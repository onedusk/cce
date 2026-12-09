"""Unified interface for the curation pipeline.

Two modes:
- CurationEngine.embedded(...) — wraps Pipeline, runs in-process
- CurationEngine.remote(base_url, api_key) — HTTP client to the REST API

Both return a JobHandle with the same interface.

Mode dispatch lives in ``curate()`` as a single ``if self._mode == "embedded"``
branch. If a third mode is ever proposed, see ADR-005 in
``docs/decompose/audit-2026-04-14/stage-1-design-pack.md`` before splitting
``CurationEngine`` into subclasses — the current two-mode dispatch was kept
deliberately flat until a concrete third-mode requirement motivates the refactor.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx

from cce.components import (
    ComponentOverrides,
    ComponentSet,
    build_components,
    build_pipeline,
    close_components,
)
from cce.config.loader import load_config, validate_required_keys
from cce.config.registry import ConfigRegistry
from cce.config.types import EngineConfig
from cce.evidence.sqlite import SQLiteEvidenceStore
from cce.evidence.store import EvidenceStore
from cce.jobs.store import JobStore
from cce.models.job import Job, JobError, JobStage, JobStatus
from cce.models.package import PublishPackage
from cce.models.request import CurationRequest
from cce.orchestrator.pipeline import Pipeline, PipelineResult
from cce.policy.types import SourcePolicy

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = {
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.REVIEW_REQUIRED,
    JobStatus.READY_FOR_APPROVAL,
}

# A finished run's write-back survives a briefly locked database (OPS-05).
_STORE_WRITE_ATTEMPTS = 3
_STORE_WRITE_RETRY_DELAY_S = 0.2


async def _store_write(write: Callable[..., Awaitable[None]], *args: object) -> None:
    """Run a job-store write, retrying it on ``sqlite3.OperationalError``."""
    for attempt in range(1, _STORE_WRITE_ATTEMPTS + 1):
        try:
            await write(*args)
            return
        except sqlite3.OperationalError as e:
            if attempt == _STORE_WRITE_ATTEMPTS:
                raise
            logger.warning(
                "Job store write failed (%s), attempt %d of %d",
                e,
                attempt,
                _STORE_WRITE_ATTEMPTS,
            )
            await asyncio.sleep(_STORE_WRITE_RETRY_DELAY_S)


async def run_pipeline_task(
    job_id: str,
    request: CurationRequest,
    policy: SourcePolicy,
    *,
    pipeline: Pipeline,
    job_store: JobStore,
    semaphore: asyncio.Semaphore,
    running_tasks: dict[str, asyncio.Task],
    on_error: Callable[[BaseException], None] | None = None,
) -> None:
    """Shared background pipeline execution.

    Used by both the API route layer and CurationEngine embedded mode.
    Updates job status through the lifecycle and stores the package whenever
    the pipeline produced one: also for a FAILED job whose earlier paths
    completed (their units only; emit-mdx still refuses it without --force).
    The package is stored before the terminal status (COR-14), and both
    writes are retried on ``sqlite3.OperationalError`` (OPS-05). When a
    write still fails, the run's own status and error are written once more;
    only a run that did not fail and whose package could not be stored is
    recorded FAILED (``pipeline_error`` at ``publish``, stage records kept).
    A cancelled run (``cancel()``, ``close()``, a caller giving up after a
    wait timeout) is recorded CANCELLED with the stage records it had and,
    like a FAILED one, a package of the paths that had finished.

    ``on_error`` receives the exception that failed the run, in memory, before
    the terminal status is stored (embedded mode hands it to the JobHandle).
    It is never stored: the API passes nothing.
    """
    job: Job | None = None
    result: PipelineResult | None = None
    # True once the run's own status and error, now on `job`, are true as
    # stored: at once for a FAILED run, else when its package is stored.
    finished = False
    # What a cancelled run had produced, handed over by the pipeline.
    cancelled: list[PipelineResult] = []
    try:
        async with semaphore:
            job = await job_store.get_job(job_id)
            if job is None:
                return
            job.status = JobStatus.RUNNING
            await job_store.update_job(job)

            result = await pipeline.run(
                request, policy, job_id=job_id, on_cancel=cancelled.append
            )
            if on_error is not None and result.error is not None:
                on_error(result.error)

            # Sync pipeline result back to stored job
            job.status = result.job.status
            job.error = result.job.error
            job.stages = result.job.stages
            job.completed_at = result.job.completed_at or datetime.now(UTC)
            finished = job.status is JobStatus.FAILED

            # Store package if produced (remap job_id to our API job ID),
            # before the terminal status: no reader sees a finished job whose
            # package is still to come (COR-14).
            if result.package:
                package = result.package.model_copy(update={"job_id": job_id})
                await _store_write(job_store.store_package, job_id, package)
            finished = True
            await _store_write(job_store.update_job, job)

    except asyncio.CancelledError:
        if job is None:
            job = await job_store.get_job(job_id)
        if job:
            job.status = JobStatus.CANCELLED
            job.completed_at = datetime.now(UTC)
            if cancelled:
                job.stages = cancelled[0].job.stages
                if cancelled[0].package:
                    package = cancelled[0].package.model_copy(update={"job_id": job_id})
                    try:
                        await _store_write(job_store.store_package, job_id, package)
                    except Exception:
                        logger.exception(
                            "Job %s: the cancelled run's package was not stored",
                            job_id,
                        )
            await job_store.update_job(job)
        raise
    except Exception as e:
        logger.exception("Pipeline failed for job %s: %s", job_id, e)
        if on_error is not None and not finished:
            on_error(e)
        if job is None:
            job = await job_store.get_job(job_id)
        if job:
            # A finished run whose write-back failed keeps its own outcome,
            # written once more (OPS-05).
            if not finished:
                job.status = JobStatus.FAILED
                job.error = JobError(
                    code="pipeline_error",
                    message=str(e),
                    # A run that returned failed storing its package.
                    stage=job.stage
                    or (JobStage.PUBLISH if result else JobStage.DISCOVER),
                )
                job.completed_at = datetime.now(UTC)
            await job_store.update_job(job)
    finally:
        # Only this run's own entry: a retry launched while this task was
        # still finishing has put its own task there (review of OPS-04).
        if running_tasks.get(job_id) is asyncio.current_task():
            running_tasks.pop(job_id, None)


async def mark_orphaned(job: Job, job_store: JobStore) -> None:
    """Record a QUEUED or RUNNING job that no task runs as FAILED (OPS-04).

    For a job a crash or kill left behind: called by a forced retry and by an
    embedded cancel, only after checking this process runs no task for it.
    """
    job.status = JobStatus.FAILED
    job.error = JobError(
        code="orphaned",
        message="No task was running this job (left by a crash or kill)",
        stage=job.stage or JobStage.DISCOVER,
    )
    job.completed_at = datetime.now(UTC)
    await job_store.update_job(job)


class JobHandle:
    """Handle to a running or completed curation job."""

    def __init__(
        self,
        job_id: str,
        *,
        # Embedded mode deps
        job_store: JobStore | None = None,
        running_tasks: dict[str, asyncio.Task] | None = None,
        engine: CurationEngine | None = None,
        # Remote mode deps
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._job_id = job_id
        self._job_store = job_store
        self._running_tasks = running_tasks
        self._engine = engine
        self._http_client = http_client
        self._error: BaseException | None = None

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def error(self) -> BaseException | None:
        """The exception that failed this job's last run, in memory only.

        Embedded mode only (always None in remote mode, until a run fails,
        and for a failure without an exception such as no evidence). An ``UnparseableResponseError`` keeps the reply text on
        ``raw_response`` for the caller to persist where it sees fit; the
        stored job and the API only ever see ``job.error``, which never
        carries reply text. Cleared by ``retry()``.
        """
        return self._error

    def _set_error(self, error: BaseException) -> None:
        self._error = error

    async def status(self) -> Job:
        """Get current job state."""
        if self._job_store is not None:
            job = await self._job_store.get_job(self._job_id)
            if job is None:
                raise ValueError(f"Job not found: {self._job_id}")
            return job
        assert self._http_client is not None
        resp = await self._http_client.get(f"/v1/curate/jobs/{self._job_id}")
        resp.raise_for_status()
        return Job.model_validate(resp.json()["data"])

    async def package(self) -> PublishPackage | None:
        """Get the completed pipeline output, or None if not yet available."""
        if self._job_store is not None:
            return await self._job_store.get_package(self._job_id)
        assert self._http_client is not None
        resp = await self._http_client.get(f"/v1/curate/jobs/{self._job_id}/package")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return PublishPackage.model_validate(resp.json()["data"])

    async def wait(self, *, poll_interval: float = 0.1, timeout: float = 600) -> Job:
        """Poll until the job reaches a terminal state."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            job = await self.status()
            if job.status in _TERMINAL_STATUSES:
                return job
            await asyncio.sleep(poll_interval)
        raise TimeoutError(f"Job {self._job_id} did not complete within {timeout}s")

    async def cancel(self) -> None:
        """Cancel a running job.

        Embedded mode: a QUEUED or RUNNING job with no task in this process
        (left by a crash or kill) is recorded FAILED with code ``orphaned``.

        Remote mode: a QUEUED or RUNNING job is cancelled and deleted on the
        server, its record included (embedded mode keeps a CANCELLED
        record). A job that already finished is left alone, in both modes.
        """
        if self._running_tasks is not None:
            task = self._running_tasks.pop(self._job_id, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            elif self._job_store is not None:
                job = await self._job_store.get_job(self._job_id)
                if job is not None and job.status in (
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                ):
                    await mark_orphaned(job, self._job_store)
            return
        assert self._http_client is not None
        # DELETE removes the job and its package: not for a finished job (CR-04).
        resp = await self._http_client.get(f"/v1/curate/jobs/{self._job_id}")
        if resp.is_success and resp.json()["data"]["status"] in _TERMINAL_STATUSES:
            return
        await self._http_client.delete(f"/v1/curate/jobs/{self._job_id}")

    async def retry(self, *, force: bool = False) -> Job:
        """Re-run the pipeline for this job.

        A QUEUED or RUNNING job is refused unless ``force`` is set and this
        process runs no task for it (a crash or kill left it behind): it is
        then recorded FAILED with code ``orphaned`` and re-queued. Force only
        when no other process is running the job (OPS-04).
        """
        if self._engine is not None:
            # A run whose status is already terminal may not have returned
            # yet: let it finish before this retry's delete_package (review
            # of COR-02; since COR-14 its package is stored before the status).
            tail = (self._running_tasks or {}).get(self._job_id)
            if tail is not None and not tail.done():
                job = await self.status()
                if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
                    await asyncio.wait({tail})
            job = await self.status()
            if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
                if not force or self._job_id in (self._running_tasks or {}):
                    raise ValueError("Job is already queued or running")
                assert self._job_store is not None
                await mark_orphaned(job, self._job_store)
            if job.request.policy_id not in self._engine._policies:
                raise ValueError(f"Policy not found: {job.request.policy_id}")
            job.status = JobStatus.QUEUED
            job.error = None
            job.stage = None
            job.progress = None
            job.stages = []
            job.completed_at = None
            self._error = None
            assert self._job_store is not None
            # The last run's package must not outlive it (COR-02).
            await self._job_store.delete_package(self._job_id)
            await self._job_store.update_job(job)
            self._engine._launch_pipeline(job, self)
            return job
        assert self._http_client is not None
        resp = await self._http_client.post(
            f"/v1/curate/jobs/{self._job_id}/retry",
            params={"force": "true"} if force else None,
        )
        resp.raise_for_status()
        return Job.model_validate(resp.json()["data"])


class CurationEngine:
    """Application facade for the curation pipeline.

    Two construction modes, selected by classmethod:
    ``embedded()`` builds and owns an in-process ``Pipeline`` (used by the
    CLI and runner scripts), and ``remote(base_url, api_key)`` becomes a
    thin HTTP client against a running CCE API server. Both modes expose
    the same ``curate() -> JobHandle`` interface; consumers don't branch.

    In embedded mode a failed run's exception is on ``JobHandle.error``, in
    memory only (e.g. ``UnparseableResponseError.raw_response``, the reply
    text): the reply text never reaches the job store, the logs or the API.
    """

    def __init__(self) -> None:
        self._mode: str = "uninitialized"
        self._config: EngineConfig | None = None
        self._pipeline: Pipeline | None = None
        self._job_store: JobStore | None = None
        self._evidence_store: EvidenceStore | None = None
        # Stores this engine opened itself; injected stores stay the caller's.
        self._owned_stores: list[SQLiteEvidenceStore | JobStore] = []
        # The set embedded() built: close() closes the providers built for it.
        self._components: ComponentSet | None = None
        self._policies: dict[str, SourcePolicy] = {}
        self._running_tasks: dict[str, asyncio.Task] = {}
        self._semaphore: asyncio.Semaphore | None = None
        self._http_client: httpx.AsyncClient | None = None

    @classmethod
    async def embedded(
        cls,
        config_path: str | None = None,
        policies_dir: str = "policies",
        taxonomies_dir: str = "taxonomies",
        path_configs_path: str | None = None,
        *,
        overrides: ComponentOverrides | None = None,
        evidence_store: EvidenceStore | None = None,
        job_store: JobStore | None = None,
    ) -> CurationEngine:
        """Create an in-process engine instance.

        Loads config, builds all components, returns ready-to-use engine.
        ``policies_dir`` / ``taxonomies_dir`` / ``path_configs_path`` feed
        ``ConfigRegistry.load`` (M06) — the registry owns path selection.
        ``overrides`` injects the caller's LLM provider(s), crawl adapter or
        embedding provider (B5); an injected provider needs no API key and
        is not closed by ``close()``.

        ``evidence_store`` / ``job_store`` (B6) are the supported way to keep
        tenants apart: one engine per tenant, each with its own stores.
        Injected stores must already be connected and are not closed by
        ``close()``. Left ``None``, both open on
        ``evidence_store.sqlite_path``, which ``CCE_EVIDENCE_SQLITE_PATH``
        overrides process-wide — so it can't separate tenants in one process.
        """
        engine = cls()
        engine._mode = "embedded"

        # Validate required keys BEFORE the registry loads optional surfaces
        # (markers, taxonomy): a missing API key must surface first, not be
        # masked by a markers error (final-review finding 3, 2026-06-09).
        config = load_config(Path(config_path) if config_path else None)
        o = overrides or ComponentOverrides()
        validate_required_keys(
            config,
            require_llm=o.llm is None,
            require_crawl=o.crawl_adapter is None,
        )

        # One registry owns every configuration surface (ADR-002, M06).
        registry = ConfigRegistry.load(
            Path("."),
            engine=config,
            policies_dir=Path(policies_dir),
            taxonomies_dir=Path(taxonomies_dir),
            path_configs_path=Path(path_configs_path) if path_configs_path else None,
        )
        engine._config = registry.engine

        try:
            # Open stores (unless the caller supplied its own — B6)
            if job_store is None:
                job_store = JobStore(db_path=engine._config.evidence_store.sqlite_path)
                await job_store.connect()
                engine._owned_stores.append(job_store)
            engine._job_store = job_store

            if evidence_store is None:
                sqlite_store = SQLiteEvidenceStore(engine._config.evidence_store)
                await sqlite_store.connect()
                engine._owned_stores.append(sqlite_store)
                evidence_store = sqlite_store
            engine._evidence_store = evidence_store

            # Build pipeline through the shared component factory (M05, ADR-001)
            engine._components = build_components(
                engine._config, registry, overrides=overrides
            )
            engine._pipeline = build_pipeline(
                engine._config, registry, engine._evidence_store, engine._components
            )
        except BaseException:
            await engine.close()  # nobody else can: the engine is never returned
            raise

        engine._policies = registry.policies

        engine._semaphore = asyncio.Semaphore(engine._config.api.max_concurrent_jobs)

        logger.info(
            "CurationEngine (embedded) ready: %d policies loaded, publish_policy=%s",
            len(engine._policies),
            engine._config.publish_policy,
        )
        return engine

    @classmethod
    def remote(
        cls,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> CurationEngine:
        """Create an HTTP client to a running CCE API server.

        ``transport`` is a test seam (audit-2026-06-09 T-04.01): pass
        ``httpx.ASGITransport(app=...)`` to drive an in-process ASGI app.
        The default (None) preserves real HTTP transport.
        """
        engine = cls()
        engine._mode = "remote"
        engine._http_client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=30.0,
            transport=transport,
        )
        return engine

    async def curate(self, request: CurationRequest) -> JobHandle:
        """Submit a curation request and return a job handle."""
        # DEFERRED (audit A2 / ADR-005): split CurationEngine into embedded/
        # remote subclasses when a third mode is proposed. Current two-mode
        # dispatch is deliberately flat.
        # See docs/decompose/audit-2026-04-14/stage-1-design-pack.md.
        if self._mode == "embedded":
            return await self._curate_embedded(request)
        return await self._curate_remote(request)

    async def close(self) -> None:
        """Release resources (DB connections, HTTP clients)."""
        # Cancel running tasks
        for task in list(self._running_tasks.values()):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._running_tasks.clear()

        for store in self._owned_stores:
            await store.close()
        self._owned_stores.clear()
        if self._components is not None:
            await close_components(self._components)
        if self._http_client is not None:
            await self._http_client.aclose()

    # -- Private --

    async def _curate_embedded(self, request: CurationRequest) -> JobHandle:
        assert self._pipeline is not None
        assert self._job_store is not None

        policy = self._policies.get(request.policy_id)
        if policy is None:
            raise ValueError(f"Policy not found: {request.policy_id}")

        job = Job(
            id=f"job_{uuid.uuid4().hex[:12]}",
            request=request,
        )
        await self._job_store.create_job(job)
        handle = JobHandle(
            job.id,
            job_store=self._job_store,
            running_tasks=self._running_tasks,
            engine=self,
        )
        self._launch_pipeline(job, handle)
        return handle

    def _launch_pipeline(self, job: Job, handle: JobHandle) -> None:
        """Launch a background pipeline task for a job."""
        policy = self._policies.get(job.request.policy_id)
        assert policy is not None
        task = asyncio.create_task(
            self._run_pipeline(job.id, job.request, policy, handle)
        )
        self._running_tasks[job.id] = task

    async def _run_pipeline(
        self,
        job_id: str,
        request: CurationRequest,
        policy: SourcePolicy,
        handle: JobHandle,
    ) -> None:
        """Background pipeline execution — delegates to shared function."""
        assert self._job_store is not None
        assert self._pipeline is not None
        assert self._semaphore is not None
        await run_pipeline_task(
            job_id,
            request,
            policy,
            pipeline=self._pipeline,
            job_store=self._job_store,
            semaphore=self._semaphore,
            running_tasks=self._running_tasks,
            on_error=handle._set_error,
        )

    async def _curate_remote(self, request: CurationRequest) -> JobHandle:
        assert self._http_client is not None
        from cce.api.schemas import JobCreateRequest

        # Map CurationRequest → JobCreateRequest (the API wire format)
        wire = JobCreateRequest(
            topic=request.topic,
            subtopics=request.subtopics,
            paths=request.paths,
            audience=request.audience,
            policy_id=request.policy_id,
            taxonomy_id=request.taxonomy_id,
            path_config_id=request.path_config_id,
            risk_profile=request.risk_profile,
            jurisdiction=(
                request.constraints.jurisdiction if request.constraints else None
            ),
            constraints=request.constraints,
            context=request.context,
        )
        resp = await self._http_client.post(
            "/v1/curate/jobs",
            json=wire.model_dump(mode="json"),
        )
        resp.raise_for_status()
        job_id = resp.json()["data"]["id"]
        return JobHandle(job_id, http_client=self._http_client)

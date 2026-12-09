"""A cancelled run keeps what it had produced.

A caller that gives up on ``wait()`` and closes the engine cancels the run.
The job used to be left CANCELLED with no stage records and no package,
whatever the run had finished by then.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cce.jobs.store import JobStore
from cce.models.job import JobStage, JobStatus
from cce.orchestrator.pipeline import Pipeline, PipelineResult
from tests.conftest import (
    MockLLMProvider,
    make_curation_request,
    make_engine_config,
    make_source_policy,
)
from tests.test_engine import _make_engine
from tests.test_orchestrator.conftest import llm as make_llm
from tests.test_orchestrator.conftest import make_adapter, verifier_json, writer_json

pytestmark = pytest.mark.integration

PATHS = ["learn", "explore"]


def _block_when_script_runs_out(
    llm: MockLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """Make ``llm`` hang on the call after its last scripted reply; the
    returned event is set once that call is waiting."""
    blocked = asyncio.Event()
    scripted = llm.complete

    async def complete(messages, **kwargs):
        if not llm._responses:
            blocked.set()
            await asyncio.Event().wait()
        return await scripted(messages, **kwargs)

    monkeypatch.setattr(llm, "complete", complete)
    return blocked


async def _cancel_run(
    sqlite_store, monkeypatch, *replies: str
) -> tuple[list[PipelineResult], asyncio.Task]:
    """Run two paths on ``replies``, cancel once the script runs out."""
    llm = make_llm(*replies)
    blocked = _block_when_script_runs_out(llm, monkeypatch)
    pipeline = Pipeline(
        config=make_engine_config(),
        crawl_adapter=make_adapter(),
        evidence_store=sqlite_store,
        llm=llm,
    )
    handed_over: list[PipelineResult] = []
    task = asyncio.create_task(
        pipeline.run(
            make_curation_request(paths=PATHS),
            make_source_policy(),
            on_cancel=handed_over.append,
        )
    )
    await asyncio.wait_for(blocked.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return handed_over, task


async def test_cancelled_pipeline_hands_over_its_finished_path(
    sqlite_store, monkeypatch
):
    [partial], _ = await _cancel_run(
        sqlite_store, monkeypatch, writer_json(), verifier_json()
    )

    assert partial.job.status is JobStatus.CANCELLED
    assert partial.job.stage is JobStage.WRITE  # where it was, not PUBLISH
    stages = [rec.stage for rec in partial.job.stages]
    assert stages == [
        JobStage.DISCOVER,
        JobStage.WRITE,
        JobStage.VERIFY,
        JobStage.PUBLISH,
    ]
    assert [unit.path for unit in partial.package.units] == ["learn"]
    [record] = partial.package.verification
    assert (record.path, record.decision) == ("learn", "pass")


async def test_cancelled_pipeline_with_no_finished_path_keeps_its_stages(
    sqlite_store, monkeypatch
):
    [partial], _ = await _cancel_run(sqlite_store, monkeypatch)

    assert partial.package is None
    assert partial.job.status is JobStatus.CANCELLED
    assert [rec.stage for rec in partial.job.stages] == [JobStage.DISCOVER]


async def test_wait_timeout_then_close_keeps_the_finished_path(
    tmp_path: Path, monkeypatch
):
    """The live failure: ``wait()`` times out, the caller closes the engine,
    and the first article, already written and verified, is gone."""
    engine = await _make_engine(
        tmp_path, monkeypatch, llm_responses=[writer_json(), verifier_json()]
    )
    try:
        blocked = _block_when_script_runs_out(
            engine._pipeline._writer._llm, monkeypatch
        )
        handle = await engine.curate(
            make_curation_request(paths=PATHS, policy_id="test-policy")
        )
        await asyncio.wait_for(blocked.wait(), timeout=5)
        with pytest.raises(TimeoutError):
            await handle.wait(timeout=0.05)
    finally:
        await engine.close()

    store = JobStore(db_path=tmp_path / "engine_test.db")
    await store.connect()
    try:
        job = await store.get_job(handle.job_id)
        package = await store.get_package(handle.job_id)
    finally:
        await store.close()

    assert job.status is JobStatus.CANCELLED
    assert job.completed_at is not None
    assert [rec.stage for rec in job.stages] == [
        JobStage.DISCOVER,
        JobStage.WRITE,
        JobStage.VERIFY,
        JobStage.PUBLISH,
    ]
    assert package.job_id == handle.job_id
    assert [unit.path for unit in package.units] == ["learn"]
    assert [record.path for record in package.verification] == ["learn"]

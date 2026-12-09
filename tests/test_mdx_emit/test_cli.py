"""Tests for the emit-mdx CLI command."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cce.cli import app
from cce.jobs.store import JobStore
from cce.models.content import Citation
from cce.models.job import JobStatus
from tests.conftest import (
    make_content_unit,
    make_curation_request,
    make_evidence,
    make_job,
    make_publish_package,
)

pytestmark = pytest.mark.integration

runner = CliRunner()


async def _seed_store(
    db_path: Path, status: JobStatus = JobStatus.COMPLETED
) -> tuple[str, str]:
    """Seed a job store with a job (completed by default) + package.
    Returns (job_id, topic)."""
    store = JobStore(db_path=db_path)
    await store.connect()
    try:
        ev = make_evidence(id="ev_cli_1", url="https://example.com/1")
        unit = make_content_unit(
            path="learn",
            content="## CLI Test\n\nA claim [ev:ev_cli_1].",
            citations=[Citation(evidence_id="ev_cli_1", url="https://example.com/1")],
        )
        job = make_job(
            status=status,
            request=make_curation_request(
                topic="cli test topic",
                paths=["learn"],
                policy_id="test-policy",
            ),
        )
        pkg = make_publish_package(
            job_id=job.id,
            units=[unit],
            evidence=[ev],
        )
        await store.create_job(job)
        await store.store_package(job.id, pkg)
        return job.id, "cli test topic"
    finally:
        await store.close()


def _run_emit(*args: str, db_path: Path, target: Path) -> object:
    """Invoke the emit-mdx CLI with a config pointing to the test DB."""
    # Write a minimal config YAML that points to our test DB
    config_path = db_path.parent / "config.yaml"
    config_path.write_text(f"evidence_store:\n  sqlite_path: {db_path}\n")
    return runner.invoke(
        app,
        ["emit-mdx", *args, "--target", str(target), "--config", str(config_path)],
    )


class TestEmitMdxCli:
    def test_happy_path_by_job(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit("--job", job_id, db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert "Emitted:" in result.output
        assert "learn/page.mdx" in result.output
        # Verify files exist
        topic_dirs = [d for d in target.iterdir() if d.is_dir()]
        assert len(topic_dirs) == 1
        assert (topic_dirs[0] / "learn" / "page.mdx").exists()

    def test_happy_path_by_topic(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        _, topic = asyncio.run(_seed_store(db_path))

        result = _run_emit("--topic", topic, db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert "Emitted:" in result.output
        # Audit 2.1: the --topic value is slugified before it names a directory.
        assert [p.name for p in target.iterdir()] == ["cli-test-topic"]

    def test_missing_job_and_topic(self, tmp_path):
        target = tmp_path / "content"
        target.mkdir()
        config_path = tmp_path / "config.yaml"
        config_path.write_text("evidence_store:\n  sqlite_path: dummy.db\n")

        result = runner.invoke(
            app,
            ["emit-mdx", "--target", str(target), "--config", str(config_path)],
        )

        assert result.exit_code == 1
        assert "provide --job, --topic, or --all" in result.output

    def test_nonexistent_job(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        # Seed to create the DB schema, but use a fake job ID
        asyncio.run(_seed_store(db_path))

        result = _run_emit("--job", "job_nonexistent", db_path=db_path, target=target)

        assert result.exit_code == 1
        assert "no package found" in result.output

    def test_nonexistent_target(self, tmp_path):
        db_path = tmp_path / "test.db"
        asyncio.run(_seed_store(db_path))

        result = _run_emit(
            "--job",
            "job_any",
            db_path=db_path,
            target=tmp_path / "nonexistent",
        )

        assert result.exit_code == 1
        assert "does not exist" in result.output

    def test_no_completed_jobs_for_topic(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        # Seed DB with schema but search for a topic that doesn't exist
        asyncio.run(_seed_store(db_path))

        result = _run_emit("--topic", "unknown-topic", db_path=db_path, target=target)

        assert result.exit_code == 1
        assert "no completed jobs" in result.output

    def test_all_flag(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        asyncio.run(_seed_store(db_path))

        result = _run_emit("--all", db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert "Emitted:" in result.output
        assert "1 topic(s)" in result.output

    def test_dry_run_no_files_written(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit("--dry-run", "--job", job_id, db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert "Would emit:" in result.output
        assert "no files written" in result.output
        # Verify no files were actually created
        content_dirs = [d for d in target.iterdir() if d.is_dir()]
        assert len(content_dirs) == 0

    def test_verbose_shows_stats(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()

        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit("--verbose", "--job", job_id, db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert "citations" in result.output
        assert "KB" in result.output


class TestEmitAllNewestPerTopic:
    """SEC-07: --all emits the newest completed job of each topic directory.
    It used to write every job newest-first, so the oldest run won."""

    @staticmethod
    async def _seed(db_path: Path) -> dict[str, str]:
        from datetime import UTC, datetime, timedelta

        day0 = datetime(2026, 9, 1, tzinfo=UTC)
        store = JobStore(db_path=db_path)
        await store.connect()
        ids: dict[str, str] = {}
        try:
            for name, topic, day, with_package in [
                ("same_slug_oldest", "Sleep Hygiene!", 0, True),
                ("older", "sleep hygiene", 1, True),
                ("newer", "sleep hygiene", 2, True),
                ("other_with_package", "other topic", 1, True),
                ("other_newest_no_package", "other topic", 3, False),
            ]:
                job = make_job(
                    status=JobStatus.COMPLETED,
                    created_at=day0 + timedelta(days=day),
                    request=make_curation_request(topic=topic, paths=["learn"]),
                )
                await store.create_job(job)
                if with_package:
                    unit = make_content_unit(
                        path="learn", content=f"## {name} run\n\nA claim [ev:ev_1]."
                    )
                    await store.store_package(
                        job.id,
                        make_publish_package(
                            job_id=job.id,
                            units=[unit],
                            evidence=[make_evidence(id="ev_1")],
                        ),
                    )
                ids[name] = job.id
            return ids
        finally:
            await store.close()

    def test_newest_completed_job_per_topic_wins(self, tmp_path):
        import json

        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        ids = asyncio.run(self._seed(db_path))

        result = _run_emit("--all", db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert sorted(p.name for p in target.iterdir()) == [
            "other-topic",
            "sleep-hygiene",
        ]
        sleep = target / "sleep-hygiene"
        assert "newer run" in (sleep / "learn" / "page.mdx").read_text()
        assert json.loads((sleep / "meta.json").read_text())["jobId"] == ids["newer"]
        # A newest job without a package doesn't hide the older one that has one.
        other = target / "other-topic"
        assert "other_with_package run" in (other / "learn" / "page.mdx").read_text()
        assert f"Skipped: {ids['older']}" in result.output
        assert f"Skipped: {ids['same_slug_oldest']}" in result.output
        assert "2 topic(s)" in result.output

    def test_dry_run_lists_each_topic_once(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        asyncio.run(self._seed(db_path))

        result = _run_emit("--all", "--dry-run", db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert result.output.count("Would emit: sleep-hygiene/") == 1
        assert "2 topic(s), no files written" in result.output


class TestEmitJobStatusGuard:
    """B8: emit-mdx --job refuses a job that isn't completed unless --force."""

    @pytest.mark.parametrize(
        "status",
        [
            JobStatus.REVIEW_REQUIRED,
            JobStatus.READY_FOR_APPROVAL,
            # A failed job can carry the package of the paths that completed.
            JobStatus.FAILED,
            # So can a cancelled one.
            JobStatus.CANCELLED,
        ],
    )
    def test_non_completed_job_is_refused(self, tmp_path, status):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path, status))

        result = _run_emit("--job", job_id, db_path=db_path, target=target)

        assert result.exit_code == 1
        assert f"job status '{status.value}'" in result.output
        assert "--force" in result.output
        assert list(target.iterdir()) == []

    def test_all_skips_a_cancelled_job_with_a_package(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        asyncio.run(_seed_store(db_path, JobStatus.CANCELLED))

        result = _run_emit("--all", db_path=db_path, target=target)

        assert result.exit_code == 1
        assert "no completed jobs found" in result.output
        assert list(target.iterdir()) == []

    def test_failed_job_without_a_package_names_its_status(self, tmp_path):
        """Review of B8: the CHANGELOG promises the status is named; a failed
        job has no package, so the no-package error now carries it."""

        async def seed_failed() -> str:
            store = JobStore(db_path=tmp_path / "test.db")
            await store.connect()
            try:
                job = make_job(status=JobStatus.FAILED)
                await store.create_job(job)
                return job.id
            finally:
                await store.close()

        target = tmp_path / "content"
        target.mkdir()
        job_id = asyncio.run(seed_failed())

        result = _run_emit("--job", job_id, db_path=tmp_path / "test.db", target=target)

        assert result.exit_code == 1
        assert f"no package found for job {job_id} (job status 'failed')" in (
            result.output
        )

    def test_dry_run_is_refused_too(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path, JobStatus.REVIEW_REQUIRED))

        result = _run_emit("--job", job_id, "--dry-run", db_path=db_path, target=target)

        assert result.exit_code == 1
        assert "review_required" in result.output

    def test_force_emits_a_review_job(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path, JobStatus.REVIEW_REQUIRED))

        result = _run_emit("--job", job_id, "--force", db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        assert any(target.rglob("page.mdx"))


class TestCiteBy:
    """B12: --cite-by evidence keys footnotes by evidence ID with locators."""

    def test_cite_by_evidence_writes_locators(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit(
            "--job", job_id, "--cite-by", "evidence", db_path=db_path, target=target
        )

        assert result.exit_code == 0, result.output
        [page] = list(target.rglob("page.mdx"))
        assert '"locator": "chunk:0"' in page.read_text()

    def test_default_keying_has_no_locator_in_the_page(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit("--job", job_id, db_path=db_path, target=target)

        assert result.exit_code == 0, result.output
        [page] = list(target.rglob("page.mdx"))
        assert '"locator"' not in page.read_text()

    def test_unknown_cite_by_is_rejected(self, tmp_path):
        db_path = tmp_path / "test.db"
        target = tmp_path / "content"
        target.mkdir()
        job_id, _ = asyncio.run(_seed_store(db_path))

        result = _run_emit(
            "--job", job_id, "--cite-by", "page", db_path=db_path, target=target
        )

        assert result.exit_code == 1
        assert "unknown --cite-by 'page'" in result.output

"""Direct unit tests for the M07 pipeline phase helpers (T-07.06).

Pins branches previously reachable only through full Pipeline.run()
integration runs: terminal-decision interpretation (the audit-1.1-era
FAIL-only fix), score/edit phase gating (humanization disabled / scorer
pass / editor citation-drift fallback), draft_source provenance
(finding 1.5), and explicit (path, iteration) grouping invariance
(T-07.05).
"""

from __future__ import annotations

import logging
import random
from datetime import UTC, datetime

import pytest

from cce.config.types import VerifierConfig, WriterConfig
from cce.models.content import Citation, ClaimMapping
from cce.models.job import Job, JobStage, JobStatus, StageRecord
from cce.models.style import StyleScores
from cce.orchestrator.pipeline import (
    Pipeline,
    _build_sibling_digest,
    _per_path_iteration_counts,
    _zero_tokens,
)
from cce.synthesis.editor import EditorOutput
from cce.verification.gate import GateDecision, GateResult
from cce.verification.verifier import VerificationReport
from tests.conftest import (
    MockCrawlAdapter,
    MockLLMProvider,
    make_content_unit,
    make_curation_request,
    make_engine_config,
    make_evidence,
    make_verification_report,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fakes / builders
# ---------------------------------------------------------------------------


def _pipeline(**kwargs) -> Pipeline:
    """Pipeline wired with protocol fakes; the helpers under test do no I/O."""
    return Pipeline(
        config=make_engine_config(),
        crawl_adapter=MockCrawlAdapter(),
        evidence_store=None,  # type: ignore[arg-type] — unused by these helpers
        llm=MockLLMProvider(),
        **kwargs,
    )


def _gate_result(decision: GateDecision, iteration: int = 1) -> GateResult:
    return GateResult(
        decision=decision,
        confidence=0.0,
        coverage=0.0,
        feedback="",
        report=VerificationReport(),
        iteration=iteration,
    )


def _style_scores(*, humanization_pass: bool) -> StyleScores:
    return StyleScores(
        sentence_length_stddev=20.0,
        suppressed_vocab_hits=0,
        type_token_ratio=0.80,
        formulaic_transition_count=0,
        contrastive_frame_count=0,
        hedging_phrase_count=0,
        em_dash_count=0,
        word_count=100,
        humanization_pass=humanization_pass,
    )


class _StubScorer:
    """Protocol-compliant scorer stub with a fixed humanization verdict."""

    def __init__(self, *, humanization_pass: bool) -> None:
        self._pass = humanization_pass

    def score(self, content: str) -> StyleScores:
        return _style_scores(humanization_pass=self._pass)


class _StubEditor:
    """Protocol-compliant editor stub returning a scripted EditorOutput."""

    def __init__(self, output: EditorOutput) -> None:
        self._output = output
        self.calls = 0

    async def edit(self, unit, *, path_config=None, scores=None, annotations=None):
        self.calls += 1
        return self._output


def _editor_output(*, content: str, preserved: bool) -> EditorOutput:
    return EditorOutput(
        edited_content=content,
        notes="",
        citations_preserved=preserved,
        word_count_before=10,
        word_count_after=len(content.split()),
        raw_response="",
        token_usage={"input_tokens": 7, "output_tokens": 3},
    )


def _job() -> Job:
    return Job(id="job_test", request=make_curation_request())


# ---------------------------------------------------------------------------
# _interpret_terminal_decisions — truth table
# ---------------------------------------------------------------------------


class TestInterpretTerminalDecisions:
    def _interpret(self, by_path: dict[str, list[GateResult]]) -> JobStatus:
        pipeline = _pipeline()
        paths = list(by_path)
        flat = [gr for group in by_path.values() for gr in group]
        return pipeline._interpret_terminal_decisions(flat, paths, by_path)

    def test_all_pass_yields_completed(self):
        status = self._interpret(
            {
                "blog": [_gate_result(GateDecision.PASS)],
                "faq": [_gate_result(GateDecision.PASS)],
            }
        )
        assert status == JobStatus.COMPLETED

    def test_any_review_yields_review_required(self):
        status = self._interpret(
            {
                "blog": [_gate_result(GateDecision.PASS)],
                "faq": [_gate_result(GateDecision.REVIEW)],
            }
        )
        assert status == JobStatus.REVIEW_REQUIRED

    def test_fail_only_yields_review_required(self):
        """Pins the audit-1.1-era fix: FAIL with no REVIEW must not COMPLETE."""
        status = self._interpret(
            {
                "blog": [_gate_result(GateDecision.FAIL)],
                "faq": [_gate_result(GateDecision.FAIL)],
            }
        )
        assert status == JobStatus.REVIEW_REQUIRED

    def test_mixed_pass_and_fail_yields_review_required(self):
        status = self._interpret(
            {
                "blog": [_gate_result(GateDecision.PASS)],
                "faq": [_gate_result(GateDecision.FAIL)],
            }
        )
        assert status == JobStatus.REVIEW_REQUIRED

    def test_terminal_decision_uses_max_iteration_not_list_order(self):
        """T-07.05: within a path, the highest iteration is terminal even
        when the group's list order is shuffled."""
        status = self._interpret(
            {
                "blog": [
                    _gate_result(GateDecision.PASS, iteration=2),
                    _gate_result(GateDecision.FAIL, iteration=1),
                ],
            }
        )
        assert status == JobStatus.COMPLETED

    def test_empty_path_group_is_terminal_fail(self):
        """A path whose writer produced no content contributes zero gate
        results — terminal FAIL, so the job routes to review."""
        status = self._interpret(
            {
                "blog": [_gate_result(GateDecision.PASS)],
                "faq": [],
            }
        )
        assert status == JobStatus.REVIEW_REQUIRED

    def test_flat_list_fallback_without_by_path(self):
        """Direct callers without the by-path mapping use the legacy
        iteration-boundary partitioning."""
        pipeline = _pipeline()
        status = pipeline._interpret_terminal_decisions(
            [_gate_result(GateDecision.PASS)], ["blog"]
        )
        assert status == JobStatus.COMPLETED


class TestPublishPolicy:
    """B8: under publish_policy=human no job reaches COMPLETED by itself."""

    def _interpret(self, by_path, policy: str) -> JobStatus:
        pipeline = Pipeline(
            config=make_engine_config(publish_policy=policy),
            crawl_adapter=MockCrawlAdapter(),
            evidence_store=None,  # type: ignore[arg-type]
            llm=MockLLMProvider(),
        )
        flat = [gr for group in by_path.values() for gr in group]
        return pipeline._interpret_terminal_decisions(flat, list(by_path), by_path)

    @pytest.mark.parametrize(
        "decisions",
        [
            combo
            for n in (1, 2, 3)
            for combo in __import__("itertools").product(
                [GateDecision.PASS, GateDecision.FAIL, GateDecision.REVIEW, None],
                repeat=n,
            )
        ],
    )
    def test_human_policy_never_completes(self, decisions):
        by_path = {
            f"p{i}": ([] if d is None else [_gate_result(d)])
            for i, d in enumerate(decisions)
        }
        status = self._interpret(by_path, "human")
        assert status != JobStatus.COMPLETED
        if all(d == GateDecision.PASS for d in decisions):
            assert status == JobStatus.READY_FOR_APPROVAL
        else:
            assert status == JobStatus.REVIEW_REQUIRED

    def test_auto_policy_still_completes_on_all_pass(self):
        status = self._interpret({"blog": [_gate_result(GateDecision.PASS)]}, "auto")
        assert status == JobStatus.COMPLETED


# ---------------------------------------------------------------------------
# _score_draft — humanization gating branches
# ---------------------------------------------------------------------------


class TestScoreDraft:
    def test_humanization_disabled_is_noop(self):
        """scorer=None → unit unchanged, no style scores, no SCORE record."""
        pipeline = _pipeline()
        unit = make_content_unit()
        job = _job()

        scored, style = pipeline._score_draft(unit, "blog", job)

        assert scored is unit
        assert style is None
        assert job.stages == []

    def test_scorer_pass_records_score_stage(self):
        pipeline = _pipeline(scorer=_StubScorer(humanization_pass=True))  # type: ignore[arg-type]
        unit = make_content_unit()
        job = _job()

        scored, style = pipeline._score_draft(unit, "blog", job)

        assert style is not None and style.humanization_pass is True
        assert scored.style_scores == style
        [rec] = job.stages
        assert rec.stage == JobStage.SCORE
        assert rec.path == "blog"
        assert rec.metrics is not None
        assert rec.metrics["path"] == "blog"
        assert rec.metrics["humanization_pass"] is True

    def test_scorer_runs_without_job_record(self):
        """job=None (direct loop invocation outside the full pipeline)
        still scores but appends nothing."""
        pipeline = _pipeline(scorer=_StubScorer(humanization_pass=False))  # type: ignore[arg-type]
        unit = make_content_unit()

        scored, style = pipeline._score_draft(unit, "blog", None)

        assert style is not None and style.humanization_pass is False
        assert scored.style_scores == style


# ---------------------------------------------------------------------------
# _edit_draft — editor success vs citation-drift fallback (finding 1.5)
# ---------------------------------------------------------------------------


class TestEditDraft:
    async def _edit(
        self,
        *,
        preserved: bool,
        content: str = "Rewritten [ev:test_001].",
        token_usage: dict | None = None,
    ):
        editor = _StubEditor(_editor_output(content=content, preserved=preserved))
        pipeline = _pipeline(editor=editor)  # type: ignore[arg-type]
        unit = make_content_unit()
        job = _job()
        edited = await pipeline._edit_draft(
            unit,
            style_scores=_style_scores(humanization_pass=False),
            path_evidence=[make_evidence()],
            path_config=None,
            path="blog",
            iteration=1,
            job=job,
            token_usage=token_usage,
            log=logging.getLogger("test_pipeline_helpers"),
        )
        return unit, edited, job

    async def test_editor_success_sets_draft_source_editor(self):
        original, edited, job = await self._edit(preserved=True)

        assert edited.content == "Rewritten [ev:test_001]."
        assert edited.draft_source == "editor"
        [rec] = job.stages
        assert rec.stage == JobStage.EDIT
        assert rec.path == "blog"
        assert rec.metrics is not None
        assert rec.metrics["citations_preserved"] is True

    async def test_citation_drift_falls_back_to_writer_draft(self):
        """Editor output dropped a citation → the writer's draft is retained
        and draft_source stays 'writer'."""
        original, edited, job = await self._edit(
            preserved=False, content="Rewrite without the marker."
        )

        assert edited is original
        assert edited.draft_source == "writer"
        assert "without the marker" not in edited.content
        [rec] = job.stages
        assert rec.stage == JobStage.EDIT
        assert rec.metrics is not None
        assert rec.metrics["citations_preserved"] is False

    async def test_editor_tokens_thread_into_per_path_dict(self):
        """Token accumulation threads the per-path dict (audit P1 pattern)."""
        tokens = _zero_tokens()
        await self._edit(preserved=True, token_usage=tokens)

        assert tokens["input_tokens"] == 7
        assert tokens["output_tokens"] == 3


# ---------------------------------------------------------------------------
# _apply_verification_scores — provenance survives the score update
# ---------------------------------------------------------------------------


class TestApplyVerificationScores:
    def test_preserves_draft_source_and_aggregates_tags(self):
        """The pre-M07 9-field ContentUnit reconstruction would have reset
        draft_source to its default; model_copy + with_scores must not."""
        ev = make_evidence(tags=["sleep", "memory"])
        unit = make_content_unit(
            content=f"Sleep helps memory [ev:{ev.id}].",
            citations=[Citation(evidence_id=ev.id, url=ev.url)],
            draft_source="editor",
            style_scores=_style_scores(humanization_pass=True),
        )
        report = make_verification_report()
        lookup = {ev.id: ev}

        result = Pipeline._apply_verification_scores(unit, report, lookup, lookup)

        assert result.draft_source == "editor"
        assert result.style_scores == unit.style_scores
        assert result.tags == ["memory", "sleep"]
        assert result.scores.confidence == report.confidence_score
        assert result.scores.coverage == report.pass_rate
        assert result.scores.source_diversity == 1.0

    def test_citations_are_rebuilt_from_the_markers_in_the_content(self):
        """COR-13: citations came from the model's citations_used list, which
        can disagree with the markers the page's footnotes are built from.
        They now follow the markers: first-appearance order, one per ID, in
        the canonical ID form, and only IDs the path's evidence holds."""
        a, b, c, unused = (
            make_evidence(id=f"ev_{n}", url=f"https://{n}.example/x", tags=[n])
            for n in ("aaa", "bbb", "ccc", "ddd")
        )
        beyond_cap = make_evidence(id="ev_eee", tags=["eee"])
        content = (
            "Second source first [ev:ev_bbb]. Bare form [ev_aaa]. No prefix "
            "[ev:ccc]. Repeated [ev:ev_bbb]. Unknown [ev:ev_zzz]. Beyond the "
            "path's cap [ev:ev_eee]."
        )
        unit = make_content_unit(
            content=content,
            # What the model listed: one cited ID missing, one never cited.
            citations=[
                Citation(evidence_id=a.id, url=a.url),
                Citation(evidence_id=unused.id, url=unused.url),
            ],
        )
        path_lookup = {ev.id: ev for ev in (a, b, c, unused)}
        job_lookup = {**path_lookup, beyond_cap.id: beyond_cap}

        result = Pipeline._apply_verification_scores(
            unit, make_verification_report(), job_lookup, path_lookup
        )

        assert result.citations == [
            Citation(evidence_id=ev.id, url=ev.url) for ev in (b, a, c)
        ]
        assert result.tags == ["aaa", "bbb", "ccc"]
        # 3 of the path's 4 source URLs, as the writer computes it.
        assert result.scores.source_diversity == 0.75
        # Markers that don't resolve stay in the content, for the gate and emit.
        assert result.content == content

    def test_no_marker_means_no_citation_and_zero_diversity(self):
        ev = make_evidence()
        unit = make_content_unit(
            content="No marker here.",
            citations=[Citation(evidence_id=ev.id, url=ev.url)],
        )
        report = make_verification_report()

        result = Pipeline._apply_verification_scores(
            unit, report, {ev.id: ev}, {ev.id: ev}
        )
        no_evidence = Pipeline._apply_verification_scores(unit, report, {}, {})

        assert result.citations == []
        assert result.scores.source_diversity == 0.0
        assert no_evidence.scores.source_diversity == 0.0


# ---------------------------------------------------------------------------
# _per_path_iteration_counts — explicit grouping, order invariance (T-07.05)
# ---------------------------------------------------------------------------


def _write_record(path: str, iteration: int) -> StageRecord:
    return StageRecord(
        stage=JobStage.WRITE,
        path=path,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        metrics={"path": path, "iterations": iteration},
    )


class TestPerPathIterationCountsGrouping:
    def test_stage_order_shuffle_does_not_change_output(self):
        records = [
            _write_record(p, i)
            for p, n in (("a", 2), ("b", 3), ("c", 1))
            for i in range(1, n + 1)
        ]
        rng = random.Random(1337)

        for _ in range(10):
            rng.shuffle(records)
            job = Job(id="j1", request=make_curation_request(paths=["a", "b", "c"]))
            job.stages.extend(records)
            assert _per_path_iteration_counts(job, ["a", "b", "c"]) == [2, 3, 1]

    def test_metrics_path_fallback_for_pre_m07_records(self):
        """Records stored before StageRecord.path existed group via
        metrics['path']."""
        legacy = StageRecord(
            stage=JobStage.WRITE,
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            metrics={"path": "a", "iterations": 4},
        )
        job = Job(id="j1", request=make_curation_request(paths=["a"]))
        job.stages.append(legacy)

        assert legacy.path is None
        assert _per_path_iteration_counts(job, ["a"]) == [4]


# ---------------------------------------------------------------------------
# _build_sibling_digest — claims path, empty input, heading fallback (M03)
# ---------------------------------------------------------------------------


class TestBuildSiblingDigest:
    def test_empty_units_returns_empty_string(self):
        assert _build_sibling_digest([]) == ""

    def test_claims_path_lists_evidence_map_claims_under_path_heading(self):
        unit = make_content_unit(
            path="learn",
            evidence_map=[
                ClaimMapping(
                    claim="Loneliness affects 16% of people", evidence_ids=["e1"]
                ),
                ClaimMapping(
                    claim="Isolation raises heart-disease risk 29%", evidence_ids=["e2"]
                ),
            ],
        )

        digest = _build_sibling_digest([unit])

        assert "## From the 'learn' article:" in digest
        assert "- Loneliness affects 16% of people" in digest
        assert "- Isolation raises heart-disease risk 29%" in digest

    def test_claims_capped_at_25(self):
        unit = make_content_unit(
            path="learn",
            evidence_map=[
                ClaimMapping(claim=f"claim {i}", evidence_ids=[]) for i in range(40)
            ],
        )

        digest = _build_sibling_digest([unit])

        assert digest.count("- claim ") == 25

    def test_empty_evidence_map_falls_back_to_content_headings(self):
        """Degraded (non-JSON) writer parse yields evidence_map=[]; the digest
        falls back to the draft's own '#' headings so it stays non-empty."""
        unit = make_content_unit(
            path="explore",
            content=(
                "# Eight Dimensions\n\nSome prose here.\n\n"
                "## Curated Resources\n\nMore prose."
            ),
            evidence_map=[],
        )

        digest = _build_sibling_digest([unit])

        assert digest != ""
        assert "- Eight Dimensions" in digest
        assert "- Curated Resources" in digest

    def test_lists_the_evidence_each_sibling_cites(self):
        """Later writers are told which evidence is already used, per sibling,
        in citation order; a sibling that cites nothing gets no such line."""
        cited = make_content_unit(
            path="learn",
            evidence_map=[ClaimMapping(claim="A", evidence_ids=["ev_b"])],
            citations=[
                Citation(evidence_id="ev_b", url="https://b.example"),
                Citation(evidence_id="ev_a", url="https://a.example"),
            ],
        )
        uncited = make_content_unit(
            path="explore",
            evidence_map=[ClaimMapping(claim="B", evidence_ids=[])],
            citations=[],
        )

        learn, explore = _build_sibling_digest([cited, uncited]).split("\n\n")

        assert learn.endswith("- A\nEvidence it cites: ev_b, ev_a")
        assert "Evidence it cites" not in explore

    def test_multiple_units_each_get_their_own_heading(self):
        u1 = make_content_unit(
            path="learn",
            evidence_map=[ClaimMapping(claim="A", evidence_ids=[])],
        )
        u2 = make_content_unit(
            path="explore",
            evidence_map=[ClaimMapping(claim="B", evidence_ids=[])],
        )

        digest = _build_sibling_digest([u1, u2])

        assert "## From the 'learn' article:" in digest
        assert "## From the 'explore' article:" in digest


# ---------------------------------------------------------------------------
# Writer / verifier call config (B1)
# ---------------------------------------------------------------------------


def test_pipeline_passes_writer_and_verifier_config():
    """B1: the Pipeline hands EngineConfig.writer/verifier to its agents."""
    writer_cfg = WriterConfig(temperature=0.35)
    verifier_cfg = VerifierConfig(temperature=0.05)
    pipeline = Pipeline(
        config=make_engine_config(writer=writer_cfg, verifier=verifier_cfg),
        crawl_adapter=MockCrawlAdapter(),
        evidence_store=None,  # type: ignore[arg-type] — unused here
        llm=MockLLMProvider(),
    )

    assert pipeline._writer._config == writer_cfg
    assert pipeline._verifier._config == verifier_cfg


def test_draft_rank_puts_a_one_sentence_draft_below_a_full_one():
    """A one-claim draft scores confidence 1.0; ranking on confidence alone
    would keep it over a full draft with a few flagged claims."""
    from cce.orchestrator.pipeline import _draft_rank

    def result(iteration: int, confidence: float, **counts: int) -> GateResult:
        return GateResult(
            decision=GateDecision.FAIL,
            confidence=confidence,
            coverage=0.0,
            feedback="",
            report=VerificationReport(**counts),
            iteration=iteration,
        )

    full = result(1, 0.85, total_claims=35, supported=30, unsupported=5)
    stub = result(2, 1.0, total_claims=1, supported=1)
    cleaner = result(3, 0.9, total_claims=30, supported=28, uncited=2)

    assert max([full, stub, cleaner], key=_draft_rank) is cleaner
    assert max([full, stub], key=_draft_rank) is full
    # Equal counts: the higher confidence, then the later iteration.
    assert _draft_rank(result(2, 0.5, supported=3)) > _draft_rank(
        result(1, 0.5, supported=3)
    )

"""Oráculo determinístico offline para `ff-jobs reevaluate` (0 HTTP, 0 tokens)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import InvalidStateTransitionError, JobRepository, JobStatus
from ff_jobs.reevaluate import reevaluate_cutoff_jobs, retry_failed_builds
from ff_jobs.schemas import (
    CutoffDetails,
    DismissReasonCode,
    DismissSource,
    EvidenceGraph,
    EvidenceItem,
    JobSpec,
)

FIXED_NOW = datetime(2026, 12, 26, 16, 0, 0, tzinfo=UTC)


class _FixedClock:
    def __init__(self, dt: datetime = FIXED_NOW) -> None:
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt


def _fail_llm() -> Any:
    raise AssertionError("LLM não pode ser chamado em ff-jobs reevaluate (0 tokens)!")


def _fail_rebase() -> Any:
    raise AssertionError("Rebase API não pode ser chamada em ff-jobs reevaluate (0 HTTP)!")


def _make_updated_graph() -> EvidenceGraph:
    return EvidenceGraph(
        items=[
            EvidenceItem(
                id="code:r:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:1|file:app.py",
                repo="r",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:r:go",
                term="Go",
                source_type="code_authored",
                pointer="commit:2|file:main.go",
                repo="r",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:r:docker",
                term="Docker",
                source_type="code_authored",
                pointer="commit:3|dockerfile:Dockerfile:1",
                repo="r",
                verified_import=True,
            ),
        ]
    )


def _seed_reevaluate_db(db_path: Path) -> JobRepository:
    recent_ts = FIXED_NOW - timedelta(days=1)
    repo = JobRepository(db_path, clock=_FixedClock(recent_ts))

    # 1. Vaga cutoff que vai passar após atualizar EvidenceGraph (Python -> Python, Go, Docker)
    spec_pass = JobSpec(must_haves=["Python", "Go", "Docker"], detected_language="pt")
    repo.upsert_new_job("cutoff-will-pass", "PassCo", "Senior Backend", "https://p.test/1")
    repo.mark_dismissed(
        "cutoff-will-pass",
        reason="Cobertura de must_haves insuficiente: 0.33 < 0.60",
        match_score=0.33,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        job_spec=spec_pass,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.33,
            weighted_score=0.33,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["Go", "Docker"],
            reasons=["Cobertura de must_haves insuficiente: 0.33 < 0.60"],
        ),
    )

    # 2. Vaga cutoff que permanece reprovada
    spec_fail = JobSpec(must_haves=["Python", "Rust", "Haskell"], detected_language="pt")
    repo.upsert_new_job("cutoff-still-fails", "FailCo", "Staff Eng", "https://f.test/2")
    repo.mark_dismissed(
        "cutoff-still-fails",
        reason="Cobertura de must_haves insuficiente: 0.33 < 0.60",
        match_score=0.33,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        job_spec=spec_fail,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.33,
            weighted_score=0.33,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["Rust", "Haskell"],
            reasons=["Cobertura de must_haves insuficiente: 0.33 < 0.60"],
        ),
    )

    # 3. Vaga cutoff barrada por hard_exclusion presente na descrição
    spec_excl = JobSpec(must_haves=["Python"], detected_language="pt")
    repo.upsert_new_job(
        "cutoff-hard-excl",
        "ExclCo",
        "Architect",
        "https://e.test/3",
        raw_payload={"description": "Stack principal: Salesforce e Python"},
    )
    repo.mark_dismissed(
        "cutoff-hard-excl",
        reason="Hard exclusion detectada no anúncio: salesforce",
        match_score=1.0,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.HARD_EXCLUSION,
        job_spec=spec_excl,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.HARD_EXCLUSION,
            must_have_coverage=1.0,
            weighted_score=1.0,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            triggered_hard_exclusions=["salesforce"],
            reasons=["Hard exclusion detectada no anúncio: salesforce"],
        ),
    )

    # 4. Vaga legada sem job_spec_json
    with repo.transaction() as conn:
        ts_str = recent_ts.isoformat()
        conn.execute(
            """
            INSERT INTO jobs (
                slug, company, title, apply_url, status, dismissed,
                last_error, created_at, updated_at
            ) VALUES (
                'legacy-no-spec', 'LegCo', 'Sr Dev', 'https://leg.test/4', 'NEW', 1,
                'Cobertura de must_haves insuficiente: 0.50 < 0.60 (missing: Go)',
                ?, ?
            )
            """,
            (ts_str, ts_str),
        )

    # 5. Vaga descartada manualmente (100% match no spec, MAS protegida)
    spec_full = JobSpec(must_haves=["Python", "Go"], detected_language="pt")
    repo.upsert_new_job("manual-protected", "ManCo", "Dev", "https://m.test/5")
    repo.mark_dismissed(
        "manual-protected",
        reason="Empresa recusada manualmente",
        dismiss_source=DismissSource.MANUAL,
        dismiss_reason_code=DismissReasonCode.MANUAL,
        job_spec=spec_full,
    )

    # 6. Vaga encerrada remotamente (100% match no spec, MAS protegida)
    repo.upsert_new_job("remote-protected", "RemCo", "Dev", "https://r.test/6")
    repo.mark_dismissed(
        "remote-protected",
        reason="Encerrada no Rebase",
        dismiss_source=DismissSource.REMOTE,
        dismiss_reason_code=DismissReasonCode.REMOTE_CLOSED,
        job_spec=spec_full,
    )

    # 7. READY_TO_APPLY protegida
    repo.upsert_new_job("ready-protected", "RdyCo", "Dev", "https://rdy.test/7")
    repo.mark_ready_to_apply("ready-protected", 0.90, "a.tex", "a.pdf", "1" * 64)

    # 8. APPLIED protegida
    repo.upsert_new_job("applied-protected", "AppCo", "Dev", "https://app.test/8")
    repo.mark_applied("applied-protected", allow_from_new=True)

    # 9. build_exhausted (NEW, dismissed=0, attempts=3)
    repo.upsert_new_job("build-exhausted-job", "ExhCo", "Platform", "https://exh.test/9")
    for i in range(3):
        repo.record_build_failure("build-exhausted-job", f"Gate 3 falha {i + 1}")

    return repo


def test_cli_reevaluate_zero_http_zero_tokens_dry_run_and_apply(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    repo = _seed_reevaluate_db(db_file)
    evidence_file = tmp_path / "evidence_graph.json"
    evidence_file.write_text(_make_updated_graph().model_dump_json(), encoding="utf-8")
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text(
        "min_must_have_score: 0.60\nhard_exclusions:\n  - salesforce\n",
        encoding="utf-8",
    )

    cli_app = create_app(rebase_factory=_fail_rebase, llm_factory=_fail_llm)
    runner = CliRunner()
    env = {
        "COLUMNS": "240",
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
    }

    # 1. Default (sem flags) e --dry-run explícito não mutam o banco
    res_default = runner.invoke(cli_app, ["reevaluate"], env=env)
    assert res_default.exit_code == 0, res_default.output
    assert "DRY-RUN" in res_default.output
    assert "REPROVADA -> APROVADA" in res_default.output
    assert "0.33 -> 1.00" in res_default.output
    assert "Go" in res_default.output and "Docker" in res_default.output
    assert "Legadas sem job_spec ignoradas: 1" in res_default.output

    pass_after_dry = repo.get_job("cutoff-will-pass")
    assert pass_after_dry is not None and pass_after_dry.dismissed is True

    res_dry = runner.invoke(cli_app, ["reevaluate", "--dry-run"], env=env)
    assert res_dry.exit_code == 0, res_dry.output
    pass_after_dry2 = repo.get_job("cutoff-will-pass")
    assert pass_after_dry2 is not None and pass_after_dry2.dismissed is True

    # 2. --apply promove SOMENTE cutoff-will-pass
    res_apply = runner.invoke(cli_app, ["reevaluate", "--apply"], env=env)
    assert res_apply.exit_code == 0, res_apply.output
    assert "APPLY" in res_apply.output
    assert "Aplicadas: 1" in res_apply.output

    promoted = repo.get_job("cutoff-will-pass")
    assert promoted is not None
    assert promoted.status == JobStatus.NEW
    assert promoted.dismissed is False
    assert promoted.dismiss_source is None
    assert promoted.dismiss_reason_code is None
    assert promoted.last_error is None
    new_details = promoted.parse_cutoff_details()
    assert new_details is not None
    assert new_details.approved is True
    assert new_details.must_have_coverage == pytest.approx(1.0)
    assert "cutoff-will-pass" in [j.slug for j in repo.list_pending_for_build(limit=10)]

    # Todas as demais permanecem estritamente intactas
    still_fail = repo.get_job("cutoff-still-fails")
    assert still_fail is not None and still_fail.dismissed is True
    assert still_fail.dismiss_source == "cutoff"

    excl = repo.get_job("cutoff-hard-excl")
    assert excl is not None and excl.dismissed is True
    assert excl.dismiss_source == "cutoff"

    legacy = repo.get_job("legacy-no-spec")
    assert legacy is not None and legacy.dismissed is True
    assert legacy.dismiss_source is None

    manual = repo.get_job("manual-protected")
    assert manual is not None and manual.dismissed is True
    assert manual.dismiss_source == "manual"

    remote = repo.get_job("remote-protected")
    assert remote is not None and remote.dismissed is True
    assert remote.dismiss_source == "remote"

    ready = repo.get_job("ready-protected")
    assert ready is not None and ready.status == JobStatus.READY_TO_APPLY

    applied = repo.get_job("applied-protected")
    assert applied is not None and applied.status == JobStatus.APPLIED

    exhausted = repo.get_job("build-exhausted-job")
    assert exhausted is not None and exhausted.attempts == 3
    assert exhausted.dismiss_source == "build_exhausted"


def test_cli_reevaluate_retry_failed_isolated_flow(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    repo = _seed_reevaluate_db(db_file)
    cli_app = create_app(rebase_factory=_fail_rebase, llm_factory=_fail_llm)
    runner = CliRunner()
    env = {"COLUMNS": "240", "FF_JOBS_DB_PATH": str(db_file)}

    # Dry-run não altera attempts
    res_dry = runner.invoke(cli_app, ["reevaluate", "--retry-failed", "--dry-run"], env=env)
    assert res_dry.exit_code == 0, res_dry.output
    assert "build-exhausted-job" in res_dry.output
    assert "Elegíveis: 1" in res_dry.output
    exh_before = repo.get_job("build-exhausted-job")
    assert exh_before is not None and exh_before.attempts == 3

    # Apply reseta SOMENTE build-exhausted-job
    res_apply = runner.invoke(cli_app, ["reevaluate", "--retry-failed", "--apply"], env=env)
    assert res_apply.exit_code == 0, res_apply.output
    assert "Resetadas: 1" in res_apply.output

    exh_after = repo.get_job("build-exhausted-job")
    assert exh_after is not None
    assert exh_after.attempts == 0
    assert exh_after.dismiss_source is None
    assert exh_after.dismiss_reason_code is None
    assert exh_after.last_error is None
    assert exh_after.status == JobStatus.NEW
    assert exh_after.dismissed is False

    # Demais vagas permanecem intocadas
    assert repo.get_job("cutoff-will-pass").dismissed is True  # type: ignore[union-attr]
    assert repo.get_job("manual-protected").dismissed is True  # type: ignore[union-attr]
    assert repo.get_job("remote-protected").dismissed is True  # type: ignore[union-attr]
    assert repo.get_job("applied-protected").status == JobStatus.APPLIED  # type: ignore[union-attr]


def test_reevaluate_filters_validation_and_db_defense_in_depth(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    repo = _seed_reevaluate_db(db_file)
    graph = _make_updated_graph()

    # Defesa em profundidade no repositório
    approved_details = CutoffDetails(
        approved=True,
        reason_code=None,
        must_have_coverage=1.0,
        weighted_score=1.0,
        min_must_have_score=0.60,
        matched_must_haves=["Python", "Go"],
    )
    with pytest.raises(InvalidStateTransitionError):
        repo.reactivate_cutoff_job(
            "manual-protected", cutoff_details=approved_details, match_score=1.0
        )
    with pytest.raises(InvalidStateTransitionError):
        repo.reactivate_cutoff_job(
            "remote-protected", cutoff_details=approved_details, match_score=1.0
        )

    # Filtro --since-days exclui vaga antiga
    old_ts = (FIXED_NOW - timedelta(days=30)).isoformat()
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET updated_at = ? WHERE slug = 'cutoff-will-pass'",
            (old_ts,),
        )
    rep_recent = reevaluate_cutoff_jobs(
        repo,
        evidence_graph=graph,
        min_must_have_score=0.60,
        since_days=7,
        now=FIXED_NOW,
    )
    assert all(c.slug != "cutoff-will-pass" for c in rep_recent.candidates)

    # Filtro --slug funciona mesmo em vaga antiga
    rep_slug = reevaluate_cutoff_jobs(
        repo,
        evidence_graph=graph,
        min_must_have_score=0.60,
        slug="cutoff-will-pass",
        now=FIXED_NOW,
    )
    assert [c.slug for c in rep_slug.candidates] == ["cutoff-will-pass"]

    # retry_failed com slug protegido não muta
    rep_prot = retry_failed_builds(repo, slug="manual-protected", apply=True, now=FIXED_NOW)
    assert rep_prot.applied_count == 0
    assert rep_prot.skipped_protected_count == 1

    # Validação de flags conflitantes e slug inexistente na CLI
    runner = CliRunner()
    cli_app = create_app(rebase_factory=_fail_rebase, llm_factory=_fail_llm)
    env = {"FF_JOBS_DB_PATH": str(db_file)}
    assert runner.invoke(cli_app, ["reevaluate", "--dry-run", "--apply"], env=env).exit_code == 1
    assert (
        runner.invoke(
            cli_app, ["reevaluate", "--retry-failed", "--slug", "nao-existe"], env=env
        ).exit_code
        == 1
    )

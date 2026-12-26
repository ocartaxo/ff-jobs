"""Oráculo determinístico offline para o relatório `ff-jobs rejected`."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository
from ff_jobs.rejected import (
    compute_rejected_report,
    export_rejected_report,
    format_rejected_report_json,
    format_rejected_report_markdown,
)
from ff_jobs.schemas import (
    CutoffDetails,
    DismissReasonCode,
    DismissSource,
    EvidenceGraph,
    EvidenceItem,
    RejectedReport,
    SalaryInfo,
)

FIXED_NOW = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)


class _FixedClock:
    def __init__(self, dt: datetime = FIXED_NOW) -> None:
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt


def _make_graph() -> EvidenceGraph:
    return EvidenceGraph(
        repos_head_sha={"/tmp/indexed-repo": "abc123"},
        items=[
            EvidenceItem(
                id="code:indexed-repo:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:abc123|file:app.py",
                repo="indexed-repo",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:indexed-repo:pytest",
                term="pytest",
                source_type="code_authored",
                pointer="commit:abc123|import:test_app.py:1",
                repo="indexed-repo",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:indexed-repo:react",
                term="React",
                source_type="code_authored",
                pointer="commit:abc123|import:App.tsx:1",
                repo="indexed-repo",
                verified_import=True,
            ),
            EvidenceItem(
                id="metric:k8s-prose",
                term="Orquestração de microsserviços em Kubernetes em produção",
                source_type="declared_metric",
                pointer="business_metrics.yaml:metrics[0]",
                verified_import=False,
            ),
        ],
    )


def _seed_comprehensive_db(db_path: Path) -> JobRepository:
    recent_ts = FIXED_NOW - timedelta(days=2)
    old_ts = FIXED_NOW - timedelta(days=45)

    repo = JobRepository(db_path, clock=_FixedClock(recent_ts))

    # Vagas ativas (NÃO devem aparecer em rejected)
    repo.upsert_new_job("active-new", "A", "Dev", "https://a.test/1")
    repo.upsert_new_job("active-ready", "B", "Dev", "https://b.test/2")
    repo.mark_ready_to_apply("active-ready", 0.90, "a.tex", "a.pdf", "1" * 64)
    repo.upsert_new_job("active-applied", "C", "Dev", "https://c.test/3")
    repo.mark_applied("active-applied", allow_from_new=True)

    # 1. cutoff / hard_blocker
    repo.upsert_new_job("cut-blocker", "BlockCo", "Sr Eng", "https://b.test/blk")
    repo.mark_dismissed(
        "cut-blocker",
        reason="Hard blocker: Visto obrigatório",
        match_score=0.20,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.HARD_BLOCKER,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.HARD_BLOCKER,
            must_have_coverage=0.50,
            weighted_score=0.40,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["Playwright"],
            triggered_hard_blockers=["Visto obrigatório"],
            reasons=["Hard blocker: Visto obrigatório"],
        ),
    )

    # 2. cutoff / hard_exclusion
    repo.upsert_new_job("cut-exclusion", "ExcCo", "Architect", "https://e.test/exc")
    repo.mark_dismissed(
        "cut-exclusion",
        reason="Hard exclusion detectada no anúncio: salesforce",
        match_score=1.0,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.HARD_EXCLUSION,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.HARD_EXCLUSION,
            must_have_coverage=1.0,
            weighted_score=1.0,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=[],
            triggered_hard_exclusions=["salesforce"],
            reasons=["Hard exclusion detectada no anúncio: salesforce"],
        ),
    )

    # 3. cutoff / low_coverage near-miss exato na borda IEEE-754 (0.60 - 0.45 == 0.15)
    repo.upsert_new_job("nm-edge-usd", "EdgeUSD", "Senior Python", "https://nm.test/usd")
    repo.mark_dismissed(
        "nm-edge-usd",
        reason="Cobertura de must_haves insuficiente: 0.45 < 0.60",
        match_score=0.55,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        salary_info=SalaryInfo(
            source="announced",
            country="US",
            currency="USD",
            monthly_min=8000.0,
            monthly_max=10000.0,
            original_period="monthly",
            confidence=0.95,
            rationale="Anunciado USD 8k-10k/mês",
        ),
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.45,
            weighted_score=0.55,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["CI/CD", "Kubernetes", "Playwright"],
            reasons=["Cobertura de must_haves insuficiente: 0.45 < 0.60"],
        ),
    )

    # 4. cutoff / low_coverage near-miss mais próximo com salário estimado BRL
    repo.upsert_new_job("nm-close-brl", "CloseBRL", "Sr Backend", "https://nm.test/brl")
    repo.mark_dismissed(
        "nm-close-brl",
        reason="Cobertura de must_haves insuficiente: 0.50 < 0.60",
        match_score=0.62,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        salary_info=SalaryInfo(
            source="estimated",
            country="BR",
            currency="BRL",
            monthly_min=18000.0,
            monthly_max=24000.0,
            original_period="monthly",
            confidence=0.60,
            rationale="Estimativa Sênior CLT BR",
        ),
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.50,
            weighted_score=0.62,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["CI/CD", "Unit Testing", "Vue"],
            reasons=["Cobertura de must_haves insuficiente: 0.50 < 0.60"],
        ),
    )

    # 5. cutoff / low_coverage fora da janela delta=0.15 (0.40 < 0.60, gap=0.20)
    repo.upsert_new_job("cut-far-low", "FarCo", "Staff Eng", "https://far.test/1")
    repo.mark_dismissed(
        "cut-far-low",
        reason="Cobertura de must_haves insuficiente: 0.40 < 0.60",
        match_score=0.30,
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.40,
            weighted_score=0.30,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["CI/CD", "Git", "ReactJS", "Rust", "Playwright"],
            reasons=["Cobertura de must_haves insuficiente: 0.40 < 0.60"],
        ),
    )

    # 6. build_exhausted / build_failed (dismissed=0, attempts=3)
    repo.upsert_new_job("build-fail-3", "FailCo", "Backend", "https://fail.test/1")
    for i in range(3):
        repo.record_build_failure("build-fail-3", f"Gate 3 falha tentativa {i + 1}")

    # 7. manual / manual
    repo.upsert_new_job("manual-skip", "ManCo", "Dev", "https://man.test/1")
    repo.mark_dismissed(
        "manual-skip",
        reason="Modelo híbrido não desejado [SP]",
        dismiss_source=DismissSource.MANUAL,
        dismiss_reason_code=DismissReasonCode.MANUAL,
    )

    # 8. remote / remote_closed
    repo.upsert_new_job("remote-gone", "RemCo", "Dev", "https://rem.test/1")
    repo.mark_dismissed(
        "remote-gone",
        reason="Vaga encerrada ou oculta no catálogo Rebase",
        dismiss_source=DismissSource.REMOTE,
        dismiss_reason_code=DismissReasonCode.REMOTE_CLOSED,
    )

    # 9-12. Registros legados (dismiss_source=NULL, cutoff_details_json=NULL)
    legacy_rows = [
        (
            "legacy-low-nm",
            "LegLow",
            "Sr Fullstack",
            1,
            0,
            0.48,
            "Cobertura de must_haves insuficiente: 0.50 < 0.60 "
            "(matched: Java; missing: Kubernetes, Playwright)",
            old_ts.isoformat(),
        ),
        (
            "legacy-exc",
            "LegExc",
            "Data Arch",
            1,
            0,
            1.0,
            "Hard exclusion detectada no anúncio: snowflake",
            recent_ts.isoformat(),
        ),
        (
            "legacy-manual",
            "LegMan",
            "Lead",
            1,
            0,
            None,
            "Descarte manual antigo",
            recent_ts.isoformat(),
        ),
        (
            "legacy-exhausted",
            "LegFail",
            "Platform",
            0,
            3,
            None,
            "Falha persistente de compilação",
            recent_ts.isoformat(),
        ),
    ]
    with repo.transaction() as conn:
        for slug, company, title, dismissed, attempts, score, err, ts in legacy_rows:
            conn.execute(
                """
                INSERT INTO jobs (
                    slug, company, title, apply_url, status, dismissed,
                    attempts, match_score, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    company,
                    title,
                    f"https://leg.test/{slug}",
                    dismissed,
                    attempts,
                    score,
                    err,
                    ts,
                    ts,
                ),
            )

    return repo


def test_rejected_report_counts_buckets_and_legacy_separation(tmp_path: Path) -> None:
    repo = _seed_comprehensive_db(tmp_path / "jobs.db")
    report = compute_rejected_report(
        repo,
        near_miss_delta=0.15,
        limit=20,
        evidence_graph=_make_graph(),
        now=FIXED_NOW,
    )

    # 8 estruturados + 4 legados = 12 (ativas NEW/READY/APPLIED ficam de fora)
    assert report.total_rejected == 12
    assert report.cutoff_count == 7  # 5 estruturados + legacy-low-nm + legacy-exc
    assert report.build_exhausted_count == 2  # build-fail-3 + legacy-exhausted
    assert report.manual_count == 2  # manual-skip + legacy-manual
    assert report.remote_count == 1  # remote-gone
    assert report.legacy_count == 4

    by_src = {b.key: b.count for b in report.by_source}
    assert by_src == {
        "cutoff": 7,
        "build_exhausted": 2,
        "manual": 2,
        "remote": 1,
    }
    by_rsn = {b.key: b.count for b in report.by_reason_code}
    assert by_rsn == {
        "low_coverage": 4,
        "build_failed": 2,
        "hard_exclusion": 2,
        "manual": 2,
        "hard_blocker": 1,
        "remote_closed": 1,
    }


def test_missing_must_haves_ranking_and_anti_hallucination(tmp_path: Path) -> None:
    repo = _seed_comprehensive_db(tmp_path / "jobs.db")
    report = compute_rejected_report(
        repo,
        limit=20,
        evidence_graph=_make_graph(),
        sources_repos=["/tmp/indexed-repo", "/tmp/rust"],
        now=FIXED_NOW,
    )

    stats_by_term = {s.canonical_term: s for s in report.missing_must_haves}
    # Frequência exata somente sobre cutoff/low_coverage:
    # ci-cd: 3, playwright: 3, kubernetes: 2, demais: 1
    assert [(s.canonical_term, s.count) for s in report.missing_must_haves[:3]] == [
        ("ci-cd", 3),
        ("playwright", 3),
        ("kubernetes", 2),
    ]

    # Gaps de indexação/sinônimo vs. portfólio
    assert stats_by_term["ci-cd"].gap_type == "potential_indexing_or_synonym_gap"
    assert stats_by_term["git"].gap_type == "potential_indexing_or_synonym_gap"
    assert stats_by_term["kubernetes"].gap_type == "potential_indexing_or_synonym_gap"
    assert stats_by_term["unit-testing"].gap_type == "potential_indexing_or_synonym_gap"
    assert stats_by_term["reactjs"].gap_type == "potential_indexing_or_synonym_gap"
    assert stats_by_term["rust"].gap_type == "potential_indexing_or_synonym_gap"

    assert stats_by_term["playwright"].gap_type == "portfolio_gap"
    assert stats_by_term["vue"].gap_type == "portfolio_gap"

    # Política anti-alucinação: nenhum diagnóstico recomenda adicionar tecnologia sem prova
    for stat in report.missing_must_haves:
        assert "adicione " not in stat.gap_hint.lower()
        assert "invente" not in stat.gap_hint.lower()


def test_near_miss_filtering_ieee754_edge_and_salary(tmp_path: Path) -> None:
    repo = _seed_comprehensive_db(tmp_path / "jobs.db")

    report_15 = compute_rejected_report(repo, near_miss_delta=0.15, now=FIXED_NOW)
    assert [nm.slug for nm in report_15.near_misses] == [
        "nm-close-brl",  # gap 0.10, cov 0.50, weighted 0.62
        "legacy-low-nm",  # gap 0.10, cov 0.50, weighted 0.48
        "nm-edge-usd",  # gap 0.15 exact (IEEE-754 edge!)
    ]
    by_slug = {nm.slug: nm for nm in report_15.near_misses}
    assert by_slug["nm-edge-usd"].gap_to_cutoff == pytest.approx(0.15)
    assert by_slug["nm-edge-usd"].salary_display == "USD 8,000–10,000/mês (US, anunciado)"
    assert by_slug["nm-close-brl"].salary_display == "BRL 18,000–24,000/mês (BR, estimado)"
    assert by_slug["legacy-low-nm"].is_legacy is True

    # Com delta=0.25, cut-far-low (gap=0.20) entra ao final
    report_25 = compute_rejected_report(repo, near_miss_delta=0.25, now=FIXED_NOW)
    assert [nm.slug for nm in report_25.near_misses] == [
        "nm-close-brl",
        "legacy-low-nm",
        "nm-edge-usd",
        "cut-far-low",
    ]


def test_cli_rejected_filters_exports_and_validation(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    repo = _seed_comprehensive_db(db_file)
    evidence_file = tmp_path / "evidence_graph.json"
    evidence_file.write_text(_make_graph().model_dump_json(), encoding="utf-8")

    # Export determinístico .md e .json
    r1 = compute_rejected_report(
        repo,
        since_days=10,
        near_miss_delta=0.15,
        evidence_graph=_make_graph(),
        now=FIXED_NOW,
    )
    r2 = compute_rejected_report(
        repo,
        since_days=10,
        near_miss_delta=0.15,
        evidence_graph=_make_graph(),
        now=FIXED_NOW,
    )
    assert format_rejected_report_json(r1) == format_rejected_report_json(r2)
    assert format_rejected_report_markdown(r1) == format_rejected_report_markdown(r2)
    # legacy-low-nm tem 45 dias e é excluída por since_days=10
    assert r1.total_rejected == 11
    assert "Política anti-alucinação" in format_rejected_report_markdown(r1)

    md_out = tmp_path / "out" / "rejected.md"
    json_out = tmp_path / "out" / "rejected.json"
    export_rejected_report(r1, md_out)
    export_rejected_report(r1, json_out)
    assert md_out.is_file()
    assert RejectedReport.model_validate_json(json_out.read_text(encoding="utf-8")) == r1

    runner = CliRunner()
    cli_app = create_app()
    env = {
        "COLUMNS": "240",
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_SOURCES_CONFIG": str(tmp_path / "missing_sources.yaml"),
    }

    res_rich = runner.invoke(cli_app, ["rejected", "--near-miss-delta", "0.15"], env=env)
    assert res_rich.exit_code == 0, res_rich.output
    assert "Near-Misses" in res_rich.output
    assert "nm-edge-usd" in res_rich.output

    res_json = runner.invoke(
        cli_app,
        ["rejected", "--source", "cutoff", "--reason", "low_coverage", "--json"],
        env=env,
    )
    assert res_json.exit_code == 0, res_json.output
    parsed = RejectedReport.model_validate_json(res_json.output)
    assert parsed.total_rejected == 4
    assert parsed.source_filter == "cutoff"
    assert parsed.reason_filter == "low_coverage"

    res_bad_src = runner.invoke(cli_app, ["rejected", "--source", "invalid"], env=env)
    assert res_bad_src.exit_code == 1
    res_bad_rsn = runner.invoke(cli_app, ["rejected", "--reason", "invalid"], env=env)
    assert res_bad_rsn.exit_code == 1


def test_rejected_reads_real_jobs_db_snapshot_cleanly(tmp_path: Path) -> None:
    real_db = Path(__file__).resolve().parents[1] / "data" / "jobs.db"
    if not real_db.is_file():
        pytest.skip("data/jobs.db ausente no ambiente")

    snapshot = tmp_path / "real_snapshot.db"
    shutil.copy2(real_db, snapshot)
    with sqlite3.connect(snapshot) as conn:
        expected_legacy = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE dismissed = 1 OR attempts >= 3"
            ).fetchone()[0]
        )

    repo = JobRepository(snapshot)
    report = compute_rejected_report(repo, near_miss_delta=0.15, now=FIXED_NOW)
    assert report.total_rejected == expected_legacy
    assert report.legacy_count == expected_legacy

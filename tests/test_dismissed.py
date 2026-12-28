"""Testes unitários e CLI para o relatório de vagas DISMISSED (`ff-jobs dismissed`)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository
from ff_jobs.dismissed import (
    compute_dismissed_report,
    export_dismissed_report,
    format_dismissed_report_json,
    format_dismissed_report_markdown,
)
from ff_jobs.schemas import (
    CutoffDetails,
    DismissedReport,
    DismissReasonCode,
    DismissSource,
    SalaryInfo,
)

FIXED_NOW = datetime(2026, 12, 28, 15, 0, 0, tzinfo=UTC)


class _FixedClock:
    def __init__(self, dt: datetime = FIXED_NOW) -> None:
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt


def _seed_dismissed_db(db_path: Path) -> JobRepository:
    ts_recent = FIXED_NOW - timedelta(days=1)
    ts_mid = FIXED_NOW - timedelta(days=3)
    ts_old = FIXED_NOW - timedelta(days=30)

    repo = JobRepository(db_path, clock=_FixedClock(ts_recent))

    # Vagas NÃO-DISMISSED (não devem aparecer em dismissed)
    repo.upsert_new_job("active-new", "ActiveCo", "Backend Dev", "https://a.test/1")
    repo.upsert_new_job("active-ready", "ReadyCo", "Platform Eng", "https://b.test/2")
    repo.mark_ready_to_apply(
        "active-ready",
        0.92,
        "output/active-ready/cv.tex",
        "output/active-ready/cv.pdf",
        "1" * 64,
    )
    repo.upsert_new_job("active-applied", "AppliedCo", "Staff Eng", "https://c.test/3")
    repo.mark_applied("active-applied", allow_from_new=True)

    # build_exhausted com dismissed=0 NÃO deve aparecer em dismissed
    repo.upsert_new_job("build-exhausted-open", "FailCo", "SRE", "https://f.test/4")
    for attempt in range(3):
        repo.record_build_failure(
            "build-exhausted-open",
            f"LaTeX overflow #{attempt + 1}",
            max_attempts=3,
        )

    # 1. cutoff moderno com SalaryInfo estimado e cutoff_details_json
    repo_mid = JobRepository(db_path, clock=_FixedClock(ts_mid))
    repo_mid.upsert_new_job("cutoff-modern-est", "Wellhub", "Platform Eng", "https://w.test/1")
    repo_mid.mark_dismissed(
        "cutoff-modern-est",
        reason="Cobertura insuficiente",
        match_score=0.25,
        salary_info=SalaryInfo(
            source="estimated",
            country="BR",
            currency="BRL",
            monthly_min=15000.0,
            monthly_max=21000.0,
            original_period="monthly",
            confidence=0.65,
            rationale="Estimativa Sênior BR",
        ),
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.LOW_COVERAGE,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.LOW_COVERAGE,
            must_have_coverage=0.33,
            weighted_score=0.25,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=["Kubernetes", "Go"],
            reasons=["Cobertura de must_haves insuficiente: 0.33 < 0.60"],
        ),
    )

    # 2. cutoff moderno com SalaryInfo anunciado e match_score preenchido via cutoff_details
    repo_mid.upsert_new_job("cutoff-announced-usd", "CloudCo", "Sr Dev", "https://c.test/usd")
    repo_mid.mark_dismissed(
        "cutoff-announced-usd",
        reason=None,
        match_score=None,
        salary_info=SalaryInfo(
            source="announced",
            country="US",
            currency="USD",
            monthly_min=7000.0,
            monthly_max=9500.0,
            original_period="monthly",
            confidence=0.95,
            rationale="Anunciado USD 7k-9.5k/mês",
        ),
        dismiss_source=DismissSource.CUTOFF,
        dismiss_reason_code=DismissReasonCode.HARD_BLOCKER,
        cutoff_details=CutoffDetails(
            approved=False,
            reason_code=DismissReasonCode.HARD_BLOCKER,
            must_have_coverage=0.80,
            weighted_score=0.72,
            min_must_have_score=0.60,
            matched_must_haves=["Python"],
            missing_must_haves=[],
            triggered_hard_blockers=["US Citizen only"],
            reasons=["Hard blocker: US Citizen only"],
        ),
    )

    # 3. manual sobre READY_TO_APPLY com cv_pdf_path E motivo contendo '|' e quebra de linha
    repo.upsert_new_job("manual-ready-both", "Pipe | Co", "Architect", "https://p.test/1")
    repo.mark_ready_to_apply(
        "manual-ready-both",
        0.88,
        "output/manual-ready-both/cv.tex",
        "output/manual-ready-both/cv_manual-ready-both.pdf",
        "2" * 64,
    )
    repo.mark_dismissed(
        "manual-ready-both",
        reason="Linha 1 | detalhe\nLinha 2",
        dismiss_source=DismissSource.MANUAL,
        dismiss_reason_code=DismissReasonCode.MANUAL,
    )

    # 4. manual sobre READY_TO_APPLY com cv_pdf_path e SEM motivo
    repo.upsert_new_job("manual-ready-pdf-only", "PdfOnlyCo", "Staff Dev", "https://p.test/2")
    repo.mark_ready_to_apply(
        "manual-ready-pdf-only",
        0.91,
        "output/manual-ready-pdf-only/cv.tex",
        "output/manual-ready-pdf-only/cv_manual-ready-pdf-only.pdf",
        "3" * 64,
    )
    repo.mark_dismissed(
        "manual-ready-pdf-only",
        reason=None,
        dismiss_source=DismissSource.MANUAL,
        dismiss_reason_code=DismissReasonCode.MANUAL,
    )

    # 5. manual sobre NEW sem cv_pdf_path e sem reason
    repo.upsert_new_job("manual-new-bare", "BareCo", "Backend", "https://b.test/bare")
    repo.mark_dismissed(
        "manual-new-bare",
        reason=None,
        dismiss_source=DismissSource.MANUAL,
        dismiss_reason_code=DismissReasonCode.MANUAL,
    )

    # 6. remote closed
    repo.upsert_new_job("remote-closed-job", "ClosedCo", "DevOps", "https://r.test/1")
    repo.mark_dismissed(
        "remote-closed-job",
        reason="Vaga encerrada no catálogo Rebase",
        dismiss_source=DismissSource.REMOTE,
        dismiss_reason_code=DismissReasonCode.REMOTE_CLOSED,
    )

    # 7. Registro legado antigo (30 dias atrás) com dismiss_source=None e salary textual bruto
    repo_old = JobRepository(db_path, clock=_FixedClock(ts_old))
    repo_old.upsert_new_job(
        "legacy-cutoff-low",
        "LegacyCo",
        "Java Eng",
        "https://l.test/1",
        salary="USD 6,000/month",
    )
    repo_old.mark_dismissed(
        "legacy-cutoff-low",
        reason="Cobertura de must_haves insuficiente: 0.40 < 0.60 (missing: Kubernetes)",
        match_score=0.41,
    )

    return repo


def test_dismissed_scope_excludes_active_and_build_exhausted(tmp_path: Path) -> None:
    repo = _seed_dismissed_db(tmp_path / "jobs.db")
    report = compute_dismissed_report(repo, now=FIXED_NOW)

    slugs = {item.slug for item in report.items}
    assert report.total_dismissed == 7
    assert slugs == {
        "cutoff-modern-est",
        "cutoff-announced-usd",
        "manual-ready-both",
        "manual-ready-pdf-only",
        "manual-new-bare",
        "remote-closed-job",
        "legacy-cutoff-low",
    }
    assert "active-new" not in slugs
    assert "active-ready" not in slugs
    assert "active-applied" not in slugs
    assert "build-exhausted-open" not in slugs


def test_dismissed_fields_resolution_and_markdown_escaping(tmp_path: Path) -> None:
    repo = _seed_dismissed_db(tmp_path / "jobs.db")
    report = compute_dismissed_report(repo, now=FIXED_NOW)
    by_slug = {item.slug: item for item in report.items}

    # cutoff moderno estimado
    est = by_slug["cutoff-modern-est"]
    assert est.company == "Wellhub"
    assert est.match_score == pytest.approx(0.25)
    assert est.salary_display == "BRL 15,000–21,000/mês (BR, estimado)"
    assert est.artifact_or_reason == "Cobertura de must_haves insuficiente: 0.33 < 0.60"
    assert est.cv_pdf_path is None

    # cutoff moderno anunciado com fallback de score via cutoff_details
    ann = by_slug["cutoff-announced-usd"]
    assert ann.match_score == pytest.approx(0.72)
    assert ann.salary_display == "USD 7,000–9,500/mês (US, anunciado)"
    assert ann.artifact_or_reason == "Hard blocker: US Citizen only"

    # manual sobre READY_TO_APPLY com PDF + motivo
    both = by_slug["manual-ready-both"]
    assert both.match_score == pytest.approx(0.88)
    assert both.cv_pdf_path == "output/manual-ready-both/cv_manual-ready-both.pdf"
    assert both.artifact_or_reason == (
        "output/manual-ready-both/cv_manual-ready-both.pdf | Linha 1 | detalhe Linha 2"
    )

    # manual sobre READY_TO_APPLY apenas com PDF
    pdf_only = by_slug["manual-ready-pdf-only"]
    assert (
        pdf_only.artifact_or_reason
        == "output/manual-ready-pdf-only/cv_manual-ready-pdf-only.pdf"
    )

    # manual sobre NEW sem PDF nem reason
    bare = by_slug["manual-new-bare"]
    assert bare.match_score is None
    assert bare.salary_display is None
    assert bare.artifact_or_reason == "manual"

    # remote closed
    remote = by_slug["remote-closed-job"]
    assert remote.dismiss_source == "remote"
    assert remote.dismiss_reason_code == "remote_closed"
    assert remote.artifact_or_reason == "Vaga encerrada no catálogo Rebase"

    # legado com fallback de salary bruto e inferência de source
    leg = by_slug["legacy-cutoff-low"]
    assert leg.dismiss_source == "cutoff"
    assert leg.dismiss_reason_code == "low_coverage"
    assert leg.salary_display == "USD 6,000/month"
    assert "Cobertura de must_haves insuficiente: 0.40 < 0.60" in leg.artifact_or_reason

    # Markdown preserva colunas intactas mesmo com '|' e '\n' na entrada
    md = format_dismissed_report_markdown(report)
    assert "| Slug | Empresa | Score | Faixa de Valor Estimado | Artefato / Motivo |" in md
    pipe_line = next(line for line in md.splitlines() if "`manual-ready-both`" in line)
    # Remove pipes escapados para contar separadores de coluna (5 colunas => 6 pipes)
    assert pipe_line.replace("\\|", "").count("|") == 6
    assert "Pipe \\| Co" in pipe_line
    assert "Linha 1 \\| detalhe Linha 2" in pipe_line


def test_dismissed_filters_ordering_and_determinism(tmp_path: Path) -> None:
    repo = _seed_dismissed_db(tmp_path / "jobs.db")

    # Ordenação determinística: updated_at DESC, slug ASC
    full_1 = compute_dismissed_report(repo, now=FIXED_NOW)
    full_2 = compute_dismissed_report(repo, now=FIXED_NOW)
    assert format_dismissed_report_json(full_1) == format_dismissed_report_json(full_2)
    assert format_dismissed_report_markdown(full_1) == format_dismissed_report_markdown(full_2)

    assert [item.slug for item in full_1.items] == [
        "manual-new-bare",
        "manual-ready-both",
        "manual-ready-pdf-only",
        "remote-closed-job",
        "cutoff-announced-usd",
        "cutoff-modern-est",
        "legacy-cutoff-low",
    ]

    # Filtro --source cutoff inclui o legado inferido
    only_cutoff = compute_dismissed_report(repo, source="cutoff", now=FIXED_NOW)
    assert only_cutoff.total_dismissed == 3
    assert [i.slug for i in only_cutoff.items] == [
        "cutoff-announced-usd",
        "cutoff-modern-est",
        "legacy-cutoff-low",
    ]

    # Filtro --since-days 10 exclui legacy-cutoff-low (30 dias)
    recent_only = compute_dismissed_report(repo, since_days=10, now=FIXED_NOW)
    assert recent_only.total_dismissed == 6
    assert all(i.slug != "legacy-cutoff-low" for i in recent_only.items)

    # Filtro --limit preserva total_dismissed após filtros
    limited = compute_dismissed_report(repo, limit=2, now=FIXED_NOW)
    assert limited.total_dismissed == 7
    assert [i.slug for i in limited.items] == ["manual-new-bare", "manual-ready-both"]

    with pytest.raises(ValueError, match="Origem de descarte inválida"):
        compute_dismissed_report(repo, source="invalid", now=FIXED_NOW)

    with pytest.raises(ValueError, match="since_days"):
        compute_dismissed_report(repo, since_days=0, now=FIXED_NOW)

    with pytest.raises(ValueError, match="limit"):
        compute_dismissed_report(repo, limit=0, now=FIXED_NOW)


def test_cli_dismissed_table_exports_json_and_empty(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    _seed_dismissed_db(db_file)

    runner = CliRunner()
    cli_app = create_app(clock=_FixedClock(FIXED_NOW))
    env = {
        "COLUMNS": "240",
        "FF_JOBS_DB_PATH": str(db_file),
    }

    res = runner.invoke(cli_app, ["dismissed"], env=env)
    assert res.exit_code == 0, res.output
    assert "Vagas DISMISSED: 7" in res.output
    for header in ("Slug", "Empresa", "Score", "Faixa de Valor Estimado", "Artefato / Motivo"):
        assert header in res.output
    assert "cutoff-modern-est" in res.output
    assert "BRL 15,000–21,000/mês (BR, estimado)" in res.output
    assert "manual-ready-both" in res.output

    md_out = tmp_path / "exports" / "dismissed.md"
    res_md = runner.invoke(
        cli_app,
        ["dismissed", "--source", "cutoff", "--export", str(md_out)],
        env=env,
    )
    assert res_md.exit_code == 0, res_md.output
    assert md_out.is_file()
    md_text = md_out.read_text(encoding="utf-8")
    assert "| Slug | Empresa | Score | Faixa de Valor Estimado | Artefato / Motivo |" in md_text
    assert "`cutoff-modern-est`" in md_text
    assert "`manual-ready-both`" not in md_text

    json_out = tmp_path / "exports" / "dismissed.json"
    res_json = runner.invoke(
        cli_app,
        ["dismissed", "--since-days", "10", "--limit", "3", "--json", "--export", str(json_out)],
        env=env,
    )
    assert res_json.exit_code == 0, res_json.output
    parsed_stdout = DismissedReport.model_validate_json(res_json.output)
    parsed_file = DismissedReport.model_validate_json(json_out.read_text(encoding="utf-8"))
    assert parsed_stdout == parsed_file
    assert parsed_stdout.total_dismissed == 6
    assert len(parsed_stdout.items) == 3

    # Export programático direto
    exported = export_dismissed_report(parsed_stdout, tmp_path / "exports" / "direct.json")
    assert exported.is_file()

    # Banco vazio
    empty_db = tmp_path / "empty.db"
    JobRepository(empty_db, clock=_FixedClock(FIXED_NOW))
    res_empty = runner.invoke(cli_app, ["dismissed", "--db-path", str(empty_db)], env=env)
    assert res_empty.exit_code == 0, res_empty.output
    assert "Vagas DISMISSED: 0" in res_empty.output
    assert "Nenhuma vaga em estado DISMISSED encontrada." in res_empty.output

    # Erro de validação de --source na CLI
    res_bad = runner.invoke(cli_app, ["dismissed", "--source", "bogus"], env=env)
    assert res_bad.exit_code == 1


def test_dismissed_supports_legacy_sqlite_schema_without_optional_columns(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE jobs (
                slug TEXT PRIMARY KEY,
                company TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                apply_url TEXT NOT NULL DEFAULT '',
                rebase_url TEXT NOT NULL DEFAULT '',
                salary TEXT,
                hiring_models TEXT NOT NULL DEFAULT '[]',
                published_at TEXT,
                raw_payload TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'NEW',
                match_score REAL,
                cv_tex_path TEXT,
                cv_pdf_path TEXT,
                cv_sha256 TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                dismissed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                cv_generated_at TEXT,
                applied_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO jobs (
                slug, company, title, salary, status, match_score,
                last_error, dismissed, created_at, updated_at
            ) VALUES (
                'old-schema-job', 'OldCorp', 'Python Dev', 'BRL 12,000/mês',
                'NEW', 0.45, 'Cobertura de must_haves insuficiente: 0.40 < 0.60',
                1, '2026-12-01T10:00:00+00:00', '2026-12-02T10:00:00+00:00'
            )
            """
        )

    repo = JobRepository(legacy_db, auto_migrate=False, clock=_FixedClock(FIXED_NOW))
    report = compute_dismissed_report(repo, now=FIXED_NOW)
    assert report.total_dismissed == 1
    entry = report.items[0]
    assert entry.slug == "old-schema-job"
    assert entry.company == "OldCorp"
    assert entry.match_score == pytest.approx(0.45)
    assert entry.salary_display == "BRL 12,000/mês"
    assert entry.dismiss_source == "cutoff"
    assert entry.dismiss_reason_code == "low_coverage"

"""Testes unitários somente-leitura para a especificação do template base (Etapa 1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ff_jobs.template_spec import (
    CANONICAL_BODY_SECTIONS,
    CUSTOM_ENVIRONMENTS,
    CUSTOM_MACROS,
    DEFAULT_TEMPLATE_RELPATH,
    LATEXMK_ENGINE_FLAG,
    PREAMBLE_DELIMITER,
    extract_preamble_and_body,
    inspect_template,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_inspect_template_reads_ats_optmized_readonly() -> None:
    template_path = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH
    before_bytes = template_path.read_bytes()

    inspection = inspect_template(template_path)

    assert inspection.latexmk_engine_flag == LATEXMK_ENGINE_FLAG == "-lualatex"
    assert PREAMBLE_DELIMITER not in inspection.preamble
    assert inspection.body.startswith(PREAMBLE_DELIMITER)
    assert (inspection.preamble + inspection.body).encode("utf-8") == before_bytes
    assert len(inspection.sha256) == 64

    for macro in CUSTOM_MACROS:
        assert f"\\newcommand{{{macro.name}}}" in inspection.preamble
    for env in CUSTOM_ENVIRONMENTS:
        assert f"\\newenvironment{{{env.name}}}" in inspection.preamble
    assert len(CANONICAL_BODY_SECTIONS) == 6
    assert template_path.read_bytes() == before_bytes


def test_extract_preamble_and_body_rejects_invalid_tex() -> None:
    with pytest.raises(ValueError, match="Delimitador de preâmbulo ausente"):
        extract_preamble_and_body(r"\documentclass{article}")

    with pytest.raises(ValueError, match="Delimitador de fechamento ausente"):
        extract_preamble_and_body(r"\documentclass{article}\begin{document}Olá")

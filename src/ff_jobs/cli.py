"""Interface de linha de comando (CLI) do `ff-jobs`."""

from __future__ import annotations

import typer

from ff_jobs import __version__

app = typer.Typer(
    name="ff-jobs",
    help=(
        "Serviço CLI local para coleta de vagas no Rebase Jobs e geração determinística "
        "e fail-closed de currículos em LaTeX/PDF."
    ),
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ff-jobs {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Exibe a versão do ff-jobs e encerra.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Ponto de entrada raiz da CLI `ff-jobs`."""


if __name__ == "__main__":
    app()

"""pophealth CLI: generate data, load it, ask questions, run the eval."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(help="Population health analytics agent", no_args_is_help=True)
console = Console()


@app.command()
def synthea(
    patients: int = typer.Option(1000, help="Population size"),
    state: str = typer.Option("Massachusetts", help="US state for demographics"),
    seed: int = typer.Option(4242, help="Random seed for reproducibility"),
):
    """Generate synthetic patients with Synthea (downloads the jar on first run)."""
    from pophealth.pipeline.synthea import generate

    csv_dir = generate(population=patients, state=state, seed=seed)
    console.print(f"[green]Synthea CSV output:[/green] {csv_dir}")


@app.command()
def load(
    csv_dir: Path = typer.Option(None, help="Synthea csv/ directory (default: data/synthea/csv)"),
):
    """Load Synthea CSVs into the configured backend (duckdb or snowflake)."""
    from pophealth.db.connect import get_backend
    from pophealth.pipeline.load import load as load_csvs
    from pophealth.pipeline.load import quote_ident
    from pophealth.pipeline.synthea import OUTPUT_DIR

    csv_dir = csv_dir or OUTPUT_DIR / "csv"
    backend = get_backend()
    try:
        loaded = load_csvs(backend, csv_dir)
        console.print(f"[green]Loaded {len(loaded)} tables into {backend.dialect}:[/green]")
        for t in loaded:
            n = backend.run_query(f"SELECT COUNT(*) FROM {quote_ident(t)}").rows[0][0]
            console.print(f"  {t}: {n:,} rows")
    except (FileNotFoundError, ValueError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    finally:
        backend.close()


@app.command()
def schema():
    """Print the schema card the agent sees."""
    from pophealth.agent.schema_card import build_schema_card
    from pophealth.db.connect import get_backend

    backend = get_backend(read_only=True)
    try:
        console.print(build_schema_card(backend))
    finally:
        backend.close()


@app.command()
def ask(
    question: str = typer.Argument(..., help="Analytics question in plain English"),
    thread: str = typer.Option("cli", help="Conversation thread id (memory)"),
    show_sql: bool = typer.Option(True, help="Print the generated SQL"),
):
    """Ask the agent a question about the population."""
    from pophealth.agent.graph import ask as run_ask
    from pophealth.agent.graph import build_graph
    from pophealth.db.connect import get_backend

    backend = get_backend(read_only=True)
    try:
        graph = build_graph(backend)
        state = run_ask(graph, question, thread_id=thread)
        if show_sql and state.get("sql"):
            console.print("[dim]SQL:[/dim]")
            console.print(f"[cyan]{state['sql']}[/cyan]")
        console.print()
        console.print(state.get("answer", "(no answer)"))
        console.print(
            f"\n[dim]{state.get('latency_s', 0):.1f}s, attempts: {state.get('attempts', 0)}, "
            f"tokens in/out: {state.get('input_tokens', 0)}/{state.get('output_tokens', 0)}[/dim]"
        )
    finally:
        backend.close()


@app.command()
def eval(
    questions_file: Path = typer.Option(None, help="Eval questions YAML"),
    limit: int = typer.Option(0, help="Run only the first N questions (0 = all)"),
    only: str = typer.Option(None, help="Run a single question by id"),
):
    """Run the text-to-SQL eval set and report accuracy/latency/cost."""
    from pophealth.evalrun import run_eval

    results = run_eval(questions_file=questions_file, limit=limit or None, only=only)
    table = Table(title="Eval results")
    table.add_column("id")
    table.add_column("ok")
    table.add_column("latency", justify="right")
    table.add_column("attempts", justify="right")
    for r in results["cases"]:
        table.add_row(
            r["id"],
            "[green]pass[/green]" if r["ok"] else f"[red]fail[/red] {r.get('reason', '')}",
            f"{r['latency_s']:.1f}s",
            str(r["attempts"]),
        )
    console.print(table)
    s = results["summary"]
    console.print(
        f"\naccuracy: {s['passed']}/{s['total']} ({s['accuracy']:.0%}), "
        f"median latency: {s['median_latency_s']:.1f}s, "
        f"tokens in/out: {s['input_tokens']}/{s['output_tokens']}, "
        f"est. cost: ${s['est_cost_usd']:.2f}"
    )


if __name__ == "__main__":
    app()

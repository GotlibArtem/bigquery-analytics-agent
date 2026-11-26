"""CLI: chat with the agent, inspect traces and metrics, run the behavioural evals.

The CLI is a thin client of the deployed App (the same role a Slack or web adapter plays
in production): identity comes from --user, which stands in for the gateway's login.
"""

import asyncio
import logging
import warnings

import typer
import yaml
from rich.prompt import Confirm

from analytics_agent import console as ui
from analytics_agent.agents.app import AgentRuntime, build_runtime
from analytics_agent.agents.chat import ChatSession, TurnOutcome
from analytics_agent.agents.state import ToolEnv
from analytics_agent.agents.tools import find_reports_core
from analytics_agent.exceptions import AppError
from analytics_agent.observability.metrics import compute_metrics
from analytics_agent.reports.services import UndoLastDeletion
from analytics_agent.settings import get_settings

app = typer.Typer(add_completion=False, help="BigQuery analytics agent for executives.")

HELP = """\
Ask a question in plain English, e.g. "What was our revenue by brand last quarter?"
Commands:
  /trace [id]   show what the agent did for the last (or given) turn
  /metrics      reliability, self-correction, safety and cost metrics
  /reports      list your saved reports
  /undo         restore the reports deleted last (30-day window)
  /new          start a new conversation
  /help         this help
  /exit         quit"""


def quiet_logs(verbose: bool) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.ERROR)
    if not verbose:
        warnings.filterwarnings("ignore")
        for name in ("google_adk", "google_genai", "httpx", "anthropic"):
            logging.getLogger(name).setLevel(logging.ERROR)


@app.command()
def chat(
    user: str = typer.Option(..., "--user", "-u", help="User id from config/users.yaml"),
    session: str | None = typer.Option(None, "--session", help="Resume a session by id"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show logs"),
) -> None:
    """Start an interactive chat as USER."""
    quiet_logs(verbose)
    asyncio.run(chat_loop(user, session))


async def chat_loop(user: str, session_id: str | None) -> None:
    settings = get_settings()
    runtime = build_runtime(settings)
    try:
        scope = runtime.deps.access.scope_for(user)
    except AppError as exc:
        ui.error(str(exc))
        return
    chat = ChatSession(runtime, user, session_id)
    resumed = await chat.start()
    brands = "all brands" if scope.brands is None else ", ".join(sorted(scope.brands))
    ui.info(
        f"{'Resumed' if resumed else 'New'} session {chat.session_id} as {scope.display_name} "
        f"({brands}). Model: {settings.model}. Type /help for commands."
    )
    last_trace = ""
    while True:
        try:
            text = ui.console.input("[bold]you> [/bold]").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text.startswith("/"):
            command, _, argument = text.partition(" ")
            if command in ("/exit", "/quit"):
                break
            if command == "/new":
                chat = ChatSession(runtime, user)
                await chat.start()
                ui.info(f"New session {chat.session_id}.")
                continue
            run_command(command, argument.strip() or last_trace, runtime, user)
            continue
        last_trace = await ask(chat, text) or last_trace


async def ask(chat: ChatSession, text: str) -> str:
    try:
        with ui.console.status("Thinking…"):
            outcome = await chat.send(text)
        outcome = await handle_confirmations(chat, outcome)
    except AppError as exc:
        ui.error(str(exc))
        return ""
    ui.answer(outcome.text, outcome.trace_id)
    return outcome.trace_id


async def handle_confirmations(chat: ChatSession, outcome: TurnOutcome) -> TurnOutcome:
    """The approval prompt shows the list rendered from the database by the tool."""
    while outcome.confirmations:
        # The model's own wording is not shown here: the user approves what the tool
        # rendered from the database. Every pending request gets an answer.
        decisions = []
        for request in outcome.confirmations:
            ui.confirmation(request.hint or f"Approve {request.tool_name}?")
            decisions.append((request, Confirm.ask("Approve?", default=False, console=ui.console)))
        with ui.console.status("Working…"):
            outcome = await chat.answer_all(decisions)
    return outcome


def run_command(command: str, argument: str, runtime: AgentRuntime, user: str) -> None:
    settings = runtime.deps.settings
    deps = runtime.deps
    if command == "/help":
        ui.console.print(HELP)
    elif command == "/trace":
        if not argument:
            ui.error("No turn yet. Ask a question first, or pass a trace id.")
        else:
            ui.trace(settings.trace_path, argument)
    elif command == "/metrics":
        ui.metrics(compute_metrics(settings.trace_path))
    elif command == "/reports":
        env = ToolEnv(deps=deps, user_id=user, session_id="cli", invocation_id="cli", state={})
        reports = find_reports_core(env, None, False)["reports"]
        for report in reports:
            ui.console.print(f"- {report['title']} [dim]({report['created_at']})[/dim]")
        if not reports:
            ui.info("No saved reports.")
    elif command == "/undo":
        try:
            result = UndoLastDeletion(
                repo=deps.reports,
                owner_id=user,
                undo_window_days=settings.undo_window_days,
            )()
        except AppError as exc:
            ui.error(str(exc))
            return
        ui.info(
            f"Restored {len(result.restored_titles)} report(s): "
            + ", ".join(result.restored_titles)
        )
    else:
        ui.error(f"Unknown command {command}. Type /help.")


@app.command()
def trace(trace_id: str) -> None:
    """Show the spans of one turn (a unique prefix of the trace id is enough)."""
    ui.trace(get_settings().trace_path, trace_id)


@app.command()
def metrics() -> None:
    """Aggregate the trace log into reliability, safety and cost metrics."""
    ui.metrics(compute_metrics(get_settings().trace_path))


@app.command()
def users() -> None:
    """List the demo users and their brand scope."""
    config = yaml.safe_load(get_settings().users_config.read_text())
    for user_id, entry in config["users"].items():
        brands = "all brands" if entry["brands"] == "*" else ", ".join(entry["brands"])
        ui.console.print(f"[bold]{user_id}[/bold]: {entry['display_name']} — {brands}")


@app.command(name="eval")
def run_eval(
    only: str | None = typer.Option(
        None, "--only", help="Run only these scenario ids (comma-separated)"
    ),
    runs: int = typer.Option(1, "--runs", min=1, help="Runs per scenario (pass rate)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the behavioural evals in evals/scenarios.yaml and write a scorecard."""
    from analytics_agent.evaluation.runner import run_all, write_scorecard

    quiet_logs(verbose)
    settings = get_settings()
    with ui.console.status("Running scenarios…"):
        results = asyncio.run(run_all(settings, only, runs))
    for result in results:
        mark = "[green]PASS[/green]" if result.passed else "[red]FAIL[/red]"
        ui.console.print(f"{mark} {result.scenario.id} ({result.runs_passed}/{len(result.runs)})")
        for turn in result.turns:
            for check in turn.checks:
                if not check.passed:
                    ui.console.print(f"    [red]✗[/red] {check.name} [dim]{check.detail}[/dim]")
    path = write_scorecard(results, settings.model)
    passed = sum(r.passed for r in results)
    ui.info(f"{passed}/{len(results)} scenarios passed. Scorecard: {path}")


if __name__ == "__main__":
    app()

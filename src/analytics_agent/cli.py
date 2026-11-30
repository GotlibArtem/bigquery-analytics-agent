"""CLI: chat with the agent, inspect traces and metrics, run the behavioural evals.

The CLI is a thin client of the deployed App (the same role a Slack or web adapter plays
in production): identity comes from --user, which stands in for the gateway's login.
"""

import asyncio
import logging

import typer
import yaml
from google.auth.exceptions import DefaultCredentialsError
from pydantic import ValidationError
from rich.prompt import Confirm

from analytics_agent import console as ui
from analytics_agent.agents.app import AgentRuntime, build_runtime
from analytics_agent.agents.chat import ChatSession, TurnOutcome
from analytics_agent.agents.state import ToolEnv
from analytics_agent.agents.tools import find_reports_core
from analytics_agent.exceptions import AppError
from analytics_agent.observability.cost import Prices
from analytics_agent.observability.logs import configure_logging
from analytics_agent.observability.metrics import compute_metrics
from analytics_agent.observability.tracing import redact
from analytics_agent.reports.services import GetReport, UndoLastDeletion
from analytics_agent.settings import Settings, get_settings

logger = logging.getLogger(__name__)

app = typer.Typer(add_completion=False, help="BigQuery analytics agent for executives.")

HELP = """\
Ask a question in plain English, e.g. "What was our revenue by brand last quarter?"
Commands:
  /trace [id]   show what the agent did for the last (or given) turn
  /metrics      reliability, self-correction, safety and cost metrics
  /good, /bad   rate the last answer (optionally add a note)
  /reports      list your saved reports
  /report <id>  open a saved report
  /undo         restore the reports deleted last (30-day window)
  /new          start a new conversation
  /help         this help
  /exit         quit"""


@app.command()
def chat(
    user: str = typer.Option(..., "--user", "-u", help="User id from config/users.yaml"),
    session: str | None = typer.Option(None, "--session", help="Resume a session by id"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show logs"),
) -> None:
    """Start an interactive chat as USER."""
    asyncio.run(chat_loop(user, session, verbose))


def load_settings() -> Settings:
    """Settings, or a readable setup message instead of a validation traceback."""
    try:
        return get_settings()
    except ValidationError as exc:
        problems = "\n".join(
            f"- {'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        ui.error(f"The configuration is incomplete (see README: Setup):\n{problems}")
        raise typer.Exit(code=1) from exc


def open_runtime(settings: Settings) -> AgentRuntime:
    """The agent runtime, or a readable setup message for the usual first-run problems."""
    try:
        return build_runtime(settings)
    except DefaultCredentialsError as exc:
        ui.error(
            "Google Cloud credentials were not found. Run:\n"
            "  gcloud auth application-default login\n"
            "and set GOOGLE_CLOUD_PROJECT (see README: Setup)."
        )
        raise typer.Exit(code=1) from exc
    except (AppError, ValueError, OSError) as exc:
        ui.error(f"The agent could not start: {exc}")
        raise typer.Exit(code=1) from exc


async def chat_loop(user: str, session_id: str | None, verbose: bool = False) -> None:
    settings = load_settings()
    configure_logging(settings.log_path, verbose)
    runtime = open_runtime(settings)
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
            argument = argument.strip()
            if command == "/trace":
                argument = argument or last_trace
            run_command(command, argument, runtime, user, last_trace)
            continue
        last_trace = await ask(chat, text) or last_trace


async def ask(chat: ChatSession, text: str) -> str:
    try:
        # The status line follows the agent's steps (analysing, querying BigQuery, ...).
        with ui.console.status("Thinking…") as status:
            outcome = await chat.send(text, on_progress=status.update)
        outcome = await handle_confirmations(chat, outcome)
    except AppError as exc:
        ui.error(str(exc), exc.trace_id)
        return exc.trace_id
    except Exception:  # last resort: a client-side bug must not end the session
        logger.exception("cli_turn_failed")
        ui.error("Something went wrong while showing the answer. The session is still usable.")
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
        with ui.console.status("Working…") as status:
            outcome = await chat.answer_all(decisions, on_progress=status.update)
    return outcome


def run_command(
    command: str, argument: str, runtime: AgentRuntime, user: str, last_trace: str = ""
) -> None:
    settings = runtime.deps.settings
    deps = runtime.deps
    if command == "/help":
        ui.console.print(HELP)
    elif command == "/trace":
        if not argument:
            ui.error("No turn yet. Ask a question first, or pass a trace id.")
        else:
            ui.trace(settings.trace_path, argument, owner_id=user)
    elif command in ("/good", "/bad"):
        if not last_trace:
            ui.error("No answer to rate yet.")
            return
        # The signal the learning loop starts from: Trio candidates and failure mining.
        deps.tracer.record(
            last_trace, "feedback", "ok", None, rating=command[1:], note=redact(argument)
        )
        ui.info("Thanks, recorded.")
    elif command == "/metrics":
        ui.metrics(compute_metrics(settings.trace_path, Prices.from_settings(settings)))
    elif command == "/reports":
        env = ToolEnv(deps=deps, user_id=user, session_id="cli", invocation_id="cli", state={})
        reports = find_reports_core(env, None, False)["reports"]
        for report in reports:
            ui.console.print(
                f"- [bold]{report['report_id'][:8]}[/bold] {report['title']} "
                f"[dim]({report['created_at']})[/dim]"
            )
        if reports:
            ui.info("Open one with /report <id>.")
        if not reports:
            ui.info("No saved reports.")
    elif command == "/report":
        try:
            report = GetReport(repo=deps.reports, owner_id=user, report_id=argument)()
        except AppError as exc:
            ui.error(str(exc))
            return
        ui.report(report.title, report.body, report.created_at.strftime("%Y-%m-%d %H:%M UTC"))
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
    """Operator view: the spans of any turn (a unique prefix of the trace id is enough).

    Inside a chat, /trace only opens the signed-in user's own turns.
    """
    ui.trace(load_settings().trace_path, trace_id)


@app.command()
def metrics() -> None:
    """Aggregate the trace log into reliability, safety and cost metrics."""
    settings = load_settings()
    ui.metrics(compute_metrics(settings.trace_path, Prices.from_settings(settings)))


@app.command()
def users() -> None:
    """List the demo users and their brand scope."""
    config = yaml.safe_load(load_settings().users_config.read_text())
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

    settings = load_settings()
    configure_logging(settings.log_path, verbose)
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

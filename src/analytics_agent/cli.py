"""Typer + Rich chat REPL with /trace, /metrics, /undo, /help."""

import typer

app = typer.Typer(add_completion=False, help="Chat with the BigQuery analytics agent.")


@app.command()
def chat(
    user: str = typer.Option(..., "--user", "-u", help="User id from config/users.yaml"),
) -> None:
    """Start an interactive session as USER."""
    typer.echo(f"analytics-agent: session for '{user}' (agent not wired yet)")


if __name__ == "__main__":
    app()

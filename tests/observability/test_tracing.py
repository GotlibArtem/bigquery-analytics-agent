from pathlib import Path

from analytics_agent.observability.tracing import Tracer, load_trace


def record_turn(tracer: Tracer, trace_id: str, user_id: str) -> None:
    turn = tracer.start_span(trace_id, "turn", None, user_id=user_id, question="q")
    tracer.record(trace_id, "sql_guard", "ok", turn.span_id, sql="SELECT 1")
    tracer.finish(turn, "ok")


def test_load_trace_with_owner_returns_only_that_users_turn(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    tracer = Tracer(path)
    record_turn(tracer, "e-ceo-turn", "ceo")
    record_turn(tracer, "e-manager-turn", "apparel_manager")

    own = load_trace(path, "e-manager", owner_id="apparel_manager")
    other = load_trace(path, "e-ceo", owner_id="apparel_manager")

    assert {span["trace_id"] for span in own} == {"e-manager-turn"}
    assert len(own) == 2
    assert other == []


def test_load_trace_prefix_matching_several_turns_returns_nothing(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    tracer = Tracer(path)
    record_turn(tracer, "e-1", "ceo")
    record_turn(tracer, "e-2", "ceo")

    assert load_trace(path, "e-", owner_id="ceo") == []
    assert load_trace(path, "", owner_id="ceo") == []
    assert len(load_trace(path, "e-1")) == 2

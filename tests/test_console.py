from analytics_agent.console import span_label


def test_span_label_failed_query_shows_why_it_failed() -> None:
    span = {
        "name": "bigquery",
        "duration_ms": 412,
        "status": "error",
        "attributes": {
            "code": "QueryInvalidError",
            "reason": "Bad int64 value at [3:7] (the value BigQuery quoted is withheld)",
        },
    }

    label = span_label(span)

    assert "code=QueryInvalidError" in label
    assert "reason=Bad int64 value at [3:7]" in label

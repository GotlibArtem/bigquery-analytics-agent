"""Per-user presentation preferences ("I prefer tables", "keep it short").

Stored in ADK `user:` state, so they follow the user across sessions. A closed set of
names and values: the model picks from it, code turns the choice into an instruction, so
free user text never becomes part of the system prompt. Learning preferences from
behaviour (implicit signals) is production design (docs/design.md §6.4).
"""

from collections.abc import Mapping

from analytics_agent.exceptions import AppError

PREFERENCES_KEY = "user:preferences"
DEFAULT = "default"

PREFERENCES: dict[str, dict[str, str]] = {
    "format": {
        "tables": "Present figures in Markdown tables.",
        "bullets": "Present figures as bullet points, not tables.",
        "prose": "Write short prose; use a table only when asked.",
    },
    "depth": {
        "brief": "Keep answers brief: the headline and the key numbers only.",
        "detailed": "Give detailed answers: breakdowns, context and caveats.",
    },
}


class UnknownPreferenceError(AppError):
    """The preference name or value is not one the agent supports."""


def validate_preference(name: str, value: str) -> tuple[str, str]:
    key, choice = name.strip().lower(), value.strip().lower()
    if key not in PREFERENCES:
        raise UnknownPreferenceError(
            f"Unknown preference '{name}'. Supported: {', '.join(PREFERENCES)}."
        )
    if choice != DEFAULT and choice not in PREFERENCES[key]:
        options = ", ".join([*PREFERENCES[key], DEFAULT])
        raise UnknownPreferenceError(f"'{name}' can be one of: {options}.")
    return key, choice


def updated_preferences(current: Mapping[str, str], name: str, value: str) -> dict[str, str]:
    """The preferences after setting one; `default` removes it."""
    result = dict(current)
    if value == DEFAULT:
        result.pop(name, None)
    else:
        result[name] = value
    return result


def preferences_prompt(preferences: Mapping[str, str]) -> str:
    lines = [
        f"- {PREFERENCES[name][value]}"
        for name, value in preferences.items()
        if value in PREFERENCES.get(name, {})
    ]
    if not lines:
        return ""
    return (
        "This user's standing preferences (follow them unless this request says otherwise):\n"
        + "\n".join(lines)
    )

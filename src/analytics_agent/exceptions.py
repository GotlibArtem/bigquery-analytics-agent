"""Base domain exceptions. Tool wrappers turn them into structured errors for the LLM."""


class AppError(Exception):
    """Base for all expected, user-explainable errors."""

    trace_id: str = ""  # set by the chat client when the error ended a turn

    @property
    def code(self) -> str:
        return type(self).__name__

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": str(self)}

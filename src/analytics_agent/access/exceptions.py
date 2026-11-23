from analytics_agent.exceptions import AppError


class UnknownUserError(AppError):
    """The user id is not in the access map."""


class AccessConfigError(AppError):
    """The access map is missing or malformed."""

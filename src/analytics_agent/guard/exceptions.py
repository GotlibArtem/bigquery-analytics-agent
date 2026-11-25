"""Guard errors. Messages are written for the LLM: each says what to do instead."""

from analytics_agent.exceptions import AppError


class SqlGuardError(AppError):
    """Base for SQL rejected by the guard."""


class SqlSyntaxError(SqlGuardError):
    pass


class NotReadOnlyError(SqlGuardError):
    pass


class UnknownTableError(SqlGuardError):
    pass


class ForbiddenColumnError(SqlGuardError):
    pass


class ForbiddenParameterError(SqlGuardError):
    pass


class SelectStarError(SqlGuardError):
    pass


class ReservedNameError(SqlGuardError):
    pass


class ForbiddenFunctionError(SqlGuardError):
    pass


class UnsupportedSqlError(SqlGuardError):
    pass


class OutOfScopeBrandError(SqlGuardError):
    pass


class CustomerLevelDataError(SqlGuardError):
    pass

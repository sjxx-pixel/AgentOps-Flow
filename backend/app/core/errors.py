from typing import Any


class ServiceError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ):
        self.status = status
        self.code = code
        self.details = details or {}
        super().__init__(message)


def unauthenticated():
    return ServiceError(401, "UNAUTHENTICATED", "Invalid authentication")


def forbidden():
    return ServiceError(403, "FORBIDDEN", "Insufficient permission")


def missing():
    return ServiceError(404, "NOT_FOUND", "Resource not found")


def invalid_header():
    return ServiceError(400, "INVALID_HEADER", "Invalid or missing header")


def invalid(message: str):
    return ServiceError(422, "VALIDATION_ERROR", message)


def conflict(message: str):
    return ServiceError(409, "CONFLICT", message)

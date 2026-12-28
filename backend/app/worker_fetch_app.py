"""Narrow 2-route read-only FastAPI app for Execution Plane worker fetches.

Shares `app.state` with the main Control Plane FastAPI app and exposes ONLY:
  - GET /api/v1/source-snapshots/{snapshot_id}/download
  - GET /api/v1/eval-executions/{execution_id}/dataset-inputs

Zero auth/login/admin/project/credential/mutation endpoints or OpenAPI docs are mounted.
Used by Desktop zero-port IPC (`desktop_ipc.py`) ONLY while the built-in Docker CI
stack is running (0 TCP ports when idle).
"""

from __future__ import annotations

import re
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError
from starlette.exceptions import HTTPException

from app.api.evaluations_routes import download_eval_execution_inputs
from app.api.snapshots_routes import download_source_snapshot
from app.core.errors import ServiceError

WORKER_FETCH_ALLOWED_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/source-snapshots/{snapshot_id}/download",
        "/api/v1/eval-executions/{execution_id}/dataset-inputs",
    }
)
_UUID_PATTERN = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_ALLOWED_REQUEST_PATH_RE = re.compile(
    rf"^/api/v1/(?:source-snapshots/{_UUID_PATTERN}/download|eval-executions/{_UUID_PATTERN}/dataset-inputs)$"
)


def _error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    details: object = None,
) -> JSONResponse:
    correlation = getattr(request.state, "correlation_id", str(uuid4()))
    return JSONResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "details": details if isinstance(details, dict) else {},
                "correlation_id": correlation,
            }
        },
        status_code=status,
        headers={"X-Correlation-Id": correlation},
    )


def create_worker_fetch_app(main_app: FastAPI) -> FastAPI:
    """Create a 2-route GET-only FastAPI app sharing `main_app.state`."""
    fetch_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    fetch_app.state = main_app.state

    fetch_app.add_api_route(
        "/api/v1/source-snapshots/{snapshot_id}/download",
        download_source_snapshot,
        methods=["GET"],
    )
    fetch_app.add_api_route(
        "/api/v1/eval-executions/{execution_id}/dataset-inputs",
        download_eval_execution_inputs,
        methods=["GET"],
    )

    @fetch_app.middleware("http")
    async def _restrict_to_get_and_correlate(request: Request, call_next):
        request.state.correlation_id = str(uuid4())
        raw_path_bytes = request.scope.get("raw_path")
        raw_path = (
            raw_path_bytes.decode("latin-1")
            if isinstance(raw_path_bytes, (bytes, bytearray))
            else request.url.path
        )
        if (
            request.method.upper() != "GET"
            or not _ALLOWED_REQUEST_PATH_RE.fullmatch(request.url.path)
            or not _ALLOWED_REQUEST_PATH_RE.fullmatch(raw_path)
        ):
            return _error_response(
                request,
                403,
                "FORBIDDEN",
                "Endpoint not permitted on worker fetch listener",
            )
        response = await call_next(request)
        response.headers["X-Correlation-Id"] = request.state.correlation_id
        return response

    @fetch_app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError):
        return _error_response(request, exc.status, exc.code, str(exc), exc.details)

    @fetch_app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, _exc: RequestValidationError):
        return _error_response(request, 422, "VALIDATION_ERROR", "Invalid request")

    @fetch_app.exception_handler(StaleDataError)
    async def _stale(request: Request, _exc: StaleDataError):
        return _error_response(request, 409, "STALE_VERSION", "Resource changed concurrently")

    @fetch_app.exception_handler(IntegrityError)
    async def _conflict(request: Request, _exc: IntegrityError):
        return _error_response(request, 409, "CONFLICT", "Constraint conflict")

    @fetch_app.exception_handler(OperationalError)
    async def _unavailable(request: Request, _exc: OperationalError):
        return _error_response(request, 503, "DEPENDENCY_UNAVAILABLE", "Database unavailable")

    @fetch_app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        return _error_response(request, exc.status_code, "HTTP_ERROR", "Request rejected")

    return fetch_app

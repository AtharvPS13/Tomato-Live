from http import HTTPStatus
from uuid import uuid4

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


def _response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    error = ErrorDetail(code=code, message=message, request_id=uuid4().hex)
    return JSONResponse(
        status_code=status, content=ErrorResponse(error=error).model_dump(), headers=headers
    )


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return _response(
            exc.status_code,
            HTTPStatus(exc.status_code).name,
            str(exc.detail),
            dict(exc.headers or {}),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Echo field names only. Validation errors can contain passwords and raw request bodies.
        fields = (str(part) for part in exc.errors()[0]["loc"] if part != "body")
        field = ".".join(fields) or "request body"
        return _response(422, "INVALID_INPUT", f"Invalid {field}")

    @app.exception_handler(psycopg.Error)
    @app.exception_handler(SQLAlchemyError)
    async def database_error(
        request: Request, exc: SQLAlchemyError | psycopg.Error
    ) -> JSONResponse:
        return _response(503, "SERVICE_UNAVAILABLE", "Database unavailable")

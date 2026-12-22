"""Errors in the OpenAI error object, the one format every service speaks."""

from __future__ import annotations

from gatewaykit.core.schemas import GatewayError as ApiError

__all__ = ["ApiError", "bad_request", "conflict", "not_found", "unauthorized", "unavailable"]


def bad_request(message: str, code: str = "invalid_request") -> ApiError:
    return ApiError(400, message, type="invalid_request_error", code=code)


def unauthorized(message: str = "Invalid API key.") -> ApiError:
    return ApiError(
        401,
        message,
        type="authentication_error",
        code="invalid_api_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def not_found(what: str) -> ApiError:
    return ApiError(404, f"{what} not found.", type="invalid_request_error", code="not_found")


def conflict(message: str, code: str) -> ApiError:
    return ApiError(409, message, type="invalid_request_error", code=code)


def unavailable(message: str, code: str = "service_unavailable") -> ApiError:
    return ApiError(
        503, message, type="service_unavailable", code=code, headers={"Retry-After": "1"}
    )

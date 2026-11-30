"""Shared error type for the JSON API."""

from __future__ import annotations


class ApiError(Exception):
    """A domain error that maps to a JSON response."""

    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def payload(self) -> dict:
        body = {"error": {"code": self.code, "message": self.message}}
        body.update(self.extra)
        return body

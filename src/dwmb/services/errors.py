from __future__ import annotations

from typing import Any


class DomainError(Exception):
    status_code = 400
    code = "domain_error"

    def __init__(self, detail: str, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.extra = extra or {}


class NotFoundError(DomainError):
    status_code = 404
    code = "not_found"


class ValidationError(DomainError):
    status_code = 422
    code = "validation_error"


class ConflictError(DomainError):
    status_code = 409
    code = "conflict"


class DuplicateEntityError(ConflictError):
    code = "possible_duplicate"

    def __init__(self, detail: str, candidates: list[dict[str, Any]]) -> None:
        super().__init__(detail, extra={"candidates": candidates})
        self.candidates = candidates

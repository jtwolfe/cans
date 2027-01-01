"""Stable protocol errors with public, data-independent reasons."""
from typing import Any


class CansError(Exception):
    def __init__(self, code: str, reason: str, retry_after_ms: int | None = None) -> None:
        super().__init__(reason)
        self.code = code
        self.retry_after_ms = retry_after_ms

    def result(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "reason": str(self)}
        if self.retry_after_ms is not None:
            error["retry_after_ms"] = self.retry_after_ms
        return {"error": error}


class UnavailableError(CansError):
    def __init__(self) -> None:
        super().__init__("unavailable", "Pigeonhole unavailable")


def malformed(reason: str = "Invalid input") -> CansError:
    return CansError("malformed", reason)


def integrity_error() -> CansError:
    return CansError("integrity_error", "Pigeonhole integrity check failed")

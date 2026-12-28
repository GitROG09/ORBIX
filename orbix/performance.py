from __future__ import annotations

from time import perf_counter
from typing import Any

from orbix.database import ProfileRepository


class MeasuredOperation:
    def __init__(
        self,
        repository: ProfileRepository,
        operation: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.repository = repository
        self.operation = operation
        self.details = details or {}
        self.started_at = 0.0
        self.failed = False

    def mark_failed(self) -> None:
        self.failed = True

    def __enter__(self) -> MeasuredOperation:
        self.started_at = perf_counter()
        return self

    def __exit__(self, exception_type, exception, traceback) -> bool:
        duration_ms = (perf_counter() - self.started_at) * 1000
        self.repository.record_metric(
            self.operation,
            duration_ms,
            exception_type is None and not self.failed,
            self.details,
        )
        return False

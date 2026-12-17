from __future__ import annotations

from typing import Any, Protocol

ProgressTask = Any


class ProgressBar(Protocol):
    def __enter__(self) -> "ProgressBar": ...
    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool | None: ...
    def add_task(
        self,
        description: str,
        *,
        total: int | float | None = None,
        completed: int | float = 0,
    ) -> ProgressTask: ...
    def update(
        self,
        task_id: ProgressTask,
        *,
        total: int | float | None = None,
        completed: int | float | None = None,
        advance: int | float | None = None,
        description: str | None = None,
    ) -> None: ...


class ProgressReporter(Protocol):
    def log(self, message: str, *, style: str | None = None) -> None: ...
    def create_progress(
        self,
        *,
        disabled: bool = False,
        spinner_name: str = "line",
    ) -> ProgressBar: ...


class NullProgressBar:
    """Headless no-op progress bar when running speedforge_core without a UI reporter."""

    def __init__(self) -> None:
        self._next_id = 0

    def __enter__(self) -> "NullProgressBar":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def add_task(
        self,
        description: str,
        *,
        total: int | float | None = None,
        completed: int | float = 0,
    ) -> int:
        self._next_id += 1
        return self._next_id

    def update(
        self,
        task_id: ProgressTask,
        *,
        total: int | float | None = None,
        completed: int | float | None = None,
        advance: int | float | None = None,
        description: str | None = None,
    ) -> None:
        return None


class NullProgressReporter:
    """Default no-op reporter keeping speedforge_core free of UI/terminal dependencies."""

    def log(self, message: str, *, style: str | None = None) -> None:
        return None

    def create_progress(
        self,
        *,
        disabled: bool = False,
        spinner_name: str = "line",
    ) -> NullProgressBar:
        return NullProgressBar()


def resolve_reporter(reporter: ProgressReporter | None) -> ProgressReporter:
    return reporter if reporter is not None else NullProgressReporter()

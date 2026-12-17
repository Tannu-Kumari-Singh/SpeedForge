from __future__ import annotations

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

console = Console()


class RichProgressReporter:
    """Rich terminal console + progress bar adapter for speedforge_cli."""

    def __init__(self, target_console: Console | None = None) -> None:
        self.console = target_console or console

    def log(self, message: str, *, style: str | None = None) -> None:
        if style:
            self.console.print(f"[{style}]{message}[/{style}]")
        else:
            self.console.print(message)

    def create_progress(
        self,
        *,
        disabled: bool = False,
        spinner_name: str = "line",
    ) -> Progress:
        spinner = SpinnerColumn(spinner_name=spinner_name) if spinner_name else SpinnerColumn()
        return Progress(
            spinner,
            TextColumn("[bold]{task.description}"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=self.console,
            disable=disabled,
        )

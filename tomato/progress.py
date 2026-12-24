"""Single-container readiness. Publish only the oldest successful loop tick."""

import time
from pathlib import Path

MAX_AGE = 8.0


class Progress:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.last: dict[str, float] = {}
        self.published = 0.0

    def tick(self, name: str) -> None:
        if self.path is None:
            return
        now = time.monotonic()
        self.last[name] = now
        if len(self.last) == 4 and now - self.published >= 1:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(str(min(self.last.values())))
            temporary.replace(self.path)
            self.published = now


def healthy(path: Path) -> bool:
    try:
        return 0 <= time.monotonic() - float(path.read_text()) < MAX_AGE
    except (OSError, ValueError):
        return False

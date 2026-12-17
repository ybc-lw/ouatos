"""Completed-step bookkeeping."""
from __future__ import annotations

import json
import os
from pathlib import Path


class Progress:
    """Completed-step list persisted atomically as JSON.

    `completed` is always a prefix of the step order: a step counts as done only
    while every step before it is done. Re-running a step therefore invalidates
    all later steps, because they were made on top of the old result.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.options: dict = {}
        self.completed: list[str] = []

    @classmethod
    def load(cls, path: Path) -> "Progress":
        progress = cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return progress
        if isinstance(data, dict) and data.get("schema") == 1:
            progress.options = dict(data.get("options", {}))
            progress.completed = [str(s) for s in data.get("completed", [])]
        return progress

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = {"schema": 1, "options": self.options, "completed": self.completed}
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def begin(self, name: str, order: list[str]) -> None:
        """A step is about to run: it and every step after it are no longer known to be done."""
        position = order.index(name)
        kept = [n for n in self.completed if n in order and order.index(n) < position]
        if kept != self.completed:
            self.completed = kept
            self.save()

    def mark_done(self, name: str, order: list[str]) -> None:
        """Record a finished step, unless an earlier step is still missing."""
        position = order.index(name)
        if len(self.completed) == position:
            self.completed.append(name)
        self.save()

    def reset(self, options: dict) -> None:
        self.options = options
        self.completed = []
        self.save()

"""Decisions for one persisted tmux window ↔ Rex terminal binding.

Only a matching close observation authorizes archival. An existing relay can
survive an undoable close even when Rex reports the block as not found.
"""

from collections import Counter
from dataclasses import dataclass
from enum import Enum, auto

from .backends import Window


class Action(Enum):
    FINISH_JOIN = auto()
    FORGET = auto()
    OPEN = auto()
    CHECK = auto()
    TRANSFER = auto()
    WAIT = auto()
    PARK = auto()
    ARCHIVE = auto()
    REOPEN = auto()


@dataclass
class Snapshot:
    """One reconciliation pass. Only confirmed tmux operations change windows."""

    windows: dict[str, Window]
    blocks: dict[str, dict]
    owners: dict[str, str | None]
    live: set[str]
    titles: dict[str, str | None]
    counts: Counter

    @classmethod
    def capture(cls, windows, blocks, owners, live, layout):
        return cls(
            windows,
            blocks,
            owners,
            live,
            {w["window_id"]: w.get("label") for w in layout.get("windows") or []},
            Counter(entry.get("window_id") for entry in blocks.values()),
        )


def plan(link, *, window, present, owner, session, closed, live, recent, last):
    """Choose one action using a snapshot and any newer recorded close intent."""
    if link.get("from_shell") and "wid" not in link and present and not closed:
        return Action.FINISH_JOIN
    if not window:
        return Action.FORGET
    if not link.get("block"):
        return Action.OPEN
    if present:
        return Action.WAIT if closed else Action.CHECK
    if owner is not None:
        return Action.WAIT if owner == session else Action.TRANSFER
    if live:
        return Action.WAIT
    if link.get("parked"):
        return Action.PARK
    if closed:
        return Action.PARK if last else Action.ARCHIVE
    return Action.WAIT if recent else Action.REOPEN


@dataclass(frozen=True)
class Failure:
    message: str
    delay: int
    retry_at: float

    @classmethod
    def retry(cls, error, now, previous=None):
        delay = min(30, previous.delay * 2) if previous else 1
        return cls(str(error), delay, now + delay)

"""The records the chat service keeps and passes around. No behaviour lives here."""

import hashlib
import json
from dataclasses import dataclass, field

STATES = ("planned", "working", "needs approval", "waiting", "done", "dropped")
PLAN_STATES = ("proposed", "approved", "running", "waiting", "done", "undone", "stuck",
               "rejected", "replaced", "expired")


class Rejected(Exception):
    """Something asked for cannot be done as given. The text is the reason, fit for the chat."""


@dataclass(frozen=True)
class Message:
    id: str
    chat_id: str
    sender: str                            # account ID as this app sees it
    text: str                              # mentions as names, the bot's own mention removed
    created: float                         # seconds since 1970
    mentions: frozenset[str] = frozenset()
    parent: str | None = None              # ID of the quoted message
    private: bool = False
    from_bot: bool = False
    edited: bool = False                   # changed after it was sent; such a message never approves


@dataclass(frozen=True)
class Task:
    number: int
    what: str
    topic: str
    who: str                               # shown name: the bot, a person or another session
    state: str                             # one of STATES
    next: str                              # the next step, or what it waits for
    chat_id: str
    message_id: str
    private: bool
    asked_by: str                          # account ID
    updated: float


@dataclass(frozen=True)
class Wait:
    task: int
    person: str                            # account ID
    chat_id: str
    what: str
    until: float
    asked: float                           # when, in seconds since 1970
    answered_by: str | None = None         # ID of the message that answered it


@dataclass(frozen=True)
class Plan:
    name: str                              # the task's number and a letter: 7a, 7b
    task: int
    asked_by: str                          # account ID
    operations: tuple[dict, ...]           # {"name": str, "args": {str: str}}
    files: dict[str, str]                  # path -> the complete new text
    base: str                              # the commit the files were changed from
    digest: str                            # plan_digest() of the four fields above and the name
    state: str                             # one of PLAN_STATES
    created: float
    message_id: str | None = None          # the message that shows this plan


@dataclass(frozen=True)
class Step:
    index: int
    state: str                             # started, done, undone
    before: dict = field(default_factory=dict)
    result: str = ""
    started: float = 0.0


@dataclass(frozen=True)
class Session:
    """One working folder and one model session. A question needs no task."""
    id: int
    chat_id: str
    task: int | None = None
    codex: str | None = None               # the model's own session ID
    turns: int = 0
    base: str = ""                         # the commit its files came from


def plan_digest(name: str, operations, files: dict[str, str], base: str) -> str:
    """Identifies exactly what was shown for approval."""
    content = json.dumps([name, list(operations), files, base], sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()

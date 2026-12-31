"""What the bot does with a message, and the pause before it reads what one person wrote."""

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from .approval import parse_command, says
from .records import Message

_QUIET = "quiet|be quiet|安静|别说话|不用回复"
# `stop` in other words. It counts only when it is said to the bot, not every "please stop" is.
_STOPS = (r"(?:please[\s,]+)?stop(?:[\s,]+(?:now|everything|all|(?:task |plan )?([0-9]{1,6}[a-z]?)))?"
          r"(?:[\s,]+(?:please|now))*|请?先?(?:停一下|停下|停止|停|暂停)")
_ORDER = ("ask", "answer", "followup", "ignore")       # in a batch, the one further left wins


def strongest(kinds: Iterable[str]) -> str:
    """What several messages of one person are together."""
    return min((kind for kind in kinds if kind in _ORDER), key=_ORDER.index, default="ignore")


@dataclass(frozen=True)
class View:
    """What is known when a message arrives."""
    bot: str                               # account ID, like all people here
    approver: str
    enabled: bool                          # the group is enabled, not asked for a private chat
    parent_is_bot: bool                    # the quoted message is the bot's
    waiting: dict[str, tuple[int, ...]]    # person -> tasks that wait for them in this chat
    answered: dict[str, float]             # person -> when the bot last answered them in this chat
    quiet_until: float = 0.0               # both times are compared with the time of the message
    asked: bool = False                    # another program asked the sender something through the bot's account


@dataclass(frozen=True)
class Decision:
    kind: str                              # one of _ORDER, or approval, stop, resume, tasks, quiet
    reason: str                            # for the log, never text from the chat
    tasks: tuple[int, ...] = ()            # that wait for the sender
    meant: tuple = ()                      # what it means and for which task, once that was judged
    asked: bool = False                    # another program asked the sender something

    @property
    def awaited(self) -> bool:
        """Whether this may be the answer to an open question, whoever asked it. Such a message is never left out."""
        return self.asked or bool(self.tasks)


def decide(m: Message, view: View, *, is_filter: Callable[[str], bool],
           followup_seconds: float = 300) -> Decision:
    """The first rule that fits wins. Whether the sender may stop or resume is not checked here."""
    if not (m.private or view.enabled):
        return Decision("ignore", "group not enabled")
    if m.from_bot:
        return Decision("ignore", "written by a bot")
    by_approver = m.sender == view.approver
    if m.private and not by_approver:
        return Decision("ignore", "private, not from the approver")

    # how it is addressed to the bot, empty when it is not
    addressed = ("private message" if m.private else
                 "mentions the bot" if view.bot in m.mentions else
                 "replies to the bot" if view.parent_is_bot else "")
    others = m.mentions - {view.bot}
    tasks = view.waiting.get(m.sender, ())

    def may_answer(kind: str, reason: str) -> Decision:
        return Decision(kind, reason, tasks, asked=view.asked)

    # Who mentions someone else speaks to them and gives no command.
    command = None if others else parse_command(m.text)
    if command:
        reason = addressed or "from the approver"
        if command.kind == "stop" and (addressed or by_approver):
            return may_answer("stop", reason)
        # 同意 2 picks an option in a discussion, only 同意 2a can be a plan
        names_plan = command.name is not None and not command.name.isdigit()
        if command.kind in ("approve", "reject") and (addressed or by_approver and names_plan):
            return may_answer("approval", reason)
        if command.kind == "resume" and addressed:
            return may_answer("resume", reason)
    if addressed:
        # As a reply of somebody who was asked, "任务 完成" and "不用回复" are answers. With a mention they are not.
        if view.bot in m.mentions or not (view.parent_is_bot and (tasks or view.asked)):
            if is_filter(m.text):
                return may_answer("tasks", addressed)
            if not others and says(_QUIET, m.text):
                return Decision("quiet", addressed)
        # A quote is the usual way to point at a message. With a mention of somebody else it is said to them.
        if not others or addressed != "replies to the bot":
            return may_answer("ask", addressed)
    if tasks or view.asked:
        return may_answer("answer", "a task waits for the sender" if tasks else
                          "another program asked the sender through the bot")
    if others:
        return Decision("ignore", "mentions someone else")
    if m.created - view.answered.get(m.sender, float("-inf")) <= followup_seconds:
        if m.created < view.quiet_until:
            return Decision("ignore", "follow-up in quiet time")
        return Decision("followup", "the bot just answered the sender")
    return Decision("ignore", "not for the bot")


def nearly_stop(text: str) -> str:
    """The command that these other words for a stop mean, empty when they are none or a command already."""
    found = None if parse_command(text) else says(_STOPS, text)
    return f"stop {found[1] or ''}".strip() if found else ""


@dataclass
class Batch:
    """What one person wrote in one chat until they paused."""
    sender: str
    chat_id: str
    decision: Decision
    messages: list[Message]
    last: float = 0.0                      # when the last of them came


class Pause:
    """Keeps what one person writes in one chat together until they pause. After a gap a whole day can arrive at once, so
    what counts is when it was written.

    What was judged at an earlier try comes back together, however far apart it was written. It takes along what can
    answer no question, and stays apart from all else.

    The listener adds and the service takes what is due, each on its own thread.
    """

    def __init__(self, seconds: float = 10):
        self.seconds = seconds
        self._open: list[Batch] = []
        self._lock = threading.Lock()

    def add(self, m: Message, decision: Decision, now: float) -> bool:
        """False when an ignored message has no open batch to join, or is for someone else."""
        with self._lock:
            batch = next((each for each in self._open if self._belongs(m, decision, each)), None)
            if batch is None:
                if decision.kind == "ignore":
                    return False
                batch = Batch(m.sender, m.chat_id, decision, [])
                self._open.append(batch)
            strongest = min(batch.decision, decision, key=lambda d: _ORDER.index(d.kind))
            tasks = dict.fromkeys(batch.decision.tasks + decision.tasks)       # each one once
            batch.decision = replace(strongest, tasks=tuple(tasks), asked=batch.decision.asked or decision.asked)
            if m not in batch.messages:
                batch.messages.append(m)
            batch.last = now
            return True

    def _belongs(self, m: Message, decision: Decision, batch: Batch) -> bool:
        if (m.sender, m.chat_id) != (batch.sender, batch.chat_id):
            return False
        near = any(abs(m.created - each.created) <= self.seconds for each in batch.messages)
        if decision.kind == "ignore":      # it never mentions the bot, so any mention is someone else
            return near and not m.mentions
        if decision.meant or batch.decision.meant:
            return decision.meant == batch.decision.meant or not (decision.meant or decision.awaited)
        return near

    def due(self, now: float) -> list[Batch]:
        """The batches whose writers have paused, the oldest words first."""
        with self._lock:
            found = [batch for batch in self._open if now - batch.last >= self.seconds]
            self._open = [batch for batch in self._open if now - batch.last < self.seconds]
        for batch in found:                # what failed before joins at the end
            batch.messages.sort(key=lambda m: m.created)
        return sorted(found, key=lambda batch: batch.messages[0].created)

"""What makes sure that no message is lost: polls beside the listener, and which messages are not finished."""

import logging
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime, tzinfo
from math import inf
from threading import RLock

from devagent.operate.feishu import FeishuError
from devagent.operate.records import PLAN_STATES, Message
from devagent.operate.speak import Decision
from devagent.operate.store import Store

log = logging.getLogger(__name__)

_DAY = 86400
_PAGE = 500                                # messages that one `since` gives at most
_OVERLAP = 60                              # seconds read again, a message can appear in the list after a newer one
_LATE = 60                                 # seconds after which the listener should have brought a message
_AGAIN = (300, 900, 3600)                  # seconds to the next try of work that failed, the last one stays
_ALONE = 3                                 # failures beside other work that goes through, then it is given up


class Inbox:
    def __init__(self, store: Store, feishu, clock: Callable[[], float], kept: Callable[[str], bool]):
        """`kept` says whether the text with this key waits until the chat takes it."""
        self._store, self._feishu, self._clock, self._kept = store, feishu, clock, kept
        self._started, self._heard, self._lost = clock(), 0.0, 0.0
        self.dead = ""                     # why the listener's connection cannot be alive
        self._refused: dict[str, int] = {}     # chat -> polls in a row that failed
        # ID -> what was decided, and once the work on it has begun, since when and the last ID of its batch. After
        # work that failed: when, how often, how often `alone`, whether it `waits` for its next try, and at a `limit`
        # in a list the task whose calls are used up, None for the day. `task` is the one that the work was for, and
        # `meant` how the messages were judged.
        self._open: dict[str, dict] = store.get("unfinished", {})
        self._lock = RLock()

    def heard(self, m: Message) -> None:
        """The listener brought this message, so its connection was alive after everything older."""
        self._heard = max(self._heard, m.created)
        if m.created > self._lost:
            self.dead = ""

    def read(self, chat_id: str, take: Callable[[Message], None], decide: Callable[[Message], Decision]) -> None:
        """Takes what was said in a chat since the last time, at most a week back.

        A chat that was never read is new. What was said there before is background for the model, and nothing in it is
        acted on. After a gap the same goes for what is older than a day, except what can answer an open question, and
        `stop` and `resume`, which count at any age. The mark never moves past a message that `take` could not save.
        """
        mark, now, left = self._store.get(f"read:{chat_id}"), self._clock(), 0
        first = self._store.get(f"first:{chat_id}")
        if first is None:
            first = self._started
            self._store.set(f"first:{chat_id}", first)
        gap = [self._store.get(f"polled:{chat_id}", mark or first), now]
        after = now - 7 * _DAY if mark is None else max(mark - _OVERLAP, now - 7 * _DAY)
        more = True
        while more:
            found, last = self._since(chat_id, after), None
            try:
                for m in found:
                    if m.created < first:
                        self._store.add_message(m, "ignore", "from before the first start")
                    elif (m.created < now - _DAY and not m.from_bot and not (decision := decide(m)).awaited
                          and decision.kind not in ("stop", "resume")):
                        left += self._leave(m, decision, gap)
                    else:
                        self._late(m, take)
                    last = m.created
            finally:
                if last is not None:
                    self._store.set(f"read:{chat_id}", last)
            more, after = len(found) >= _PAGE, last
        if mark is None and last is None:
            self._store.set(f"read:{chat_id}", first)          # nothing was said yet, but it is not new any more
        self._store.set(f"polled:{chat_id}", now)
        if left:
            log.warning("Chat %s: %s messages from more than a day ago were not acted on", chat_id, left)

    def _since(self, chat_id: str, after: float) -> list[Message]:
        try:
            found = self._feishu.since(chat_id, after)
        except FeishuError as error:       # it holds no key and no answer, but the code that says why
            self._refused[chat_id] = self._refused.get(chat_id, 0) + 1
            log.warning("Chat %s cannot be read: %s", chat_id, error)
            raise
        self._refused.pop(chat_id, None)
        return found

    def unread(self, names: dict[str, str]) -> str:
        """Which chat could not be read five times in a row. One that is not in `names` is the private one."""
        found = [chat_id for chat_id, times in list(self._refused.items()) if times >= 5]
        chat = f"The group {names[found[0]]}" if found and found[0] in names else "The private chat"
        return f"{chat} cannot be read" if found else ""

    def waiting(self, zone: tzinfo) -> str:
        """What is wrong when a message is not finished an hour after it came."""
        now = self._clock()
        since = min((entry.get("noted", now) for entry in list(self._open.values())), default=now)
        at = datetime.fromtimestamp(since, zone).strftime("%d %b %H:%M")
        return f"A message has been waiting since {at}" if now - since > 3600 else ""

    def _leave(self, m: Message, decision: Decision, gap: list[float]) -> bool:
        """Keeps an old message as background. If it was for the bot, `tell_gap` has something to say."""
        if self._store.message(m.id):
            return False
        if decision.kind != "ignore":
            self._store.set(f"gap:{m.chat_id}", gap)
        return self._store.add_message(m, "ignore", "more than a day old")

    def tell_gap(self, chat_id: str, post: Callable[..., str | None], zone: tzinfo) -> None:
        """Says once that messages for the bot were left alone. What does not go out is tried after the next poll."""
        if gap := self._store.get(f"gap:{chat_id}"):
            since, until = (datetime.fromtimestamp(time, zone).strftime("%d %b %H:%M") for time in gap)
            line = (f"I was away from {since} to {until}. What was written more than a day ago I have read, but not "
                    "acted on. Whoever still needs something from me, please write it again.")
            if post(chat_id, line, key=f"gap:{chat_id}:{gap[1]}"):
                self._store.set(f"gap:{chat_id}", None)

    def _late(self, m: Message, take: Callable[[Message], None]) -> None:
        """A message that a poll found. If the listener never brought it, and nothing after it, its connection is
        dead: Feishu's library gives up without a word when a reconnect is refused."""
        known = self._store.message(m.id) is not None
        take(m)
        if (not self.dead and not known and not m.from_bot
                and max(self._started + _LATE, self._heard) < m.created < self._clock() - _LATE):
            self.lose(f"Message {m.id} never came through the connection to Feishu", m.created)

    def lose(self, why: str, since: float = inf) -> None:
        """The connection is dead, until the listener brings something newer. After the listener's end it never does."""
        self._lost, self.dead = since, why
        log.error("%s, from now on the polls bring what is written", why)

    def give_up(self) -> str:
        """Why a new process is needed for the connection, empty while that has time. A poll brings every message two
        minutes late, and when a second listener takes messages away, a new process does not help."""
        now, (last, times) = self._clock(), self._store.get("deaf", [0, 0])
        if not self.dead or now < self._started + 3600:
            return ""
        self._store.set("deaf", [now, times + 1 if now < last + _DAY else 1])
        return self.dead

    @property
    def deaf(self) -> str:
        """What is wrong when a new process did not help either: it had to end too, or has the same trouble. One that
        has heard something and is not dead after an hour did help."""
        now, (last, times) = self._clock(), self._store.get("deaf", [0, 0])
        works = self._heard and not self.dead and now > self._started + 3600
        if works or times + bool(self.dead) < 2 or now >= last + _DAY:
            return ""
        why = f". {self.dead}" if self._lost == inf else ", is a second listener running?"
        return f"Messages arrive only by polling{why}"

    # messages that are not finished

    def begin(self, m: Message, decision: Decision) -> None:
        """Notes a message before it is saved. One that is only noted comes again."""
        self._change({m.id: {"kind": decision.kind, "reason": decision.reason, "tasks": decision.tasks,
                             "asked": decision.asked, "noted": self._clock(), "from": [m.sender, m.chat_id]}})

    def at_work(self, messages: list[Message]) -> None:
        """Notes the begin of the work. A part without a mention gets its entry only now, that of the request."""
        first = next((self._open[m.id] for m in messages if m.id in self._open), None)
        begun = {"since": self._clock(), "last": messages[-1].id}
        self._change({m.id: self._open.get(m.id, first) | begun for m in messages if first})

    def judged(self, messages: list[Message], meant: tuple) -> None:
        """Notes how these were judged, and every later try keeps to it. A second look could find something else, and
        whoever heard that it is tried again would wait in vain."""
        # The checks that failed before do not count for the work.
        self._change({m.id: self._open[m.id] | {"meant": [*meant], "alone": 0} for m in messages if m.id in self._open})

    def judge_again(self, ids: Iterable[str]) -> None:
        """The words of these are others now. What was noted as an answer stays one, its question is closed."""
        self._change({id: entry | {"meant": []} for id in ids if (entry := self._open.get(id))
                      and not self._store.answered_with(self.last(id))})

    def last(self, id: str) -> str:
        """The last message of the batch that this one was in at its last try. An answer is noted under that."""
        return self._open.get(id, {}).get("last", id)

    def of(self, m: Message) -> list[Message]:
        """What is not finished of the person who wrote this, in the same chat."""
        ids = [id for id, entry in list(self._open.items()) if entry["from"] == [m.sender, m.chat_id]]
        return [message for message in map(self._store.message, ids) if message]

    def later(self, messages: list[Message], went: float, limit: list[int | str | None], task: int | None,
              meant: tuple = ()) -> bool:
        """Notes that the work on these failed, and gives whether it is tried again: for a day, unless it fails `alone`
        while other work goes through. `went` is when that was the case last. What nobody could judge is tried for the
        whole day, it can be an answer."""
        def most(name: str) -> float:
            return max((self._open[m.id].get(name, 0) for m in messages if m.id in self._open), default=0)

        now, alone = self._clock(), most("alone") + (not limit and 0 < most("failed") < went)
        if alone >= _ALONE and meant or now - most("noted") > _DAY:
            return False
        # It came to no plan, so a later one of this person is not its own.
        failed = {"since": 0, "failed": now, "tries": most("tries") + 1, "alone": alone, "waits": True, "limit": limit,
                  "task": task, "meant": [*meant]}
        self._change({m.id: self._open[m.id] | failed for m in messages if m.id in self._open})
        return True

    def due(self, went: float, missing: Callable[[int | str | None], str], halted: Callable[[int | None], bool],
            checked: float = 0.0) -> list[tuple[Message, Decision]]:
        """What is tried again now, in the way of `unfinished`. While nothing `went` through since the last failure,
        that is only the one whose last try is longest ago: an outage costs one call for each try, and what always
        fails holds up nobody. After that nobody waits an hour. For what could not be judged it is enough that another
        message was `checked`: an answer can stand behind twenty lines of small talk. It waits longer each time that it
        fails alone. What came to a limit goes on when no call is `missing` any more. What is `halted` comes at once,
        and ends."""
        def together(entry: dict) -> tuple:
            """What was judged comes back with all of the same meaning, the rest in the batches that it had."""
            return entry["from"], entry["meant"] or entry.get("last")

        now = self._clock()
        failed = sorted((entry for entry in self._open.values() if entry.get("tries") and not entry["limit"]),
                        key=lambda entry: entry["failed"])
        unread = [entry["failed"] for entry in failed if not entry["meant"]]
        works = not failed or went > failed[-1]["failed"]
        reads = works or bool(unread) and checked > max(unread)

        def comes(entry: dict) -> bool:
            if halted(entry["task"]):
                return True
            if entry["limit"]:
                return not missing(*entry["limit"]) or now - entry["noted"] > _DAY
            if works or reads and not entry["meant"]:
                return entry["failed"] + _AGAIN[0 if entry["meant"] else min(entry["alone"], len(_AGAIN) - 1)] <= now
            pause = _AGAIN[min(entry["tries"], len(_AGAIN)) - 1]
            return together(entry) == together(failed[0]) and failed[-1]["failed"] + pause <= now
        return self._take_up(comes)

    def joined(self, m: Message, decision: Decision) -> list[tuple[Message, Decision]]:
        """A new message after what it takes along: the work of the same person in the same chat that failed last, but
        not one at the limit of a task, what they want now can be something else. A message that can answer an open
        question has to be judged first, so it goes alone. What nobody could judge yet waits for its own next try: in an
        outage each new line would try all lines before it again."""
        def comes(entry: dict) -> bool:
            return (entry.get("waits", False) and entry["from"] == [m.sender, m.chat_id] and bool(entry["meant"])
                    and not any(isinstance(task, int) for task in entry["limit"]))

        failed = [entry for entry in list(self._open.values()) if comes(entry)]
        if not failed or decision.awaited:
            return [(m, decision)]
        decision = replace(decision, meant=tuple(max(failed, key=lambda entry: entry["failed"])["meant"]))
        return [*self._take_up(lambda entry: comes(entry) and entry["meant"] == [*decision.meant]), (m, decision)]

    def task_of(self, messages: list[Message]) -> int | None:
        """The task that the last try was for, when it is the same for all of these."""
        tasks = {self._open.get(m.id, {}).get("task") for m in messages}
        return tasks.pop() if len(tasks) == 1 else None

    def _take_up(self, which: Callable[[dict], bool]) -> list[tuple[Message, Decision]]:
        with self._lock:                   # the listener and the clock can ask at once
            found = self._left(lambda entry: entry.get("waits", False) and which(entry))
            self._change({m.id: self._open[m.id] | {"waits": False} for m, _ in found})
            return found

    def end(self, messages: Iterable[Message]) -> None:
        self._change({m.id: None for m in messages if m.id in self._open})

    def _change(self, changes: dict[str, dict | None]) -> None:
        with self._lock:
            if changes:
                self._open = {id: entry for id, entry in (self._open | changes).items() if entry}
                self._store.set("unfinished", self._open)

    def unfinished(self) -> list[tuple[Message, Decision]]:
        """What the last process left behind, with what was decided about it. What failed waits for its time."""
        return self._left(lambda entry: not entry.get("waits"))

    def _left(self, which: Callable[[dict], bool]) -> list[tuple[Message, Decision]]:
        found = []
        for id, entry in [(id, entry) for id, entry in self._open.items() if which(entry)]:
            m, meant = self._store.message(id), tuple(entry.get("meant", ()))
            if m is None or self._went_out(m, entry) or self._a_plan_goes_on(m, entry):
                self._change({id: None})
                continue
            kind = "ask" if meant else entry["kind"]       # it was judged to be for the bot, so it is no small talk
            found.append((m, Decision(kind, entry["reason"], tuple(entry["tasks"]), meant, entry.get("asked", False))))
        return found

    def _went_out(self, m: Message, entry: dict) -> bool:
        """Whether the work on it had come to its answer or to a plan. One batch is at work at a time, so a plan for
        this person from after its start is its own."""
        key = f"{entry.get('last', m.id)}:answer"
        if self._store.sent(key) or self._kept(key):
            return True
        return bool(entry.get("since")) and any(plan.asked_by == m.sender and plan.created >= entry["since"]
                                                for state in PLAN_STATES for plan in self._store.plans(state))

    def _a_plan_goes_on(self, m: Message, entry: dict) -> bool:
        """Whether its batch was the answer that a plan had asked for and nothing else. The plan goes on without the
        messages. Only the question of a plan has an end, the model can ask in the same words."""
        if entry.get("meant", ["answer"])[:1] not in ([], ["answer"]):
            return False                   # another wish beside it is left
        last, waits = entry.get("last", m.id), [self._store.wait(task, m.sender) for task in entry["tasks"]]
        return any(item["args"].get("what") == wait.what
                   for wait in waits if wait and wait.until < inf and wait.answered_by == last
                   for state in PLAN_STATES for plan in self._store.plans(state) if plan.task == wait.task
                   for item in plan.operations)

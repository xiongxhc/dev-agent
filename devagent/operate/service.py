"""The chat service: messages come in, commands run at once, everything else goes to its lane.

A lane is a thread with a queue. `stop` has one of its own, so nothing can hold it up, `chat` has the other
commands, `turn` the model, `plan` the operations, `read` the polls, and `say` sends what the chat did not take.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from math import inf
from threading import Event, Lock, Thread

from devagent.operate.approval import parse_command
from devagent.operate.calls import Paused
from devagent.operate.commands import Commands, awaits
from devagent.operate.config import Config, Extensions
from devagent.operate.feishu import FORMATTING_LOST, FeishuError
from devagent.operate.inbox import Inbox
from devagent.operate.lanes import failure
from devagent.operate.operations import Outcome
from devagent.operate.outbox import Outbox
from devagent.operate.plans import Plans
from devagent.operate.records import Message, Plan
from devagent.operate.speak import Batch, Decision, Pause, View, decide, nearly_stop, strongest
from devagent.operate.store import Store
from devagent.operate.tasklist import parse_filter
from devagent.operate.turns import Turns

log = logging.getLogger(__name__)

# What Markdown puts around words: a fence, code, crossed out, bold, underlined, a title, a quote, a list.
_MARKS = re.compile(r"^`{3,}\w*$|`|~~|[*_]|</?u>|^#+ |^> ?|^\s*(?:-|\d+\.) ", re.M)


class Service(Commands):
    """`handle` is for the listener's thread, `tick` for the one of the clock."""

    def __init__(self, config: Config, store: Store, feishu, worker, outbox: Outbox, registry: dict, sources: list,
                 extensions: Extensions, *, submit: Callable[[str, Callable[[], None]], None],
                 clock: Callable[[], float] = time.time):
        self.config, self.store, self.feishu, self.worker, self.outbox = config, store, feishu, worker, outbox
        self.submit, self.clock = submit, clock
        self.plans = Plans(store, outbox, registry, approver=config.approver.id, hours=config.limits.plan_hours,
                           halted=self.halted, report=self._report, clock=clock,
                           ordered=lambda ids: bool(self.turns.context.order(ids)))
        self.turns = Turns(config, store, feishu, outbox, worker, sources, self.plans, extensions,
                           run_plan=self._run_plan, halted=self._cuts_off, judged=self._judged,
                           later=self._tried_again, clock=clock)
        self.inbox, self._pause = Inbox(store, feishu, clock, outbox.kept), Pause(config.limits.pause_seconds)
        # When the last `stop` and the last `resume` were written. They are also in memory, because `stop` has to
        # work when the store does not.
        self._stopped, self._resumed = store.get("stopped", 0.0), store.get("resumed", 0.0)
        self._dropped: dict[str, Message] = {}         # each `stop` with a number, until its task is saved as dropped
        self._stops: dict[int | None, Message] = {}    # task, None for everything -> its last `stop`
        self._cut_off: Message | None = None   # the `stop` that ended the work on the lane `turn`
        self._private = store.get("private_chat")
        self._unstopped = ""               # why the model may still be at work after a `stop`
        self._next: dict[str, float] = {}  # when work that comes again is due
        self._idle = Event()               # nothing runs on the lane `turn`
        self._idle.set()
        self._saving, self._holding, self._ordering = Lock(), Lock(), Lock()
        # Work that waits for the first poll, None after it: somebody may have written `stop` while no process ran.
        self._held: list[tuple[str, Callable[[], None]]] | None = []
        self.failed = ""                   # why the process has to end, empty while it is fine
        self._at_work: set[str] = set()    # which of the lanes `turn` and `plan` are
        self._deciding = Lock()            # whether something begins or the process ends

    def halted(self, task: int | None) -> bool:
        """Whether nothing more may start, for this task or at all."""
        return self._stopped > self._resumed or task is not None and (
            task in map(self._number, list(self._dropped.values())) or self.store.task(task).state == "dropped")

    def _cuts_off(self, task: int | None) -> bool:
        """`halted` for the lane `turn`. A True ends the work on a message there, so this keeps what did it."""
        if not self.halted(task):
            return False
        self._cut_off = self._stops.get(None if self.halted(None) else task)
        return True

    def _halt(self, m: Message, decision: Decision) -> int | None:
        """The task that a `stop` names. If this person may stop it, nothing of it goes forward from now on, also
        before that is saved."""
        number = self._number(m) if decision.kind == "stop" else None
        if number is not None and not self._may_not_stop(m, number):
            self._stops[number], self._dropped[m.id] = m, m
            if self.turns.running == number:
                self._on("stop", self._end_turn)
        return number

    def _run_plan(self, name: str) -> None:
        self._on("plan", lambda: self.plans.run(name))

    def _report(self, plan: Plan, outcome: Outcome) -> None:
        self._on("turn", lambda: self.turns.report(plan, outcome))

    def _on(self, lane: str, work: Callable[[], object], *messages: Message) -> None:
        """Puts work on a lane, and the messages that it is about are finished after it, unless it gives True: then
        they are finished on another lane. An error ends only this work: it is logged without its text, which can
        hold words from the chat, and whoever wrote hears of it."""
        m = messages[-1] if messages else None
        subject = f"Message {m.id}" if m else f"Lane {lane}"

        def run() -> None:
            given = []
            with self._deciding:
                if self.failed and lane in ("turn", "plan"):
                    return                 # the process ends, the next one takes it up
                self._at_work |= {lane} & {"turn", "plan"}
            if lane == "turn":
                self._idle.clear()
            kind = failure(lambda: given.append(work()), subject)
            if lane == "turn":
                self._idle.set()
            if kind and m and lane != "say":
                self._later(self._wrong(kind), *messages, what="error", keep=True)
            elif not kind and given != [True] and not (m and m.id in self._dropped):
                # What is not ended the next process takes up, also a message whose answer could not go out.
                failure(lambda: self.inbox.end(messages), subject)
            with self._deciding:
                self._at_work.discard(lane)

        with self._holding:
            if self._held is None or lane in ("stop", "say", "read"):
                self.submit(lane, run)
            else:
                self._held.append((lane, run))

    def run(self) -> None:
        """Works until `failed` says why the process has to end."""
        self.start()                       # before the listener, what it brings would be taken up a second time
        Thread(target=self._listen, name="listener", daemon=True).start()
        while not self.failed:
            failure(self.tick, "The clock")
            time.sleep(1)

    def _listen(self) -> None:
        kind = failure(lambda: self.feishu.listen(self.handle), "The listener")
        self.inbox.lose(f"The listener ended ({kind or 'without an error'})")

    def _end(self, why: Callable[[], str]) -> None:
        """Ends the process if there is a reason, but not while something is at work that a new one would undo or
        repeat. Nothing begins after that."""
        with self._deciding:
            if not self._at_work:
                self.failed = self.failed or why()

    # messages in

    def start(self) -> None:
        """Takes up the messages that the last process did not finish. All else comes with the first `tick`."""
        for m, decision in self.inbox.unfinished():
            self._dispatch(m, decision)

    def handle(self, m: Message) -> None:
        """Takes a message from the listener and returns at once. Raises only when it cannot be saved: Feishu sends
        it again then."""
        self.inbox.heard(m)
        self._take(m)

    def catch_up(self) -> None:
        """Takes what the listener did not bring. After the first time all other work begins, also when a chat could
        not be read: an outage does not hold it up for long."""
        def read(chat_id: str) -> None:
            with suppress(FeishuError):    # the inbox has said why
                self.inbox.read(chat_id, self._take,
                                lambda m: self._decide(self._as_stop(replace(m, private=chat_id == self._private))))
            self.inbox.tell_gap(chat_id, self.outbox.post, self.config.timezone)

        for chat_id in filter(None, (*self.config.groups, self._private)):
            failure(lambda: read(chat_id), f"Chat {chat_id}")
        with self._holding:
            for held in self._held or ():
                self.submit(*held)
            self._held = None
        self._end(self.inbox.give_up)

    def _take(self, m: Message) -> None:
        by_approver = m.sender == self.config.approver.id
        if m.chat_id == self._private:     # a poll does not say that a chat is private
            m = replace(m, private=True)
        if not (by_approver if m.private else m.chat_id in self.config.groups):
            return
        m = self._as_stop(m)
        stops_all = by_approver and self._is_stop(m) and self._number(m) is None
        if stops_all:                      # before all that can fail or wait, however often it comes
            with self._ordering:
                if m.created > self._stopped:
                    self._stops[None], self._stopped = m, m.created
                    if self.halted(None):  # otherwise it was found late and a `resume` was written after it
                        self._on("stop", self._end_turn)
        with self._saving:                 # the listener and a poll can have the same message
            known = self.store.message(m.id)
            if known and not (stops_all and known.text != m.text):
                return
            if stops_all:
                self.store.set("stopped", self._stopped)
            if known:                      # it was changed into a `stop`
                self._on("stop", lambda: self._stop(m, "stop"), m)
                return
            if m.private and self._private != m.chat_id:
                self.store.set("private_chat", m.chat_id)
                self._private = m.chat_id
            decision = self._meant(m, self._decide(m))
            self._halt(m, decision)
            if decision.kind == "ask":
                self.turns.wrote(m)
            if decision.kind != "ignore":
                self.inbox.begin(m, decision)
            self.store.add_message(m, decision.kind, decision.reason)
        log.info("Message %s: %s, %s", m.id, decision.kind, decision.reason)
        # It is saved, so sending it again would change nothing. The next process takes it up.
        failure(lambda: self._dispatch(m, decision, new=True), f"Message {m.id}")
        # The polls are late with what another program asks through the bot, so the answer can be here already.
        for each in self.store.unheard(m) if m.from_bot else ():
            self._hear(each, lambda decision: each.parent == m.id or decision.asked)

    def _dispatch(self, m: Message, decision: Decision, new: bool = False) -> None:
        command = {"stop": self._stop, "resume": self._resume, "approval": self._approval, "tasks": self._tasks,
                   "quiet": self._quiet, "not plain": self._not_plain}.get(decision.kind)
        number = self._halt(m, decision)   # again, after a restart it is not in memory
        if number is not None and self._plans_of(number, "stuck"):
            self._on("plan", lambda: self._try_again(m), m)
        elif command:                      # the lane `stop` is for the approver alone, nobody else can fill it
            stops = decision.kind == "stop" and m.sender == self.config.approver.id
            self._on("stop" if stops else "chat", lambda: command(m), m)
        else:
            for each in self.inbox.joined(m, decision) if new and decision.kind != "ignore" else [(m, decision)]:
                self._pause.add(*each, self.clock())

    def _meant(self, m: Message, decision: Decision) -> Decision:
        """The decision, or another one where a text only looks like a command, or looks like none and is meant as
        one."""
        if decision.kind in ("approval", "resume", "stop") and decision.awaited and self._can_be_answer(m, decision):
            return replace(decision, kind="ask")
        if decision.kind == "tasks":
            chosen = parse_filter(m.text)
            if "word" in chosen and not self.store.tasks(private=m.private, **chosen):
                return replace(decision, kind="ask")           # a sentence that begins like the command
        plain = replace(m, text=_MARKS.sub("", m.text.replace(FORMATTING_LOST, "")).strip())
        if (m.sender == self.config.approver.id and plain.text != m.text
                and self._decide(self._as_stop(plain)).kind in ("approval", "stop", "resume")):
            return Decision("not plain", "a command with formatting, or without the one it had")
        if self._nearly(m, decision.tasks):
            return Decision("not plain", "nearly an approval")
        return decision

    def _as_stop(self, m: Message) -> Message:
        """The approver's message as the command that it means, when it says `stop` in other words to the bot alone."""
        others = m.from_bot or m.mentions - {self.config.bot.id}
        stop = nearly_stop(m.text) if m.sender == self.config.approver.id and not others else ""
        return replace(m, text=stop) if stop and self.turns.context.addressed(m) else m

    def _is_stop(self, m: Message) -> bool:
        command = parse_command(m.text)
        return bool(command and command.kind == "stop" and not m.from_bot and not m.mentions - {self.config.bot.id})

    def _decide(self, m: Message) -> Decision:
        view = View(bot=self.config.bot.id, approver=self.config.approver.id, enabled=m.chat_id in self.config.groups,
                    parent_is_bot=self.turns.context.quotes_bot(m), asked=bool(self.turns.context.asked(m)),
                    waiting=self.store.waits(m.chat_id, m.created),
                    answered=self.turns.answered(m.chat_id), quiet_until=self.store.get(f"quiet:{m.chat_id}", 0.0))
        return decide(m, view, is_filter=lambda text: parse_filter(text) is not None,
                      followup_seconds=self.config.limits.follow_up_minutes * 60)

    def _can_be_answer(self, m: Message, decision: Decision) -> bool:
        """Whether a command of somebody who was asked something leaves open what it is about. 同意, 继续 and 停 are
        also what people answer."""
        name = parse_command(m.text).name
        if decision.kind == "approval":
            if plan := self.store.plan_for_message(m.parent) or name and self.store.plan(name):
                return awaits(plan, name, decision.tasks)
            return not name or name.isdigit()  # 同意 2 is an option, only 同意 2a a plan
        nothing_to_resume = decision.kind == "resume" and not (self.halted(None) or self.turns.calls.today())
        return not name and (m.sender != self.config.approver.id or nothing_to_resume)

    def _say(self, m: Message, text: str, what: str = "answer", keep: bool = False) -> None:
        """Answers a message, once. After its `answer` went out it counts as finished, also after a restart. `keep`
        is for what somebody would wait for in vain: when the chat does not take it now, it is said later."""
        self.outbox.post(m.chat_id, text, key=f"{m.id}:{what}", reply_to=m.id, keep=keep)

    def _wrong(self, kind: str) -> str:
        return (f"Something went wrong on my side ({kind}). Please try again. If it stays like that, "
                f"{self.config.approver.name} can find the place in my log.")

    def _later(self, text: str, *messages: Message, **how) -> bool:
        """Answers the last of these messages on the lane `say`. A post can last a minute, and what comes next on
        this lane does not wait for it. The messages are finished there, which is what True says."""
        self._on("say", lambda: self._say(messages[-1], text, **how), *messages)
        return True

    # the clock

    def tick(self) -> None:
        """Every second."""
        for batch in self._pause.due(self.clock()):
            lane, work = ("chat", self._say_stopped) if self.halted(None) else ("turn", self._work)
            if lane == "turn" and batch.decision.kind == "ask":        # it can wait for others for minutes
                self.turns.announce(last := batch.messages[-1])
                self._on("say", lambda last=last: self.turns.show(last))
            self._on(lane, lambda work=work, batch=batch: work(batch), *batch.messages)
        if not self._idle.is_set() and self.halted(self.turns.running):    # it began together with the `stop`
            self._regularly("stop", 1, self._end_turn)
        self._regularly("plan", 30, self._look_after)
        self._regularly("chat", 30, self._write_status)
        self._regularly("say", 60, self._send_again)
        self._regularly("turn", 30, self.turns.look_after)
        self._regularly("turn", 60, self._take_up)
        self._regularly("read", 120, self.catch_up)
        self._regularly("read", 86400, self._prune)

    def _regularly(self, lane: str, seconds: float, work: Callable[[], None]) -> None:
        """Puts work on a lane every so many seconds, but never twice at a time."""
        now, name = self.clock(), f"{lane} {work.__name__}"
        if now < self._next.get(name, 0):
            return
        self._next[name] = inf

        def run() -> None:
            try:
                work()
            finally:
                self._next[name] = now + seconds

        self._on(lane, run)

    def _look_after(self) -> None:
        for name in self.plans.look_after():
            self._run_plan(name)

    def _take_up(self) -> None:
        """What failed is tried again when its time has come, in the way of a restart."""
        for m, decision in self.inbox.due(self.turns.went, self.turns.calls.missing, self.halted, self.turns.checked):
            self._dispatch(m, decision)

    def _send_again(self) -> None:
        """What the chat did not take, without the questions of tasks that are over."""
        for key, (task, *_) in self.store.get("asked", {}).items():
            if self.store.task(task).state in ("dropped", "done"):
                self.outbox.forget(key)
        self.outbox.again()

    def _state(self) -> tuple[str, str]:
        """How the service is and why, for the status file. What hurts most comes first."""
        if self.halted(None):
            return "stopped", f"stopped by {self.config.approver.name}"
        silent = self.clock() - (self.outbox.waiting() or inf) > 600
        reason = (self.turns.pause or silent and "the chat takes no messages"
                  or self.inbox.waiting(self.config.timezone) or self.inbox.unread(self.config.groups)
                  or self.inbox.deaf)
        return "paused" if reason else "running", " ".join(reason.split())[:200]

    def _write_status(self) -> None:
        """For a report that others read, so it counts no private task."""
        state, reason = self._state()
        tasks = {task.number for task in self.store.tasks(private=False)}
        path = self.config.data / "status.json"
        new = path.with_suffix(".new")
        new.write_text(json.dumps({
            "time": self.clock(), "state": state, "reason": reason, "open": len(tasks),
            "needs_approval": sum(plan.task in tasks for plan in self.store.plans("proposed"))}))
        new.replace(path)

    def _prune(self) -> None:
        """What people wrote is also in the conversations of the model. They are deleted between two turns."""
        days = self.config.limits.keep_days
        self.store.prune(self.clock() - days * 86400)
        self._on("turn", lambda: self.worker.prune(days))

    def _work(self, batch: Batch) -> bool | None:
        last = batch.messages[-1]
        try:
            return self._turn(batch) if self._as_it_stands(batch) else None
        finally:
            self.turns.hide(last)

    def _as_it_stands(self, batch: Batch) -> bool:
        """Takes over what the writer of these has changed or recalled, and gives whether anything is left to work on.
        That is judged again, as what it was without the rest, unless it was noted as an answer. When a part of a noted
        answer is gone its question is open again."""
        unfinished, ids = self.inbox.of(batch.messages[0]), {m.id for m in batch.messages}
        found = self.turns.context.changes(batch.messages, unfinished)
        changes = {id: now and self._as_stop(now) for id, now in found.items()}
        for now in filter(None, changes.values()):
            self._take(now)                # nothing happens, unless it is a `stop` by now
        left = [now for m in batch.messages if (now := changes.get(m.id, m))]
        gone = {m.id: m for m in (*unfinished, *batch.messages) if changes.get(m.id, m) is None}
        noted = {*gone, *map(self.inbox.last, gone), *(ids if ids & gone.keys() else ())}
        # In this order: a process that ends in between finds the same once more.
        self.inbox.judge_again(changes)
        self.store.take_over(changes)
        opened = [task for id in noted if (task := self.turns.ask_again(id))]
        if opened:
            self.inbox.judge_again(m.id for m in unfinished)
            for m in self.store.added(min(gone.values(), key=lambda m: m.created)):
                if m.id not in ids and self.store.kind(m.id) == "ignore":
                    self._hear(m, lambda decision: decision.awaited)
        if opened or ids & changes.keys() and not any(map(self.store.answered_with, ids)):
            kind = strongest(self.store.kind(m.id) for m in left)
            batch.decision = replace(batch.decision, kind=kind, meant=())
            if kind == "ignore":
                gone, left = gone | {m.id: m for m in left}, []
        self.inbox.end(gone.values())
        batch.messages = left
        if left:                           # a question that is open again was closed when these came
            open = [task for task in self.store.waits(batch.chat_id, left[-1].created).get(batch.sender, ())
                    if self.store.wait(task, batch.sender).asked < left[-1].created]
            batch.decision = replace(batch.decision, tasks=tuple(dict.fromkeys([*batch.decision.tasks, *open])))
        return bool(left)

    def _hear(self, m: Message, counts: Callable[[Decision], bool]) -> None:
        """Works on a message that nothing was done about, when it `counts` by now."""
        decision = self._meant(m, self._decide(m))
        if decision.kind != "ignore" and counts(decision):
            self.inbox.begin(m, decision)
            self.store.heard(m.id, decision.kind, decision.reason)
            failure(lambda: self._dispatch(m, decision), f"Message {m.id}")

    def _turn(self, batch: Batch) -> bool | None:
        self.inbox.at_work(batch.messages)
        self._cut_off, last, again = None, batch.messages[-1], []
        if self._cuts_off(self.inbox.task_of(batch.messages)):
            pass                           # while it waited for its next try
        elif batch.decision.kind == "ask":
            again.append(self.turns.batch(batch))
        elif kind := failure(lambda: again.append(self.turns.batch(batch)), f"Message {last.id}"):
            # It may be small talk, so this is said once for each question or answer and not under every message.
            about = self.turns.questions(batch) or self.turns.answered(batch.chat_id).get(batch.sender)
            key = f"error:{batch.chat_id}:{batch.sender}:{about}"
            self._on("say", lambda: self.outbox.post(batch.chat_id, self._wrong(kind), key=key, reply_to=last.id,
                                                     keep=True))
        if again == [True]:
            return True                    # the messages are not finished
        stop = self._cut_off
        if stop and stop.chat_id != batch.chat_id:     # in the same chat the answer to it says enough
            who, number = self.outbox.name(stop.sender, batch.chat_id), self._number(stop)
            return self._later(
                f"{who} stopped me before this was finished. Please ask again after `resume`." if number is None else
                f"{who} stopped task {number} before this was finished. Please ask again if it is still needed.",
                *batch.messages, keep=True)

    def _judged(self, batch: Batch) -> None:
        self.inbox.judged(batch.messages, batch.decision.meant)

    def _tried_again(self, batch: Batch, error: Exception, task: int | None) -> bool:
        limit, meant = [error.task] if isinstance(error, Paused) else [], batch.decision.meant
        # What nobody could judge fails alone when the checks of others go through.
        went = self.turns.went if meant else max(self.turns.went, self.turns.checked)
        return self.inbox.later(batch.messages, went, limit, task, meant)

    def _say_stopped(self, batch: Batch) -> None:
        """Once for each chat, and once for each person who may have answered a question or was told that it goes on by
        itself: nobody else would tell them that they have to write again."""
        promised = self.turns.promised(batch)
        if batch.decision.kind == "followup" and not promised:
            return
        key = f"stopped:{self._stopped}:{batch.chat_id}" + f":{batch.sender}" * (batch.decision.awaited or promised)
        self.outbox.post(batch.chat_id, f"I am stopped. {self.config.approver.name} can let me go on with `resume`, "
                         "please write again after that.", key=key, reply_to=batch.messages[-1].id, keep=True)

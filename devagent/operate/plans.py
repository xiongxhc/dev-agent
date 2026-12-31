"""A plan from its proposal to its outcome: who approved it, what became of it, who hears of it."""

import logging
import re
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from functools import partial
from itertools import takewhile
from string import ascii_lowercase

from .approval import Command, looks_like_a_plan, refusal
from .feishu import FeishuError
from .operations import OVER, Operation, Outcome, WaitForAnswer, carry_out, check_plan, needs_approval, step_line
from .outbox import key_in
from .plantext import asked_by, describe, numbered, plain, plain_lines, proposal
from .records import Message, Plan, Rejected, Task, Wait

log = logging.getLogger(__name__)

_GOING = ("approved", "running", "waiting")
_ENDED = ("done", "undone", "stuck", "replaced", "expired")
_PATIENCE = 3600                           # seconds that writing a report can take
_LONG = 3600                               # seconds a plan may wait before the approver hears of it
_BEGINS = 1800                             # seconds in which a plan that nobody approved has to begin
_NEEDED = "if it is still needed"          # ends a text that whoever asked has to read
_LATER = 600                               # seconds to the next try of what could not be posted


class Plans:
    def __init__(self, store, outbox, registry: dict[str, Operation], *, approver: str, hours: float,
                 halted: Callable[[int | None], bool], report: Callable, clock: Callable[[], float] = time.time,
                 ordered: Callable[[list[str]], bool] = lambda ids: True):
        """`ordered` says whether these messages are still an order of the approver. It raises FeishuError when the chat
        cannot be read."""
        self._store, self._outbox, self.registry, self._ordered = store, outbox, registry, ordered
        self._approver, self._hours = approver, hours
        self._halted, self._report, self._clock = halted, report, clock
        self._later: dict[str, float] = {}         # key of a message -> when it is tried again
        # Plans that ended before or in this process and the time from which their report is tried again.
        self._untold = {plan.name: 0.0 for state in _ENDED for plan in store.plans(state)
                        if self._ended(plan) and not self._told(plan)}

    def propose(self, task: Task, *, asked_by: str, chat_id: str, operations, files: dict[str, str],
                before: dict[str, bytes], base: str, session: int | None,
                second_look: Callable[[str, str], list[str]], said: str = "", mixed: bool = False,
                after: str = "", order: Iterable[str] = ()) -> Plan:
        """Stores the task's next plan. If it needs approval it is posted, otherwise it comes back as
        `approved` and the caller runs it. Raises Rejected before anything is stored.

        `after` is the open plan of the task that the model knew. When that was rejected since, also during the
        second look, this one can still hold what nobody wants any more.

        `said` is what this person wrote to get it, in their own words: an operation that is free only for an order
        of the approver has to stand in there. The rest of the chat can hold what somebody else wanted. `order`
        holds the IDs of these messages: they are looked at again before such an operation starts.
        `mixed` says that somebody other than the approver had a turn in this session. The approver's
        word frees nothing there: the plan can come from what the other one wanted, and the files can
        hold their changes."""
        self._takes_back(task, asked_by)
        count = len(self._plans_of(task.number))
        if count == len(ascii_lowercase):
            raise Rejected(f"task {task.number} had {count} plans, go on in a new task")
        plan = Plan(f"{task.number}{ascii_lowercase[count]}", task.number, asked_by, tuple(operations), files,
                    base, "", "proposed", self._clock())
        check_plan(plan, self.registry)
        text, diff = describe(plan, task, before, self.registry)
        if looks_like_a_plan(text.partition(": ")[2]):     # the title and the arguments are words of the model
            raise Rejected("the title or an argument reads like an approval, say it in another way")
        old, stuck, notes, file = self._takes_back(task, asked_by), self._stuck(task.number), "", ""
        # What waits for approval in another plan is not free here: words about that one would start it beside it.
        waits = [item for other in self._store.plans("proposed") for item in other.operations]
        twice = any(item in waits and self.registry[item["name"]].approval != "never" for item in plan.operations)
        needed = (needs_approval(plan, self.registry, asked=said if asked_by == self._approver and not mixed else None)
                  or bool(old or stuck or twice or mixed and files))
        if needed and files:
            notes = self._look(text, diff, second_look)
            old, stuck = self._takes_back(task, asked_by), self._stuck(task.number)     # it takes minutes
        if needed:
            text, file = proposal(plan, text, diff, notes, old, {
                other.name: self._store.get(f"outcome:{other.name}") for other in stuck}, self._hours)
            if not self._outbox.fits(text):
                raise Rejected("the plan is too long to be shown in one message")
        kind = key_in(f"{text}\n{file}")
        if kind:
            raise Rejected(f"the plan or the lines around a change show something that looks like {kind}")
        # Kept before the plan itself: a plan that is there can always be shown, also after a restart.
        self._store.set(f"message:{plan.name}", {
            "chat_id": (self._store.get("private_chat") or task.chat_id) if task.private else chat_id,
            "text": text, "file": file, "session": session, "needs_approval": needed,
            "replaces": old, "stuck": [other.name for other in stuck], "order": [*order] if not needed and any(
                self.registry[item["name"]].words for item in plan.operations) else []})
        try:
            plan = self._store.add_plan(task.number, asked_by=asked_by, operations=plan.operations, files=files,
                                        base=base, after=after)
        except ValueError as error:
            raise Rejected(f"{error}. Look at what is still wanted and propose that") from None
        return self._offer(plan)

    def _takes_back(self, task: Task, asked_by: str) -> list[str]:
        """The approved plans whose place a new one takes. Raises Rejected when this person may not stop
        one of them, and while nothing new starts."""
        if self._halted(task.number):
            raise Rejected("this was stopped, nothing new starts now")
        going = [plan for plan in self._plans_of(task.number) if plan.state in _GOING]
        for other in going:
            wait = self._question(other)[1]
            if asked_by not in (self._approver, task.asked_by, other.asked_by, wait and wait.person):
                raise Rejected(f"plan {other.name} is being carried out and only the approver, the person who "
                               "asked for it or the person it waits for can change it, use a new task")
        return [other.name for other in going]

    def _look(self, plan_text: str, diff: str, second_look) -> str:
        try:
            return "; ".join(map(plain, second_look(plan_text, diff))) or "nothing found"
        except Exception as error:         # the approver decides without it, but has to know
            log.warning("The second check of a plan failed: %s", type(error).__name__)
            return "it could not run"

    def _offer(self, plan: Plan) -> Plan:
        """Shows the plan if it needs approval. The message comes after the file with the changes, so
        whoever answers to it can have seen all of it."""
        shown = self._shown(plan)
        if not shown["needs_approval"]:
            with suppress(ValueError):     # the other of `propose` and `look_after` was faster
                self._store.change_plan(plan.name, state="approved", was="proposed")
            return self._store.plan(plan.name)
        self._change_task(plan, "needs approval", f"plan {plan.name}")
        if self._clock() < self._later.get(plan.name, 0):
            return plan
        message_id = None
        if not shown["file"] or self._outbox.file(shown["chat_id"], f"{plan.name}.diff",
                                                  shown["file"].encode(), key=f"{plan.name}.diff"):
            message_id = self._outbox.post(shown["chat_id"], shown["text"], key=plan.name,
                                           mention=[self._approver], session=shown["session"])
        if message_id is None:
            self._not_posted(plan.name, f"Plan {plan.name} needs your approval. It could not be posted. "
                                        f"To drop it: reject {plan.name}")
        return self._store.change_plan(plan.name, message_id=message_id)

    def _not_posted(self, key: str, text: str) -> None:
        """The approver learns it in private, once. The next try comes later: what can never go out
        would hold up this lane in every round, and `stop` takes plans back on it."""
        self._later[key] = self._clock() + _LATER
        private = self._store.get("private_chat")
        if private:
            self._outbox.post(private, text, key=f"{key}:private")

    def decide(self, command: Command, m: Message) -> tuple[str, str | None]:
        """What to answer to an approval or a rejection, and the plan to run now."""
        state = {"approve": "approved", "reject": "rejected"}[command.kind]
        private = m.private or m.chat_id == self._store.get("private_chat")
        # The quoted plan first: `approve 8a` in reply to 7a must not count for 8a.
        plan = self._store.plan_for_message(m.parent) if m.parent else None
        plan = plan or (self._store.plan(command.name) if command.name else None)
        if plan and not private and self._store.task(plan.task).private:
            plan = None
        message = self._store.message(plan.message_id) if plan and plan.message_id else None
        refused = partial(refusal, command, m, approver=self._approver, now=self._clock(), hours=self._hours,
                          shown=message and message.created)
        reason = refused(plan)
        if reason and not plan and m.sender == self._approver:
            waiting = [other.name for other in self._store.plans("proposed")
                       if private or not self._store.task(other.task).private]
            reason += f" Waiting for approval: {', '.join(waiting)}" * bool(waiting)
        if reason:
            return reason, None
        if state == "rejected":
            # The task first: cut off in between, the same message is handled again and counts again.
            older = self._give_way(plan, "planned", f"plan {plan.name} was rejected")
        elif self._halted(plan.task):
            return ("Everything is stopped. Mention me with `resume`, then approve again." if self._halted(None)
                    else f"Task {plan.task} is stopped."), None
        try:
            self._store.change_plan(plan.name, was="proposed", state=state)
        except ValueError:                 # it was decided or replaced in this moment
            return refused(self._store.plan(plan.name)), None
        if state == "rejected":
            return f"Plan {plan.name} is rejected." + f" Plan {older} goes on." * bool(older), None
        # What runs now, in the words of the plan: another text can have looked like it.
        steps = numbered(step_line(plan, self.registry, index) for index in range(len(plan.operations)))
        return f"Plan {plan.name} is approved:\n\n{steps}", plan.name

    def run(self, name: str, again: bool = False) -> None:
        """Carries the plan out as far as it goes now. Call it again while it waits and after a
        restart. A plan that ended is only told to the people, if nobody did that yet.

        `again` is for a person who asks for it with `stop 7`: a plan that is stuck is taken back once
        more, unless a newer one has run since and may have changed the same things."""
        plan = self._store.plan(name)
        if again and plan and plan.state == "stuck" and self._can_try(plan):
            # Its next message needs a key of its own.
            self._store.set(f"tries:{name}", self._store.get(f"tries:{name}", 0) + 1)
            plan = self._store.change_plan(name, state="running", was="stuck")
        if plan and plan.state in _GOING:
            for other in reversed(self._plans_of(plan.task)):       # first, before the newer one starts
                if other.state in _GOING and self._replaced_by(other):
                    self._tell(self._go_on(other))
            plan = self._store.plan(name)
            shown = self._shown(plan)
            stuck = [other.name for other in self._stuck(plan.task) if other.name not in shown["stuck"]]
            done = [other for other in shown["replaces"] if self._store.plan(other).state == "done"]
            if plan.state == "approved" and (stuck or done):    # whoever approved it did not know that
                why = f"Plan {stuck[0]} is stuck, so nothing was started." if stuck else (
                    f"Plan {done[-1]} was finished in the meantime, ask for a new plan.")
                if not stuck:
                    self._change_task(plan, "planned", f"plan {done[-1]} is done")
                plan = self._end(plan, "undone", why, "was stopped")
            elif plan.state in _GOING and self._too_late(plan):
                self._change_task(plan, "planned", f"plan {name} did not begin in time")
                plan = self._end(plan, "undone", "", f"did not begin in time, so nothing was done. Ask again {_NEEDED}")
            elif plan.state in _GOING and (taken_back := self._taken_back(plan)) is None:
                return                     # nobody can tell now, the next look comes soon
            elif plan.state in _GOING and taken_back:
                self._change_task(plan, "planned", f"plan {name} was not started")
                plan = self._end(plan, "undone", "", "was not started, because after the order something else was written "
                                 f"or the order was changed. Ask again {_NEEDED}")
            elif plan.state in _GOING:
                plan = self._go_on(plan)
        if plan:
            self._tell(plan)

    def _too_late(self, plan: Plan) -> bool:
        """Whether a plan that nobody approved has not begun soon after it was wanted: the process had ended, or
        nobody could tell whether it can run. Hours later a restart can hit people in a call."""
        return self._is_free(plan) and self._clock() - plan.created > _BEGINS

    def _taken_back(self, plan: Plan) -> bool | None:
        """Whether the order for a plan that nobody approved does not stand any more: "wait, not yet" can come while the
        lane is busy or no process runs. None when the chat cannot be read."""
        order = self._shown(plan).get("order")
        try:
            return bool(order) and self._is_free(plan) and not self._ordered(order)
        except FeishuError:
            return None

    def _is_free(self, plan: Plan) -> bool:
        """Whether nobody approved it and nothing of it has begun."""
        return (not self._shown(plan)["needs_approval"] and not self._store.steps(plan.name)
                and self._store.get(f"undo {plan.name}") is None)

    def withdraw(self, name: str) -> None:
        """Notes that a plan at work has to be taken back, whatever is resumed before its next `run`. A
        run that is going on ends between two steps. Nothing happens to a plan in any other state."""
        plan = self._store.plan(name)
        if plan and plan.state in _GOING:
            self._store.set(f"withdrawn:{name}", True)
            if self._store.get(f"undo {name}") is None:     # `carry_out` begins with this reason
                self._store.set(f"undo {name}", "stopped")

    def look_after(self) -> list[str]:
        """Lets old proposals expire, shows the ones that nobody could see yet, and gives the plans to
        run again: those on their way, and those that ended without a word to the people."""
        for plan in self._store.plans("proposed"):
            if self._store.plan(plan.name).state != "proposed":
                continue                   # decided while another one was posted
            if self._clock() - plan.created > self._hours * 3600:
                older = self._give_way(plan, "needs approval", f"plan {plan.name} has expired")
                goes_on = f"Plan {older} goes on. " * bool(older)
                with suppress(ValueError):  # approved in the last moment
                    self._end(plan, "expired", "", f"was not approved within {self._hours:g} hours and has expired. "
                              f"{goes_on}Mention me and ask again {_NEEDED}", was="proposed")
            elif plan.message_id is None and not self._halted(plan.task):
                self._offer(plan)
        names = [plan.name for state in _GOING for plan in self._store.plans(state)]
        for name, after in list(self._untold.items()):
            if self._told(self._store.plan(name)):
                self._untold.pop(name, None)
            elif self._clock() >= after:
                names.append(name)
        return names

    def _go_on(self, plan: Plan) -> Plan:
        name, chat_id, halted = plan.name, self._shown(plan)["chat_id"], False

        def stopped() -> bool:             # counts for this whole call, also when it is over soon
            nonlocal halted
            halted = halted or self._halted(plan.task) or self._store.get(f"withdrawn:{name}", False)
            return halted or bool(self._replaced_by(plan))

        def held() -> str:                 # until the newer one is decided
            return "".join(f"plan {other.name} waits for approval" for other in self._newer(plan)[-1:])

        if plan.state == "approved":
            self._change_task(plan, "working", f"plan {name}")
            self._store.change_plan(name, state="running", was="approved")
        state, text = carry_out(plan, self.registry, self._store, clock=self._clock, stopped=stopped,
                                held=held)
        # The task and what the people have to be told come first, the plan's own state last. After a
        # restart in between, the plan is asked again and gives the same.
        if state == "waiting":
            self._change_task(plan, "waiting", self._outbox.named(text, chat_id))
            plan = self._store.change_plan(name, state="waiting")
            self._ask(plan)
            self._tell_wait(plan, text)
            return plan
        if state == "done":
            self._change_task(plan, "planned", f"plan {name} is done")     # the report can close it
            return self._end(plan, state, text, "is done" if self._halted(plan.task) else "")
        if state == "undone":
            by, (reason, _, rest) = self._replaced_by(plan), text.partition("\n")
            if (by or stopped()) and f": {reason}".endswith(": stopped"):
                text = rest                # the first line of the end says it already
            if by and any(step.state == "undone" for step in self._store.steps(name).values()):
                return self._end(plan, "replaced", text, f"was replaced by plan {by}")
            if by:
                return self._store.change_plan(name, state="replaced")
            self._change_task(plan, "planned", f"plan {name} was undone")
            return self._end(plan, state, text, "was stopped" if stopped() else "")
        self._change_task(plan, "waiting", f"{self._outbox.name(self._approver, chat_id)}: plan {name} is stuck",
                          always=True)
        by = self._replaced_by(plan)
        return self._end(plan, state, text, "is stuck" + f", it was taken back for plan {by}" * bool(by))

    def _end(self, plan: Plan, state: str, text: str, how: str, was: str | None = None) -> Plan:
        """`how` is for an end that is told as it is, without a model."""
        self._store.set(f"outcome:{plan.name}", text)
        self._store.set(f"how:{plan.name}", how)
        plan = self._store.change_plan(plan.name, state=state, was=was)
        self._untold[plan.name] = 0.0
        return plan

    def _ask(self, plan: Plan) -> None:
        """Asks the person whom the plan waits for, once. The operation only stores that it waits."""
        index, wait = self._question(plan)
        key = f"{plan.name}:question:{index}"
        if not wait or self._clock() < self._later.get(key, 0):
            return
        shown, begun = self._shown(plan), self._begun(plan, before=index)
        text = f"Plan {plan.name} waits for your answer: {plain(wait.what)}"
        if begun and not shown["needs_approval"]:       # nobody has read what it does
            text += f"\n\nIt has started: {begun}"
        if not self._outbox.post(wait.chat_id, text, key=key, mention=[wait.person], session=shown["session"]):
            self._not_posted(key, f"Plan {plan.name} waits for an answer from "
                                  f"{self._outbox.name(wait.person, wait.chat_id)}. The question could not be posted.")

    def _tell_wait(self, plan: Plan, text: str) -> None:
        """What people hear when something other than a person holds the plan up. One that nobody was
        shown says once what it has started. After an hour the approver hears of any plan: what it has
        changed is live all that time and not in the repository."""
        if self._question(plan)[1]:
            return
        steps, now, kept = self._store.steps(plan.name), self._clock(), f"waits:{plan.name}"
        done = sum(step.state == "done" for step in steps.values())
        before, since = self._store.get(kept, (None, 0))
        if before != done or self._newer(plan):     # it waits for another step now, or is held
            since = now
            self._store.set(kept, (done, since))
        if self._newer(plan):
            return
        if not self._shown(plan)["needs_approval"]:
            begun = self._begun(plan)
            how = f"started: {begun}" if begun else "not started yet"
            self._say(plan, f"{plan.name}:{'started' if begun else 'not started'}",
                      f"Plan {plan.name} has {how}. Now: {plain(text)}")
        if now - since > _LONG:
            self._say(plan, f"{plan.name}:waits", f"Plan {plan.name} has been waiting for more than an hour: "
                      f"{plain(text)}\n\nTo take it back: stop {plan.task}", mention=[self._approver])

    def _begun(self, plan: Plan, before: int = 99) -> str:
        """The operations that were started, up to this one."""
        return "; ".join(plain(step_line(plan, self.registry, index))
                         for index in self._store.steps(plan.name) if index < before)

    def _say(self, plan: Plan, key: str, text: str, mention=()) -> None:
        """One message about a plan at work, once."""
        shown = self._shown(plan)
        if self._clock() >= self._later.get(key, 0) and not self._outbox.post(
                shown["chat_id"], text, key=key, mention=mention, session=shown["session"]):
            self._not_posted(key, text)

    def _question(self, plan: Plan) -> tuple[int, Wait | None]:
        """The step in which the plan waits for a person now, and what for. The task can have another
        question, or one that is over."""
        for index, step in self._store.steps(plan.name).items():
            if step.state == "started" and plan.operations[index]["name"] == WaitForAnswer.name:
                wait = self._store.wait(plan.task, plan.operations[index]["args"]["person"])
                return index, wait if wait and wait.answered_by is None else None
        return -1, None

    def _change_task(self, plan: Plan, state: str, next: str, always: bool = False) -> None:
        """The task shows its newest plan. One that was dropped stays so, and without a plan it waits for whoever was
        asked before."""
        if state == "planned" and (waits := self._store.questions(plan.task)):
            texts = [f"{self._outbox.name(wait.person, wait.chat_id)}: {wait.what}" for wait in waits]
            state, next = "waiting", "; ".join(text[:202 // len(texts) - 2] for text in texts)
        if always or not self._newer(plan) and self._store.task(plan.task).state != "dropped":
            self._store.change_task(plan.task, by=f"plan {plan.name}", state=state, next=next)

    def _give_way(self, plan: Plan, state: str, next: str) -> str:
        """The task without this plan. An older one that is at work goes on, its name comes back."""
        older = [other.name for other in self._plans_of(plan.task)
                 if other.name < plan.name and other.state in _GOING]
        if older:
            state, next = "working", f"plan {older[-1]}"
        self._change_task(plan, state, next)
        return older[-1] if older else ""

    def stuck(self, name: str) -> str:
        """What to say of a plan that could not be taken back: what is open, and how it can go on."""
        plan = self._store.plan(name)
        way = f"`stop {plan.task}` tries once more to take it back." if self._can_try(plan) else (
            "Somebody has to look at the server.")
        return f"Plan {name} {self._store.get(f'how:{name}')}.\n\n{self._outcome(plan)}\n\n{way}"

    def _can_try(self, plan: Plan) -> bool:
        """Not after a merge, and not when a newer plan has run since and may have changed the same."""
        merges = [name for name, operation in self.registry.items() if operation.stage == 3]
        merged = any(step.state == "done" and plan.operations[index]["name"] in merges
                     for index, step in self._store.steps(plan.name).items())
        return not merged and not any(self._store.steps(other.name) for other in self._newer(plan))

    def unapproved(self, plan: Plan) -> str:
        """The first line of every word about the end of a plan that needed no approval: nobody has seen it, and
        a model may leave it out. It names what would have needed one from anybody else, and is empty when nothing
        of that has run."""
        free = [plain(step_line(plan, self.registry, index)) for index in self._store.steps(plan.name)
                if getattr(self.registry.get(plan.operations[index]["name"]), "approval", "") != "never"]
        if self._shown(plan)["needs_approval"] or not free:
            return ""
        return (f"Plan {plan.name}, {asked_by(plan, self._store.task(plan.task))}, ran without approval: "
                f"{'; '.join(free)}.")

    def askers(self, plan: Plan) -> list[str]:
        """Who has to hear how it ended: whoever wanted it first, and whose message led to the plan."""
        return list(dict.fromkeys([self._store.task(plan.task).asked_by, plan.asked_by]))

    def _tell(self, plan: Plan) -> None:
        """Tells the people how the plan ended, once."""
        if (not self._ended(plan) or self._told(plan)
                or self._clock() < self._untold.get(plan.name, 0)):
            return
        text, how = self._store.get(f"outcome:{plan.name}"), self._store.get(f"how:{plan.name}")
        told = self.stuck(plan.name) if plan.state == "stuck" else f"Plan {plan.name} {how}.\n\n{self._outcome(plan)}"
        if not how:
            self._untold[plan.name] = 0.0  # `not_told` sets it when it is called in there
            self._report(plan, Outcome(plan.state, text))
            self._untold[plan.name] = self._untold[plan.name] or self._clock() + _PATIENCE
            return
        shown, key = self._shown(plan), self._key(plan)
        told = "\n\n".join(filter(None, [self.unapproved(plan), told.strip()]))
        if self._outbox.post(shown["chat_id"], told, key=key,
                             mention=[self._approver] if plan.state == "stuck" else self.askers(plan)
                             if how.endswith(_NEEDED) else re.findall(rf"^(\S+) {OVER}$", text, re.M),
                             session=shown["session"]):
            return
        self.not_told(plan)

    def not_told(self, plan: Plan) -> None:
        """For an end that its chat did not take: the text can be too long or look like a key, or the bot
        is no longer there. One fixed line goes to the same chat, and if that is not possible to the
        approver in private. With it the end counts as told, otherwise it is tried again later."""
        how = self._store.get(f"how:{plan.name}") or {"done": "is done", "undone": "was undone"}[plan.state]
        free = " It ran without approval." * bool(self.unapproved(plan))
        text, key = f"Plan {plan.name} {how}.{free} The details could not be posted.", self._key(plan)
        people = dict.fromkeys([self._approver] * (plan.state == "stuck") + self.askers(plan))
        private = self._store.get("private_chat")
        if not (self._outbox.post(self._shown(plan)["chat_id"], text, key=key, mention=people)
                or private and self._outbox.post(private, text, key=key, mention=[self._approver])):
            self._untold[plan.name] = self._clock() + _LATER

    def _outcome(self, plan: Plan) -> str:
        return plain_lines(self._store.get(f"outcome:{plan.name}"))

    def _shown(self, plan: Plan) -> dict:
        """What was kept before the plan: its chat, session, message and file."""
        return self._store.get(f"message:{plan.name}")

    def _ended(self, plan: Plan) -> bool:
        """Whether there is an end to tell. A replaced plan has one only when something was undone."""
        return plan.state in _ENDED and self._store.get(f"outcome:{plan.name}") is not None

    def _key(self, plan: Plan) -> str:
        """A plan that is stuck is not at its end, the report can still come."""
        tries = self._store.get(f"tries:{plan.name}", 0)
        return f"{plan.name}:stuck" + f":{tries}" * bool(tries) if plan.state == "stuck" else f"{plan.name}:report"

    def _told(self, plan: Plan) -> bool:
        return self._store.sent(self._key(plan)) is not None

    def _newer(self, plan: Plan) -> list[Plan]:
        """The later plans of the task that count: proposed now, or approved at some time."""
        return [other for other in self._plans_of(plan.task) if other.name > plan.name
                and other.state not in ("rejected", "expired", "replaced")]

    def _replaced_by(self, plan: Plan) -> str:
        """The newer plan that the approver agreed to, if there is one."""
        return next((other.name for other in self._newer(plan) if other.state != "proposed"), "")

    def _stuck(self, task: int) -> list[Plan]:
        return [plan for plan in self._plans_of(task) if plan.state == "stuck"]

    def _plans_of(self, task: int) -> list[Plan]:
        """All plans of a task, the oldest first."""
        return list(takewhile(bool, (self._store.plan(f"{task}{letter}") for letter in ascii_lowercase)))

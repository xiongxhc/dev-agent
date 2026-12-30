"""What the service does for each command in the chat."""

import re
import time
import unicodedata
from datetime import datetime, timedelta
from string import ascii_lowercase

from devagent.operate.approval import Command, parse_command, refusal
from devagent.operate.lanes import failure
from devagent.operate.records import Message, Plan, Task
from devagent.operate.tasklist import parse_filter, render

_GOING = ("approved", "running", "waiting")     # states of a plan at work


_AGAIN = "What waited for that goes on by itself, everything else needs a new message."
_NO_COMMAND = "This does not count as a command."
# The name of a plan, 1a, also right behind a word but not as a part of 11a.
_NAME = re.compile(r"(?<![0-9])[0-9]{1,6}[a-z](?![a-z0-9])")
# What is left without the names when a message is nothing but a yes or a no to plans. A ? makes it a question.
_SAID = re.compile(r"(?:(?P<no>reject(?:ed)?|拒绝|不同意)"
                   r"|(?P<yes>app?rov(?:ed?)?|agreed?|go ahead|yes|okay|ok|批准|同意|好的?|可以)"
                   r"|thank you|thanks|please|with|and|now|plan|the|it|i|计划|请|谢谢|和|吧|[^\w?]|_)+")


def awaits(plan: Plan, name: str | None, tasks: tuple[int, ...]) -> bool:
    """Whether a yes or a no that quotes this plan or has its name is the answer that the plan waits for. `tasks` wait
    for whoever wrote it."""
    return name in (None, plan.name) and plan.state == "waiting" and plan.task in tasks


class Commands:
    """A part of `Service`, whose state and lanes it uses."""

    def _number(self, m: Message) -> int | None:
        """The task that a command names, also when it names a plan: 7 and 7a."""
        name = parse_command(m.text).name
        return int(name.rstrip(ascii_lowercase)) if name else None

    def _task(self, m: Message, number: int) -> Task | None:
        """The task, unless it is a private one and the chat a group."""
        task = self.store.task(number)
        return task if task and (m.private or not task.private) else None

    def _end_turn(self) -> None:
        """Ends what the model does. A turn that is just beginning takes no notice of it, so this goes on until the
        lane has nothing to do any more, for ten seconds."""
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if not self.halted(self.turns.running):
                return                     # it waited on its lane, and by now something else runs
            self._unstopped = "The model may still be at work."
            if not failure(self.worker.stop, "The worker's stop"):
                self._unstopped = ""
            if self._idle.wait(1):
                return
        self._unstopped = self._unstopped or "The work that was going on has not ended yet."

    def _stop(self, m: Message, what: str = "answer") -> bool | None:
        number = self._number(m)
        if number is not None:
            text = self._may_not_stop(m, number) or self._drop(m, number)
            self._dropped.pop(m.id, None)
            return self._later(text, m)
        if m.sender != self.config.approver.id:
            return self._later(f"Only {self.config.approver.name} can stop everything.", m)
        if self.halted(None):              # otherwise it was found late and a `resume` was written after it
            text = "Everything is stopped."
            if self._plans_of(None, *_GOING) or self._unstopped:
                text = " ".join(filter(None, ["Nothing new starts.", self._take_back(m), self._unstopped]))

            def answer() -> None:
                if self.halted(None):      # it can stand behind a long post, and "I go on" was said meanwhile
                    self._say(m, f"{text} Mention me with `resume` and I go on.", what)

            self._on("say", answer, m)
            return True

    def _may_not_stop(self, m: Message, number: int) -> str:
        """Why this person cannot stop this task now, empty when they can."""
        task, approver = self._task(m, number), self.config.approver
        if not task:
            return f"There is no task {number}."
        if m.sender not in (approver.id, task.asked_by):
            return f"Only {approver.name} or whoever asked for task {number} can stop it."
        if task.state == "done":
            return f"Task {number} is done."
        taken_up = max((when for when, who, change in self.store.history(number) if "state: 'dropped' -> " in change
                        and who.startswith("ou_") and who != self.config.bot.id), default=0)
        if m.created < taken_up - 60:      # it was found late. The clocks can be a minute apart.
            return (f"Task {number} was taken up again after you wrote that, so it does not count. If you still want "
                    "to stop it, send it again.")
        return ""

    def _drop(self, m: Message, number: int) -> str:
        self.store.change_task(number, by=m.sender, state="dropped")
        self._over(m, number)
        if self.turns.running == number:
            self._end_turn()
        return f"Task {number} is dropped. {self._take_back(m, number)}".strip()

    def _over(self, m: Message, number: int) -> None:
        """This `stop` came to its answer, so one for the same task that failed before it is over as well. Later it
        would drop the task again."""
        over = [each for each in list(self._dropped.values()) if self._number(each) == number]
        for each in over:
            self._dropped.pop(each.id, None)
        self.inbox.end(each for each in over if each.id != m.id)

    def _take_back(self, m: Message, task: int | None = None) -> str:
        """Runs the plans at work once more, which undoes them, whatever is resumed before their lane gets there. The
        text for the chat of `m` names them. One of a private task is only named in private."""
        names = self._plans_of(task, *_GOING)
        for name in names:
            self.plans.withdraw(name)
            self._run_plan(name)
        shown = [name for name in names if self._task(m, self.store.plan(name).task)]
        hidden = ", ".join(name for name in names if name not in shown)
        if hidden:
            self._on("say", lambda: self.outbox.post(self._private, f"I am taking back plan {hidden}.",
                                                     key=f"{m.id}:private"))
        return f"I am taking back plan {', '.join(shown)}." if shown else ""

    def _plans_of(self, task: int | None, *states: str) -> list[str]:
        """The plans in these states, of one task or of all."""
        return [plan.name for state in states for plan in self.store.plans(state) if task in (None, plan.task)]

    def _try_again(self, m: Message) -> bool:
        """`stop 7` when a plan of task 7 is stuck, on the lane `plan`. The task shows what is still open, so it
        leaves the list only when the plan could be taken back this time."""
        number = self._number(m)
        text = self._may_not_stop(m, number)
        if not text:
            for name in self._plans_of(number, "proposed"):
                self.store.change_plan(name, state="rejected", was="proposed")
            for name in self._plans_of(number, *_GOING, "stuck"):
                self.plans.run(name, again=True)
            stuck = ", ".join(self._plans_of(number, "stuck"))
            if stuck:                      # a newer plan that was undone just now may have said something else
                self.store.change_task(number, by=self.config.bot.id, state="waiting",
                                       next=f"{self.config.approver.name}: plan {stuck} is stuck")
                self._over(m, number)
                text = f"Plan {stuck} is still stuck, so task {number} stays on the list."
            else:
                text = self._drop(m, number)
        self._dropped.pop(m.id, None)      # not after an error, then the next process tries it again
        return self._later(text, m)

    def _resume(self, m: Message) -> None:
        if m.sender != self.config.approver.id:
            return self._say(m, f"Only {self.config.approver.name} can let me go on.")
        if m.edited:
            return self._say(m, "An edited message does not let me go on, send `resume` as a new one.")
        number = self._number(m)
        if number is not None:
            return self._say(m, self._allow_more(m, number))
        stopped, last = self.halted(None), max(self._resumed, m.created)
        self.store.set("resumed", last)    # also when nothing is stopped, an older `stop` can still be found
        self._resumed = last
        if stopped:
            if not self.halted(None):      # otherwise a `stop` was written after it
                self._say(m, "I go on. What I had not answered yet has to be asked again.")
        elif self.turns.calls.today():
            self.turns.allow_more(None)
            self._say(m, f"I can use the model again today. {_AGAIN}")
        else:
            self._say(m, "Nothing is stopped.")

    def _allow_more(self, m: Message, number: int) -> str:
        if self.halted(None):
            return "Everything is stopped, `resume` without a number lets me go on."
        task = self._task(m, number)
        if not task:
            return f"There is no task {number}."
        if task.state in ("dropped", "done"):
            return f"Task {number} is {task.state}. Tell me what you want of it and I take it up again."
        self.turns.allow_more(number)
        return f"I can use the model for task {number} again. {_AGAIN}"

    def _approval(self, m: Message) -> None:
        command = parse_command(m.text)
        if m.sender == self.config.approver.id and command.kind == "approve" and m.created < self._stopped:
            # In time it would have been approved, stopped and taken back.
            return self._say(m, "You wrote `stop` after that, so it does not count. If you still want it, send it "
                                "again.", keep=True)
        text, plan = self.plans.decide(command, m)
        if plan:
            self._run_plan(plan)
        self._say(m, text, keep=True)

    def _tasks(self, m: Message) -> None:
        chosen = parse_filter(m.text)
        found = self.store.tasks(private=m.private, **chosen)
        text = render(found, {plan.task: plan.name for plan in self.store.plans("proposed")}) or "No tasks."
        shown = f"```\n{text}\n```" if found else text
        if self.outbox.fits(shown):
            self._say(m, shown)
        else:
            self.outbox.file(m.chat_id, "tasks.txt", text.encode(), key=f"{m.id}:answer")

    def _quiet(self, m: Message) -> None:
        zone = self.config.timezone
        tomorrow = datetime.fromtimestamp(m.created, zone).date() + timedelta(days=1)
        self.store.set(f"quiet:{m.chat_id}", datetime.combine(tomorrow, datetime.min.time(), zone).timestamp())
        self._say(m, "I am quiet here for the rest of the day. A mention still reaches me.")

    def _nearly(self, m: Message, tasks: tuple[int, ...] = ()) -> str:
        """What the approver hears when a yes or a no to a plan misses the exact words, empty when it is something else.
        They get the words only for plans that they named or quoted. Those for another one they would copy, and approve
        what they never meant. For a plan that is not open any more they hear what the exact words would get."""
        others = m.mentions and self.config.bot.id not in m.mentions
        if m.sender != self.config.approver.id or m.from_bot or others or parse_command(m.text):
            return ""
        text = unicodedata.normalize("NFKC", m.text).lower()
        names, said = [*dict.fromkeys(_NAME.findall(text))], _SAID.fullmatch(_NAME.sub(" ", text))
        if not said or not any(said.groups()):
            return ""
        kind, quoted = "reject" if said["no"] else "approve", self.store.plan_for_message(m.parent)
        plans = {name: self.store.plan(name) for name in names}
        if quoted and quoted.name not in names:
            plans = {names[0] if names else None: quoted}
        plans = {name: plan for name, plan in plans.items() if plan and self._task(m, plan.task)}
        if all(awaits(plan, name, tasks) for name, plan in plans.items()):
            return ""                      # also when it is about none
        # Why the exact words would not count either. Whether the plan was shown before is for them to find out.
        why = {plan.name: refusal(Command(kind, name), m, plan, approver=self.config.approver.id, now=self.clock(),
                                  shown=m.created, hours=self.config.limits.plan_hours)
               for name, plan in plans.items()}
        if len(names) > 1 and all(said.groups()):          # "approve 1a, reject 2a"
            return f"{_NO_COMMAND} Send one message for each plan."
        words, lines = [f"`{kind} {name}`" for name in why if not why[name]][:3], [*filter(None, why.values())][:3]
        if words:
            end = ", each in a message of its own." if len(words) > 1 else " and nothing else."
            lines.insert(0, f"{_NO_COMMAND} To {kind}, write {' and '.join(words)}{end}")
        return " ".join(dict.fromkeys(lines))              # each once, an edited message has one reason for all plans

    def _not_plain(self, m: Message) -> None:
        self._say(m, self._nearly(m) or f"{_NO_COMMAND} Send it again as plain text.", keep=True)

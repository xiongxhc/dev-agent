"""What a model turn changes on the task list.

The model only asks. What counts depends on who wrote the messages, on their chat and on the task's plan.
"""

import logging
import re
from dataclasses import dataclass, field

from devagent.operate.config import Config
from devagent.operate.outbox import Outbox
from devagent.operate.records import STATES, Message, Plan, Rejected, Session, Task
from devagent.operate.store import OPEN_PLAN_STATES, Store
from devagent.operate.worker import secret_like

log = logging.getLogger(__name__)

CLOSED = {"done", "dropped"}


@dataclass
class Work:
    """What one person wants in one chat, until the bot has answered."""
    person: str                            # account ID, this person's rights count
    chat_id: str
    private: bool
    messages: list[Message]                # none for the report of a plan
    key: str                               # of the message that ends it
    session: Session
    read: bool = False                     # the model has got the messages
    for_other: bool = False                # they answer another program, which acts on that by itself
    looks: int = 0
    rejections: int = 0
    switched: bool = False
    added: Task | None = None              # the first one that the last answer put on the list for the bot
    plan: str = ""                         # the open plan of the task when the model was asked last
    refused: list[str] = field(default_factory=list)      # changes that do not count, for the people


class Entries:
    def __init__(self, config: Config, store: Store, outbox: Outbox):
        self.config, self.store, self.outbox = config, store, outbox

    def known(self, work: Work, number: int) -> Task:
        """A private task does not exist for a group, the reason is the same as for a wrong number."""
        task = self.store.task(number)
        if task is None or task.private and not work.private:
            raise Rejected(f"There is no task {number}.")
        return task

    def belongs(self, work: Work, task: Task) -> bool:
        """Whether this work can be about the task. One from the command line has no chat."""
        return task.private == work.private and task.chat_id in ("", work.chat_id)

    def open_plan(self, number: int, states: tuple[str, ...] = OPEN_PLAN_STATES) -> Plan | None:
        return next((plan for state in states for plan in self.store.plans(state) if plan.task == number), None)

    def move(self, number: int, state: str, next: str) -> None:
        """A change that the bot makes by itself, with the reason or the result in one line."""
        self.store.change_task(number, by=self.config.bot.id, state=state, next=_line(next)[:200])

    def update(self, work: Work, updates: list[dict]) -> str:
        """Makes the changes that count and gives what became of each, for the model."""
        said, work.added = [], None
        for update in updates:
            fields = {name: value for name, value in update.items() if value is not None}
            number = fields.pop("number", None)
            try:
                if fields.get("state", STATES[0]) not in STATES:
                    raise Rejected(f"The states are: {', '.join(STATES)}.")
                if kind := secret_like("\n".join(fields.values())):
                    raise Rejected(f"The list cannot hold what looks like {kind}.")
                if any(len(value) > 300 for value in fields.values()):
                    raise Rejected("What is on the list has at most 300 characters.")
                if number is None:
                    said.append(f"Task {self._add(work, **fields).number} is on the list.")
                else:
                    said.append(self._change(work, number, fields))
            except (Rejected, ValueError) as error:        # the store refuses `done` while a plan is open
                log.info("A change to task %s does not count", number)
                reason = str(error)[:1].upper() + str(error)[1:]
                work.refused.append(reason)                # the answer may say that it is done
                said.append(reason)
        return " ".join(said)

    def _add(self, work: Work, what: str, **fields) -> Task:
        """A new task, or the open one with the same text in this chat."""
        what = _line(what)
        task = next((task for task in self.store.tasks(private=work.private)
                     if self.belongs(work, task) and _line(task.what).casefold() == what.casefold()), None)
        task = task or self.store.add_task(what, **{
            "who": self.outbox.name(work.person, work.chat_id), "asked_by": work.person, "by": work.person,
            "chat_id": work.chat_id, "message_id": work.messages[0].id if work.messages else "",
            "private": work.private} | fields)
        if fields.get("who") == self.config.bot.name and task.state not in CLOSED:
            work.added = work.added or task
        return task

    def _change(self, work: Work, number: int, fields: dict[str, str]) -> str:
        task, plan = self.known(work, number), self.open_plan(number)
        if work.private and not task.private and fields.keys() - {"state"}:
            raise Rejected(f"Task {number} is on the list of a group, from here only its state can be changed.")
        state = fields.get("state", task.state)
        may, only = {self.config.approver.id}, f"Only {self.config.approver.name}"
        if not (task.state == "dropped" and self._approver_dropped(number)):
            may, only = may | {task.asked_by}, f"{only} or the person who asked for it"
        if state != task.state and work.person not in may:
            if task.state == "dropped":    # a stopped plan would run on, and a change dropped with it come back
                raise Rejected(f"Task {number} was dropped. {only} can take it up again.")
            if plan and state == "dropped":        # that takes the plan back
                raise Rejected(f"Task {number} has the open plan {plan.name}. {only} can drop it.")
        if (fields.get("what", task.what) != task.what and plan and plan.state == "proposed"
                and work.person != self.config.approver.id):       # the list shows it beside the plan to approve
            raise Rejected(f"Task {number} keeps its title while plan {plan.name} waits for approval.")
        if state == "done" and plan:       # the store refuses it too, in words for the command line
            how = "still waits for approval" if plan.state == "proposed" else "is still at work"
            raise Rejected(f"Task {number} stays open: plan {plan.name} {how}. `stop {number}` takes it back.")
        if fields.get("state") == "dropped":       # alone, see below
            self.store.change_task(number, by=work.person, state=fields.pop("state"))
        self.store.change_task(number, by=work.person, **fields)
        over = task.state in CLOSED and state not in CLOSED and self.store.unanswered(number)
        return f"Task {number} is changed." + " What was asked for it before is over, ask again with `wait`." * over

    def _approver_dropped(self, number: int) -> bool:
        """Whether the last drop was the approver's. A drop is a line of its own in the history. Of anybody else only
        such a line counts, because the texts that they put on the list stand in the history too."""
        for _, who, change in reversed(self.store.history(number)):
            if who == self.config.approver.id and "-> 'dropped'" in change:
                return True
            if re.fullmatch("state: '[a-z ]+' -> 'dropped'", change):
                return False
        return False

    def task_of(self, work: Work, title: str = "") -> Task:
        """The task of the work's session. Without one it gets the first that the same answer has put on the
        list, or the open one with this title, or a new one."""
        if work.session.task is None:
            title = _line(title or work.messages[0].text.strip().partition("\n")[0])[:200]
            if not title or secret_like(title):
                title = f"Request of {self.outbox.name(work.person, work.chat_id)}"
            task = self.begin(work.added or self._add(work, title))
            work.session = self.store.change_session(work.session.id, task=task.number)
        return self.store.task(work.session.task)

    def separate(self, work: Work, task: Task) -> Task | None:
        """The task that the same answer has added, when a plan of this one is at work. The model is told that its
        new plan belongs to that task then and leaves the other plan alone."""
        return work.added if self.open_plan(task.number, ("approved", "running", "waiting")) else None

    def begin(self, task: Task) -> Task:
        """The bot works on it now. With an open plan the task keeps the state that the plan gave it."""
        state = task.state if self.open_plan(task.number) else "working"
        return self.store.change_task(task.number, by=self.config.bot.id, who=self.config.bot.name, state=state)


def _line(text: str) -> str:
    return " ".join(text.split())

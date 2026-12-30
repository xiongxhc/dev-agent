"""The work with the model: which session a message belongs to, the model's turns, and what each of its
answers leads to.

What people and the model write is data. Who may do what is decided by the account that wrote the
messages, never by a text.
"""

import logging
import re
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager, suppress
from dataclasses import replace
from math import inf
from threading import Lock

from devagent.operate.approval import looks_like_a_plan
from devagent.operate.calls import CHECK, Calls, Paused
from devagent.operate.config import Config, Extensions, Repository
from devagent.operate.context import Context
from devagent.operate.entries import CLOSED, Entries, Work
from devagent.operate.feishu import FORMATTING_LOST, Feishu
from devagent.operate.folders import Folders, session_of
from devagent.operate.github import GitHub
from devagent.operate.operations import Failed, Outcome, Waiting
from devagent.operate.outbox import Outbox
from devagent.operate.plans import Plans
from devagent.operate.prompt import MEANT_SCHEMA, NOTES_SCHEMA, meant_prompt, next_prompt, review_prompt
from devagent.operate.records import Message, Plan, Rejected, Session, Task
from devagent.operate.speak import Batch
from devagent.operate.store import Store
from devagent.operate.worker import ACTION_SCHEMA, SessionLost, Turn, Worker, WorkerError, secret_like

log = logging.getLogger(__name__)

_LOOKS, _REJECTIONS = 6, 3                 # for what one person wrote
_RESULT = 8000                             # characters of what a look finds
_OLD = 30 * 60                             # seconds after which the approver's word starts nothing by itself
# A block of code, a quote up to the next empty line as Markdown shows it, code in a line, crossed out words.
_NOT_OWN = re.compile(r"^ *(`{3,}|~{3,}).*?(?:^ *\1|\Z)|^ *>.*?(?:\n\s*\n|\Z)|(?<!`)(`+)(?!`).+?(?<!`)\2(?!`)|~~.+?~~",
                      re.M | re.S)


class _Stopped(Exception):
    """The approver stopped everything or this task. Nothing more is done or said."""


class Turns:
    """`batch` and `report` run on the lane `turn`, one at a time. The rest can be asked from anywhere."""

    def __init__(self, config: Config, store: Store, feishu: Feishu, outbox: Outbox, worker: Worker,
                 sources: list[tuple[Repository, GitHub]], plans: Plans, extensions: Extensions, *,
                 run_plan: Callable[[str], None], halted: Callable[[int | None], bool],
                 judged: Callable[[Batch], None], later: Callable[[Batch, Exception, int | None], bool],
                 clock: Callable[[], float] = time.time):
        """`judged` keeps what a batch means for its next try. `later` gets work that failed, with its task, and says
        whether it is tried again."""
        self.config, self.store, self.feishu, self.outbox, self.worker = config, store, feishu, outbox, worker
        self.plans, self.extensions, self.run_plan, self.halted, self.clock = plans, extensions, run_plan, halted, clock
        self.judged, self.later = judged, later
        self.calls, self.entries = Calls(store, config, clock), Entries(config, store, outbox)
        self.folders = Folders(store, worker, sources)
        self.context = Context(config, store, feishu, plans, extensions, self.folders.editable)
        self.running: int | None = None    # the task that the model works for at this moment
        self.went = 0.0                    # when the work on a message last came to its end
        self._signs: dict[str, str | None] = {}    # message -> the reaction on it, None before it is there
        self._signing = Lock()
        self._batches = 0
        self._failures: dict[int, str] = {}        # batch -> why the model failed in it, since a call worked
        self._actions = {"reply": self._reply, "inspect": self._inspect, "search_team": self._search,
                         "propose_plan": self._propose, "wait": self._wait, "finish": self._finish,
                         "switch": self._switch}

    @property
    def pause(self) -> str:
        """Why no call of the model is possible now, empty when nothing speaks against it. One failed batch alone
        does not: until somebody writes again, nothing would show that it was only that one."""
        return self.calls.today() or (list(self._failures.values())[-1] if len(self._failures) > 1 else "")

    def allow_more(self, task: int | None) -> None:
        """Gives the day or a task its full number of calls again."""
        self.calls.allow_more(task)

    def batch(self, batch: Batch) -> bool:
        """Works on what one person wrote. The messages are in the store already. True when it is tried again."""
        last, work, self._batches = batch.messages[-1], None, self._batches + 1
        try:
            meaning, task = self._meaning(batch)
            if meaning == "not_for_me" or meaning == "answer" and self._continues(batch, task):
                return False
            private = last.private or batch.chat_id == self.store.get("private_chat")
            work = Work(batch.sender, batch.chat_id, private, batch.messages, f"{last.id}:answer",
                        self._session(batch, task))
            with self._typing(last):
                self._open(work, work.session)
                self._go_on(work)
            if (meaning, task) == ("answer", None):
                self.context.settle(last)
            self.went = self.clock()
        except _Stopped:
            log.info("Message %s: stopped", last.id)
        except (Paused, WorkerError, Failed, Waiting) as error:
            waiting = self._waiting(batch)
            task = work.session.task if work else waiting[0] if len(waiting) == 1 else None
            if self.later(batch, error, task):
                self._say_later(batch, work, error)
                return True
            self._say_over(batch, work, error)
        return False

    def _say_later(self, batch: Batch, work: Work | None, error: Exception) -> None:
        """One message for each batch that says why it does not go on now. Without `work` the small check failed: then
        only somebody hears it whom a task waits for, everybody else may as well talk to other people."""
        limit, reason, waiting = isinstance(error, Paused), str(error), self._waiting(batch)
        tomorrow = ", at the latest tomorrow" if limit and not isinstance(error.task, int) else ""
        if work:
            self._stands(work, "working", f"paused: {error}")
            begin, end = "I cannot go on at the moment.", "I try again by myself, nobody has to write again."
            if limit:
                begin, end = "", f"I go on by myself as soon as I have calls again{tomorrow}."
        elif waiting:
            begin = f"I cannot read at the moment whether this answers my question for task {waiting[0]}."
            end, reason = f"I look at it again as soon as I can{tomorrow}.", reason * limit
        else:
            return
        mention = [] if work else [batch.sender]
        if limit and not self.promised(batch) and self.calls.first_time(error.task):
            mention.append(self.config.approver.id)        # only they can lift it
        self._say_why(batch, begin, reason, end, key=_later(batch), mention=dict.fromkeys(mention),
                      session=work and work.session.id)

    def _say_over(self, batch: Batch, work: Work | None, error: Exception) -> None:
        """Says that this is not tried again, to whoever heard that it would be or had written to the bot: with `work`
        that is certain."""
        if work:
            self._stands(work, "planned", f"not finished: {error}")
        if work or self.promised(batch) or self._waiting(batch):
            self._say_why(batch, "I could not finish this.", str(error), "Mention me and ask again.",
                          key=f"{batch.messages[-1].id}:answer")

    def promised(self, batch: Batch) -> bool:
        """Whether somebody was told that this is tried again."""
        return bool(self.store.sent(_later(batch))) or self.outbox.kept(_later(batch))

    def _stands(self, work: Work, state: str, next: str) -> None:
        """Puts on the list how the bot's own task stands. With a plan or an open question it says that already."""
        task = work.session.task and self.store.task(work.session.task)
        if (task and task.who == self.config.bot.name and task.state in ("planned", "working")
                and not self.entries.open_plan(task.number)):
            self.entries.move(task.number, state, next)

    def _say_why(self, batch: Batch, begin: str, reason: str, end: str, **how) -> None:
        for why in (reason and f"{reason.rstrip('.')}.", ""):          # the chat can refuse the words of an error
            text = " ".join(filter(None, (begin, why, end)))
            if self._say(batch.chat_id, text, reply_to=batch.messages[-1].id, **how):
                break

    def report(self, plan: Plan, outcome: Outcome) -> None:
        """Tells the people how a plan ended, in the words of the model or else as it is."""
        if self.outbox.kept(f"{plan.name}:report"):
            return                         # it goes out as soon as the chat takes it
        task, session = self.store.task(plan.task), self.store.session(session_of(self.store, plan.name))
        work = Work(plan.asked_by, session.chat_id if session else task.chat_id, task.private, [],
                    f"{plan.name}:report", session, read=True)
        words = self.store.get(f"report:{plan.name}")      # there when an earlier try to post it failed
        if words is None and session:
            words = self._told(work, plan, outcome)
            self.store.set(f"report:{plan.name}", words)
        first = self.plans.unapproved(plan)
        texts = ["\n\n".join(filter(None, (first, text))) for text in (words, outcome.text) if text]
        posted = any(self._say(work.chat_id, text, key=work.key, mention=self.plans.askers(plan),
                               session=session and session.id) for text in texts if self.outbox.fits(text))
        if not posted:
            self.plans.not_told(plan)      # its chat does not take it, so the approver hears of it in private
        elif session:
            self._has_answered(work)

    def look_after(self) -> None:
        """Every 30 seconds after `Outbox.again`, on the lane `turn`: nobody can answer a question that was given up,
        and nobody has to answer one whose task is closed."""
        asked = self.store.get("asked", {})
        for key, (task, person, question) in list(asked.items()):
            if self.outbox.kept(key):
                continue
            wait = self.store.wait(task, person)
            if not self.store.sent(key) and wait.what == question and wait.answered_by is None:
                self.store.add_wait(task, person, wait.chat_id, question, 0)
                if self.store.task(task).state not in CLOSED:
                    self._waits_or(task, "planned", f"The question could not be posted: {question}")
            del asked[key]
            self.store.set("asked", asked)
        for wait in self.store.needless():
            if any((task, person) == (wait.task, wait.person) for task, person, _ in asked.values()):
                continue                   # it did not even go out
            if self.store.history(wait.task)[-1][1] != wait.person:        # who closed it knows
                self._say(wait.chat_id, f"Task {wait.task} is closed, you do not need to answer any more.",
                          key=f"closed:{wait.task}:{wait.person}:{wait.asked}", mention=[wait.person])
            self.store.add_wait(wait.task, wait.person, wait.chat_id, wait.what, 0)

    def _told(self, work: Work, plan: Plan, outcome: Outcome) -> str:
        """What the model says about it in one turn. Empty when it does not, or wants to do something else."""
        try:
            self._open(work, work.session)
            action = self._ask(work, f"Plan {plan.name} is {outcome.state}.\n{_without_key(outcome.text)}",
                               "Tell the people in one message how this plan ended. Use `finish` if its task is done "
                               "with it, otherwise `reply`. Nothing else is carried out now.")
            # The outcome can hold the words of anybody, so it moves nothing but the plan's own task.
            own = [each for each in action["updates"] if each["number"] == plan.task and each["state"] != "dropped"]
            if own != action["updates"]:   # for the model, whoever reads the report has asked for no such thing
                self.folders.note(work.session, "The report of a plan changes only its own task, and does not drop it.")
            self.folders.note(work.session, self.entries.update(work, own))
        except (_Stopped, Paused, WorkerError, Rejected, Failed, Waiting) as error:
            log.warning("Plan %s is reported without the model (%s)", plan.name, type(error).__name__)
            return ""
        if action["action"] not in ("reply", "finish") or looks_like_a_plan(action["text"]):
            return ""
        dropped = self.store.task(plan.task).state in CLOSED       # by somebody in the meantime
        if action["action"] == "finish" and not dropped and not self.entries.open_plan(plan.task):
            self.entries.move(plan.task, "done", action["text"])
        task = self.store.task(plan.task)
        if task.state == "working" and task.who == self.config.bot.name and not self.entries.open_plan(plan.task):
            self.entries.move(plan.task, "planned", f"plan {plan.name} is {plan.state}")      # nobody goes on with it
        return "\n\n".join([action["text"], *work.refused])

    @contextmanager
    def _typing(self, message: Message):
        """Shows on the message that the bot is at work."""
        self.announce(message)
        self.show(message)
        try:
            yield
        finally:
            self.hide(message)

    def announce(self, message: Message) -> None:
        """From here on until `hide` this message can `show` that the bot has it."""
        self._signs.setdefault(message.id, None)

    def show(self, message: Message) -> None:
        with self._signing:
            if message.id in self._signs and not self._signs[message.id]:
                self._signs[message.id] = self.feishu.react(message.id)

    def hide(self, message: Message) -> None:
        with self._signing:
            if reaction := self._signs.pop(message.id, None):
                self.feishu.unreact(message.id, reaction)

    # is it meant for the bot

    def _meaning(self, batch: Batch) -> tuple[str, int | None]:
        """not_for_me, answer or other, and the task that waits for the sender if it is about one. What was
        addressed to the bot is never not_for_me. It is judged once, every later try keeps to that."""
        kind, tasks = batch.decision.kind, batch.decision.tasks
        if kind == "ask" and not tasks and not batch.decision.meant:
            batch.decision = replace(batch.decision, meant=("other", None))
        if batch.decision.meant:
            return batch.decision.meant
        sender, chat_id = batch.sender, batch.chat_id
        waiting = [f"Task {task}, asked {self.outbox.name(sender, chat_id)}: {self.store.wait(task, sender).what}"
                   for task in self._waiting(batch)]
        asked = self.context.asked(batch.messages[-1])
        # Without "No task" the model makes up a number for them, and that can be the one of a task.
        waiting += [f"No task, asked {self.outbox.name(sender, chat_id)}: {each.text}" for each in asked]
        only = tasks[0] if len(tasks) == 1 else None
        try:
            found = self._aside(meant_prompt(
                bot=self.config.bot.name, waiting=waiting, together=len(batch.messages),
                messages=self.context.said(chat_id, batch.messages, limit=10)), MEANT_SCHEMA)
        except (Paused, WorkerError) as error:
            log.warning("Message %s could not be checked: %s", batch.messages[-1].id, error)
            if kind == "ask":
                return "other", only       # the turn finds out itself what is wrong, and says it
            raise
        log.info("Message %s is %s", batch.messages[-1].id, found["meaning"])
        meant = "other", None
        if found["meaning"] != "not_for_me":
            # Without a task `other` can be a new request, and an answer one to another program.
            task = found["task"] or (only if found["meaning"] == "answer" and not asked else None)
            meant = found["meaning"], task if task in tasks else None
        elif kind != "ask":
            return "not_for_me", None
        batch.decision = replace(batch.decision, meant=meant)
        self.judged(batch)
        return meant

    def _waiting(self, batch: Batch) -> tuple[int, ...]:
        return self.store.waits(batch.chat_id, batch.messages[-1].created).get(batch.sender, ())

    def _continues(self, batch: Batch, task: int | None) -> bool:
        """Notes the awaited answer. True when a plan asked for it and goes on, so nothing is left to say."""
        if (task not in self._waiting(batch)
                or not self.store.answer_wait(task, batch.sender, batch.messages[-1].id)):
            return False                   # answered by an earlier message
        batch.decision = replace(batch.decision, meant=("other", task))        # it answers no newer question as well
        question = self.store.wait(task, batch.sender).what
        for plan in self.store.plans("waiting"):
            if plan.task == task and any(item["args"].get("what") == question for item in plan.operations):
                self.run_plan(plan.name)
                return True
        self._waits_or(task, "working", "")
        return False

    def _waits_or(self, number: int, state: str, next: str) -> None:
        """Puts on the list for whom a task still waits, or this state when no question is open. While it has a plan,
        that says how it stands."""
        if waits := self._questions(number):
            state, next = "waiting", "; ".join(text[:202 // len(waits) - 2] for text in waits)
        if not self.entries.open_plan(number):
            self.entries.move(number, state, next)

    def _questions(self, number: int) -> list[str]:
        """Who was asked what for this task and has not answered yet."""
        return [f"{self.outbox.name(wait.person, wait.chat_id)}: {wait.what}" for wait in self.store.questions(number)]

    # sessions

    def answered(self, chat_id: str) -> dict[str, float]:
        """Person -> when the bot last answered them in this chat."""
        return {person: when for person, (when, _) in self._answers(chat_id).items()}

    def _answers(self, chat_id: str) -> dict[str, list]:
        return self.store.get(f"answered:{chat_id}", {})

    def _session(self, batch: Batch, task: int | None) -> Session:
        """The session of a quoted message, else of the task, else of the last try, else of the last answer to this
        person, else a new one. One of another chat never counts: what was said there would come up here."""
        found = [self.store.session_of_sent(message.parent) for message in reversed(batch.messages) if message.parent]
        if task and (session := self.store.session_for_task(task)):
            found.append(session.id)
        found.append(self.store.session_of_sent(self.store.sent(_later(batch))))
        when, session = self._answers(batch.chat_id).get(batch.sender, (float("-inf"), None))
        if batch.messages[0].created - when <= self.config.limits.follow_up_minutes * 60:
            found.append(session)
        for session in map(self.store.session, filter(None, found)):
            if session and session.chat_id == batch.chat_id:
                return self._free(session)
        return self.store.add_session(batch.chat_id)

    def _free(self, session: Session) -> Session:
        """The session without its task, when that is closed: what comes after it is new work."""
        if session.task and (state := self.store.task(session.task).state) in CLOSED:
            self.folders.remember(session, over=session.task, dropped=state == "dropped")
            return self.store.change_session(session.id, task=None)
        return session

    def _open(self, work: Work, session: Session) -> None:
        """Goes on in this session, with files in its folder."""
        work.session, _ = self.folders.ready(session)

    # one turn

    def _go_on(self, work: Work) -> None:
        """Asks the model until one of its answers ends this work."""
        result = ""
        while result is not None:
            try:
                action = self._ask(work, result)
                self.folders.note(work.session, self.entries.update(work, action["updates"]))
                if action["action"] != "finish":
                    work.session = self._free(work.session)
                result = self._actions[action["action"]](work, action)
            except Rejected as error:
                if self.halted(work.session.task):
                    raise _Stopped from None
                work.rejections += 1
                if work.rejections == _REJECTIONS:
                    return self._give_up(work, str(error))
                result = "\n\n".join([f"That was not done. {error}", *getattr(error, "__notes__", ())])
                self._open(work, work.session)

    def _ask(self, work: Work, result: str, order: str = "") -> dict:
        """The model's next answer. It gets the messages once, then what its last answer led to. The prompt marks
        that as information, so an `order` stands outside of it."""
        session, note = work.session, f"note:{work.session.id}"
        messages = [] if work.read and session.codex else self.context.messages(work)
        plan = self.context.plan_state(session.task) if messages and session.codex else None
        waits = self._questions(session.task) if messages and session.task else []
        asked = f"Questions of this task that are still open: {'; '.join(waits)}" if waits else None
        told = "\n\n".join(filter(None, (self.store.get(note), result, plan and f"Plan {plan}", asked))) or None
        if session.codex:
            prompt = next_prompt(now=self.clock(), messages=messages, result=told)
        else:
            prompt = self.context.first_prompt(work, messages, self.clock())
            prompt += f"\n{next_prompt(result=told)}" if told else ""
        if work.person != self.config.approver.id:
            self.folders.remember(session, mixed=True)     # before the turn, one that fails can change files too
        try:
            turn = self._call(session.id, f"{prompt}\n\n{order}".strip(), session.codex, ACTION_SCHEMA, session.task)
        except Rejected as error:          # an answer that does not fit, it comes with the session too
            turn = error
        except SessionLost:
            if not session.codex:
                raise
            work.session = self.store.change_session(session.id, codex=None)
            return self._ask(work, result, order)
        work.session = self.store.change_session(session.id, codex=turn.session, turns=session.turns + 1)
        work.read = True
        self.store.set(note, "")
        if messages:
            self.store.set(f"seen:{session.id}", max(message.created for _, message in messages))
        if isinstance(turn, Rejected):
            raise turn
        return turn.action

    def _call(self, folder: int, prompt: str, codex: str | None, schema: dict, task: int | None) -> Turn:
        """Every call of the model goes through here and is counted first."""
        if self.halted(task):
            raise _Stopped
        self.calls.spend(CHECK if schema is MEANT_SCHEMA else task)
        self.running = task
        try:
            turn = self.worker.turn(folder, prompt, codex, schema)
            self._failures.clear()
            return turn
        except WorkerError as error:
            self.calls.give_back(task)
            if not self.halted(task):
                self._failures[self._batches] = str(error)
            raise
        finally:
            self.running = None
            if self.halted(task):          # whatever came back, nothing is done with it
                raise _Stopped

    def _aside(self, prompt: str, schema: dict, task: int | None = None) -> dict:
        """One small question without files, that knows nothing of any other. Nothing of it stays there."""
        self.worker.put(0, {})
        session = None
        try:
            turn = self._call(0, prompt, None, schema, task)
            session = turn.session
            return turn.action
        except Rejected as error:
            session = error.session
            raise WorkerError("The model's answer could not be read.") from None
        finally:
            with suppress(WorkerError):
                self.worker.drop(0, session)

    # what an answer leads to: the text for the next prompt, or None when the work has ended

    def _reply(self, work: Work, action: dict) -> None:
        self._end(work, action["text"])
        if work.session.task and self.store.task(work.session.task).state == "working":
            self._stands(work, "planned", action["text"])          # nothing of it goes on by itself

    def _inspect(self, work: Work, action: dict) -> str:
        looks, wanted = self.extensions.looks, action["look"]
        if wanted["name"] not in looks:
            raise Rejected(f"There is no such look. There are: {', '.join(looks) or 'none'}.")
        return self._look(work, looks[wanted["name"]][1], wanted["argument"])

    def _search(self, work: Work, action: dict) -> str:
        if not self.extensions.search_team:
            raise Rejected("There is no search here.")
        return self._look(work, self.extensions.search_team, action["query"])

    def _look(self, work: Work, function: Callable[[str], str], argument: str) -> str:
        if work.looks == _LOOKS:
            raise Rejected(f"The limit of {_LOOKS} looks is reached, answer with what you know.")
        work.looks += 1
        try:
            return _without_key(function(argument))
        except (Rejected, Failed, Waiting) as error:
            return _without_key(str(error))
        except Exception as error:         # its text can hold anything
            log.warning("A look did not work (%s)", type(error).__name__)
            return f"This look did not work ({type(error).__name__})."

    def _propose(self, work: Work, action: dict) -> None:
        before, files = self.folders.changes(work.session)
        task = self.entries.task_of(work, action["text"])
        if separate := self.entries.separate(work, task):
            work.session, files = self.folders.split(work.session, separate.number, files)
            task = self.entries.begin(separate)
        # Neither a word that is old by now nor one after a turn of somebody else frees anything.
        old = self.clock() - work.messages[0].created > _OLD
        try:
            plan = self.plans.propose(
                task, asked_by=work.person, chat_id=work.chat_id, operations=action["operations"], files=files,
                before=before, base=work.session.base, session=work.session.id, said=_own_words(work.messages),
                mixed=old or self.folders.mixed(work.session),
                second_look=lambda text, diff: self._aside(
                    review_prompt(plan_text=text, diff=diff), NOTES_SCHEMA, task.number)["notes"])
        except Rejected as error:
            work.session, diff = self.folders.renew(work.session, files)
            if diff:                       # for the model only, the people get the reason
                error.add_note("Your folder has the newest files of the main branch now, your change is not in it "
                               f"any more. It was:\n{diff}")
            raise
        last = work.messages[-1].id
        if work.refused:                   # the message of the plan cannot name them
            self._say(work.chat_id, "\n\n".join(dict.fromkeys(work.refused)), key=f"{last}:refused", reply_to=last,
                      session=work.session.id)
        if plan.state == "approved":
            self.run_plan(plan.name)
        else:
            self._has_answered(work)       # with the plan

    def _wait(self, work: Work, action: dict) -> None:
        person, question, people = action["person"], action["text"], self.context.people(work.chat_id)
        if person not in people:
            raise Rejected("`person` must be the account ID of someone in this chat.")
        task = self._without_plan(work)
        earlier = self.store.wait(task.number, person)
        # Before the post: an answer can come while it is still running. It has no end, the task waits for it.
        self.store.add_wait(task.number, person, work.chat_id, question, inf)
        try:
            self._end(work, question, mention=[person])
        except Rejected:                   # nobody has seen it: an earlier one is still open, or none is
            still = earlier and not earlier.answered_by
            what, until = (earlier.what, earlier.until) if still else (question, 0)
            self.store.add_wait(task.number, person, work.chat_id, what, until)
            raise
        self._waits_or(task.number, "waiting", "")
        if self.outbox.kept(work.key):     # it can still be given up
            self.store.set("asked", self.store.get("asked", {}) | {work.key: [task.number, person, question]})

    def _finish(self, work: Work, action: dict) -> None:
        if work.session.task and self.store.task(work.session.task).state in CLOSED:
            work.session = self._free(work.session)        # the same answer closed it on the list, and so it stays
            return self._reply(work, action)
        task = self._without_plan(work)
        self._end(work, action["text"])
        if (wait := self.store.wait(task.number, work.person)) and wait.answered_by is None:
            self.store.add_wait(wait.task, wait.person, wait.chat_id, wait.what, 0)        # they know that it is over
        self.entries.move(task.number, "done", action["text"])

    def _without_plan(self, work: Work) -> Task:
        """The session's task. While its plan is open it cannot end, and a question would take the place of the
        plan's own."""
        task = self.entries.task_of(work)
        if plan := self.entries.open_plan(task.number):
            raise Rejected(f"Task {task.number} has the open plan {plan.name}, it is {plan.state}.")
        return task

    def _switch(self, work: Work, action: dict) -> str:
        """Goes on with the same messages in the session of another task of this chat."""
        task = self.entries.known(work, action["task"])
        if not self.entries.belongs(work, task):
            raise Rejected(f"Task {task.number} belongs to another chat, its work goes on there.")
        if task.state in CLOSED:
            raise Rejected(f"Task {task.number} is {task.state}.")
        if work.switched or task.number == work.session.task:
            raise Rejected("The messages can move only once, and not to the task that they are at.")
        session = self.store.session_for_task(task.number)
        if not session or session.chat_id != work.chat_id:
            session = self.store.add_session(work.chat_id, task.number)
        self.folders.note(session, self.store.get(f"note:{work.session.id}", ""))
        self._open(work, session)
        work.switched, work.read = True, False
        return ""

    def _give_up(self, work: Work, reason: str) -> None:
        reason, number, approver = _for_people(_without_key(reason)), work.session.task, self.config.approver
        if number:
            self._waits_or(number, "planned", reason or "could not be done")
        way = "Please say it in another way" + f" or ask {approver.name}" * (work.person != approver.id) + "."
        why = [f"I could not do that: {reason[:1000].rstrip('.')}. {way}"] * bool(reason)
        for text in (*why, f"I could not do that. {way}"):
            with suppress(Rejected):       # twice: a chat that takes nothing at all, the outbox has logged it
                return self._end(work, text)

    def _end(self, work: Work, text: str, mention: Iterable[str] = ()) -> None:
        """Posts what ends this work. Raises Rejected for a text that its chat will never take."""
        if looks_like_a_plan(text):
            raise Rejected("Only the plan's own message may say this. Point to that message instead.")
        text = "\n\n".join([text, *dict.fromkeys(work.refused)])
        if not self.outbox.fits(text):
            raise Rejected("The message is too long for one post. Make it shorter, at most about 8,000 characters.")
        if not self._say(work.chat_id, text, key=work.key, mention=mention, session=work.session.id,
                         reply_to=work.messages[-1].id):
            kind = secret_like(text)
            raise Rejected(f"The message was not sent, it looks like it contains {kind}." if kind else
                           "The chat does not take this text. It may hold something that is not allowed there, such "
                           "as a phone number or a mail address. Write it in another way.")
        self._has_answered(work)

    def _say(self, chat_id: str, text: str, *, key: str, **how) -> bool:
        """Posts an answer. One that the chat does not take now is kept and goes out later, that counts too."""
        return bool(self.outbox.post(chat_id, text, key=key, keep=True, **how)) or self.outbox.kept(key)

    def _has_answered(self, work: Work) -> None:
        answers = self._answers(work.chat_id) | {work.person: [self.clock(), work.session.id]}
        self.store.set(f"answered:{work.chat_id}", answers)


def _later(batch: Batch) -> str:
    """The key of the message that says that this is tried again. What joins the batch comes after its first message."""
    return f"later:{batch.messages[0].id}"


def _own_words(messages: list[Message]) -> str:
    """What these messages say themselves: no quotes, no pasted code, nothing crossed out. One that lost its formatting
    can hold such a part unseen."""
    return "\n\n".join(_NOT_OWN.sub("", message.text) for message in messages if FORMATTING_LOST not in message.text)


def _for_people(reason: str) -> str:
    """Why an answer of the model was refused, without the name of an operation in front. Empty when it is about the
    form of the answer: that helps only the model, and has its fields in backticks."""
    if reason.startswith("there is no operation"):
        return "there is no operation for it"
    return "" if "`" in reason else re.sub(r"^[a-z]+(?:_[a-z]+)+: ", "", reason)


def _without_key(text: str) -> str:
    """At most as much as a prompt can take, and only the kind when there is something like a key in it."""
    kind = secret_like(text)
    return f"This is not shown, it looks like it contains {kind}." if kind else text[:_RESULT]

"""What the model gets to know: who wrote what in the chat, the people, the open tasks, what it can do."""

from collections.abc import Iterable
from dataclasses import replace
from itertools import takewhile
from string import ascii_lowercase

from devagent.operate.config import Config, Extensions
from devagent.operate.entries import Work
from devagent.operate.feishu import Feishu
from devagent.operate.plans import Plans
from devagent.operate.prompt import first_prompt
from devagent.operate.records import Message
from devagent.operate.store import OPEN_PLAN_STATES, Store
from devagent.operate.worker import secret_like

_LONGEST = 4000                            # characters of a message that is only background
_ASKED = 3 * 86400                         # seconds in which people answer what another program asked them


class Context:
    """Everything here comes from the one chat that the work belongs to."""

    def __init__(self, config: Config, store: Store, feishu: Feishu, plans: Plans, extensions: Extensions,
                 editable: tuple[str, ...]):
        self.config, self.store, self.feishu, self.plans = config, store, feishu, plans
        self.extensions, self.editable = extensions, editable
        self._names = {person.id: person.name for person in (config.bot, config.approver)} | {
            config.app_id: config.bot.name}        # the bot in a listed message

    def messages(self, work: Work) -> list[tuple[str, Message]]:
        """What was said and is new for the session. A new one gets the request that its task began with too."""
        if work.session.codex:
            return self.said(work.chat_id, work.messages, after=self.store.get(f"seen:{work.session.id}", 0.0))
        task = self.store.task(work.session.task) if work.session.task else None
        if task:
            first = [self.store.message(task.message_id)]
        else:
            first = self.asked(work.messages[-1]) if work.messages else []
        return self.said(work.chat_id, work.messages, first=first)

    def asked(self, m: Message) -> list[Message]:
        """What other programs asked the sender through the bot's account and is not settled. For people it is one
        bot."""
        settled = self.store.get(f"settled:{m.chat_id}", {}).get(m.sender, 0)
        return [_cut(each) for each in self.store.said_to(
            m.sender, m.chat_id, (self.config.app_id, self.config.bot.id), max(m.created - _ASKED, settled), m.created)]

    def settle(self, m: Message) -> None:
        """This message was the answer to what `asked` gives for it. With several nobody can tell which one it was for,
        so they stay open."""
        if len(self.asked(m)) > 1:
            return
        settled = self.store.get(f"settled:{m.chat_id}", {})
        settled[m.sender] = max(m.created, settled.get(m.sender, 0))       # a late try can be of an older message
        self.store.set(f"settled:{m.chat_id}", settled)

    def said(self, chat_id: str, last: list[Message], first: Iterable[Message | None] = (),
             **which) -> list[tuple[str, Message]]:
        """What was said in this chat, each with the sender's name. The messages in `last` come at the end."""
        before, end = self.store.recent(chat_id, **which), [each for one in last for each in self._with_quoted(one)]
        there = {message.id for message in before}
        before[:0] = [each for each in first if each and each.id not in there]
        known, names = {message.id for message in end}, self._names | self.feishu.names(chat_id)
        return [(names.get(message.sender, "someone"), message)
                for message in [*(_cut(message) for message in before if message.id not in known), *end]]

    def _with_quoted(self, message: Message) -> list[Message]:
        """The message after the one that it quotes, of which Feishu gives only the ID. That one stays a message
        of its own: its words are not a wish of the person who quotes them."""
        if not message.parent:
            return [message]
        quoted = self.store.message(message.parent) or self.feishu.message(message.parent)
        if quoted and quoted.chat_id == message.chat_id:
            return [_cut(quoted), replace(message, text=f"[quotes the message above] {message.text}")]
        return [replace(message, text=f"[quotes a message that cannot be read] {message.text}")]

    def first_prompt(self, work: Work, messages: list[tuple[str, Message]], now: float) -> str:
        """The start of a session, or of a new one for a task whose old one is lost."""
        number = work.session.task
        return first_prompt(
            now=now, bot=self.config.bot.name, requester=work.person,
            is_approver=work.person == self.config.approver.id,
            task=self.store.task(number) if number else None, plan_state=self._so_far(number),
            messages=messages, open_tasks=self.store.tasks(private=work.private), people=self.people(work.chat_id),
            operations={each.name: (each.approval, each.about) for each in self.plans.registry.values()},
            looks={name: about for name, (about, _) in self.extensions.looks.items()}, editable=self.editable,
            follow_up=self.config.limits.follow_up_minutes, approver=self.config.approver.name)

    def _so_far(self, number: int | None) -> str | None:
        """What a task has behind it: what its plans did, how the last one ended, and the last answer."""
        plans = takewhile(bool, (self.store.plan(f"{number}{letter}") for letter in ascii_lowercase))
        said = [f"{plan.name} is {plan.state}: " + "; ".join(
            self.plans.registry[item["name"]].describe(plan, item["args"]) for item in plan.operations
            if item["name"] in self.plans.registry) for plan in plans]
        outcome = said and self.store.get(f"outcome:{self.store.newest_plan(number).name}")
        if outcome and not secret_like(outcome):
            said.append(f"It ended like this: {outcome[:_LONGEST]}")
        if (wait := self.store.last_answer(number or 0)) and (answer := self.store.message(wait.answered_by)):
            name = (self._names | self.feishu.names(wait.chat_id)).get(wait.person, "someone")
            said.append(f"{name} was asked: {wait.what} The answer was: {answer.text[:_LONGEST]}")
        return "\n".join(filter(None, [*said, self.plan_state(number)])) or None

    def plan_state(self, number: int | None) -> str | None:
        """How the plan of this task stands, for the model."""
        plan = self.store.newest_plan(number) if number else None
        more = " A new plan would take its place." if plan and plan.state in OPEN_PLAN_STATES else ""
        return plan and f"{plan.name} is {plan.state}.{more}"

    def people(self, chat_id: str) -> dict[str, str]:
        """Who is in this chat, by account. Who wrote here counts too, the list of members is not always readable."""
        members, writers = self.feishu.names(chat_id), {
            message.sender for message in self.store.recent(chat_id) if not message.from_bot}
        return members | {person: (self._names | members).get(person, "someone") for person in writers}


def _cut(message: Message) -> Message:
    return replace(message, text=message.text[:_LONGEST])

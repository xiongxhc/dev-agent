"""What the model gets to know: who wrote what in the chat, the people, the open tasks, what it can do."""

from collections.abc import Iterable
from dataclasses import replace
from itertools import takewhile
from math import inf
from string import ascii_lowercase

from devagent.operate.config import Config, Extensions
from devagent.operate.entries import Work
from devagent.operate.feishu import Feishu, FeishuError
from devagent.operate.plans import Plans
from devagent.operate.prompt import first_prompt
from devagent.operate.records import Message
from devagent.operate.store import OPEN_PLAN_STATES, Store
from devagent.operate.worker import secret_like

_LONGEST = 4000                            # characters of a message that is only background
_ASKED = 3 * 86400                         # seconds in which people answer what another program asked them
_SETTLED = 50                              # answered ones that are kept for each person
_OTHERS = 20                               # messages of other people behind one that is read late
_JUST = 3600                               # seconds after the post of another program in which words can be for that


class Context:
    """Everything here comes from the one chat that the work belongs to."""

    def __init__(self, config: Config, store: Store, feishu: Feishu, plans: Plans, extensions: Extensions,
                 editable: tuple[str, ...]):
        self.config, self.store, self.feishu, self.plans = config, store, feishu, plans
        self.extensions, self.editable = extensions, editable
        self._names = {person.id: person.name for person in (config.bot, config.approver)} | {
            config.app_id: config.bot.name}        # the bot in a listed message

    def messages(self, work: Work) -> list[tuple[str, Message]]:
        """What was said up to the messages of this work and is new for the session. A new one gets the request that its
        task began with too."""
        until = work.messages[-1].created if work.messages else inf
        first = self.asked(work.messages[-1]) if work.messages else []
        if work.session.codex:
            return self.said(work.chat_id, work.messages, first=first, until=until,
                             after=self.store.get(f"seen:{work.session.id}", 0.0))
        if work.session.task and (began := self.store.message(self.store.task(work.session.task).message_id)):
            first = [began, *(each for each in first if each.id != began.id)]
        return self.said(work.chat_id, work.messages, first=first, until=until)

    def later(self, m: Message, people: bool = False) -> list[tuple[str, Message]]:
        """What was said after this message, which was not read at once: all of the same person, and the newest of the
        others, or only of `people`."""
        others = [each for each in self.store.recent(m.chat_id, after=m.created)
                  if each.sender != m.sender and not (people and each.from_bot)]
        names = self._names | self.feishu.names(m.chat_id)
        return [(names.get(each.sender, "someone"), _cut(each))
                for each in sorted([*self.store.added(m), *others[-_OTHERS:]], key=lambda each: each.created)]

    def changes(self, messages: list[Message], unfinished: Iterable[Message] = ()) -> dict[str, Message | None]:
        """What the writer of these has changed since it was read, None for what they have recalled: in these, and in all
        that they wrote since the first one that is `unfinished`. Feishu tells no bot about either."""
        first = min([*unfinished, *messages], key=lambda each: each.created)
        # The words of these come last, the store can have newer ones already.
        known = {each.id: each for each in [*unfinished, *self.store.added(first), *messages]}
        try:
            listed = {each.id: each for each in self.feishu.since(first.chat_id, first.created - 1)}
        except FeishuError:                # one message can still be readable
            listed, known = {}, {each.id: each for each in messages}
        # A reply inside a topic stands in no list, so what is missing there has to be asked for.
        now = {id: listed.get(id) or self.feishu.current(each) for id, each in known.items()}
        return {id: each and replace(known[id], text=each.text, edited=True) for id, each in now.items()
                if each is None or each.edited and each.text != known[id].text}

    def order(self, ids: list[str]) -> str:
        """What the approver wrote to this service in these messages, if it still stands in the chat. Empty when a part
        of it was said to somebody else, or when they have written something since, which can say "wait, not yet", or
        have changed or recalled a part, or when another program has just written to them: it can have asked for this.
        Raises FeishuError when the chat cannot be read."""
        messages = [message for message in map(self.store.message, ids) if message]
        if not messages or len(messages) != len(ids) or not all(
                message.sender == self.config.approver.id and self._said_to_us(message) for message in messages):
            return ""
        first = messages[0]
        # From the chat, the listener can be behind and brings no post of a program. In two lists, because one ends after
        # 500 messages.
        listed = {each.id: each for start in (first.created - _JUST, first.created - 1)
                  for each in self.feishu.since(first.chat_id, start)}
        asked = not first.parent and any(
            each.from_bot and each.sender in (self.config.app_id, self.config.bot.id) and each.created < first.created
            and (first.private or first.sender in each.mentions) and not self.store.is_ours(each.id)
            for each in listed.values())
        now = [listed.get(id) or self.feishu.message(id) for id in ids]
        same = all(each and not each.edited and each.text == message.text for each, message in zip(now, messages))
        # The store comes last, it has what was written while the chat was asked.
        written = {each.id for each in [*listed.values(), *self.store.added(first)]
                   if each.sender == first.sender and each.created >= first.created}
        return "\n\n".join(message.text for message in messages) if same and not asked and written <= {*ids} else ""

    def _said_to_us(self, m: Message) -> bool:
        """Whether this is for this service alone. A reply is about what it quotes: that can hold a condition, and
        another program that posts through the same app acts on its answer by itself."""
        return self.store.is_ours(m.parent) if m.parent else m.private or self.config.bot.id in m.mentions

    def addressed(self, m: Message) -> bool:
        """Whether this is said to the bot: in private, with a mention or as a reply to it."""
        return m.private or self.config.bot.id in m.mentions or self.quotes_bot(m)

    def quotes_bot(self, m: Message) -> bool:
        """Also what another program said through the bot's account."""
        quoted = self.store.message(m.parent) if m.parent else None
        return bool(m.parent) and (self.store.is_ours(m.parent) or quoted is not None and quoted.from_bot
                                   and quoted.sender in (self.config.app_id, self.config.bot.id))

    def asked(self, m: Message) -> list[Message]:
        """The last three things that other programs asked the sender through the bot's account and that are not
        settled. For people it is one bot."""
        settled = self.store.get(f"settled:{m.sender}", [])
        found = self.store.said_to(m.sender, m.chat_id, (self.config.app_id, self.config.bot.id), m.created - _ASKED,
                                   m.created)
        return [_cut(each) for each in found if each.id not in settled][-3:]

    def settle(self, messages: list[Message]) -> list[Message]:
        """These were the answer to the question that one of them quotes, else to the only one, which it gives. With
        several nobody can tell which one they were for, so all stay open."""
        asked = self.asked(messages[-1])
        quoted = [message.parent for message in messages
                  if self.quotes_bot(message) and not self.store.is_ours(message.parent)]
        over = [each for each in asked if each.id in quoted or not quoted and len(asked) == 1]
        name = f"settled:{messages[-1].sender}"
        self.store.set(name, [*self.store.get(name, []), *(each.id for each in over)][-_SETTLED:])
        return over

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

    def first_prompt(self, work: Work, messages: list[tuple[str, Message]], later: list[tuple[str, Message]],
                     now: float) -> str:
        """The start of a session, or of a new one for a task whose old one is lost."""
        number = work.session.task
        return first_prompt(
            now=now, bot=self.config.bot.name, requester=work.person,
            is_approver=work.person == self.config.approver.id,
            task=self.store.task(number) if number else None, plan_state=self._so_far(number),
            messages=messages, later=later, open_tasks=self.store.tasks(private=work.private),
            people=self.people(work.chat_id),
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
        if wait := self.store.last_answer(number or 0):
            name = (self._names | self.feishu.names(wait.chat_id)).get(wait.person, "someone")
            parts = map(self.store.message, self.store.get(f"answer:{number}:{wait.person}", [wait.answered_by]))
            if answer := "\n".join(part.text for part in parts if part):
                said.append(f"{name} was asked: {wait.what} The answer was: {answer[:_LONGEST]}")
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

"""Every text and file that leaves the chat service goes out here."""

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from threading import Lock

from .config import Person
from .feishu import FeishuError
from .lanes import failure
from .records import Message
from .worker import secret_like

log = logging.getLogger(__name__)

_PAUSES = (1, 5, 20)                       # seconds before each new try
_KEPT = 24 * 3600                          # seconds after which a text that could not go out is given up
_GIVEN_UP = ":given up"                    # ends the key of the line that says so
_TOO_MANY = 230020                         # too many messages at the moment, the next one fails as well
LONGEST = 26_000                           # size of one post. Feishu takes 30 KB.
# The bot is not in the chat, may not write there, the text is not allowed, is too long or did not
# pass the audit, the group is dissolved.
_FOR_GOOD = {230002, 230018, 230022, 230025, 230028, 232009}
# A block of code, or an account ID. The code comes first, so an ID in it is not found.
_PERSON = re.compile(r"^ *(`{3,}+|~{3,}+).*?^ *\1|\bou_[\w-]+", re.M | re.S | re.A)


def size(text: str) -> int:
    """The bytes of a text on its way to Feishu, where it is JSON in JSON."""
    return len(json.dumps(json.dumps(text, ensure_ascii=False)))


def key_in(text: str) -> str | None:
    """What a key in this text looks like, as it is written or as Markdown shows it."""
    return secret_like(text) or secret_like(re.sub(r"\\([^\w\s])", r"\1", text.replace("\\_", "_")))


def _named(text: str, names: dict[str, str]) -> str:
    return _PERSON.sub(lambda found: found[0] if found[1] else names.get(found[0], "someone"), text)


class Outbox:
    """Posts for the bot. Usable from several threads."""

    def __init__(self, feishu, store, *, bot: Person, approver: Person,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self._feishu, self._store, self._bot, self._approver = feishu, store, bot, approver
        self._clock, self._sleep = clock, sleep
        self._locks: dict[str, Lock] = {}
        self._keeping, self._sending = Lock(), Lock()

    def post(self, chat_id: str, text: str, *, key: str, mention: Iterable[str] = (),
             reply_to: str | None = None, session: int | None = None, keep: bool = False) -> str | None:
        """Posts Markdown and gives the message's ID, None when it did not go out. A key posts once,
        after that it gives the first message's ID. `mention` holds account IDs, see also `named`.

        With `keep` a text that the chat does not take now is stored, and `again` sends it later. Not
        what looks like a key, and not what Feishu refuses for good. Any other number of Feishu does not
        say for sure that it is for good, such a text is tried for a day."""
        entry = {"chat_id": chat_id, "text": text, "key": key, "mention": list(mention), "reply_to": reply_to,
                 "session": session, "since": self._clock()}
        # Behind the texts that wait for this chat already, otherwise people read them in the wrong order.
        behind = keep and any(other["chat_id"] == chat_id and other["key"] != key for other in self._unsent())
        result = self._send(entry, None if behind else _PAUSES)
        if isinstance(result, str):
            self.forget(key)
            return result
        if keep and result and result.code not in _FOR_GOOD:
            log.warning("Message %s waits until chat %s takes it", key, chat_id)
            self._keep(entry | {"code": result.code})
        return None

    def forget(self, key: str) -> None:
        """Takes back a kept text, or one that went out meanwhile."""
        self._change_unsent(lambda kept: [other for other in kept if other["key"] != key])

    def kept(self, key: str) -> bool:
        """Whether this text waits to be sent."""
        return any(entry["key"] == key for entry in self._unsent())

    def waiting(self) -> float | None:
        """Since when the oldest text waits that got no answer from Feishu at all, None when there is
        none. One that Feishu refuses with a number holds up no other."""
        return min((entry["since"] for entry in self._unsent() if entry.get("code") is None), default=None)

    def fits(self, text: str) -> bool:
        """Whether one post can hold it."""
        return size(text) <= LONGEST

    def again(self) -> None:
        """Sends what is kept, the oldest first, with one try each. A chat that takes nothing now keeps
        its order and holds up no other one. What was refused for good or for a day is given up."""
        if not self._sending.acquire(blocking=False):
            return
        try:
            silent = set()
            for entry in self._unsent():
                key, chat_id = entry["key"], entry["chat_id"]
                if chat_id in silent:
                    continue
                result = self._send(self._dated(entry), ())
                code = result.code if isinstance(result, FeishuError) else 0
                if code in (None, _TOO_MANY):
                    silent.add(chat_id)
                if isinstance(result, FeishuError):
                    if code not in _FOR_GOOD and self._clock() - entry["since"] <= _KEPT:
                        self._change_unsent(lambda kept: [
                            other | {"code": code} if other["key"] == key else other for other in kept])
                        continue
                    log.error("Message %s is given up, chat %s did not take it", key, chat_id)
                    self._give_up(entry)
                self.forget(key)
        finally:
            self._sending.release()

    def _dated(self, entry: dict) -> dict:
        """The text with a line that says when it was written: what it says may be over by now."""
        then, now = (datetime.fromtimestamp(seconds) for seconds in (entry["since"], self._clock()))
        day = "" if then.date() == now.date() else f" on {then.day} {then:%B}"
        return entry | {"text": f"Written at {then:%H:%M}{day}, it could not go out earlier.\n\n{entry['text']}"}

    def _give_up(self, entry: dict) -> None:
        """Somebody waits for this text, so one line says that it does not come: in its chat, and when
        that takes no line either, to the approver in private. That one is kept until it goes out."""
        if entry["key"].endswith(_GIVEN_UP):
            return                         # it was such a line itself
        line = {**entry, "key": entry["key"] + _GIVEN_UP, "since": self._clock(),
                "text": "An answer could not be posted here, please ask again."}
        if isinstance(self._send(line, ()), str):
            return
        private = self._store.get("private_chat")
        if private and private != entry["chat_id"]:
            line |= {"chat_id": private, "text": "An answer could not be posted in the chat it belongs to.",
                     "mention": [self._approver.id], "reply_to": None, "session": None}
        self._keep(line)

    def _keep(self, entry: dict) -> None:
        self._change_unsent(lambda kept: kept if any(other["key"] == entry["key"] for other in kept)
                            else [*kept, entry])

    def _unsent(self) -> list[dict]:
        return self._store.get("unsent", [])

    def _change_unsent(self, change: Callable[[list[dict]], list[dict]]) -> None:
        with self._keeping:
            before = self._unsent()
            after = change(before)
            if after != before:
                self._store.set("unsent", after)

    def _send(self, entry: dict, pauses: tuple | None) -> str | FeishuError | None:
        chat_id, text, key, mention, reply_to, session = (
            entry[name] for name in ("chat_id", "text", "key", "mention", "reply_to", "session"))
        names = self._names(chat_id) if mention or "ou_" in text else {}
        people = [(person, names.get(person, "someone")) for person in mention]
        text = _named(text, names)
        shown = "\n".join(filter(None, [" ".join(name for _, name in people), text]))
        return self._out(chat_id, shown, shown, key, lambda: self._feishu.send(
            chat_id, text, key=key, mention=people, reply_to=reply_to), people, reply_to, session, pauses)

    def file(self, chat_id: str, name: str, data: bytes, *, key: str) -> str | None:
        """Posts a file under the same rules."""
        result = self._out(chat_id, f"[file: {name}]", f"{name}\n{data.decode(errors='replace')}", key,
                           lambda: self._feishu.send_file(chat_id, name, data, key=key))
        return result if isinstance(result, str) else None

    def name(self, person: str, chat_id: str) -> str:
        """The shown name of an account."""
        return self._names(chat_id).get(person, "someone")

    def _names(self, chat_id: str) -> dict[str, str]:
        return {self._bot.id: self._bot.name, self._approver.id: self._approver.name,
                **self._feishu.names(chat_id)}

    def named(self, text: str, chat_id: str) -> str:
        """The text with names in place of account IDs. Code stays as it is: a diff has to show what is
        in the file."""
        return _named(text, self._names(chat_id))

    def _out(self, chat_id, shown, content, key, send, people=(), reply_to=None, session=None,
             pauses=_PAUSES) -> str | FeishuError | None:
        """The message's ID, or why the chat did not take it. None when something looks like a key.
        Without `pauses` it is not tried now."""
        with self._locks.setdefault(key, Lock()):       # two threads with one key would both send
            message_id = self._store.sent(key)
            if message_id:
                return message_id
            kind = key_in(content)
            if kind:
                return self._refuse(chat_id, key, kind)
            message_id = FeishuError("others wait before it") if pauses is None else (
                self._try(chat_id, send, pauses))
            if isinstance(message_id, str):
                # It is out, also when that cannot be noted: an error always means that nothing went out.
                failure(lambda: self._note(message_id, chat_id, shown, key, people, reply_to, session),
                        f"The note about message {message_id}")
            return message_id

    def _note(self, message_id, chat_id, shown, key, people, reply_to, session) -> None:
        """Marked last: cut off in between, it is sent again and Feishu gives the same message."""
        self._store.add_message(Message(
            message_id, chat_id, self._bot.id, shown, self._clock(), frozenset(person for person, _ in people),
            reply_to, private=chat_id == self._store.get("private_chat"), from_bot=True))
        self._store.mark_sent(key, message_id, session)

    def _refuse(self, chat_id: str, key: str, kind: str) -> None:
        """Tells the approver once, without the text. The key can hold the text, so it is not named."""
        log.error("A message for chat %s stays here, it looks like it holds %s", chat_id, kind)
        self.post(self._store.get("private_chat") or chat_id,
                  f"I did not send a message, because something in it looks like {kind}.",
                  key=f"refused {hashlib.sha256(key.encode()).hexdigest()}", mention=[self._approver.id])

    def _try(self, chat_id: str, send: Callable[[], str], pauses: tuple) -> str | FeishuError:
        for pause in (*pauses, None):
            try:
                return send()
            except FeishuError as error:
                if pause is None or error.code in _FOR_GOOD:
                    log.error("A message for chat %s did not go out: %s", chat_id, error)
                    return error
                self._sleep(pause)

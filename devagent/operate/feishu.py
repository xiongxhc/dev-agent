"""The chat service's connection to Feishu: messages come in as `Message`, posts and files go out.

Feishu's formats stay in here. They are described at https://open.feishu.cn/document.
"""

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from email.utils import mktime_tz, parsedate_tz
from operator import itemgetter
from typing import NamedTuple
from urllib.parse import quote

import requests

from .records import Message

log = logging.getLogger(__name__)

_API = "https://open.feishu.cn/open-apis"
_TOKEN_EXPIRED = 99991663
# The quoted message was recalled, lost its topic, is not visible, was deleted, or soon will be.
_GONE = {230011, 230019, 230050, 230110, 230111}
# Feishu's own processing updates many messages within two seconds. A later change is a person's.
_EDITED_AFTER_MS = 2000
# What reading an answer or a message of an undocumented shape can raise.
_ODD = (AttributeError, KeyError, TypeError, ValueError)
_SHOWN = {"interactive": "card", "merge_forward": "forwarded chat", "img": "image"}
# In front of a post that came without its formatting: what it says may be a quote or crossed out.
FORMATTING_LOST = "[formatting lost, a command has to be a plain text message]"
# These styles do not change what is said.
_EMPHASIS = {"bold", "italic", "underline"}
# A mention inside Markdown.
_AT = re.compile(r'<at\s+user_id="([^"]*)"\s*>[^<]*</at>', re.I)
# How a text comes back that its author has changed: "<p>one line</p><p>the next</p>".
_PARAGRAPHS = re.compile(r"\A<p>|</p>\s*<p>|</p>\s*\Z")
# How Feishu writes a link in a text message.
_LINK = re.compile(r"\[([^\[\]]+)\]\(((?:https?://|mailto:)[^\s()]+)\)")
# Markdown code up to the same fence again, or to the end when it is never closed.
_CODE = re.compile(r"^ *(`{3,}|~{3,})[^`\n]*\n.*?(?:^ *\1[`~]*\s*?$|\Z)", re.M | re.S)


class FeishuError(RuntimeError):
    """Feishu refused something or did not answer. Never carries a token or a response body."""

    def __init__(self, text: str, code: int | None = None):
        super().__init__(text)
        self.code = code                       # Feishu's own number for the reason


class Chat(NamedTuple):
    """A group that the bot is in."""
    id: str
    name: str
    tenant: str                                # of its owner, empty when Feishu does not say it


def parse_event(event: dict, *, bot: str, tenant: str) -> Message | None:
    """The message of an im.message.receive_v1 event. None when another tenant sent it."""
    sender, message = event["event"]["sender"], event["event"]["message"]
    # An event holds the same as a listed item, partly under other names.
    return parse_item({
        **message,
        "msg_type": message["message_type"],
        "updated": False,                      # an event is about a message that was just sent
        "body": {"content": message.get("content")},
        "sender": {**sender, "id": (sender.get("sender_id") or {}).get("open_id")},
        "mentions": [{**mention, "id": (mention.get("id") or {}).get("open_id")}
                     for mention in message.get("mentions") or []],
    }, bot=bot, tenant=tenant)


def parse_item(item: dict, *, bot: str, tenant: str) -> Message | None:
    """An item of GET /im/v1/messages. None when it is deleted or another tenant sent it, and for a
    `system` item, a notice such as "Alex invited Sam" that nobody wrote.

    `private` is False when the item has no `chat_type`.
    """
    sender, mentions = item.get("sender") or {}, item.get("mentions") or []
    if item.get("deleted") or item.get("msg_type") == "system" or sender.get("tenant_key") != tenant:
        return None
    # With the @ a name never reads like a command, whatever somebody is called.
    names = {"@_all": "@everyone", "all": "@everyone"}
    for mention in mentions:
        key, name = mention.get("key"), mention.get("name")
        # The bot's own mention goes, but the words around it do not grow together.
        shown = " " if mention.get("id") == bot else f"@{name}" if name else key
        names[key] = names[mention.get("id")] = shown      # Markdown mentions by ID, all else by key
    parent = item.get("parent_id") or None
    # In a topic the first message is the parent of all others, quoted or not.
    if item.get("thread_id") and parent == item.get("root_id"):
        parent = None
    created, changed = int(item["create_time"]), int(item.get("update_time") or 0)
    return Message(
        id=item["message_id"],
        chat_id=item["chat_id"],
        sender=sender.get("id") or "",
        text=_whole(_text(item["msg_type"], (item.get("body") or {}).get("content"), names)),
        created=created / 1000,
        mentions=frozenset(mention["id"] for mention in mentions if mention.get("id")),
        parent=parent,
        private=item.get("chat_type") == "p2p",
        from_bot=sender.get("sender_type") != "user",
        edited=bool(item.get("updated")) and changed - created >= _EDITED_AFTER_MS,
    )


def _whole(text: str) -> str:
    """The text with a mark in place of half an emoji, which cannot be stored or sent."""
    return re.sub(r"[\ud800-\udfff]", "\ufffd", text)


def _text(kind: str, content: str | None, names: dict[str, str]) -> str:
    """What a message says, or a short bracket for what is not text or cannot be read.

    `names` maps the key and the ID of a mention to what stands in its place.
    """
    detail = None
    try:
        content = json.loads(content)
        if kind == "text":
            text = _LINK.sub(lambda link: _link(*link.groups()), _PARAGRAPHS.sub("\n", content["text"]))
            # In one pass, so that a name which looks like a mention stays a name.
            return re.sub(r"@_(?:user_\d+|all)", lambda key: names.get(key[0], key[0]), text).strip()
        if kind == "post":
            return _post_text(content, names)
        detail = content.get("file_name") or content.get("title")
    except _ODD:
        pass
    kind = _SHOWN.get(kind, kind)
    return f"[{kind}: {detail}]" if detail else f"[{kind}]"


def _post_text(post: dict, names: dict[str, str]) -> str:
    if "content" not in post:
        post = next(iter(post.values()), {})   # a locale around it
    # In `content` a quote or a list is plain text. `content_v2` keeps the Markdown.
    lines = ["".join(_element(element, names) for element in line)
             for line in post.get("content_v2") or post["content"]]
    title = post.get("title")
    text = "\n".join([f"# {title}" if title else "", *lines]).strip()
    lost = text and post["content"] and not post.get("content_v2")
    return f"{FORMATTING_LOST}\n{text}" if lost else text


def _element(element: dict, names: dict[str, str]) -> str:
    """What one element in a line of a post says.

    Only words without a marking style come out plain. A command counts when it is the whole text, so
    code, crossed out words and quotes must not read like something the sender says.
    """
    tag, text = element.get("tag") or "unknown", element.get("text") or ""
    if tag == "at":
        key, name = element.get("user_id") or "", element.get("user_name")
        return names.get(key, f"@{name}" if name else key)
    if tag == "md":
        return _AT.sub(lambda at: names.get(at[1], f"@{at[1]}"), text) + "\n"  # its own block
    if tag == "code_block":
        fence = "```"
        while fence in text:
            fence += "`"
        return f"{fence}{(element.get('language') or '').lower()}\n{text}\n{fence}"
    if tag not in ("text", "a"):
        shown = element.get("emoji_type") or _SHOWN.get(tag, tag)
        return f"[{shown}: {text}]" if text else f"[{shown}]"
    if tag == "a":
        text = _link(text, element.get("href") or "")
    styles = set(element.get("style") or ()) - _EMPHASIS if text.strip() else set()
    if styles - {"lineThrough"}:
        text = f"`{text}`"
    return f"~~{text}~~" if "lineThrough" in styles else text


def _link(text: str, address: str) -> str:
    """The words of a link and its address. Only a real address stands alone."""
    return address if text in ("", address) and "://" in address else f"{text} ({address})"


def _blocks(text: str) -> list[str]:
    """The Markdown blocks of a text. Code is one block, also with empty lines in it."""
    blocks, end = [], 0
    for code in _CODE.finditer(text):
        blocks += [*re.split(r"\n\s*\n", text[end:code.start()]), code[0]]
        end = code.end()
    blocks += re.split(r"\n\s*\n", text[end:])
    return [block.strip("\n") for block in blocks if block.strip()]


def _id(value: str) -> str:
    """An ID as one part of a path. One that would lead to another path is refused."""
    if value in ("", ".", ".."):
        raise FeishuError(f"{value!r} is not an ID")
    return quote(value, safe="")


def _page(answer: dict) -> tuple[list[dict], str | None]:
    """The items on one page of a list, and the token of the next page if there is one."""
    data = answer["data"]
    if data.get("has_more") and not data.get("page_token"):
        raise KeyError("page_token")           # without it the same page would come again
    return data.get("items") or [], data["page_token"] if data.get("has_more") else None


class Feishu:
    """What one app can do in Feishu. Usable from several threads."""

    def __init__(self, app_id: str, app_secret: str, *, bot: str, tenant: str,
                 http: requests.Session | None = None):
        if http is None:
            http = requests.Session()
            http.trust_env = False             # a login in the machine's .netrc would replace the token
        self.bot, self.tenant = bot, tenant
        self._app_id, self._app_secret, self._http = app_id, app_secret, http
        self._lock = threading.Lock()
        self._token, self._expires, self._date = "", 0.0, None
        self._names: dict[str, tuple[float, dict[str, str]]] = {}

    def verify(self) -> None:
        """Raises FeishuError when this app's bot is not the configured one."""
        if self._call("GET", "/bot/v3/info", lambda answer: answer["bot"]["open_id"]) != self.bot:
            raise FeishuError("This app's bot is not the configured one")

    def clock(self) -> str:
        """How far the clock here is off, by the last answer. Empty below ten seconds. A message seems late or early
        with a wrong one."""
        date = parsedate_tz(self._date)
        ahead = time.time() - mktime_tz(date) if date else 0
        return (f"The clock here is {abs(ahead):.0f} seconds {'ahead of' if ahead > 0 else 'behind'} the one of Feishu"
                if abs(ahead) >= 10 else "")

    def send(self, chat_id: str, text: str, *, key: str, mention: Iterable[tuple[str, str]] = (),
             reply_to: str | None = None) -> str:
        """Posts Markdown and gives the message's ID. The same key posts only once in an hour.

        `mention` holds pairs of account ID and name. Nothing in the text itself can mention anyone.
        When the message in `reply_to` is gone, the text is posted without quoting it.
        """
        front = []
        for account, name in mention:
            front += [{"tag": "at", "user_id": account, "user_name": name}, {"tag": "text", "text": " "}]
        # A space of no width after its "<" makes an at-tag plain text.
        text = re.sub(r"<(?=at\b)", "<\u200b", text, flags=re.I)
        # An md element needs its line for itself, and text right after code in one element can get lost.
        lines = [[{"tag": "md", "text": block}] for block in _blocks(text)]
        content = {"zh_cn": {"content": [front, *lines] if front else lines}}
        return self._send(chat_id, "post", content, key, reply_to)

    def send_file(self, chat_id: str, name: str, data: bytes, *, key: str) -> str:
        """Posts a file and gives the message's ID. It needs another key than the post it goes with."""
        file = self._call("POST", "/im/v1/files", lambda answer: answer["data"]["file_key"],
                          data={"file_type": "stream", "file_name": name}, files={"file": data})
        return self._send(chat_id, "file", {"file_key": file}, key)

    def message(self, message_id: str) -> Message | None:
        """One message, for example a quoted one. None when it is deleted or not readable."""
        try:
            # A forwarded chat comes together with the messages in it.
            found = self._call("GET", f"/im/v1/messages/{_id(message_id)}", lambda answer: [
                item for item in answer["data"]["items"] if item.get("message_id") == message_id])
        except FeishuError as error:
            log.warning("Message %s cannot be read: %s", message_id, error)
            return None
        return self._read(found[0]) if found else None

    def current(self, m: Message) -> Message | None:
        """A message as it stands in the chat now, None when its author has recalled it. Feishu tells no bot about
        either. The message as it was when that cannot be found out."""
        try:
            found = self._call("GET", f"/im/v1/messages/{_id(m.id)}", lambda answer: [
                item for item in answer["data"]["items"] if item.get("message_id") == m.id])
        except FeishuError as error:
            return None if error.code in _GONE else m
        if not found or found[0].get("deleted"):
            return None
        read = self._read(found[0])
        return replace(m, text=read.text, edited=True) if read and read.edited else m

    def since(self, chat_id: str, after: float) -> list[Message]:
        """What was said in a chat after this time, oldest first, at most 500 messages.

        When there are more, that is logged. Ask again from the last one.
        Replies inside a topic are missing, Feishu lists only the message that started it.
        """
        messages: list[Message] = []
        for item in self._pages("/im/v1/messages", container_id_type="chat", container_id=chat_id,
                                start_time=int(after), sort_type="ByCreateTimeAsc", page_size=50):
            message = self._read(item)
            if message and message.created > after:
                if len(messages) == 500:
                    log.warning("Chat %s has more than 500 new messages", chat_id)
                    break
                messages.append(message)
        return messages

    def chats(self) -> list[Chat]:
        """The groups that the bot is in. Raises FeishuError when the list is not readable."""
        try:
            return [Chat(chat["chat_id"], _whole(chat.get("name") or ""), chat.get("tenant_key") or "")
                    for chat in self._pages("/im/v1/chats", page_size=100)]
        except _ODD as error:
            kind = type(error).__name__        # not raised here, it would keep the answer
        raise FeishuError(f"Feishu gave no usable list of chats ({kind})")

    def names(self, chat_id: str) -> dict[str, str]:
        """Account ID -> shown name, kept for ten minutes. Empty when they are not readable."""
        until, names = self._names.get(chat_id, (0.0, {}))
        if time.monotonic() >= until:
            try:
                people = self._pages(f"/im/v1/chats/{_id(chat_id)}/members",
                                     member_id_type="open_id", page_size=100)
                names = {person["member_id"]: _whole(person["name"])
                         for person in people if person.get("name")}
            except (FeishuError, *_ODD) as error:
                log.warning("The names in chat %s cannot be read: %r", chat_id, error)
                return {}
            self._names[chat_id] = (time.monotonic() + 600, names)
        return dict(names)

    def react(self, message_id: str, emoji: str = "Typing") -> str | None:
        """Adds a reaction and gives its ID. A failure is only logged."""
        try:
            return self._call("POST", f"/im/v1/messages/{_id(message_id)}/reactions",
                              lambda answer: answer["data"]["reaction_id"],
                              json={"reaction_type": {"emoji_type": emoji}})
        except FeishuError as error:
            log.info("No reaction on message %s: %s", message_id, error)
            return None

    def unreact(self, message_id: str, reaction_id: str | None) -> None:
        """Takes a reaction away, if react() gave one. A failure is only logged."""
        if not reaction_id:
            return
        try:
            self._call("DELETE", f"/im/v1/messages/{_id(message_id)}/reactions/{_id(reaction_id)}",
                       lambda answer: None)
        except FeishuError as error:
            log.info("The reaction on message %s stays: %s", message_id, error)

    def listen(self, on_message: Callable[[Message], None]) -> None:
        """Passes on every message and does not return. `on_message` has to return within 3 seconds,
        otherwise Feishu sends the message again. It does so as well when `on_message` raises."""
        import lark_oapi as lark               # takes seconds to load

        def receive(data) -> None:
            message_id = None
            try:
                message_id = data.event.message.message_id
                event = json.loads(lark.JSON.marshal(data))
                message = parse_event(event, bot=self.bot, tenant=self.tenant)
            except Exception:                  # sent again it would be the same
                log.exception("Message %s cannot be parsed", message_id)
                return
            if message:
                try:
                    on_message(message)
                except Exception:
                    log.exception("Message %s was not handled", message_id)
                    raise                      # the SDK answers 500 then, and Feishu sends it again

        events = (lark.EventDispatcherHandler.builder("", "")
                  .register_p2_im_message_receive_v1(receive).build())
        # At a lower level the SDK logs the connection's address, and that is all it takes to connect.
        lark.ws.Client(self._app_id, self._app_secret, event_handler=events,
                       log_level=lark.LogLevel.ERROR).start()

    def _send(self, chat_id: str, kind: str, content: dict, key: str,
              reply_to: str | None = None) -> str:
        def sent(answer: dict) -> str:
            return answer["data"]["message_id"]

        body = {"msg_type": kind, "content": json.dumps(content, ensure_ascii=False),
                "uuid": hashlib.sha256(key.encode()).hexdigest()[:50]}
        if reply_to:
            try:
                return self._call("POST", f"/im/v1/messages/{_id(reply_to)}/reply", sent, json=body)
            except FeishuError as error:
                if error.code not in _GONE:
                    raise
        return self._call("POST", "/im/v1/messages", sent, params={"receive_id_type": "chat_id"},
                          json={"receive_id": chat_id, **body})

    def _read(self, item: dict) -> Message | None:
        """A listed message. One that cannot be parsed is logged and left out."""
        try:
            return parse_item(item, bot=self.bot, tenant=self.tenant)
        except Exception as error:
            message_id = item.get("message_id") if isinstance(item, dict) else None
            log.warning("Message %s cannot be parsed (%s)", message_id, type(error).__name__)
            return None

    def _pages(self, path: str, **params) -> Iterator[dict]:
        """The items of a list, page by page."""
        for _ in range(100):                   # an end, in case Feishu never names a last page
            items, token = self._call("GET", path, _page, params=params)
            yield from items
            if not token:
                return
            params = {**params, "page_token": token}
        log.warning("%s %s has more than 100 pages", path, params.get("container_id", ""))

    def _call(self, method: str, path: str, pick: Callable, **kwargs):
        """A request with the app's token. A token that Feishu no longer takes is renewed once."""
        token = ""
        for last in (False, True):
            token = self._auth(refused=token)
            try:
                return self._request(method, path, pick,
                                     headers={"Authorization": f"Bearer {token}"}, **kwargs)
            except FeishuError as error:
                if last or error.code != _TOKEN_EXPIRED:
                    raise

    def _auth(self, refused: str = "") -> str:
        """The app's token. It is renewed a minute before it ends, or when Feishu refused it."""
        with self._lock:
            if self._token in ("", refused) or time.monotonic() >= self._expires:
                self._token, seconds = self._request(
                    "POST", "/auth/v3/tenant_access_token/internal",
                    itemgetter("tenant_access_token", "expire"),
                    json={"app_id": self._app_id, "app_secret": self._app_secret})
                self._expires = time.monotonic() + seconds - 60
            return self._token

    def _request(self, method: str, path: str, pick: Callable, **kwargs):
        """One request. `pick` takes what the caller needs out of the answer.

        An error names the request and Feishu's code or the kind of failure, nothing else: the text of
        an exception can hold a header, and an answer can hold the token.
        """
        try:
            # A redirect would take the secret or a message to another server.
            response = self._http.request(method, _API + path, timeout=10, allow_redirects=False, **kwargs)
            self._date, answer = response.headers.get("Date"), response.json()
            code = int(answer["code"])
            if code == 0:
                return pick(answer)
            failure = f"Feishu refused {method} {path} with code {code}"
        except (OSError, *_ODD) as error:      # OSError: all errors of requests
            code = None
            failure = f"Feishu gave no usable answer to {method} {path} ({type(error).__name__})"
        # Not raised above: there the error would keep the exception, with the request and the answer.
        raise FeishuError(failure, code)

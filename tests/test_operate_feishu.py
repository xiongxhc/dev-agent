"""The chat service's connection to Feishu. Nothing here uses the network: a fake server sits below a
real `requests` session, so every test sees the request that Feishu would get."""

import hashlib
import json
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from devagent.operate import feishu
from devagent.operate.approval import parse_command
from devagent.operate.feishu import FORMATTING_LOST, Feishu, FeishuError, parse_event, parse_item

BOT = ("@_user_1", "ou_bot", "Bot")
SAM = ("@_user_2", "ou_sam", "Sam")


def event(content, kind="text", mentions=(BOT,), sender=None, **message):
    """An im.message.receive_v1 event with the fields Feishu documents."""
    return {
        "schema": "2.0",
        "header": {"event_id": "e1", "event_type": "im.message.receive_v1", "token": "",
                   "create_time": "1609073151400", "app_id": "cli_app", "tenant_key": "ours"},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_alex", "union_id": "on_alex"},
                       "sender_type": "user", "tenant_key": "ours", **(sender or {})},
            "message": {
                "message_id": "om_1", "chat_id": "oc_group", "chat_type": "group",
                "create_time": "1609073151345", "message_type": kind,
                "content": content if isinstance(content, str) else json.dumps(content),
                **({"mentions": [{"key": key, "id": {"open_id": account, "union_id": "on_x"},
                                  "name": name, "tenant_key": "ours"}
                                 for key, account, name in mentions]} if mentions else {}),
                **message}}}


def item(content, kind="text", mentions=(BOT,), sender=None, **fields):
    """The same message as GET /im/v1/messages lists it. Real items have `chat_type`, although
    Feishu's page does not name it."""
    return {
        "message_id": "om_1", "chat_id": "oc_group", "chat_type": "group", "msg_type": kind,
        "create_time": "1609073151345", "update_time": "1609073151345", "deleted": False,
        "updated": False,
        "sender": {"id": "ou_alex", "id_type": "open_id", "is_agent": False, "sender_type": "user",
                   "tenant_key": "ours", **(sender or {})},
        "body": {"content": content if isinstance(content, str) else json.dumps(content)},
        **({"mentions": [{"key": key, "id": account, "id_type": "open_id", "name": name,
                          "tenant_key": "ours"} for key, account, name in mentions]}
           if mentions else {}),
        **fields}


def read(content, kind="text", mentions=(BOT,)):
    """Parses the message in both shapes. They must give the same."""
    message = parse_event(event(content, kind, mentions), bot="ou_bot", tenant="ours")
    assert message == parse_item(item(content, kind, mentions), bot="ou_bot", tenant="ours")
    return message


def at(key, name=""):
    return {"tag": "at", "user_id": key, "user_name": name}


def words(text):
    return {"tag": "text", "text": text}


def link(text, address):
    return {"tag": "a", "text": text, "href": address}


def post(*lines, title=""):
    """Real posts have both. They differ only where the original is Markdown."""
    return {"title": title, "content": list(lines), "content_v2": list(lines)}


# Reading

SAMPLE = {"title": "", "content": [
    [{"tag": "at", "user_id": "@_user_1", "user_name": "Bot"}, {"tag": "text", "text": " port 8080 "},
     {"tag": "a", "text": "docs", "href": "https://example.com/x"}],
    [{"tag": "code_block", "language": "BASH", "text": "ls"}]]}


SAMPLE["content_v2"] = SAMPLE["content"]


@pytest.mark.parametrize("content", [SAMPLE, {"zh_cn": SAMPLE}, {"en_us": SAMPLE}])
def test_a_post_reads_the_same_with_and_without_a_locale_around_it(content):
    message = read(content, "post")
    assert message.text == "port 8080 docs (https://example.com/x)\n```bash\nls\n```"
    assert message.mentions == {"ou_bot"}


@pytest.mark.parametrize("text, lines, expected", [
    ("@_user_1", [[at("@_user_1", "Bot")]], ""),
    ("@_user_1 approve 7a", [[at("@_user_1", "Bot"), words(" approve 7a")]], "approve 7a"),
    ("approve 7a @_user_1", [[words("approve 7a "), at("@_user_1", "Bot")]], "approve 7a"),
    ("@_user_1\nask @_user_2\nport 8080",
     [[at("@_user_1", "Bot")], [words("ask "), at("@_user_2", "Sam")], [words("port 8080")]],
     "ask @Sam\nport 8080"),
    ("see [docs](https://example.com/x)",
     [[words("see "), link("docs", "https://example.com/x")]],
     "see docs (https://example.com/x)"),
    ("see https://example.com/x",
     [[words("see "), link("https://example.com/x", "https://example.com/x")]],
     "see https://example.com/x"),
    ("ask [Alex](mailto:alex@example.com)",
     [[words("ask "), link("Alex", "mailto:alex@example.com")]],
     "ask Alex (mailto:alex@example.com)"),
    ("@_all port 8080", [[at("@_all", "Everyone"), words(" port 8080")]], "@everyone port 8080"),
])
def test_a_text_message_and_a_post_with_the_same_words_give_the_same_text(text, lines, expected):
    assert read({"text": text}, "text", (BOT, SAM)).text == expected
    assert read(post(*lines), "post", (BOT, SAM)).text == expected


def test_a_mention_is_not_replaced_inside_a_longer_one():
    long = ("@_user_10", "ou_sam", "Sam")
    text = "@_user_1 what did @_user_10 do? @_user_10"
    message = read({"text": text}, "text", (BOT, long))
    assert message.text == "what did @Sam do? @Sam"
    assert message.mentions == {"ou_bot", "ou_sam"}
    assert read({"text": text}).text == "what did @_user_10 do? @_user_10"


def test_a_name_that_looks_like_a_mention_stays_a_name():
    mentions = (("@_user_1", "ou_alex", "@_user_2"), SAM, ("@_user_3", "ou_x", ""))
    text = read({"text": "@_user_1 / @_user_2 / @_user_3"}, "text", mentions).text
    assert text == "@@_user_2 / @Sam / @_user_3"


def test_a_mention_may_touch_the_text_after_it():
    assert read({"text": "@_user_2昨天做了什么？"}, "text", (SAM,)).text == "@Sam昨天做了什么？"


def test_half_an_emoji_is_replaced_because_it_cannot_be_stored():
    sam = ("@_user_2", "ou_sam", "Sam \ude00")
    assert read({"text": "hi \ud83d"}).text == "hi \ufffd"
    assert read({"text": "@_user_2 \U0001f600"}, "text", (sam,)).text == "@Sam \ufffd \U0001f600"
    chat, _ = connect(ok(items=[{"member_id": "ou_sam", "name": "Sam \ud83d"}]))
    assert chat.names("oc_group") == {"ou_sam": "Sam \ufffd"}


def test_a_mention_of_everyone_is_not_a_person():
    message = read({"text": "@_all port 8080"}, "text", (("@_all", "", "All"),))
    assert (message.text, message.mentions) == ("@All port 8080", frozenset())
    said = event({"text": "@_all port 8080"}, mentions=())
    said["event"]["message"]["mentions"] = [{"key": "@_all", "id": {"user_id": "all"}, "name": "All"}]
    assert parse_event(said, bot="ou_bot", tenant="ours") == message


def test_a_post_gives_title_lines_and_brackets_for_what_is_not_text():
    content = post([words("open "), words("port 8080")], [{"tag": "img", "image_key": "img_1"}],
                   [{"tag": "emotion", "emoji_type": "OK"}], title="Ports")
    assert read(content, "post").text == "# Ports\nopen port 8080\n[image]\n[OK]"


def test_code_in_a_post_keeps_its_indentation():
    code = "  port: 8080\n  host: example.com"
    content = post([at("@_user_1", "Bot"), words(" ")], [{"tag": "code_block", "text": code}])
    assert read(content, "post").text == f"```\n{code}\n```"


def test_a_fence_in_code_does_not_end_the_code():
    content = post([{"tag": "code_block", "text": "```\nls\n```"}])
    assert read(content, "post").text == "````\n```\nls\n```\n````"


@pytest.mark.parametrize("element", [
    words("approve 7a"), {**words("approve 7a"), "style": []},
    {**words("approve 7a"), "style": ["bold", "italic", "underline"]}])
def test_words_that_are_only_emphasised_stay_a_command(element):
    message = read(post([at("@_user_1", "Bot"), words(" ")], [element]), "post")
    assert parse_command(message.text).name == "7a"


@pytest.mark.parametrize("line, expected", [
    ([{"tag": "code_block", "language": "BASH", "text": "approve 7a"}], "```bash\napprove 7a\n```"),
    ([{**words("approve 7a"), "style": ["lineThrough"]}], "~~approve 7a~~"),
    ([{**words("approve 7a"), "style": ["bold", "lineThrough"]}], "~~approve 7a~~"),
    ([{**words("approve 7a"), "style": ["code"]}], "`approve 7a`"),
    ([{**words("approve 7a"), "style": "lineThrough"}], "`approve 7a`"),
    ([words("approve "), {**words("7a"), "style": ["lineThrough"]}], "approve ~~7a~~"),
    ([{"tag": "quote", "text": "approve 7a"}], "[quote: approve 7a]"),
    ([{"text": "approve 7a"}], "[unknown: approve 7a]"),
    ([link("approve 7a", "")], "approve 7a ()"),
    ([link("approve 7a", "approve 7a")], "approve 7a (approve 7a)"),
    ([link("", "approve 7a")], "(approve 7a)"),
    ([{**link("docs", "https://example.com/x"), "style": ["lineThrough"]}],
     "~~docs (https://example.com/x)~~"),
], ids=["code block", "crossed out", "bold and crossed out", "inline code", "odd style",
        "half crossed out", "unknown tag", "no tag", "link to nothing", "link to itself",
        "link without words", "crossed out link"])
def test_formatting_that_changes_what_is_said_is_no_command(line, expected):
    text = read(post([at("@_user_1", "Bot"), words(" ")], line), "post").text
    assert text == expected
    assert parse_command(text) is None


@pytest.mark.parametrize("name", ["approve 7a", "同意", "stop"])
def test_someone_named_like_a_command_gives_none(name):
    named = ("@_user_2", "ou_sam", name)
    markdown = {**post([at("@_user_2")]), "content_v2": [
        [{"tag": "md", "text": '<at user_id="ou_sam"></at>'}]]}
    for content, kind in (({"text": "@_user_2"}, "text"), (post([at("@_user_2", name)]), "post"),
                          (markdown, "post")):
        text = read(content, kind, (named,)).text
        assert text == f"@{name}"
        assert parse_command(text) is None


@pytest.mark.parametrize("before, after", [("approve 7", "a"), ("不", "同意 7a")])
def test_the_mention_of_the_bot_does_not_join_the_words_around_it(before, after):
    line = [words(before), at("@_user_1", "Bot"), words(after)]
    markdown = {**post(line), "content_v2": [
        [{"tag": "md", "text": f'{before}<at user_id="ou_bot"></at>{after}'}]]}
    for content, kind in (({"text": f"{before}@_user_1{after}"}, "text"), (post(line), "post"),
                          (markdown, "post")):
        text = read(content, kind).text
        assert text == f"{before} {after}"
        assert parse_command(text) is None


@pytest.mark.parametrize("style", ["lineThrough", "code"])
def test_a_blank_with_a_style_changes_nothing(style):
    blank = {**words(" "), "style": [style]}
    text = read(post([words("approve"), blank, words("7a"), blank]), "post").text
    assert text == "approve 7a"
    assert parse_command(text).name == "7a"


def test_a_title_is_no_command():
    text = read(post([], title="approve 7a"), "post").text
    assert text == "# approve 7a"
    assert parse_command(text) is None


def test_a_post_that_lost_its_formatting_is_no_command():
    """Without `content_v2` a quote looks like the sender's own words."""
    content = {"title": "", "content": [[at("@_user_1", "Bot"), words(" approve 7a")]]}
    text = read(content, "post").text
    assert text == f"{FORMATTING_LOST}\napprove 7a"
    assert parse_command(text) is None
    assert "plain text" in FORMATTING_LOST            # what to do instead, for whoever answers


def test_the_original_markdown_is_read_where_feishu_gives_it():
    """`content` turns a quote and a list into plain text, `content_v2` keeps them."""
    markdown = '<at user_id="ou_bot"></at> <at user_id="ou_sam">Samuel</at>\n> approve 7a'
    content = {**post([words("approve 7a")]), "content_v2": [[{"tag": "md", "text": markdown}]]}
    text = read(content, "post", (BOT, SAM)).text
    assert text == "@Sam\n> approve 7a"
    alone = {**post([words("approve 7a")]), "content_v2": [[{"tag": "md", "text": "> approve 7a"}]]}
    assert parse_command(read(alone, "post").text) is None


def test_what_the_bot_sent_reads_back_as_it_was():
    chat, server = connect(ok(message_id="om_9"))
    text = "Plan 7a\n1. publish port 8080\n\n```diff\n+a\n\n-b\n```\n\n> ~~approve 6a~~ `ls`"
    chat.send("oc_group", text, key="k")
    lines = sent(server.requests[0])["content"]["zh_cn"]["content"]
    back = {**post([words("Plan 7a publish port 8080 approve 6a ls")]), "content_v2": lines}
    assert read(back, "post").text == text


@pytest.mark.parametrize("kind, content, expected", [
    ("image", {"image_key": "img_1"}, "[image]"),
    ("file", {"file_key": "file_1", "file_name": "notes.pdf"}, "[file: notes.pdf]"),
    ("interactive", {"title": "Build failed", "elements": [[words("x")]]}, "[card: Build failed]"),
    ("interactive", {"title": "", "elements": []}, "[card]"),
    ("sticker", {"file_key": "file_1"}, "[sticker]"),
    ("merge_forward", {"content": "Merged and Forwarded Message"}, "[forwarded chat]"),
    ("audio", {"file_key": "file_1", "duration": 2000}, "[audio]"),
    ("video_chat", {"topic": "Weekly", "start_time": "1609073151345"}, "[video_chat]"),
    ("text", "not json", "[text]"),
    ("text", "[]", "[text]"),
    ("text", {}, "[text]"),
    ("text", {"text": None}, "[text]"),
    ("post", {}, "[post]"),
    ("post", {"zh_cn": "x"}, "[post]"),
    ("post", {"title": "x", "content": None}, "[post]"),
    ("image", "not json", "[image]"),
])
def test_what_is_not_text_or_cannot_be_read_gives_a_short_bracket(kind, content, expected):
    assert read(content, kind).text == expected


def test_an_event_gives_every_field():
    message = parse_event(event({"text": "port 8080"}, mentions=(), chat_type="p2p",
                                parent_id="om_0", root_id="om_0"), bot="ou_bot", tenant="ours")
    assert (message.id, message.chat_id, message.sender) == ("om_1", "oc_group", "ou_alex")
    assert message.created == 1609073151.345
    assert (message.parent, message.private, message.from_bot) == ("om_0", True, False)
    assert message.mentions == frozenset()


def test_a_group_message_that_quotes_nothing():
    message = read({"text": "port 8080"})
    assert (message.parent, message.private, message.from_bot) == (None, False, False)


@pytest.mark.parametrize("ids, parent", [
    ({"thread_id": "omt_1", "root_id": "om_first", "parent_id": "om_first"}, None),
    ({"thread_id": "omt_1", "root_id": "om_first", "parent_id": "om_other"}, "om_other"),
    ({"thread_id": "omt_1"}, None),
    ({"root_id": "om_first", "parent_id": "om_first"}, "om_first"),
    ({"root_id": "om_first", "parent_id": "om_other"}, "om_other"),
], ids=["in a topic", "quote in a topic", "starts a topic", "reply", "reply to a reply"])
def test_only_a_real_quote_has_a_parent(ids, parent):
    said, listed = event({"text": "approve"}, **ids), item({"text": "approve"}, **ids)
    assert parse_event(said, bot="ou_bot", tenant="ours").parent == parent
    assert parse_item(listed, bot="ou_bot", tenant="ours").parent == parent


def test_a_listed_message_is_private_when_feishu_says_so():
    private, unknown = item({"text": "hi"}, chat_type="p2p"), item({"text": "hi"})
    del unknown["chat_type"]
    assert parse_item(private, bot="ou_bot", tenant="ours").private
    assert not parse_item(unknown, bot="ou_bot", tenant="ours").private


def test_a_notice_of_feishu_is_not_something_a_person_said():
    notice = {"template": "{from_user} invited {to_chatters} to this chat.",
              "from_user": ["Alex"], "to_chatters": ["Sam"]}
    said = item(notice, "system", sender={"sender_type": ""})
    assert parse_item(said, bot="ou_bot", tenant="ours") is None


@pytest.mark.parametrize("updated, later, edited", [
    (True, 2000, True), (True, 60000, True), (True, 1999, False), (True, 0, False),
    (False, 60000, False)])
def test_a_change_of_feishu_itself_is_not_an_edit(updated, later, edited):
    listed = item({"text": "approve 7a"}, updated=updated, update_time=str(1609073151345 + later))
    assert parse_item(listed, bot="ou_bot", tenant="ours").edited is edited


def test_an_event_is_never_an_edit():
    said = event({"text": "approve 7a"}, update_time="1687343654666", updated=True)
    assert parse_event(said, bot="ou_bot", tenant="ours").edited is False


def test_messages_of_bots_are_marked():
    said = event({"text": "done"}, sender={"sender_type": "bot"})
    listed = item({"text": "done"}, sender={"id": "cli_app", "sender_type": "app"})
    assert parse_event(said, bot="ou_bot", tenant="ours").from_bot
    assert parse_item(listed, bot="ou_bot", tenant="ours").from_bot
    nobody = item({"text": "done"}, sender={"id": None})
    assert parse_item(nobody, bot="ou_bot", tenant="ours").sender == ""


@pytest.mark.parametrize("tenant", ["theirs", "", None])
def test_a_sender_who_is_not_known_to_be_of_our_tenant_gives_none(tenant):
    sender = {"tenant_key": tenant}
    assert parse_event(event({"text": "hi"}, sender=sender), bot="ou_bot", tenant="ours") is None
    assert parse_item(item({"text": "hi"}, sender=sender), bot="ou_bot", tenant="ours") is None


# Requests

class Server(requests.adapters.BaseAdapter):
    """Answers in place of Feishu, one answer per request, and keeps the requests.

    An answer is JSON, raw bytes, an exception, or an address to redirect to."""

    def __init__(self, *answers, login=None):
        super().__init__()
        self.answers, self.login, self.logins, self.requests = list(answers), login, 0, []
        self.headers = {}

    def send(self, request, **options):
        assert options["timeout"], "a request without a timeout can hang for ever"
        if request.path_url == "/open-apis/auth/v3/tenant_access_token/internal":
            self.logins += 1
            answer = self.login or {"code": 0, "expire": 7200,
                                    "tenant_access_token": f"t-secret-{self.logins}"}
        else:
            self.requests.append(request)
            answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response.url, response.request = 200, request.url, request
        response.headers.update(self.headers)
        if isinstance(answer, str):
            response.status_code, response.headers["Location"], answer = 307, answer, b""
        response._content = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return response

    def close(self):
        pass


def connect(*answers, **options):
    server = Server(*answers, **options)
    http = requests.Session()
    http.mount("https://", server)
    return Feishu("cli_app", "app-secret", bot="ou_bot", tenant="ours", http=http), server


def ok(**data):
    return {"code": 0, "msg": "success", "data": data}


def refused(code):
    return {"code": code, "msg": "refused, your token was t-secret-1"}


def target(request):
    """Method, path below the API and query of a request."""
    parts = urlsplit(request.url)
    assert (parts.scheme, parts.netloc) == ("https", "open.feishu.cn")
    query = {name: values[0] for name, values in parse_qs(parts.query).items()}
    return request.method, parts.path.removeprefix("/open-apis"), query


def sent(request):
    """The body of a message that was sent, with its content unpacked."""
    body = json.loads(request.body)
    return {**body, "content": json.loads(body["content"])}


def test_send_posts_one_md_element_per_block_after_real_mentions():
    chat, server = connect(ok(message_id="om_9"))
    text = ("Plan 7a\n1. publish port 8080\n2. test it\n\n"
            "The change:\n```diff\n+a\n\n-b\n```\nTo approve: approve 7a")
    people = [("ou_alex", "Alex"), ("ou_sam", "Sam")]
    assert chat.send("oc_group", text, key="7a plan", mention=people) == "om_9"

    assert target(server.requests[0]) == ("POST", "/im/v1/messages", {"receive_id_type": "chat_id"})
    assert server.requests[0].headers["Authorization"] == "Bearer t-secret-1"
    body = sent(server.requests[0])
    assert (body["receive_id"], body["msg_type"]) == ("oc_group", "post")
    mentions, *blocks = body["content"]["zh_cn"]["content"]
    assert [element for element in mentions if element["tag"] == "at"] == [
        {"tag": "at", "user_id": "ou_alex", "user_name": "Alex"},
        {"tag": "at", "user_id": "ou_sam", "user_name": "Sam"}]
    assert blocks == [[{"tag": "md", "text": block}] for block in (
        "Plan 7a\n1. publish port 8080\n2. test it", "The change:", "```diff\n+a\n\n-b\n```",
        "To approve: approve 7a")]


@pytest.mark.parametrize("text, blocks", [
    ("one line", ["one line"]),
    ("a\n \n\n\nb\n", ["a", "b"]),
    ("```\na\n\nnever closed", ["```\na\n\nnever closed"]),
    ("````diff\n ```\n\n+x\n````\n\nb", ["````diff\n ```\n\n+x\n````", "b"]),
    ("~~~\na\n\n~~~\nb", ["~~~\na\n\n~~~", "b"]),
    ("```inline``` a\n\nb", ["```inline``` a", "b"]),
    ("- a\n  ```\n  x\n  ```\n- b", ["- a", "  ```\n  x\n  ```", "- b"]),
])
def test_blocks_end_at_empty_lines_and_around_code(text, blocks):
    chat, server = connect(ok(message_id="om_9"))
    chat.send("oc_group", text, key="k")
    lines = sent(server.requests[0])["content"]["zh_cn"]["content"]
    assert [line[0]["text"] for line in lines] == blocks


@pytest.mark.parametrize("tag", [
    '<at user_id="all"></at>', '<at user_id="ou_sam">Sam</at>', '<AT user_id="ou_sam">Sam</AT>',
    '<At\nuser_id="all"></At>', '<at id=all></at>'])
def test_a_text_cannot_mention_anyone(tag):
    chat, server = connect(ok(message_id="om_9"))
    text = f"{tag} said {tag}\n\n```\n{tag}\n```"
    chat.send("oc_group", text, key="k", mention=[("ou_alex", "Alex")])
    mentions, *blocks = sent(server.requests[0])["content"]["zh_cn"]["content"]
    assert mentions[0] == {"tag": "at", "user_id": "ou_alex", "user_name": "Alex"}
    said = "\n\n".join(block["text"] for [block] in blocks)
    assert "<at" not in said.lower()
    assert said.replace("\u200b", "") == text              # what people see stays the same


def test_other_tags_in_a_text_stay_as_they_are():
    chat, server = connect(ok(message_id="om_9"))
    text = '<attribute name="port">8080</attribute> <b>at</b> alex@example.com'
    chat.send("oc_group", text, key="k")
    assert sent(server.requests[0])["content"]["zh_cn"]["content"] == [[{"tag": "md", "text": text}]]


def test_the_same_key_gives_the_same_uuid_and_another_key_another_one():
    chat, server = connect(*[ok(message_id="om_9")] * 3)
    for key in ("om_1 answer", "om_1 answer", "om_2 answer"):
        chat.send("oc_group", "hi", key=key)
    first, again, other = [sent(request)["uuid"] for request in server.requests]
    assert first == again == hashlib.sha256(b"om_1 answer").hexdigest()[:50]
    assert other != first


def test_a_reply_goes_to_the_quoted_message():
    chat, server = connect(ok(message_id="om_9"))
    assert chat.send("oc_group", "hi", key="k", reply_to="om/1?x") == "om_9"
    assert target(server.requests[0]) == ("POST", "/im/v1/messages/om%2F1%3Fx/reply", {})
    assert sent(server.requests[0])["content"] == {"zh_cn": {"content": [[{"tag": "md", "text": "hi"}]]}}


@pytest.mark.parametrize("code", [230011, 230019, 230050, 230110, 230111])
def test_a_reply_to_a_message_that_is_gone_is_posted_normally(code):
    chat, server = connect(refused(code), ok(message_id="om_9"))
    assert chat.send("oc_group", "hi", key="k", reply_to="om_1") == "om_9"
    reply, normal = server.requests
    assert target(normal) == ("POST", "/im/v1/messages", {"receive_id_type": "chat_id"})
    assert sent(normal) == {**sent(reply), "receive_id": "oc_group"}


@pytest.mark.parametrize("failure", [refused(230002), requests.ReadTimeout("slow")])
def test_a_reply_that_fails_for_another_reason_is_not_posted_a_second_time(failure):
    chat, server = connect(failure)
    with pytest.raises(FeishuError):
        chat.send("oc_group", "hi", key="k", reply_to="om_1")
    assert len(server.requests) == 1


def test_send_file_uploads_and_then_sends_the_file():
    chat, server = connect(ok(file_key="file_1"), ok(message_id="om_9"))
    assert chat.send_file("oc_group", "7a 变更.diff", b"+port 8080\n", key="7a diff") == "om_9"
    upload, message = server.requests
    assert target(upload) == ("POST", "/im/v1/files", {})
    parts = upload.body.split(b"--" + upload.headers["Content-Type"].split("boundary=")[1].encode())
    fields = [part[2:-2].split(b"\r\n\r\n") for part in parts[1:-1]]
    assert fields == [[b'Content-Disposition: form-data; name="file_type"', b"stream"],
                      [b'Content-Disposition: form-data; name="file_name"', "7a 变更.diff".encode()],
                      [b'Content-Disposition: form-data; name="file"; filename="file"', b"+port 8080\n"]]
    assert sent(message) == {"receive_id": "oc_group", "msg_type": "file",
                             "content": {"file_key": "file_1"},
                             "uuid": hashlib.sha256(b"7a diff").hexdigest()[:50]}


def test_verify_accepts_only_the_configured_bot():
    mine, other = ({"code": 0, "bot": {"open_id": account}} for account in ("ou_bot", "ou_other"))
    chat, server = connect(mine, other)
    assert chat.verify() is None
    assert target(server.requests[0]) == ("GET", "/bot/v3/info", {})
    with pytest.raises(FeishuError):
        chat.verify()


@pytest.mark.parametrize("ahead, said", [(9, ""), (12, "12 seconds ahead of"), (-12, "12 seconds behind")])
def test_the_clock_is_compared_with_the_one_of_feishu(monkeypatch, ahead, said):
    chat, server = connect({"code": 0, "bot": {"open_id": "ou_bot"}})
    server.headers["Date"] = "Tue, 29 Dec 2026 10:00:00 GMT"
    now = datetime(2026, 12, 29, 10, tzinfo=timezone.utc).timestamp() + ahead
    monkeypatch.setattr(feishu.time, "time", lambda: now)
    assert chat.clock() == ""                               # nothing was asked yet
    chat.verify()
    assert chat.clock() == (said and f"The clock here is {said} the one of Feishu")


# Errors and the token

@pytest.mark.parametrize("failure", [
    refused(230002),
    {"code": "t-secret-1"},
    {"msg": "t-secret-1"},
    ["t-secret-1"],
    ok(note="no message ID, t-secret-1"),
    b"<html>t-secret-1</html>",
    requests.ConnectionError("failed: Bearer t-secret-1"),
    requests.ReadTimeout("Bearer t-secret-1"),
    TimeoutError("Bearer t-secret-1"),
])
def test_an_error_never_contains_the_token_or_the_answer(failure):
    chat, _ = connect(failure)
    with pytest.raises(FeishuError) as caught:
        chat.send("oc_group", "hi", key="k")
    assert "secret" not in "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert caught.value.__context__ is None           # it would hold the request and the answer


@pytest.mark.parametrize("failure", [
    {"code": 10014, "msg": "app-secret is wrong"}, {"code": 0, "msg": "app-secret"},
    requests.ReadTimeout("app-secret")])
def test_a_failed_login_never_shows_the_secret(failure):
    chat, server = connect(login=failure)
    with pytest.raises(FeishuError) as caught:
        chat.verify()
    assert "app-secret" not in "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert caught.value.__context__ is None
    assert server.requests == []


def test_an_error_names_the_request_and_the_code_of_feishu():
    chat, _ = connect(refused(230002))
    with pytest.raises(FeishuError, match="POST /im/v1/messages .*230002") as caught:
        chat.send("oc_group", "hi", key="k")
    assert caught.value.code == 230002


def test_a_redirect_is_not_followed():
    chat, server = connect("https://example.com/", ok(message_id="om_9"))
    with pytest.raises(FeishuError):
        chat.send("oc_group", "hi", key="k")
    assert len(server.requests) == 1


def test_a_token_that_feishu_no_longer_takes_is_renewed_once():
    expired = refused(99991663)
    chat, server = connect(expired, ok(message_id="om_9"), expired, expired)
    assert chat.send("oc_group", "hi", key="k") == "om_9"
    first, again = server.requests
    assert first.headers["Authorization"] == "Bearer t-secret-1"
    assert again.headers["Authorization"] == "Bearer t-secret-2"
    assert first.body == again.body
    with pytest.raises(FeishuError):
        chat.send("oc_group", "hi", key="k")
    assert len(server.requests) == 4


def test_the_token_is_kept_and_renewed_before_it_ends(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(feishu.time, "monotonic", lambda: now[0])
    chat, server = connect(*[ok(message_id="om_9")] * 3)
    for now[0], logins in ((1000.0, 1), (8100.0, 1), (8190.0, 2)):
        chat.send("oc_group", "hi", key="k")
        assert server.logins == logins


def test_threads_share_one_login(monkeypatch):
    chat, server = connect(*[{"code": 0, "bot": {"open_id": "ou_bot"}}] * 5)
    answer = server.send

    def slowly(request, **options):
        time.sleep(0.05)
        return answer(request, **options)

    monkeypatch.setattr(server, "send", slowly)
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda _: chat.verify(), range(5)))
    assert (server.logins, len(server.requests)) == (1, 5)


def test_a_login_stored_on_the_machine_does_not_replace_the_token(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("default login someone password something\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    server, http = Server({"code": 0, "bot": {"open_id": "ou_bot"}}), requests.Session()
    http.mount("https://", server)
    monkeypatch.setattr(feishu.requests, "Session", lambda: http)
    Feishu("cli_app", "app-secret", bot="ou_bot", tenant="ours").verify()
    assert server.requests[0].headers["Authorization"] == "Bearer t-secret-1"


# Looking things up

def test_message_reads_a_quoted_message():
    inner = item({"text": "inside"}, message_id="om_2", upper_message_id="om_1")
    chat, server = connect(ok(items=[item({"text": "@_user_1 port 8080"}, message_id="om/1")]),
                           ok(items=[inner, item({"content": "x"}, "merge_forward")]))
    assert chat.message("om/1").text == "port 8080"
    assert target(server.requests[0]) == ("GET", "/im/v1/messages/om%2F1", {})
    assert chat.message("om_1").text == "[forwarded chat]"


@pytest.mark.parametrize("answer", [
    ok(items=[item("This message was recalled", deleted=True)]),
    ok(items=[{"message_id": "om_1", "deleted": True}]),
    ok(items=[item({"text": "hi"}, sender={"tenant_key": "theirs"})]),
    ok(items=[]),
    refused(230110), refused(230050), requests.ReadTimeout("slow")])
def test_a_quoted_message_that_is_deleted_or_not_readable_gives_none(answer):
    chat, _ = connect(answer)
    assert chat.message("om_1") is None


def test_since_follows_the_pages_and_leaves_out_what_is_not_newer():
    def said(name, created, **fields):
        return item({"text": name}, message_id=name, create_time=created, **fields)

    chat, server = connect(
        ok(has_more=True, page_token="p2", items=[
            said("before", "1609073151000"), said("at", "1609073151345"), said("a", "1609073151346")]),
        ok(has_more=False, items=[
            said("gone", "1609073152000", deleted=True),
            item({"template": "x"}, "system", create_time="1609073152500"),
            said("b", "1609073153000")]))
    assert [message.text for message in chat.since("oc_group", 1609073151.345)] == ["a", "b"]
    first, second = server.requests
    query = {"container_id_type": "chat", "container_id": "oc_group", "start_time": "1609073151",
             "sort_type": "ByCreateTimeAsc", "page_size": "50"}
    assert target(first) == ("GET", "/im/v1/messages", query)
    assert target(second) == ("GET", "/im/v1/messages", {**query, "page_token": "p2"})


def page(content, count=50, more=True, **fields):
    return ok(has_more=more, page_token="next", items=[item({"text": content}, **fields)] * count)


def test_since_stops_at_500_messages_and_says_when_there_are_more(caplog):
    chat, _ = connect(*[page("hi")] * 9, page("hi", more=False))
    assert len(chat.since("oc_group", 0)) == 500
    assert caplog.text == ""
    chat, _ = connect(*[page("hi")] * 11)
    assert len(chat.since("oc_group", 0)) == 500
    assert "oc_group" in caplog.text and "500" in caplog.text


def test_since_finds_a_message_behind_500_that_are_not_ours():
    theirs = page("hi", sender={"tenant_key": "theirs"})
    chat, _ = connect(*[theirs] * 10, page("approve 7a", 1, more=False))
    assert [message.text for message in chat.since("oc_group", 0)] == ["approve 7a"]


def test_since_does_not_read_for_ever(caplog):
    chat, server = connect(*[page("hi", 0)] * 101)
    assert chat.since("oc_group", 0) == []
    assert len(server.requests) == 100
    assert "100 pages" in caplog.text


# Answers of a shape that Feishu does not document

def without(name):
    listed = item({"text": "quiet words"}, message_id="om_bad")
    del listed[name]
    return listed


@pytest.mark.parametrize("answer", [ok(items=None), ok(items=[without("chat_id")])],
                         ids=["no items", "item without chat_id"])
def test_message_takes_an_odd_answer_as_not_readable(answer, caplog):
    chat, _ = connect(answer)
    assert chat.message("om_bad") is None
    assert "om_bad" in caplog.text and "words" not in caplog.text


@pytest.mark.parametrize("answer", [{"code": 0, "data": None}, ok(items=[{"name": "Sam"}])],
                         ids=["no data", "member without member_id"])
def test_names_takes_an_odd_answer_as_not_readable(answer, caplog):
    chat, _ = connect(answer)
    assert chat.names("oc_group") == {}
    assert "oc_group" in caplog.text


@pytest.mark.parametrize("answer", [
    {"code": 0, "data": None}, ok(has_more=True, items=[item({"text": "hi"})]),
    ok(has_more=True, page_token="", items=[item({"text": "hi"})])],
    ids=["no data", "more without page_token", "more with an empty page_token"])
def test_since_raises_feishu_error_for_an_odd_answer(answer):
    chat, server = connect(answer)
    with pytest.raises(FeishuError):
        chat.since("oc_group", 0)
    assert len(server.requests) == 1


@pytest.mark.parametrize("bad", [
    without("chat_id"), without("msg_type"), without("create_time"),
    item({"text": "quiet words"}, message_id="om_bad", create_time="soon")],
    ids=["without chat_id", "without msg_type", "without create_time", "odd time"])
def test_since_logs_and_skips_an_item_it_cannot_parse(bad, caplog):
    good = [item({"text": name}, message_id=name) for name in ("a", "b")]
    chat, _ = connect(ok(items=[good[0], bad, None, good[1]]))
    assert [message.id for message in chat.since("oc_group", 0)] == ["a", "b"]
    assert "om_bad" in caplog.text and "words" not in caplog.text


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_an_id_that_would_lead_to_another_path_is_refused(value):
    chat, server = connect()
    assert chat.message(value) is None
    assert chat.names(value) == {}
    assert chat.react(value) is None
    assert chat.unreact("om_1", value) is None
    if value:                                         # an empty one means: quote nothing
        with pytest.raises(FeishuError):
            chat.send("oc_group", "hi", key="k", reply_to=value)
    assert server.requests == []


def test_a_changed_text_comes_without_its_paragraphs():
    """Only a text that was changed has them."""
    def text(content):
        return parse_item(item({"text": content}, updated=True, update_time="1609073160000"), bot="ou_bot", tenant="ours").text
    assert text("<p>stop</p>") == "stop" and text("<p>one line</p><p>the next</p>") == "one line\nthe next"
    assert text("a <p> in the middle") == "a <p> in the middle"


READ = parse_item(item({"text": "8080 is open"}), bot="ou_bot", tenant="ours")
CHANGED = {"updated": True, "update_time": "1609073160000"}


@pytest.mark.parametrize("answer, now", [
    (ok(items=[item({"text": "8080 is open"})]), READ),
    (ok(items=[item({"text": "<p>not yet</p>"}, **CHANGED)]), replace(READ, text="not yet", edited=True)),
    (ok(items=[item({"text": "8080 is open"}, deleted=True)]), None), (ok(items=[]), None),
    *[(refused(code), None) for code in (230011, 230019, 230050, 230110, 230111)],
    (refused(230002), READ), (refused(99991400), READ), (requests.ReadTimeout("slow"), READ), (ok(items=None), READ)],
    ids=lambda value: None)
def test_a_message_as_it_stands_now(answer, now):
    """Only a clear answer that it is gone counts as one. An outage takes back nothing."""
    chat, _ = connect(answer)
    assert chat.current(READ) == now


def test_since_without_messages_and_since_that_is_refused():
    chat, _ = connect(ok(has_more=False), refused(230002))
    assert chat.since("oc_group", 0) == []
    with pytest.raises(FeishuError):
        chat.since("oc_group", 0)


def test_names_are_read_from_all_pages_and_kept_ten_minutes(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(feishu.time, "monotonic", lambda: now[0])
    alex, sam = ({"member_id": f"ou_{name.lower()}", "name": name} for name in ("Alex", "Sam"))
    chat, server = connect(ok(has_more=True, page_token="p2", items=[alex]),
                           ok(has_more=False, items=[sam]), ok(has_more=False, items=[sam]))
    names = chat.names("oc/1")
    assert names == {"ou_alex": "Alex", "ou_sam": "Sam"}
    query = {"member_id_type": "open_id", "page_size": "100"}
    assert target(server.requests[0]) == ("GET", "/im/v1/chats/oc%2F1/members", query)
    assert target(server.requests[1])[2] == {**query, "page_token": "p2"}
    names.clear()
    now[0] += 599
    assert chat.names("oc/1") == {"ou_alex": "Alex", "ou_sam": "Sam"}
    now[0] += 2
    assert chat.names("oc/1") == {"ou_sam": "Sam"}


def test_names_that_cannot_be_read_are_empty_and_asked_for_again(caplog):
    sam = {"member_id": "ou_sam", "name": "Sam"}
    chat, _ = connect(refused(232011), ok(has_more=True, page_token="p2", items=[sam]),
                      requests.ConnectionError("gone"), ok(items=[sam]))
    assert chat.names("oc_group") == {}
    assert "232011" in caplog.text and "secret" not in caplog.text
    assert chat.names("oc_group") == {}
    assert chat.names("oc_group") == {"ou_sam": "Sam"}


def test_a_reaction_is_added_and_taken_away():
    chat, server = connect(ok(reaction_id="r/1"), ok())
    assert chat.react("om/1") == "r/1"
    assert chat.unreact("om/1", "r/1") is None
    added, removed = server.requests
    assert target(added) == ("POST", "/im/v1/messages/om%2F1/reactions", {})
    assert json.loads(added.body) == {"reaction_type": {"emoji_type": "Typing"}}
    assert target(removed) == ("DELETE", "/im/v1/messages/om%2F1/reactions/r%2F1", {})


@pytest.mark.parametrize("failure", [refused(231003), requests.ReadTimeout("slow"), b"", ok()])
def test_reactions_never_raise(failure):
    chat, server = connect(failure, refused(231003))
    assert chat.react("om_1") is None
    assert chat.unreact("om_1", "r1") is None
    assert chat.unreact("om_1", None) is None        # what a failed react() returned
    assert len(server.requests) == 2


# Listening

@pytest.mark.filterwarnings("ignore::DeprecationWarning:lark_oapi")          # from loading the SDK
def test_listen_passes_messages_on_and_survives_a_callback_that_raises(monkeypatch, caplog):
    import lark_oapi
    from lark_oapi.core.model import RawRequest

    started, answers, heard = [], [], []
    topic = {"thread_id": "omt_1", "root_id": "om_first", "parent_id": "om_first"}

    class Connection:
        """The SDK's connection without a network. The SDK's own dispatcher takes the events."""

        def __init__(self, app_id, app_secret, *, event_handler, log_level):
            started.append((app_id, app_secret, log_level))
            self.events = event_handler

        def start(self):
            for said in (event({"text": "@_user_1 first"}, message_id="om_first"),
                         event({"text": "theirs"}, sender={"tenant_key": "theirs"}),
                         event({"text": "odd"}, message_id="om_odd", message_type=None),
                         event({"text": "second"}, **topic)):
                request = RawRequest()
                request.body = json.dumps(said).encode()
                answers.append(self.events.do(request).status_code)

    def on_message(message):
        heard.append(message)
        if message.id == "om_first":
            raise ValueError("broken")

    monkeypatch.setattr(lark_oapi.ws, "Client", Connection)
    chat, _ = connect()
    chat.listen(on_message)

    assert [message.text for message in heard] == ["first", "second"]       # an error ends nothing
    assert heard[1] == parse_event(event({"text": "second"}, **topic), bot="ou_bot", tenant="ours")
    assert heard[1].parent is None                    # the SDK's object keeps the topic's ID
    # After an error Feishu sends the event again. For one that cannot be parsed that would not help.
    assert answers == [500, 200, 200, 200]
    assert "om_first" in caplog.text and "ValueError" in caplog.text
    assert "om_odd" in caplog.text
    # At a lower level the SDK logs the connection's address, and that is all it takes to connect.
    assert started == [("cli_app", "app-secret", lark_oapi.LogLevel.ERROR)]


def test_the_sdk_is_loaded_only_to_listen():
    code = "import sys, devagent.operate.feishu; sys.exit('lark_oapi' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_chats_are_read_from_all_pages():
    team, other = ({"chat_id": f"oc_{name}", "name": name, "tenant_key": "tenant_1", "external": False}
                   for name in ("team", "other"))
    chat, server = connect(ok(has_more=True, page_token="p2", items=[team]), ok(has_more=False, items=[other]))
    assert chat.chats() == [("oc_team", "team", "tenant_1"), ("oc_other", "other", "tenant_1")]
    assert target(server.requests[0]) == ("GET", "/im/v1/chats", {"page_size": "100"})
    assert target(server.requests[1])[2] == {"page_size": "100", "page_token": "p2"}


def test_a_chat_without_a_name_or_a_tenant_is_in_the_list():
    chat, _ = connect(ok(items=[{"chat_id": "oc_team"}]))
    assert chat.chats() == [("oc_team", "", "")]


@pytest.mark.parametrize("answer", [refused(99991672), {"code": 0, "data": None}, ok(items=[{"name": "words"}]),
                                    ok(items=["words"])], ids=["refused", "no data", "no chat_id", "no object"])
def test_chats_that_cannot_be_read_are_an_error(answer):
    chat, _ = connect(answer)
    with pytest.raises(FeishuError) as error:
        chat.chats()
    assert "words" not in str(error.value) and error.value.__context__ is None

"""Every text that leaves the service: the real store in a file, a chat that keeps what it was given."""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Event

import pytest

from devagent.operate.config import Person
from devagent.operate.feishu import FeishuError
from devagent.operate.outbox import LONGEST, Outbox, size
from devagent.operate.records import Message
from devagent.operate.store import Store


BOT, SAM = Person("ou_bot", "Helper"), Person("ou_sam", "Sam")


LATE = re.compile(r"\AWritten at \d\d:\d\d( on \d+ [A-Z][a-z]+)?, it could not go out earlier\.\n\n")


class Chat:
    """In place of `Feishu`. The next `failures` posts fail. `posts` has the texts without the line that says when a
    kept one was written, `sent` has them as they came."""

    def __init__(self):
        self.posts, self.sent, self.failures, self.count = [], [], 0, 0
        self.people = {"oc_group": {"ou_alex": "Alex", "ou_sam": "Sam"}, "oc_private": {"ou_sam": "Sam"}}

    def _refused(self, *args, **kwargs):
        raise FeishuError("Feishu refused POST /im/v1/messages with code 1", 1)

    def _post(self, chat_id, text, key, mention=(), reply_to=None):
        if self.failures:
            self.failures -= 1
            self._refused()
        self.posts.append((chat_id, text, list(mention), reply_to))
        self.count += 1
        return f"om_bot{self.count}"

    def send(self, chat_id, text, *, key, mention=(), reply_to=None):
        self.sent.append(text)
        return self._post(chat_id, LATE.sub("", text), key, mention, reply_to)

    def send_file(self, chat_id, name, data, *, key):
        return self._post(chat_id, (name, data), key)

    def names(self, chat_id):
        return self.people.get(chat_id, {})


@pytest.fixture
def path(tmp_path):
    return tmp_path / "operate.db"


@pytest.fixture
def store(path):
    with closing(Store(path)) as opened:
        yield opened


@pytest.fixture
def chat():
    return Chat()


@pytest.fixture
def pauses():
    return []


@pytest.fixture
def outbox(chat, store, pauses):
    return Outbox(chat, store, bot=BOT, approver=SAM, clock=lambda: 1000.0, sleep=pauses.append)


def test_a_key_sends_once_also_after_a_restart(outbox, chat, store, path):
    assert outbox.post("oc_group", "The port is 8080.", key="om_1:reply") == "om_bot1"
    assert outbox.post("oc_group", "The port is 8080, I think.", key="om_1:reply") == "om_bot1"
    with closing(Store(path)) as reopened:
        again = Outbox(chat, reopened, bot=BOT, approver=SAM)
        assert again.post("oc_group", "The port is 8080.", key="om_1:reply") == "om_bot1"
        assert again.file("oc_group", "7a.diff", b"+1", key="om_1:reply") == "om_bot1"
    assert chat.posts == [("oc_group", "The port is 8080.", [], None)]


def test_what_was_sent_is_part_of_the_conversation(outbox, chat, store):
    session = store.add_session("oc_group").id
    store.set("private_chat", "oc_private")
    outbox.post("oc_group", "Which address?", key="1", mention=["ou_alex"], reply_to="om_7", session=session)
    outbox.file("oc_group", "7a.diff", b"+1", key="2")
    outbox.post("oc_private", "Done.", key="3")
    assert chat.posts[0] == ("oc_group", "Which address?", [("ou_alex", "Alex")], "om_7")
    assert store.recent("oc_group") == [
        Message("om_bot1", "oc_group", "ou_bot", "Alex\nWhich address?", 1000.0, frozenset({"ou_alex"}),
                "om_7", from_bot=True),
        Message("om_bot2", "oc_group", "ou_bot", "[file: 7a.diff]", 1000.0, from_bot=True)]
    assert store.recent("oc_private")[0].private is True
    assert store.session_of_sent("om_bot1") == session
    assert store.is_ours("om_bot2") and store.session_of_sent("om_bot2") is None


def test_a_post_that_fails_twice_goes_out_once(outbox, chat, store, pauses):
    chat.failures = 2
    assert outbox.post("oc_group", "Done.", key="7a:report") == "om_bot1"
    assert len(chat.posts) == 1 and pauses == [1, 5]
    assert store.sent("7a:report") == "om_bot1"


def test_after_four_failures_the_post_is_given_up_and_can_be_tried_again(outbox, chat, store, pauses, caplog):
    chat.failures = 4
    assert outbox.post("oc_group", "Port 8080 is open.", key="7a:report") is None
    assert chat.posts == [] and pauses == [1, 5, 20]
    assert store.sent("7a:report") is None and store.recent("oc_group") == []
    assert "code 1" in caplog.text and "8080" not in caplog.text
    assert outbox.post("oc_group", "Port 8080 is open.", key="7a:report") == "om_bot1"


SECRET = "ghp_" + "a1B2" * 9


def anywhere(path, chat, caplog):
    """All that is left of a text: what was posted, what is in the log, what is in the database."""
    return str(chat.posts) + caplog.text + "".join(
        file.read_bytes().decode("latin-1") for file in path.parent.iterdir())


@pytest.mark.parametrize("private, told", [(None, "oc_group"), ("oc_private", "oc_private")])
def test_a_text_with_a_key_stays_here_and_the_approver_learns_the_kind(outbox, chat, store, path, caplog,
                                                                      private, told):
    caplog.set_level(logging.DEBUG)
    store.set("private_chat", private)
    for _ in range(2):              # whoever tries again does not make the approver read it twice
        assert outbox.post("oc_group", f"Use {SECRET} for it", key=f"7a message_group {SECRET}") is None
    [(chat_id, text, mention, _)] = chat.posts
    assert (chat_id, mention) == (told, [("ou_sam", "Sam")])
    assert "a GitHub token" in text
    assert SECRET not in anywhere(path, chat, caplog)


def test_a_file_whose_name_holds_a_key_stays_here_too(outbox, chat):
    assert outbox.file("oc_group", f"{SECRET}.diff", b"+1", key="1") is None
    assert SECRET not in str(chat.posts)


def test_a_key_that_markdown_shows_whole_stays_here_too(outbox, chat):
    assert outbox.post("oc_group", "Use " + SECRET.replace("_", "\\_"), key="1") is None
    assert "a GitHub token" in chat.posts[0][1]


def test_a_file_with_a_key_stays_here_too(outbox, chat, path, caplog):
    assert outbox.file("oc_group", "7a.diff", f"\xff\n+token = '{SECRET}'".encode("latin-1"), key="1") is None
    assert len(chat.posts) == 1 and "a GitHub token" in chat.posts[0][1]
    assert SECRET not in anywhere(path, chat, caplog)


@pytest.mark.parametrize("text, shown", [
    ("Wait for ou_alex: the address", "Wait for Alex: the address"),
    ("等ou_alex确认", "等Alex确认"),
    ("ou_bot asks ou_other, not ou_alex-2", "Helper asks someone, not someone"),
    ("you_alex stays", "you_alex stays"),
    ("ou_alex:\n````diff\n+who = ou_alex\n ```\n+who = ou_sam\n````\nou_sam",
     "Alex:\n````diff\n+who = ou_alex\n ```\n+who = ou_sam\n````\nSam"),
])
def test_people_are_named_but_code_stays_as_it_is(outbox, chat, store, text, shown):
    outbox.post("oc_group", text, key="1")
    assert chat.posts[0][1] == store.recent("oc_group")[0].text == outbox.named(text, "oc_group") == shown


def test_the_names_are_asked_for_once_for_a_message(outbox, chat):
    asked, names = [], chat.names
    chat.names = lambda chat_id: asked.append(chat_id) or names(chat_id)
    outbox.post("oc_group", "ou_alex, ou_sam and ou_kim", key="1", mention=["ou_alex", "ou_sam"])
    assert asked == ["oc_group"]
    outbox.post("oc_group", "Stopped.", key="2")        # nobody is named, so nothing can hold it up
    assert asked == ["oc_group"]


def test_a_long_run_of_backticks_does_not_hold_up_the_other_threads(outbox):
    start = time.monotonic()
    outbox.named("`" * 50_000 + "x" * 50_000, "oc_group")
    assert time.monotonic() - start < 1


def test_the_approver_has_a_name_when_the_chat_does_not_tell_it(outbox, chat):
    chat.people = {}
    assert [outbox.name(person, "oc_group") for person in ("ou_sam", "ou_bot", "ou_alex")] == [
        "Sam", "Helper", "someone"]


def test_two_threads_with_one_key_post_once(outbox, chat):
    first, go_on, send = Event(), Event(), chat.send

    def slow(*args, **kwargs):
        first.set()
        go_on.wait(5)
        return send(*args, **kwargs)

    chat.send = slow
    with ThreadPoolExecutor() as threads:
        one = threads.submit(outbox.post, "oc_group", "Plan 7a", key="7a")
        assert first.wait(5)
        two = threads.submit(outbox.post, "oc_group", "Plan 7a", key="7a")
        with pytest.raises(TimeoutError):
            two.result(0.1)
        go_on.set()
        assert one.result(5) == two.result(5) == "om_bot1"
    assert len(chat.posts) == 1


# what could not go out

NO_ANSWER, NOT_IN_THE_GROUP, TOO_LONG, UNKNOWN = None, 230002, 230025, 5


@pytest.fixture
def broken(chat):
    """Chat -> the number with which Feishu refuses a post there, None when it does not answer."""
    codes, send, chat.tries = {}, chat._post, []

    def post(chat_id, text, *args):
        chat.tries.append(text)
        if chat_id in codes:
            raise FeishuError("Feishu refused it", codes[chat_id])
        return send(chat_id, text, *args)

    chat._post = post
    return codes


def texts(chat):
    return [text for _, text, *_ in chat.posts]


@pytest.mark.parametrize("restart", [False, True])
def test_an_answer_that_could_not_go_out_goes_out_once_later(outbox, chat, store, broken, restart):
    broken["oc_group"] = NO_ANSWER
    session = store.add_session("oc_group").id
    assert outbox.post("oc_group", "ou_alex: 80", key="1", mention=["ou_alex"], reply_to="om_7", session=session, keep=True) is None
    outbox.again()
    assert outbox.kept("1") and chat.posts == [] and store.recent("oc_group") == []
    if restart:
        outbox = Outbox(chat, store, bot=BOT, approver=SAM, clock=lambda: 1060.0)
    broken.clear()
    for _ in range(3):
        outbox.again()
    assert chat.posts == [("oc_group", "Alex: 80", [("ou_alex", "Alex")], "om_7")] and not outbox.kept("1")
    assert store.session_of_sent("om_bot1") == session and outbox.post("oc_group", "80", key="1", keep=True) == "om_bot1"


def test_the_same_answer_again_is_kept_once_and_can_go_out_at_once(outbox, chat, store, broken):
    """Its message is handled again after a restart."""
    broken["oc_group"] = NO_ANSWER
    for _ in range(2):
        outbox.post("oc_group", "80", key="1", keep=True)
    assert len(store.get("unsent")) == 1
    broken.clear()
    assert outbox.post("oc_group", "80", key="1", keep=True) == "om_bot1" and not outbox.kept("1")
    outbox.again()
    assert texts(chat) == ["80"]


def test_a_chat_that_is_down_holds_up_no_other_and_keeps_its_order(outbox, chat, broken):
    broken["oc_group"] = NO_ANSWER
    for key, chat_id in [("1", "oc_group"), ("2", "oc_private"), ("3", "oc_group")]:
        outbox.post(chat_id, key, key=key, keep=True)
    chat.tries.clear()
    outbox.again()
    assert texts(chat) == ["2"] and chat.tries == ["1"]         # the second one there would fail as well
    broken.clear()
    assert outbox.post("oc_group", "4", key="4", keep=True) is None and outbox.kept("4")      # behind the others
    outbox.again()
    assert texts(chat) == ["2", "1", "3", "4"]


@pytest.mark.parametrize("code", [NOT_IN_THE_GROUP, 230018, 230022, TOO_LONG, 230028, 232009])
def test_what_is_refused_for_good_is_not_kept(outbox, chat, broken, pauses, caplog, code):
    broken["oc_group"] = code
    assert outbox.post("oc_group", "1", key="1", keep=True) is None
    assert not outbox.kept("1") and chat.tries == ["1"] and pauses == []
    broken["oc_group"] = NO_ANSWER
    outbox.post("oc_group", "2", key="2", keep=True)
    broken["oc_group"] = code
    outbox.again()
    assert not outbox.kept("2") and chat.posts == [] and "Message 2 is given up" in caplog.text


@pytest.mark.parametrize("code", [NO_ANSWER, 230020])             # 230020: too many messages at the moment
def test_a_chat_that_takes_nothing_now_keeps_its_order(outbox, chat, broken, code):
    broken["oc_group"] = code
    for key in ("1", "2"):
        outbox.post("oc_group", key, key=key, keep=True)
    chat.tries.clear()
    outbox.again()
    assert chat.tries == ["1"] and outbox.kept("1") and outbox.kept("2")


@pytest.mark.parametrize("code", [UNKNOWN, 230035])               # 230035: muted, which can pass
def test_a_text_that_may_go_out_later_is_kept_and_holds_up_nothing(outbox, chat, broken, code):
    broken["oc_group"] = code
    for key in ("1", "2"):
        outbox.post("oc_group", key, key=key, keep=True)
    chat.tries.clear()
    outbox.again()
    assert chat.tries == ["1", "2"] and outbox.kept("1") and outbox.kept("2")


def test_since_when_the_oldest_text_waits(outbox, broken):
    assert outbox.waiting() is None
    broken["oc_group"] = NO_ANSWER
    for key, now in [("1", 1000.0), ("2", 1300.0)]:
        outbox._clock = lambda now=now: now
        outbox.post("oc_group", key, key=key, keep=True)
    assert outbox.waiting() == 1000.0
    broken.clear()
    outbox.again()
    assert outbox.waiting() is None


def test_a_text_that_is_refused_with_a_number_is_no_silence_of_the_chat(outbox, broken):
    broken["oc_group"] = 230001                             # a wrong parameter, all others go out
    outbox.post("oc_group", "1", key="1", keep=True)
    assert outbox.kept("1") and outbox.waiting() is None
    for code, since in [(NO_ANSWER, 1000.0), (230001, None)]:
        broken["oc_group"] = code
        outbox.again()
        assert outbox.waiting() == since


@pytest.mark.parametrize("hours, shown", [(1, "12:00"), (24, "12:00 on 5 January")])
def test_a_kept_text_says_when_it_was_written(outbox, broken, chat, hours, shown):
    """What it says may be over by now, and it can be the longest that one post holds."""
    noon = datetime(2027, 1, 5, 12).timestamp()
    longest = "x" * (LONGEST - size(""))
    assert outbox.fits(longest) and not outbox.fits(longest + "x")
    outbox._clock, broken["oc_group"] = lambda: noon, NO_ANSWER
    outbox.post("oc_group", longest, key="1", keep=True)
    broken.clear()
    outbox._clock = lambda: noon + hours * 3600
    outbox.again()
    text = chat.sent[-1]
    assert text == f"Written at {shown}, it could not go out earlier.\n\n{longest}"
    assert size(text) < 30_000                              # what Feishu takes


def test_a_kept_text_can_be_taken_back(outbox, broken, chat):
    broken["oc_group"] = NO_ANSWER
    for key in ("1", "2"):
        outbox.post("oc_group", key, key=key, keep=True)
    outbox.forget("1")
    broken.clear()
    outbox.again()
    assert [text for _, text, *_ in chat.posts] == ["2"] and not outbox.kept("1")


HERE = "An answer could not be posted here, please ask again."
THERE = ("oc_private", "An answer could not be posted in the chat it belongs to.", [("ou_sam", "Sam")], None)


def waits_for_a_day(outbox, broken, *chats):
    """An answer to Alex is kept, and more than a day goes by."""
    broken |= dict.fromkeys(chats or ["oc_group"], NO_ANSWER)
    outbox.post("oc_group", "Port 8080", key="om_1:reply", mention=["ou_alex"], reply_to="om_1", keep=True)
    outbox._clock = lambda: 1000.0 + 24 * 3600 + 1


def test_after_a_day_a_text_gets_one_more_try(outbox, chat, broken):
    """The service can have been off for that long."""
    waits_for_a_day(outbox, broken)
    broken.clear()
    outbox.again()
    outbox.again()
    assert texts(chat) == ["Port 8080"] and not outbox.kept("om_1:reply")


@pytest.mark.parametrize("private", ["oc_private", None])
def test_after_a_day_a_text_is_given_up_and_somebody_hears_it(outbox, chat, store, broken, caplog, private):
    store.set("private_chat", private)
    waits_for_a_day(outbox, broken)
    outbox.again()
    assert chat.posts == [] and not outbox.kept("om_1:reply")
    assert "om_1:reply" in caplog.text and "8080" not in caplog.text
    if not private:
        broken.clear()
    for _ in range(3):
        outbox.again()
    assert chat.posts == [THERE if private else ("oc_group", HERE, [("ou_alex", "Alex")], "om_1")]


def test_when_nothing_answered_for_a_day_the_approver_hears_it_after_that(outbox, chat, store, broken):
    store.set("private_chat", "oc_private")
    waits_for_a_day(outbox, broken, "oc_group", "oc_private")
    outbox.again()
    outbox = Outbox(chat, store, bot=BOT, approver=SAM, clock=outbox._clock)
    outbox.again()
    assert chat.posts == []
    broken.clear()
    for _ in range(3):
        outbox.again()
    assert chat.posts == [THERE]


def test_the_line_about_an_answer_has_no_line_of_its_own(outbox, broken):
    waits_for_a_day(outbox, broken)
    for days in (1, 2, 3, 4):
        outbox._clock = lambda days=days: 1000.0 + days * (24 * 3600 + 1)
        outbox.again()
    assert outbox.waiting() is None


def test_a_kept_text_that_is_refused_for_good_is_told_in_its_chat(outbox, chat, broken):
    waits_for_a_day(outbox, broken)
    outbox._clock = lambda: 1060.0
    broken.clear()
    post = chat._post
    chat._post = lambda chat_id, text, *args: chat._refused() if "8080" in text else post(chat_id, text, *args)
    chat._refused = lambda: (_ for _ in ()).throw(FeishuError("not allowed", 230022))
    for _ in range(3):
        outbox.again()
    assert chat.posts == [("oc_group", HERE, [("ou_alex", "Alex")], "om_1")] and outbox.waiting() is None


def test_two_calls_at_the_same_time_send_once(outbox, chat, broken):
    broken["oc_group"] = NO_ANSWER
    outbox.post("oc_group", "1", key="1", keep=True)
    broken.clear()
    first, go_on, post = Event(), Event(), chat._post
    chat._post = lambda *args: (first.set(), go_on.wait(5), post(*args))[2]
    with ThreadPoolExecutor() as threads:
        one = threads.submit(outbox.again)
        assert first.wait(5)
        threads.submit(outbox.again).result(1)          # does not wait for the first one
        go_on.set()
        one.result(5)
    assert texts(chat) == ["1"]


def test_a_post_that_cannot_be_noted_still_gives_its_message(outbox, store, monkeypatch, caplog):
    """It is out. An error would say the opposite, and somebody would do the work before it again."""
    with monkeypatch.context() as patch:
        patch.setattr(store, "mark_sent", lambda *args: 1 / 0)
        assert outbox.post("oc_group", "Port 80", key="1", keep=True) == "om_bot1"
    assert "ZeroDivisionError" in caplog.text and "Port 80" not in caplog.text and not outbox.kept("1")


def test_only_what_should_be_is_kept(outbox, broken):
    broken["oc_group"] = NO_ANSWER
    outbox.post("oc_group", "Plan 7a", key="7a")
    outbox.post("oc_group", f"Use {SECRET}", key="2", keep=True)
    assert not outbox.kept("7a") and not outbox.kept("2")


def test_a_text_fits_by_the_size_that_feishu_counts(outbox):
    assert outbox.fits("a" * 20_000) and not outbox.fits("a" * 30_000)
    assert outbox.fits("\u5b57" * 4_000) and not outbox.fits("\u5b57" * 5_000)

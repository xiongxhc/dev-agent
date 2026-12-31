"""Which messages are not finished, and what a poll finds that the listener did not bring."""

import sqlite3
from contextlib import closing
from datetime import timezone

import pytest

from devagent.operate.feishu import FeishuError
from devagent.operate.inbox import Inbox
from devagent.operate.records import Message
from devagent.operate.speak import Decision
from devagent.operate.store import Store

ALEX, KIM, TEAM = "ou_alex", "ou_kim", "oc_team"
DAY = 86400
ASK = Decision("ask", "mentions the bot")


class Bench:
    """An inbox on one database, a chat with everything that was said, and `take` as the service has it."""

    def __init__(self, path):
        self.path, self.now, self.said, self.taken, self.asked = path, 100 * DAY, [], [], []
        self.refused, self.kept, self.posts, self.offline = set(), set(), [], False
        self.start()

    def start(self):
        self.store = Store(self.path, lambda: self.now)
        self.inbox = Inbox(self.store, self, lambda: self.now, kept=lambda key: key in self.kept)

    def restart(self):
        self.store.close()
        self.start()

    def write(self, ago=0.0, sender=ALEX, **fields):
        message = Message(f"om_{len(self.said) + 1}", TEAM, sender, "hello", self.now - ago, **fields)
        self.said = sorted([*self.said, message], key=lambda each: each.created)
        return message

    def since(self, chat_id, after):
        self.asked.append(self.now - after)
        if self.refused:
            raise self.refused.pop()
        return [each for each in self.said if each.created > after][:500]

    def take(self, message):
        if self.store.add_message(message):
            self.taken.append(message.id)

    def read(self):
        self.now += 120
        self.taken.clear()
        self.inbox.read(TEAM, self.take, self.decide)
        self.inbox.tell_gap(TEAM, self.post, timezone.utc)
        return list(self.taken)

    def decide(self, message):
        return Decision("ask" if message.mentions else "ignore", "")

    def post(self, chat_id, text, *, key):
        if self.offline:
            return None
        self.posts.append((key, text))
        return "om_bot"


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path / "operate.db")
    with closing(bench.store):
        yield bench


def test_a_chat_that_was_never_read_is_background(bench):
    old = [bench.write(ago) for ago in (8 * DAY, 6 * DAY, 60)]
    bench.now += 1
    new = bench.write()                                     # written while the first poll is on its way
    assert bench.read() == [new.id]
    assert [bench.store.message(each.id) is not None for each in old] == [False, True, True]
    bench.restart()
    later = bench.write()
    assert bench.read() == [later.id]


def test_a_message_lost_in_a_gap_is_found_although_a_newer_one_came(bench):
    bench.read()
    lost, newer = bench.write(ago=30), bench.write()
    bench.take(newer)                                       # the listener
    bench.refused = {FeishuError("Feishu refused GET /im/v1/messages with code 1")}
    with pytest.raises(FeishuError):
        bench.read()
    assert bench.read() == [lost.id]


def left_alone(bench, message):
    kept = bench.store.message(message.id)
    return kept is not None and message.id not in bench.taken


def test_after_a_long_time_only_the_last_day_is_acted_on(bench, caplog):
    bench.write(ago=3 * DAY)                                 # long before the bot goes away
    bench.read()
    bench.now += 3 * DAY
    asked, talk = bench.write(ago=2 * DAY, mentions={"ou_bot"}), bench.write(ago=2 * DAY)
    new = bench.write(ago=DAY / 2)
    assert bench.read() == [new.id]
    assert left_alone(bench, asked) and left_alone(bench, talk)
    [(_, line)] = bench.posts
    assert "from 11 Apr 00:02 to 14 Apr 00:04" in line and "write it again" in line
    assert "2 messages" in caplog.text
    assert bench.read() == [] and len(bench.posts) == 1


@pytest.mark.parametrize("asked", [{"tasks": (1,)}, {"asked": True}], ids=["by a task", "by another program"])
def test_an_old_message_that_can_be_an_answer_counts(bench, asked):
    bench.read()
    bench.now += 3 * DAY
    answer, talk = (bench.write(ago=2.5 * DAY, sender=sender) for sender in (KIM, ALEX))
    bench.decide = lambda m: Decision("answer", "", **asked) if m.sender == KIM else Decision("followup", "")
    assert bench.read() == [answer.id] and left_alone(bench, talk)


def test_a_gap_right_at_the_first_start_has_a_beginning_too(bench):
    bench.refused.add(FeishuError("no answer"))
    with pytest.raises(FeishuError):
        bench.read()
    bench.now += 3 * DAY
    bench.write(ago=2 * DAY, mentions={"ou_bot"})
    assert bench.read() == []
    assert "from 11 Apr 00:00 to 14 Apr 00:04" in bench.posts[0][1]


def test_small_talk_that_is_left_alone_is_not_worth_a_line(bench):
    bench.read()
    bench.now += 3 * DAY
    bench.write(ago=2 * DAY)
    assert bench.read() == [] and bench.posts == []


def test_a_poll_goes_back_a_week_at_most(bench):
    bench.read()
    bench.now += 30 * DAY
    bench.read()
    assert bench.asked[-1] == 7 * DAY


def test_the_line_about_a_gap_goes_out_once_even_when_it_has_to_be_tried_again(bench):
    bench.read()
    bench.now += 3 * DAY
    bench.write(ago=2 * DAY, mentions={"ou_bot"})
    bench.offline = True
    bench.read()
    bench.offline = False
    bench.restart()
    bench.read()
    bench.read()
    assert len(bench.posts) == 1


def test_more_than_one_answer_can_hold(bench):
    bench.read()
    bench.now += 1000
    wrote = [bench.write(ago=700 - number).id for number in range(700)]
    bench.now += 1
    assert bench.read() == wrote


def test_the_mark_stays_before_a_message_that_cannot_be_saved(bench):
    bench.read()
    bench.now += 4000                      # further apart than what every poll reads again
    first, second, third = (bench.write(ago) for ago in (3000, 2000, 1000))

    def take(message):
        if message.id == second.id:
            raise sqlite3.OperationalError("database or disk is full")
        bench.take(message)

    with pytest.raises(sqlite3.OperationalError):
        bench.inbox.read(TEAM, take, bench.decide)
    bench.now += 3600
    assert bench.read() == [second.id, third.id]


def test_a_dead_connection_shows_in_a_message_that_never_came(bench, caplog):
    bench.read()
    assert not bench.inbox.dead
    lost = bench.write()
    assert bench.read() == [lost.id] and lost.id in bench.inbox.dead
    bench.write()
    bench.read()
    assert caplog.text.count("never came") == 1            # said once, not for every message


@pytest.mark.parametrize("reason", ["it is new", "a newer one came", "a bot wrote it", "the listener brought it",
                                    "nobody listened yet"])
def test_a_connection_that_can_be_alive(bench, reason):
    if reason != "nobody listened yet":
        bench.read()
    message = bench.write(ago=-90 if reason == "it is new" else -30, from_bot=reason == "a bot wrote it")
    if reason == "a newer one came":
        bench.inbox.heard(bench.write(ago=-31))
    if reason == "the listener brought it":
        bench.take(message)
    bench.read()
    assert bench.store.message(message.id) and not bench.inbox.dead


def test_a_message_that_shows_up_after_a_newer_one_is_found(bench):
    bench.read()
    newer = bench.write()
    assert bench.read() == [newer.id]
    late = bench.write(ago=125)
    assert late.created < newer.created and bench.read() == [late.id]


def test_a_message_is_finished_when_its_answer_only_waits_for_the_chat(bench):
    first, second = bench.write(), bench.write()
    for message in (first, second):
        bench.inbox.begin(message, ASK)
        bench.store.add_message(message)
    bench.kept = {f"{first.id}:answer"}
    assert bench.inbox.unfinished() == [(second, ASK)]


def test_a_connection_that_brings_newer_messages_again_is_not_dead(bench):
    bench.read()
    before, lost = bench.write(ago=1), bench.write()
    bench.take(before)                                      # the listener brought it
    bench.read()
    assert lost.id in bench.inbox.dead
    bench.inbox.heard(before)                               # Feishu sends an older one again
    assert bench.inbox.dead
    bench.inbox.heard(bench.write())
    bench.now += 7200
    assert not bench.inbox.dead and not bench.inbox.give_up()


# work that failed

def failed(bench, *messages):
    """Work on these messages began and failed. The minutes until they come back."""
    bench.inbox.at_work(messages)
    assert bench.inbox.later(messages, 0, [], None)
    begun = bench.now
    while not (due := bench.inbox.due(0, str, bool)):
        bench.now += 60
    assert due == [(message, ASK) for message in messages] and bench.inbox.due(0, str, bool) == []
    return (bench.now - begun) / 60


def noted(bench, count):
    messages = [bench.write() for _ in range(count)]
    for message in messages:
        bench.inbox.begin(message, ASK)
        bench.store.add_message(message)
    return messages


def test_what_failed_comes_back_after_5_15_and_60_minutes_and_then_every_hour(bench):
    first, second = noted(bench, 2)
    assert [failed(bench, first, second) for _ in range(5)] == [5, 15, 60, 60, 60]
    third, = noted(bench, 1)                                # it joins the others and does not begin again at 5
    assert failed(bench, first, second, third) == 60
    bench.inbox.end([first, second, third])
    assert bench.inbox.due(0, str, bool) == bench.inbox.unfinished() == []


def test_what_nobody_could_judge_comes_back_in_the_batches_that_it_had(bench):
    """Each of them is a call of its own, and while the model is away one is enough for each try."""
    first, second, third = noted(bench, 3)
    for batch in ([first, second], [third]):
        bench.now += 1
        bench.inbox.at_work(batch)
        bench.inbox.later(batch, 0, [], None)
    bench.now += 300
    assert bench.inbox.due(0, str, bool) == [(first, ASK), (second, ASK)]
    bench.inbox.at_work([first, second])
    bench.inbox.later([first, second], 0, [], None)
    bench.now += 900
    assert bench.inbox.due(0, str, bool) == [(third, ASK)]


def test_only_what_nobody_could_judge_comes_sooner_when_other_checks_go_through(bench):
    judged, unread = bench.write(ago=20), bench.write(ago=10)
    for m, meant in ((judged, ("other", None)), (judged, ("other", None)), (unread, ())):
        bench.store.add_message(m)
        bench.inbox.begin(m, ASK) if m.id not in bench.inbox._open else None
        assert bench.inbox.later([m], 0.0, [], None, meant)
        bench.now += 1
    bench.now += 300
    assert bench.inbox.due(0.0, lambda task: "", lambda task: False) == []
    assert bench.inbox.due(0.0, lambda task: "", lambda task: False, checked=bench.now - 303) == []
    [(m, _)] = bench.inbox.due(0.0, lambda task: "", lambda task: False, checked=bench.now)
    assert m.id == unread.id


def test_the_checks_that_failed_do_not_count_for_the_work(bench):
    m, = noted(bench, 1)
    for _ in range(5):                                      # beside others that go through
        assert bench.inbox.later([m], bench.now + 1, [], None)
        bench.now += 2
    bench.inbox.judged([m], ("answer", 1))
    assert [bench.inbox.later([m], bench.now + number, [], 1, ("other", 1)) for number in (1, 1, 1)] == [True, True, False]


def test_a_restart_keeps_what_a_message_can_answer(bench):
    message, = bench.write(),
    asked = Decision("answer", "a question", (3,), asked=True)
    bench.inbox.begin(message, asked)
    bench.store.add_message(message)
    bench.restart()
    assert bench.inbox.unfinished() == [(message, asked)]


def test_a_restart_does_not_try_again_before_its_time(bench):
    waits, begun = noted(bench, 2)
    bench.inbox.later([waits], 0, [], None)
    bench.restart()
    assert bench.inbox.unfinished() == [(begun, ASK)] and bench.inbox.due(0, str, bool) == []
    bench.now += 300
    assert bench.inbox.due(0, str, bool) == [(waits, ASK)]
    bench.restart()                                         # it died right after it had taken them
    assert bench.inbox.unfinished() == [(waits, ASK), (begun, ASK)]


def test_a_plan_from_other_work_of_the_same_person_does_not_end_what_failed(bench):
    message, = noted(bench, 1)
    bench.inbox.at_work([message])
    bench.inbox.later([message], 0, [], None)
    task = bench.store.add_task("Publish a port", who="Helper", asked_by=ALEX, chat_id="oc_other", message_id="",
                                by=ALEX).number
    bench.store.add_plan(task, asked_by=ALEX, operations=[], files={}, base="c0")
    bench.now += 300
    assert bench.inbox.due(0, str, bool) == [(message, ASK)]

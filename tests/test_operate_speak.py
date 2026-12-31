"""What the bot reacts to. A wrong yes here makes it talk when nobody asked it."""

import sys
import threading
from dataclasses import replace

import pytest

from devagent.operate.records import Message
from devagent.operate.speak import Decision, Pause, View, decide

BOT, SAM, ALEX = "ou_bot", "ou_sam", "ou_alex"             # Sam is the approver
NOW = 1_800_000_000.0

# facts about a message or its chat, joined with |
AT_BOT, AT_SAM, AT_ALEX = ({"mentions": frozenset({who})} for who in (BOT, SAM, ALEX))
AT_BOT_AND_ALEX = {"mentions": frozenset({BOT, ALEX})}
REPLY = {"parent_is_bot": True}
PRIVATE = {"private": True}
WAITED_FOR = {"waiting": {ALEX: (7, 9)}}
ASKED = {"asked": True}                                    # by another program, through the bot's account
ANSWERED = {"answered": {ALEX: NOW - 60}}
QUIET = {"quiet_until": NOW + 1}


def decision(text, sender=ALEX, facts={}, is_filter=lambda text: text == "tasks", **settings):
    on_message = ("mentions", "private", "from_bot", "edited")
    said = {key: facts[key] for key in facts if key in on_message}
    known = {key: facts[key] for key in facts if key not in on_message}
    view = {"bot": BOT, "approver": SAM, "enabled": True, "parent_is_bot": False, "waiting": {},
            "answered": {}}
    return decide(Message("om_1", "oc_team", sender, text, NOW, **said), View(**view | known),
                  is_filter=is_filter, **settings)


@pytest.mark.parametrize("text, sender, facts, kind", [
    # 1. not enabled, a bot, private but not from the approver
    ("stop", SAM, AT_BOT | {"enabled": False}, "ignore"),
    ("stop", SAM, AT_BOT | {"from_bot": True}, "ignore"),
    ("is the page up?", ALEX, PRIVATE | REPLY | WAITED_FOR, "ignore"),
    ("is the page up?", SAM, PRIVATE | {"enabled": False}, "ask"),      # not a group
    # 2. stop
    ("stop", SAM, {}, "stop"),
    ("停 7", SAM, {"waiting": {SAM: (7,)}}, "stop"),
    ("stop", SAM, {"edited": True}, "stop"),
    ("stop", ALEX, AT_BOT, "stop"),
    ("stop", ALEX, {}, "ignore"),
    # 3. approve, reject, resume
    ("approve 7a", SAM, {"waiting": {SAM: (7,)}}, "approval"),
    ("不同意7a", SAM, {}, "approval"),
    ("approve", SAM, REPLY, "approval"),
    ("approve", SAM, {}, "ignore"),
    ("同意 2", SAM, {}, "ignore"),                                      # an option, not a plan
    ("approve 7", SAM, AT_BOT, "approval"),
    ("approve 7a", ALEX, REPLY, "approval"),
    ("approve 7a", ALEX, {}, "ignore"),
    ("继续", SAM, AT_BOT, "resume"),
    ("继续", SAM, {}, "ignore"),
    # 4. the task list
    ("tasks", ALEX, AT_BOT | WAITED_FOR, "tasks"),
    ("tasks", SAM, PRIVATE, "tasks"),
    ("tasks", ALEX, {}, "ignore"),
    # 5. quiet
    ("quiet", ALEX, AT_BOT | WAITED_FOR, "quiet"),
    ("Be quiet!", ALEX, REPLY, "quiet"),
    ("安静", ALEX, AT_BOT, "quiet"),
    ("别说话。", ALEX, AT_BOT, "quiet"),
    ("不用回复", ALEX, AT_BOT, "quiet"),
    ("quiet", ALEX, {}, "ignore"),
    ("is it quiet?", ALEX, AT_BOT, "ask"),
    # as a reply of somebody who was asked, both can be the answer: "is the move done?", "shall I write to them?"
    *[(text, ALEX, REPLY | question, "ask") for text in ("tasks", "不用回复") for question in (WAITED_FOR, ASKED)],
    *[(text, SAM, PRIVATE | REPLY | {"waiting": {SAM: (7,)}}, "ask") for text in ("tasks", "不用回复")],
    *[(text, ALEX, REPLY | AT_BOT | WAITED_FOR, kind) for text, kind in (("tasks", "tasks"), ("不用回复", "quiet"))],
    # 6. addressed
    ("is the page up?", ALEX, AT_BOT | QUIET, "ask"),
    ("is the page up?", ALEX, REPLY | WAITED_FOR, "ask"),
    ("is the page up?", ALEX, REPLY | AT_SAM, "ignore"),               # said to Sam
    # 7. it waits for the sender
    ("it is port 8080", ALEX, WAITED_FOR | ANSWERED, "answer"),
    ("it is port 8080", ALEX, WAITED_FOR | AT_SAM | QUIET, "answer"),
    ("it is port 8080", ALEX, {"waiting": {SAM: (7,), ALEX: ()}}, "ignore"),
    *[("it is port 8080", ALEX, ASKED | more, "answer") for more in (
        {}, ANSWERED, QUIET | ANSWERED, AT_SAM, REPLY | AT_SAM)],
    ("it is port 8080", ALEX, ASKED | REPLY, "ask"),
    ("it is port 8080", ALEX, ASKED | {"from_bot": True}, "ignore"),
    ("stop", ALEX, ASKED, "answer"),                                   # and as a reply it is for the service to decide
    # 8. for someone else
    ("can you look?", ALEX, AT_SAM | ANSWERED, "ignore"),
    # 9. just answered
    ("and the logs?", ALEX, {"answered": {ALEX: NOW - 299}}, "followup"),
    ("and the logs?", ALEX, {"answered": {ALEX: NOW - 300}}, "followup"),
    ("and the logs?", ALEX, {"answered": {ALEX: NOW - 301}}, "ignore"),
    ("and the logs?", SAM, ANSWERED, "ignore"),
    ("and the logs?", ALEX, ANSWERED | QUIET, "ignore"),
    ("and the logs?", ALEX, ANSWERED | {"quiet_until": NOW}, "followup"),
])
def test_first_rule_that_fits(text, sender, facts, kind):
    found = decision(text, sender, facts)
    assert found.kind == kind and found.reason


@pytest.mark.parametrize("text, facts, kind, tasks", [
    ("it is port 8080", AT_BOT | {"waiting": {ALEX: (7,)}}, "ask", (7,)),      # maybe the answer
    ("it is port 8080", AT_BOT | {"waiting": {SAM: (7,)}}, "ask", ()),
    ("it is port 8080", AT_BOT, "ask", ()),
    ("it is port 8080", WAITED_FOR, "answer", (7, 9)),
    ("同意", REPLY | {"waiting": {ALEX: (7,)}}, "approval", (7,)),             # yes to its question
    ("继续", REPLY | {"waiting": {ALEX: (7,)}}, "resume", (7,)),
    ("tasks", AT_BOT | WAITED_FOR, "tasks", (7, 9)),
    ("stop", AT_BOT | WAITED_FOR, "stop", (7, 9)),
    ("quiet", AT_BOT | WAITED_FOR, "quiet", ()),
])
def test_names_the_tasks_that_wait_for_the_sender(text, facts, kind, tasks):
    found = decision(text, ALEX, facts)
    assert (found.kind, found.tasks) == (kind, tasks)


@pytest.mark.parametrize("text", ["it is port 8080", "同意", "继续", "停", "tasks"])
@pytest.mark.parametrize("facts", [{}, REPLY, AT_BOT])
def test_whatever_can_be_an_answer_says_so(text, facts):
    """What says so is never left out, however old it is, and is judged before anything is made of it."""
    assert not decision(text, ALEX, facts).awaited
    for question in (ASKED, WAITED_FOR, ASKED | WAITED_FOR):
        found = decision(text, ALEX, facts | question)
        assert found.awaited and (found.asked, found.tasks) == ("asked" in question, (7, 9) * ("waiting" in question))


def test_the_time_for_a_follow_up_can_be_set():
    facts = {"answered": {ALEX: NOW - 61}}
    assert decision("and the logs?", ALEX, facts, followup_seconds=60).kind == "ignore"


@pytest.mark.parametrize("facts, kind", [(AT_ALEX, "ignore"), (AT_BOT_AND_ALEX, "ask")])
@pytest.mark.parametrize("name", ["stop", "approve 7a", "继续", "安静"])
def test_a_shown_name_is_no_command(name, facts, kind):
    """A mention is in the text as the person's shown name, and that can read like a command."""
    assert decision(name, SAM, facts).kind == kind


ORDINARY = """\
the page is slow today
did anyone see the new numbers?
I approve of the new logo
please stop by my desk later
lunch at twelve?
ok
yes
thanks!
the tasks for this week are clear
quiet day today
can we continue tomorrow?
let's resume after the break
do not approve it yet
the stop button is red now
I will reject the offer
好的
同意，明天再说
不同意见都可以提
停车场满了
继续吧
先停一下，我去开会
任务太多了
安静的会议室在三楼
不用回复我的邮件了
批准了吗？
收到
我看一下
下午三点开会
谁有端口列表？
端口 8080 是谁在用？
""".splitlines()


@pytest.mark.parametrize("sender", [SAM, ALEX])
def test_thirty_ordinary_messages(sender):
    found = [decision(text, sender, is_filter=lambda text: True) for text in ORDINARY]
    assert [d.kind for d in found] == ["ignore"] * 30
    assert all(d.reason for d in found)


ASK, FOLLOWUP, IGNORE = (Decision(kind, f"why {kind}") for kind in ("ask", "followup", "ignore"))
ANSWER = Decision("answer", "why answer", (7,))


def said(text, sender=ALEX, chat="oc_team", mentions=(), after=0):
    return Message(f"om_{text}", chat, sender, text, NOW + after, frozenset(mentions))


def texts(batches):
    return [(b.sender, b.chat_id, [m.text for m in b.messages]) for b in batches]


def test_people_and_chats_are_never_mixed():
    pause = Pause()
    assert pause.add(said("is the page up?"), ASK, 100)
    assert pause.add(said("restart it", SAM), ASK, 101)
    assert pause.add(said("in private", SAM, "oc_sam"), ASK, 102)
    assert not pause.add(said("lunch?", chat="oc_other"), IGNORE, 103)
    assert pause.add(said("the start page"), IGNORE, 104)
    assert texts(pause.due(114)) == [(ALEX, "oc_team", ["is the page up?", "the start page"]),
                                     (SAM, "oc_team", ["restart it"]),
                                     (SAM, "oc_sam", ["in private"])]


def test_a_new_message_restarts_the_pause():
    pause = Pause()
    pause.add(said("is the page up?"), ASK, 100)
    pause.add(said("the start page"), IGNORE, 109)
    assert pause.due(118.9) == []
    assert texts(pause.due(119)) == [(ALEX, "oc_team", ["is the page up?", "the start page"])]
    assert pause.due(200) == []                            # handed over once


@pytest.mark.parametrize("text, mentions, facts, kind", [
    ("@Alex ask @Helper", {ALEX, BOT}, {}, "ask"),                     # named, and one answer too many does no harm
    ("@Helper @Alex please restart web", {ALEX, BOT}, REPLY, "ask"),
    ("@Alex is that right?", {ALEX}, REPLY, "ignore"),                 # a quote points at the message
    ("@Alex is that right?", {ALEX}, REPLY | {"waiting": {SAM: (2,)}}, "answer"),
    ("thanks", (), REPLY, "ask"),
    ("tasks", {ALEX}, REPLY, "tasks")])
def test_a_quote_with_a_mention_of_somebody_else_is_said_to_them(text, mentions, facts, kind):
    found = decision(text, SAM, facts | {"mentions": frozenset(mentions)})
    assert found.kind == kind and found.tasks == ((2,) if kind == "answer" else ())


def test_what_was_judged_before_stays_apart_from_all_that_means_something_else():
    pause, judged = Pause(), replace(ASK, meant=("other", 7))
    pause.add(said("done"), judged, 100)
    pause.add(said("8081 is open too"), ANSWER, 100)
    pause.add(said("go on, please"), judged, 101)
    pause.add(said("on the test host"), ASK, 102)          # it can answer no question, so it is one request with that
    pause.add(said("and quickly"), IGNORE, 103)
    pause.add(said("8082 as well"), ANSWER, 103)
    first, second = pause.due(113)
    assert texts([first, second]) == [
        (ALEX, "oc_team", ["done", "go on, please", "on the test host", "and quickly"]),
        (ALEX, "oc_team", ["8081 is open too", "8082 as well"])]
    assert first.decision == judged and second.decision == ANSWER


@pytest.mark.parametrize("later, joins", [(10, True), (-10, True), (11, False), (-11, False), (8 * 3600, False)])
@pytest.mark.parametrize("next", [IGNORE, ASK, ANSWER, FOLLOWUP])
def test_after_a_gap_only_what_was_written_together_joins(later, joins, next):
    """A whole day is handed over within a second then."""
    pause = Pause(seconds=10)
    pause.add(said("which port?"), ANSWER, 100)
    assert pause.add(said("good morning", after=later), next, 100) is (joins or next is not IGNORE)
    batches = pause.due(110)
    assert [len(batch.messages) for batch in batches] == ([2] if joins else [1] * (1 + (next is not IGNORE)))
    assert batches == sorted(batches, key=lambda batch: batch.messages[0].created)


def test_a_part_of_an_answer_joins_the_words_that_it_was_written_with():
    """Two answers of one person arrive at once, with a remark after the second one."""
    pause = Pause(seconds=10)
    for text, after, one in (("8080 is open", 0, ANSWER), ("8081 is open", 7200, ANSWER), ("on the test host", 7205, IGNORE),
                             ("lunch?", 9000, IGNORE)):
        pause.add(said(text, after=after), one, 100)
    assert texts(pause.due(110)) == [(ALEX, "oc_team", ["8080 is open"]),
                                     (ALEX, "oc_team", ["8081 is open", "on the test host"])]


def test_what_was_judged_alike_comes_back_together_however_far_apart_it_was_written():
    pause, judged = Pause(seconds=10), replace(ASK, meant=("other", None))
    pause.add(said("publish port 8080"), judged, 100)
    pause.add(said("which services run?", after=60, sender=SAM), judged, 100)
    pause.add(said("on the test host", after=600), judged, 100)
    pause.add(said("call it web2", after=900), ASK, 101)    # it can answer nothing, so it is about the same
    pause.add(said("8081 is open", after=901), replace(ANSWER, tasks=(), asked=True), 101)
    assert texts(pause.due(111)) == [
        (ALEX, "oc_team", ["publish port 8080", "on the test host", "call it web2"]),
        (SAM, "oc_team", ["which services run?"]), (ALEX, "oc_team", ["8081 is open"])]


def test_a_long_message_in_many_parts_stays_together():
    pause = Pause(seconds=10)
    pause.add(said("0"), ASK, 100)
    for part in range(8, 33, 8):
        assert pause.add(replace(said(str(part)), created=NOW + part), IGNORE, 100 + part)


def test_a_message_to_someone_else_stays_out():
    pause = Pause(seconds=5)
    pause.add(said("is the page up?"), ASK, 100)
    assert pause.add(said("Sam knows the port", mentions=[SAM]), ANSWER, 101)
    assert not pause.add(said("lunch, Sam?", mentions=[SAM]), IGNORE, 104)
    assert texts(pause.due(106)) == [(ALEX, "oc_team", ["is the page up?", "Sam knows the port"])]


def test_an_ignored_message_opens_nothing():
    pause = Pause()
    assert not pause.add(said("lunch?"), IGNORE, 100)
    assert pause.due(200) == []


@pytest.mark.parametrize("given, kept", [
    ((FOLLOWUP, ANSWER, ASK), Decision("ask", "why ask", (7,))),
    ((ASK, ANSWER, FOLLOWUP), Decision("ask", "why ask", (7,))),
    ((ANSWER, Decision("ask", "why ask", (7, 9))), Decision("ask", "why ask", (7, 9))),
    ((Decision("ask", "why ask", (9,)), ANSWER), Decision("ask", "why ask", (9, 7))),
    ((FOLLOWUP, ANSWER), ANSWER),
    ((ANSWER, FOLLOWUP, IGNORE), ANSWER),
    ((FOLLOWUP, IGNORE), FOLLOWUP),
    ((replace(ANSWER, asked=True), ASK), Decision("ask", "why ask", (7,), asked=True)),
])
def test_a_batch_keeps_the_strongest_decision_and_all_tasks(given, kept):
    pause = Pause()
    for number, one in enumerate(given):
        assert pause.add(said(str(number)), one, 100)
    (batch,) = pause.due(110)
    assert batch.decision == kept and len(batch.messages) == len(given)


def test_two_threads_lose_no_message():
    """The listener adds while the service takes what is due."""
    pause, taken = Pause(seconds=0), []
    messages = [said(str(number)) for number in range(3000)]
    listener = threading.Thread(target=lambda: [pause.add(m, ASK, 100) for m in messages])
    usual = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        listener.start()
        while listener.is_alive():
            taken += [m for batch in pause.due(100) for m in batch.messages]
    finally:
        sys.setswitchinterval(usual)
        listener.join()
    taken += [m for batch in pause.due(100) for m in batch.messages]
    assert taken == messages

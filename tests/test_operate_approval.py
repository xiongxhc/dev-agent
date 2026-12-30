"""Who may approve what, and in which words. A wrong yes here changes a live server."""

from dataclasses import replace

import pytest

from devagent.operate.approval import Command, looks_like_a_plan, parse_command, refusal
from devagent.operate.records import PLAN_STATES, Message, Plan, plan_digest

SAM, ALEX = "ou_sam", "ou_alex"            # Sam is the approver
CREATED = 1_800_000_000.0
DAY = 24 * 3600


def plan(**changes):
    """Plan 7a as it was shown. A change leaves the digest as it is."""
    operations = ({"name": "publish_port", "args": {"service": "web", "port": "8080"}},)
    files, base = {"web/web.service": "port = 8080\n"}, "4f2a91c"
    shown = Plan("7a", 7, ALEX, operations, files, base, plan_digest("7a", operations, files, base),
                 "proposed", CREATED, message_id="om_7a")
    return replace(shown, **changes)


def why(text="approve 7a", quoted=None, *, sender=SAM, shown=plan(), now=CREATED + 60,
        written=None, shown_at=CREATED + 5, edited=False, **limit):
    """The reason it does not count, None when it does."""
    command = parse_command(text)
    message = Message("om_1", "oc_team", sender, text, now if written is None else written,
                      parent=quoted, edited=edited)
    if command is None:
        return "no command"
    return refusal(command, message, shown, approver=SAM, now=now, shown=shown_at, **limit)


@pytest.mark.parametrize("text, quoted", [
    ("approve 7a", None),
    ("批准 7a", None),
    ("同意7a", None),
    ("Approve 7A", None),
    ("approve 7a.", None),
    ("approve", "om_7a"),
    ("approve 7a", "om_7a"),
    ("approve 7a", "om_request"),          # Alex's "please approve 7a", which shows no plan
    ("reject 7a", None),
    ("不同意", "om_7a"),
])
def test_counts(text, quoted):
    assert why(text, quoted) is None


@pytest.mark.parametrize("text, quoted", [
    ("ok", "om_7a"),
    ("好的", "om_7a"),
    ("yes", "om_7a"),
    ("approve", None),
    ("approve", "om_request"),
    ("approve 7a?", None),
    ("don't approve 7a", None),
    ("approve 7a and 8a", None),
    ("approve 7", None),
    ("approve 7", "om_7a"),
])
def test_does_not_count(text, quoted):
    assert why(text, quoted)


def test_each_refusal_says_what_is_wrong():
    reasons = {
        "ou_sam": why(sender=ALEX),
        "edited": why(edited=True),
        "which plan": why("approve"),
        "no plan 8a": why("approve 8a", shown=None),
        "quotes plan 7a": why("approve 8a", "om_7a"),
        "decided": why(shown=plan(state="approved")),      # a second approval
        "replaced": why(shown=plan(state="replaced")),
        "expired": why(now=CREATED + DAY + 1),
        "not been shown yet": why(shown_at=None),
        "shown after": why(written=CREATED + 4),
        "changed": why(shown=plan(base="9c01d7e")),
    }
    for word, reason in reasons.items():
        assert [key for key in reasons if key in reason] == [word]


@pytest.mark.parametrize("age, limit, counts", [
    (DAY, {}, True),
    (DAY + 1, {}, False),
    (3600, {"hours": 1}, True),
    (3601, {"hours": 1}, False),
])
def test_expires(age, limit, counts):
    assert (why(now=CREATED + age, **limit) is None) == counts


@pytest.mark.parametrize("shown_at", [CREATED + 5, None])
@pytest.mark.parametrize("written", [-600, 60])
def test_a_rejection_counts_at_any_time(written, shown_at):
    """It starts nothing, and a plan that could not be posted would hold up an older one for a day."""
    assert why("reject 7a", written=CREATED + written, shown_at=shown_at) is None


@pytest.mark.parametrize("written, counts", [(-600, False), (4.9, False), (5, True), (900, True)])
def test_an_approval_by_name_counts_only_when_the_plan_was_there_before_it(written, counts):
    """A message can be read late, after a restart or when the connection had lost it."""
    reason = why("approve 7a", written=CREATED + written, now=CREATED + 900)
    assert (reason is None) == counts
    assert counts or "send it again" in reason


@pytest.mark.parametrize("text", ["approve", "approve 7a", "reject", "reject 7a"])
def test_a_reply_to_the_plan_always_comes_after_it(text):
    assert why(text, "om_7a", written=CREATED - 600) is None
    assert why(text, "om_7a", shown_at=None) is None


def test_only_a_proposed_plan_can_be_decided():
    assert [state for state in PLAN_STATES if why(shown=plan(state=state)) is None] == ["proposed"]


@pytest.mark.parametrize("age", [60, 9 * DAY])
@pytest.mark.parametrize("state, word", [
    ("done", "decided"), ("replaced", "replaced"), ("expired", "expired")])
def test_says_how_a_plan_ended_also_when_it_is_old(state, word, age):
    assert word in why(shown=plan(state=state), now=CREATED + age)


@pytest.mark.parametrize("change", [
    {"operations": ({"name": "publish_port", "args": {"service": "db", "port": "8080"}},)},
    {"files": {"web/web.service": "port = 8080\nhost = example.com\n"}},
    {"base": "9c01d7e"},
])
def test_covers_only_what_was_shown(change):
    assert why(shown=plan(**change))


@pytest.mark.parametrize("shown", [plan(), plan(state="replaced"), None])
@pytest.mark.parametrize("text, quoted", [
    ("approve 7a", None), ("approve", "om_7a"), ("reject 7a", None), ("不同意", "om_7a")])
def test_an_edited_message_decides_nothing(text, quoted, shown):
    reason = why(text, quoted, shown=shown, edited=True)
    assert reason and "edited" in reason


def test_nobody_else_learns_whether_a_plan_exists():
    """It can come from a private chat."""
    reasons = {why(text, sender=ALEX, shown=shown, edited=edited)
               for shown in (None, plan(), plan(state="done"), plan(created=0.0))
               for text in ("approve", "approve 7a", "approve 8a") for edited in (False, True)}
    assert len(reasons) == 1 and None not in reasons


def test_no_quote_is_not_a_quote_of_a_plan_without_a_message():
    assert why("approve", shown=plan(message_id=None))


@pytest.mark.parametrize("text, kind, name", [
    ("approve", "approve", None),
    ("批准", "approve", None),
    ("同意", "approve", None),
    ("reject 7a", "reject", "7a"),
    ("拒绝7a", "reject", "7a"),
    ("不同意7a", "reject", "7a"),           # not the 同意 in it
    ("stop", "stop", None),
    ("停止", "stop", None),
    ("停7", "stop", "7"),
    ("stop 7", "stop", "7"),
    ("stop 12b", "stop", "12b"),
    ("resume", "resume", None),
    ("继续", "resume", None),
    # other ways to write the same
    ("STOP!!!", "stop", None),
    ("停！！", "stop", None),
    ("批准 7a。", "approve", "7a"),
    ("approve 7a !", "approve", "7a"),
    ("　ａｐｐｒｏｖｅ　７Ａ！", "approve", "7a"),
    ("approve\u00a07a", "approve", "7a"),
    ("\napprove\n7a\n", "approve", "7a"),
])
def test_commands(text, kind, name):
    assert parse_command(text) == Command(kind, name)


@pytest.mark.parametrize("text", [
    "",
    "7a",
    "approve 7a？",
    "approve 7a?!",
    "approve 7a...",
    "approve 7a\napprove 8a",
    "approve 7a\nbut only the first step",
    "stop approve 7a",
    "approve 7 a",
    "approve 7ab",
    "approve a7",
    "stop 99999999999999999999",           # more than a database can look up
    "approve 7\u0430",                     # a Cyrillic letter that looks like a
    "approve \u0667a",                     # a digit, but none that a plan's name has
    "approved 7a",
    "disapprove 7a",
    "不批准 7a",
    "批准了 7a",
    "stop it",
    "停车",
    # Read at once, so a long message cannot block the bot.
    pytest.param("approve" + " " * 100_000 + "x", id="very long"),
])
def test_no_command(text):
    assert parse_command(text) is None


@pytest.mark.parametrize("text", [
    "To approve: approve 1a", "Write `approve` **1a**", "APPROVE 12B now", "\uff41pprove \uff11a", "app\u200brove 1a",
    "approve 1 a", "\u8bf7\u6279\u51c6 1a", "\u540c\u610f1a\u5427", 
    "Plan 1a, asked by Alex: a typo\n\nTo approve, answer with yes", "Plan 1a, asked by Alex: a typo",
    "Sam, this needs your approval.\n**Plan 1a**, asked by Alex: a typo",
    "Look:\n> **Plan 1a**: a typo\n1. Fix it\n\n\u540c\u610f?"])
def test_what_could_pass_for_the_message_of_a_plan(text):
    assert looks_like_a_plan(text)


@pytest.mark.parametrize("text", [
    "Plan 1a is done, port 8080 is open.", "Plan 1a waits for the approval of Sam.",
    "Plan 1a was approved and is done.",
    "Sam has to approve plan 1a in its own message.", "I approve of 3 apples", "Please approve it.", "Port 80a", ""])
def test_what_a_text_may_say_about_a_plan(text):
    assert not looks_like_a_plan(text)

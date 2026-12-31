"""What the chat service remembers, always in a real SQLite file."""

import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from math import inf

import pytest

from devagent.operate.records import (STATES, Message, Plan, Session, Step, Task, Wait,
                                      plan_digest)
from devagent.operate.store import Store
from devagent.operate.tasklist import parse_filter


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class SlowClock:
    """Once `slow` is set it holds up a change in the middle, so that someone else can come in."""

    def __init__(self, error: Exception | None = None):
        self.slow, self.inside, self.error = threading.Event(), threading.Event(), error

    def __call__(self) -> float:
        if self.slow.is_set():
            self.inside.set()
            time.sleep(0.1)
            if self.error:
                raise self.error
        return 1000.0


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "operate.db"


@pytest.fixture
def store(path, clock):
    with closing(Store(path, clock)) as opened:
        yield opened


def message(id="om_1", **fields):
    return Message(**{"id": id, "chat_id": "oc_group", "sender": "ou_alex", "text": "hello",
                      "created": 900.0, **fields})


def add(store, what="Publish port 8080", **fields):
    return store.add_task(what, **{"who": "Helper", "asked_by": "ou_alex", "chat_id": "oc_group",
                                   "message_id": "om_1", "by": "ou_alex", **fields})


def propose(store, task=1, **fields):
    return store.add_plan(task, **{"asked_by": "ou_alex", "operations": [], "files": {},
                                   "base": "c0", **fields})


def numbers(tasks):
    return [task.number for task in tasks]


def modes(path):
    return {file.name: stat.S_IMODE(file.stat().st_mode) for file in path.parent.iterdir()}


@contextmanager
def two_users(path, stores):
    """The threads of the service share one store, the command line opens a second one."""
    opened = [Store(path) for _ in range(stores)]
    try:
        yield opened[0], opened[-1]
    finally:
        for store in opened:
            store.close()


# messages

def test_a_message_reads_back_as_it_came_in(store):
    asked = message("om_1", text="approve 7a'); --", mentions=frozenset({"ou_sam", "ou_alex"}),
                    parent="om_0", private=True)
    answer = message("om_2", sender="ou_bot", created=901.5, from_bot=True)
    changed = message("om_3", created=902.0, edited=True)
    assert store.add_message(asked) is True
    assert store.add_message(answer) is True
    assert store.add_message(changed) is True
    assert store.message("om_1") == asked
    assert store.message("om_3") == changed
    assert store.recent("oc_group") == [asked, answer, changed]
    assert store.message("om_4") is None


def test_a_repeated_message_is_stored_once_and_keeps_the_first_text(store):
    store.add_message(message(text="approve 7a"))
    assert store.add_message(message(text="approve 7b", edited=True)) is False
    assert [(m.text, m.edited) for m in store.recent("oc_group")] == [("approve 7a", False)]


def test_recent_gives_the_newest_messages_oldest_first(store):
    for id, created in [("om_3", 3.0), ("om_1", 1.0), ("om_2", 2.0), ("om_5", 4.0), ("om_4", 4.0)]:
        store.add_message(message(id, created=created))
    store.add_message(message("om_6", chat_id="oc_other", created=6.0))

    def ids(**arguments):
        return [m.id for m in store.recent("oc_group", **arguments)]

    assert ids() == ["om_1", "om_2", "om_3", "om_5", "om_4"]      # same time: as they came in
    assert ids(limit=2) == ["om_5", "om_4"]
    assert ids(after=3.0) == ["om_5", "om_4"]
    assert store.last_time("oc_group") == 4.0
    assert store.last_time("oc_empty") == 0.0


def test_prune_removes_old_messages_and_no_task(store):
    add(store)                                                      # at 1000.0, older than both
    store.add_message(message("om_1", created=1999.0))
    store.add_message(message("om_2", created=2000.0))
    assert store.prune(2000.0) == 1
    assert store.message("om_1") is None
    assert store.message("om_2") is not None
    assert numbers(store.tasks(private=False)) == [1]


def test_why_the_bot_spoke_or_stayed_silent_can_be_looked_up(store, path):
    store.add_message(message(), kind="ignore", reason="it mentions someone else")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id, kind, reason FROM messages").fetchall() == [
            ("om_1", "ignore", "it mentions someone else")]


# tasks

def test_a_task_reads_back_as_it_was_added(store):
    task = store.add_task("Publish port 8080", who="Helper", asked_by="ou_alex", chat_id="oc_group",
                          message_id="om_1", by="ou_sam", topic="Voice calls", state="waiting",
                          next="backend address from Sam", private=True)
    assert task == Task(1, "Publish port 8080", "Voice calls", "Helper", "waiting",
                        "backend address from Sam", "oc_group", "om_1", True, "ou_alex", 1000.0)
    assert store.task(1) == task
    assert store.task(1).private is True
    assert store.task(2) is None
    assert store.task(10 ** 20) is None                             # a number from the chat


def test_a_task_number_is_never_used_again(store, path):
    add(store)
    store.change_task(1, by="ou_alex", state="dropped")
    assert add(store).number == 2
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM tasks WHERE number = 2")            # by hand, its plans stay
    assert add(store).number == 3


def test_private_tasks_are_left_out_unless_asked_for(store):
    add(store, "Publish port 8080")
    add(store, "Move the port", private=True)
    assert numbers(store.tasks(private=False)) == [1]
    assert numbers(store.tasks(private=True)) == [1, 2]
    assert numbers(store.tasks(private=False, state="planned")) == [1]
    assert numbers(store.tasks(private=False, word="port")) == [1]
    assert numbers(store.tasks(private=True, word="port")) == [1, 2]


def test_tasks_are_the_open_ones_unless_a_state_is_given(store):
    for state in STATES:
        add(store, state=state)
    assert [task.state for task in store.tasks(private=False)] == [
        "planned", "working", "needs approval", "waiting"]
    assert [task.state for task in store.tasks(private=False, state="done")] == ["done"]


@pytest.mark.parametrize("text, found", [
    ("tasks", [1, 2, 3]),
    ("tasks ALEX", [1]),                                            # who, not who asked
    ("tasks café screens", [2]),
    ("tasks 8080", [3]),
    ("tasks waiting", [3]),
    ("tasks por_", []),                                             # no wildcards
])
def test_the_list_can_be_narrowed_with_a_message(store, text, found):
    add(store, "Test settings", who="Alex")
    add(store, "Test settings", topic="CAFÉ screens")
    add(store, "Publish port 8080", state="waiting")
    assert numbers(store.tasks(private=False, **parse_filter(text))) == found


def test_every_change_keeps_who_made_it_and_when(store, clock):
    add(store, by="ou_alex")
    clock.now = 1010.0
    changed = store.change_task(1, by="ou_sam", state="waiting", next="backend address from Sam")
    assert (changed.state, changed.next, changed.updated) == (
        "waiting", "backend address from Sam", 1010.0)
    assert store.task(1) == changed
    clock.now = 1020.0
    store.change_task(1, by="Another session", what="Publish port 8080 again")
    assert store.history(1) == [
        (1000.0, "ou_alex", "added"),
        (1010.0, "ou_sam", "state: 'planned' -> 'waiting', next: '' -> 'backend address from Sam'"),
        (1020.0, "Another session", "what: 'Publish port 8080' -> 'Publish port 8080 again'"),
    ]


def test_a_change_to_the_same_values_is_no_change(store, clock):
    before = add(store)
    clock.now = 1010.0
    assert store.change_task(1, by="ou_sam", what="Publish port 8080", state="planned") == before
    assert len(store.history(1)) == 1


@pytest.mark.parametrize("number, fields", [
    (1, {"next": "x", "state": "finished"}),
    (1, {"next": "x", "asked_by": "ou_sam"}),
    (1, {"next": "x", "private": True}),
    (1, {"state = 'done' --": "x"}),
    (2, {"state": "done"}),
    (10 ** 20, {"state": "done"}),
])
def test_a_change_with_an_unknown_field_state_or_number_is_refused(store, number, fields):
    before = add(store)
    with pytest.raises(ValueError):
        store.change_task(number, by="ou_alex", **fields)
    assert store.task(1) == before
    assert len(store.history(1)) == 1


def test_a_task_with_an_unknown_state_is_not_added(store):
    with pytest.raises(ValueError):
        add(store, state="finished")
    assert store.task(1) is None


# waits

def test_waits_names_the_open_waits_of_a_chat_by_person(store, clock):
    store.add_wait(2, "ou_sam", "oc_group", "a test", 2000.0)
    store.add_wait(1, "ou_sam", "oc_group", "the backend address", 2000.0)
    store.add_wait(3, "ou_alex", "oc_group", "a decision", 3000.0)
    store.add_wait(4, "ou_sam", "oc_other", "a date", 3000.0)
    clock.now = 2000.0
    assert store.waits("oc_group") == {"ou_sam": (1, 2), "ou_alex": (3,)}
    clock.now = 2000.5
    assert store.waits("oc_group") == {"ou_alex": (3,)}


def test_only_the_first_answer_to_a_wait_counts(store):
    store.add_wait(1, "ou_sam", "oc_group", "the backend address", 2000.0)
    assert store.wait(1, "ou_sam") == Wait(1, "ou_sam", "oc_group", "the backend address", 2000.0, 1000.0)
    assert store.answer_wait(1, "ou_sam", "om_5") is True
    assert store.answer_wait(1, "ou_sam", "om_6") is False
    assert store.wait(1, "ou_sam") == Wait(1, "ou_sam", "oc_group", "the backend address", 2000.0, 1000.0, "om_5")
    assert store.waits("oc_group") == {}


def test_without_a_wait_there_is_nothing_to_answer(store):
    assert store.wait(1, "ou_sam") is None and store.questions(1) == []
    assert store.answer_wait(1, "ou_sam", "om_5") is False
    assert store.answer_wait(10 ** 20, "ou_sam", "om_5") is False   # a number from the model


def test_a_new_wait_replaces_the_one_before_for_the_same_person(store):
    store.add_wait(1, "ou_sam", "oc_group", "the backend address", 2000.0)
    store.answer_wait(1, "ou_sam", "om_5")
    store.add_wait(1, "ou_sam", "oc_group", "a decision", 3000.0)
    assert store.questions(1) == [Wait(1, "ou_sam", "oc_group", "a decision", 3000.0, 1000.0)]
    assert store.waits("oc_group") == {"ou_sam": (1,)}


def test_a_task_can_wait_for_several_people(store, clock):
    store.add_wait(1, "ou_sam", "oc_group", "the backend address", 2000.0)
    store.add_wait(1, "ou_alex", "oc_group", "a decision", 3000.0)
    assert [wait.what for wait in store.questions(1)] == ["the backend address", "a decision"]
    assert store.waits("oc_group") == {"ou_sam": (1,), "ou_alex": (1,)}
    store.answer_wait(1, "ou_alex", "om_5")
    assert [wait.person for wait in store.questions(1)] == ["ou_sam"] and store.wait(1, "ou_alex").answered_by == "om_5"
    clock.now = 2000.1
    assert store.questions(1) == [] and store.wait(1, "ou_sam").answered_by is None         # over, not answered


@pytest.mark.parametrize("closed", ["done", "dropped"])
def test_a_question_without_an_end_is_open_until_its_task_is_closed(store, clock, closed):
    number = add(store, "Publish port 8080", state="waiting").number
    store.add_wait(number, "ou_alex", "oc_group", "Can you open it?", inf)
    clock.now += 90 * 86400
    for state in ("planned", "working", "needs approval", "waiting", "planned"):
        store.change_task(number, by="ou_sam", state=state)
        assert store.waits("oc_group") == {"ou_alex": (number,)} and store.questions(number)[0].until == inf
    store.change_task(number, by="ou_sam", state=closed)
    clock.now += 1
    store.change_task(number, by="ou_sam", state="waiting")                 # taken up again, for something else
    assert store.waits("oc_group") == {} and store.questions(number) == []


def test_a_wait_counts_for_what_was_written_a_minute_before_it_at_most(store):
    """The clock of the chat can be behind this one, and a question is there before its post has come back."""
    store.add_wait(1, "ou_sam", "oc_group", "Which port?", 2000.0)             # it is 1000 now
    assert store.waits("oc_group", 940.0) == {"ou_sam": (1,)} and store.waits("oc_group", 939.9) == {}


def test_a_wait_counts_for_what_was_written_before_its_end(store, clock):
    clock.now = 800.0
    store.add_wait(1, "ou_sam", "oc_group", "Which port?", 900.0)
    clock.now = 1000.0
    assert store.waits("oc_group") == {}
    assert store.waits("oc_group", 900.0) == {"ou_sam": (1,)}
    assert store.waits("oc_group", 900.1) == {}


@pytest.mark.parametrize("state", ["done", "dropped"])
def test_a_closed_task_waits_for_nobody(store, state):
    add(store)
    store.add_wait(1, "ou_sam", "oc_group", "the backend address", 2000.0)
    assert store.waits("oc_group") == {"ou_sam": (1,)}
    store.change_task(1, by="ou_alex", state=state)
    assert store.waits("oc_group") == {}


# plans and their steps

def test_a_new_plan_takes_the_next_letter_and_replaces_the_open_one(store):
    assert propose(store, 7).name == "7a"
    assert store.plan("7a").state == "proposed"
    assert propose(store, 7).name == "7b"
    assert store.plan("7a").state == "replaced"
    assert store.newest_plan(7) == store.plan("7b")
    assert store.plan("7b").state == "proposed"
    assert store.newest_plan(8) is None
    assert store.plan("8a") is None


def test_a_new_plan_leaves_decided_plans_and_other_tasks_alone(store):
    propose(store, 7)
    propose(store, 8)
    store.change_plan("7a", state="approved")
    propose(store, 7)
    assert [store.plan(name).state for name in ("7a", "7b", "8a")] == [
        "approved", "proposed", "proposed"]


def test_after_the_last_letter_there_is_no_further_plan(store):
    names = [propose(store, 7).name for _ in range(26)]
    assert (names[0], names[25]) == ("7a", "7z")
    with pytest.raises(ValueError):
        propose(store, 7)
    assert store.plan("7z").state == "proposed"


@pytest.mark.parametrize("state", ["proposed", "approved", "running", "waiting"])
def test_a_task_with_an_open_plan_cannot_be_done(store, state):
    before = add(store)
    propose(store, 1)
    store.change_plan("1a", state=state)
    with pytest.raises(ValueError, match=rf"task 1 .* 1a \({state}\), `dropped`"):
        store.change_task(1, by="ou_alex", next="x", state="done")
    assert store.task(1) == before
    assert len(store.history(1)) == 1
    for other in ("working", "needs approval", "waiting", "planned", "dropped"):
        assert store.change_task(1, by="ou_alex", state=other).state == other


@pytest.mark.parametrize("state", ["done", "undone", "stuck", "rejected", "replaced", "expired"])
def test_a_task_whose_plan_has_ended_can_be_done(store, state):
    add(store)
    propose(store, 1)
    store.change_plan("1a", state=state)
    propose(store, 2)                                               # open, but of another task
    assert store.change_task(1, by="ou_alex", state="done").state == "done"


def test_an_open_plan_counts_also_when_a_later_one_has_ended(store):
    add(store)
    propose(store, 1)
    store.change_plan("1a", state="waiting")
    propose(store, 1)
    store.change_plan("1b", state="rejected")
    with pytest.raises(ValueError, match="1a"):
        store.change_task(1, by="ou_alex", state="done")


def test_dropping_a_task_rejects_a_plan_that_is_only_proposed(store):
    add(store)
    propose(store, 1)
    propose(store, 2)                                               # of another task
    store.change_task(1, by="ou_alex", state="dropped")
    assert [store.plan(name).state for name in ("1a", "2a")] == ["rejected", "proposed"]
    assert store.change_task(1, by="ou_alex", state="done").state == "done"


@pytest.mark.parametrize("state", ["approved", "running", "waiting"])
def test_dropping_a_task_leaves_a_plan_that_was_approved_to_the_service(store, state):
    add(store)
    propose(store, 1)
    store.change_plan("1a", state=state)
    store.change_task(1, by="ou_alex", state="dropped")
    assert store.plan("1a").state == state
    with pytest.raises(ValueError, match="1a"):
        store.change_task(1, by="ou_alex", state="done")


def test_dropping_a_task_again_rejects_a_plan_proposed_since(store):
    add(store, state="dropped")
    propose(store, 1)
    store.change_task(1, by="ou_alex", state="dropped")
    assert store.plan("1a").state == "rejected"


def test_a_drop_that_fails_changes_neither_the_task_nor_the_plan(path):
    clock = SlowClock(error=OSError("the clock stopped"))
    with closing(Store(path, clock)) as store:
        add(store)
        propose(store, 1)
        clock.slow.set()
        with pytest.raises(OSError):
            store.change_task(1, by="ou_alex", state="dropped")
        assert (store.task(1).state, store.plan("1a").state) == ("planned", "proposed")


def test_a_plan_and_its_steps_read_back_equal_after_reopening(path, clock):
    operations = [{"name": "publish_port", "args": {"port": "8080"}},
                  {"name": "message_group", "args": {"group": "Web", "text": "端口 \"8080\"\n已开放"}}]
    files = {"services/web.service": "port = 8080\n", "notes/端口.md": ""}
    with closing(Store(path, clock)) as store:
        plan = store.add_plan(7, asked_by="ou_alex", operations=operations, files=files, base="c0")
        store.start_step("7a", 0, {"open": False, "ports": [8080], "unit": None})
        clock.now = 1010.0
        store.start_step("7a", 1, {})
        store.start_step("7a", 2, {"text": "旧"})
        store.finish_step("7a", 0, "port 8080 answers")
        store.undo_step("7a", 1, "taken back")
        store.start_step("7b", 0, {})
    with closing(Store(path, clock)) as store:
        assert store.plan("7a") == plan == Plan(
            name="7a", task=7, asked_by="ou_alex", operations=tuple(operations), files=files,
            base="c0", digest=plan_digest("7a", operations, files, "c0"), state="proposed",
            created=1000.0, message_id=None)
        assert store.steps("7a") == {
            0: Step(0, "done", {"open": False, "ports": [8080], "unit": None},
                    "port 8080 answers", 1000.0),
            1: Step(1, "undone", {}, "taken back", 1010.0),
            2: Step(2, "started", {"text": "旧"}, "", 1010.0)}
        assert store.steps("8a") == {}


def test_the_digest_fits_operations_that_can_be_read_only_once(store):
    operations = [{"name": "publish_port", "args": {"port": "8080"}}]
    plan = propose(store, 7, operations=iter(operations))
    assert plan.operations == tuple(operations)
    assert plan.digest == plan_digest("7a", operations, {}, "c0")


def test_a_plan_is_found_by_its_message_and_by_its_state(store):
    propose(store, 7)
    propose(store, 8)
    shown = store.change_plan("7a", message_id="om_9")
    assert (shown.message_id, shown.state) == ("om_9", "proposed")
    assert store.plan_for_message("om_9") == shown
    assert store.plan_for_message("om_8") is None
    assert store.plan_for_message(None) is None                     # a message that quotes nothing
    assert [plan.name for plan in store.plans("proposed")] == ["7a", "8a"]
    approved = store.change_plan("7a", state="approved")
    assert (approved.message_id, approved.state) == ("om_9", "approved")
    assert store.plans("approved") == [approved]
    assert [plan.name for plan in store.plans("proposed")] == ["8a"]


@pytest.mark.parametrize("name, state", [("7a", "finished"), ("7b", "approved")])
def test_a_plan_change_with_an_unknown_state_or_name_is_refused(store, name, state):
    before = propose(store, 7)
    with pytest.raises(ValueError):
        store.change_plan(name, state=state)
    assert store.plan("7a") == before


def test_a_plan_in_another_state_than_expected_does_not_change(store):
    before = propose(store, 7)
    with pytest.raises(ValueError):
        store.change_plan("7a", state="running", message_id="om_9", was="approved")
    assert store.plan("7a") == before
    assert store.change_plan("7a", state="approved", was="proposed").state == "approved"


def test_a_step_starts_only_once(store):
    store.start_step("7a", 0, {"open": False})
    with pytest.raises(ValueError):
        store.start_step("7a", 0, {"open": True})
    assert store.steps("7a")[0].before == {"open": False}


def test_a_step_that_never_started_cannot_end(store):
    with pytest.raises(ValueError):
        store.finish_step("7a", 0, "port 8080 answers")
    with pytest.raises(ValueError):
        store.undo_step("7a", 0, "taken back")
    assert store.steps("7a") == {}


def test_a_step_that_was_taken_back_stays_so(store):
    store.start_step("7a", 0, {"open": False})
    store.undo_step("7a", 0, "taken back")
    with pytest.raises(ValueError, match="undone"):
        store.finish_step("7a", 0, "port 8080 answers")
    with pytest.raises(ValueError, match="undone"):
        store.undo_step("7a", 0, "taken back again")
    assert store.steps("7a")[0] == Step(0, "undone", {"open": False}, "taken back", 1000.0)


def test_a_step_that_is_done_can_only_be_taken_back(store):
    store.start_step("7a", 0, {"open": False})
    store.finish_step("7a", 0, "port 8080 answers")
    with pytest.raises(ValueError, match="done"):
        store.finish_step("7a", 0, "port 8080 answers again")
    assert store.steps("7a")[0].result == "port 8080 answers"
    store.undo_step("7a", 0, "taken back")
    assert store.steps("7a")[0] == Step(0, "undone", {"open": False}, "taken back", 1000.0)


# model sessions

def test_a_session_can_start_without_a_task_and_get_one_later(store):
    first = store.add_session("oc_group", task=7)
    question = store.add_session("oc_group")
    assert (first, question) == (Session(1, "oc_group", 7), Session(2, "oc_group"))
    assert store.session_for_task(7) == first
    changed = store.change_session(2, task=7, codex="codex-1", turns=3, base="c0")
    assert changed == Session(2, "oc_group", 7, "codex-1", 3, "c0")
    assert store.session(2) == store.session_for_task(7) == changed
    assert store.change_session(2, codex=None) == Session(2, "oc_group", 7, None, 3, "c0")
    assert store.session(1) == first
    assert store.session(3) is None
    assert store.session_for_task(8) is None


@pytest.mark.parametrize("id, fields", [
    (1, {"turns": 1, "chat_id": "oc_other"}),
    (2, {"turns": 1}),
])
def test_a_session_change_with_an_unknown_field_or_number_is_refused(store, id, fields):
    before = store.add_session("oc_group")
    with pytest.raises(ValueError):
        store.change_session(id, **fields)
    assert store.session(1) == before


# messages the bot sent, small values

def test_a_sent_message_is_known_by_its_key_and_by_its_id(store):
    assert store.sent("om_1 answer") is None
    store.mark_sent("om_1 answer", "om_2", 5)
    store.mark_sent("om_3 list", "om_4", None)
    assert store.sent("om_1 answer") == "om_2"
    assert store.session_of_sent("om_2") == 5
    assert store.session_of_sent("om_4") is None
    assert store.session_of_sent("om_1") is None
    assert store.is_ours("om_4") is True
    assert store.is_ours("om_1") is False


def test_a_key_marked_twice_keeps_both_messages(store):
    store.mark_sent("om_1 answer", "om_9", 5)
    store.mark_sent("om_1 answer", "om_2", 6)
    assert store.sent("om_1 answer") == "om_9"
    assert (store.session_of_sent("om_9"), store.session_of_sent("om_2")) == (5, 6)
    assert store.is_ours("om_9") and store.is_ours("om_2")


def test_small_values_are_kept_as_json(path):
    with closing(Store(path)) as store:
        assert store.get("halted") is None
        assert store.get("turns", 0) == 0
        store.set("halted", True)
        store.set("halted", False)
        store.set("turns", {"2026-01-31": 3})
    with closing(Store(path)) as store:
        assert store.get("halted", True) is False
        assert store.get("turns") == {"2026-01-31": 3}


# several threads, another process, a crash

@pytest.mark.parametrize("stores", [1, 2])
def test_two_threads_adding_at_the_same_time_get_different_numbers(path, stores):
    together = threading.Barrier(2, timeout=5)

    def work(store):
        together.wait()
        return [(add(store).number, propose(store, 7).name) for _ in range(13)]

    with two_users(path, stores) as users, ThreadPoolExecutor(2) as pool:
        added = [pair for pairs in pool.map(work, users) for pair in pairs]
    assert sorted(number for number, _ in added) == list(range(1, 27))
    assert "".join(sorted(name[1] for _, name in added)) == "abcdefghijklmnopqrstuvwxyz"


@pytest.mark.parametrize("stores", [1, 2])
def test_of_two_approvals_at_the_same_time_one_counts(path, stores):
    def approve(store):
        return store.change_plan("7a", state="approved", was="proposed")

    with (two_users(path, stores) as users, ThreadPoolExecutor(2) as pool,
          closing(sqlite3.connect(path, isolation_level=None)) as other):
        propose(users[0], 7)
        other.execute("BEGIN IMMEDIATE")                            # holds up both in the middle
        approvals = [pool.submit(approve, store) for store in users]
        time.sleep(0.1)
        other.execute("COMMIT")
        refused = [approval.exception() for approval in approvals if approval.exception()]
        assert [type(error) for error in refused] == [ValueError]
        assert users[0].plan("7a").state == "approved"


def test_a_reader_never_sees_half_a_change(path):
    clock = SlowClock()
    with closing(Store(path, clock)) as store, ThreadPoolExecutor(1) as pool:
        propose(store, 7)
        clock.slow.set()
        second = pool.submit(propose, store, 7)
        assert clock.inside.wait(5)                                 # 7a is replaced, no 7b yet
        assert [plan.name for plan in store.plans("proposed")] == ["7b"]
        assert second.result().name == "7b"


def test_a_change_that_fails_takes_no_message_of_another_thread_with_it(path):
    clock = SlowClock(error=OSError("the clock stopped"))
    with closing(Store(path, clock)) as store, ThreadPoolExecutor(1) as pool:
        propose(store, 7)
        clock.slow.set()
        second = pool.submit(propose, store, 7)
        assert clock.inside.wait(5)
        assert store.add_message(message()) is True
        assert second.exception() is clock.error
        assert store.message("om_1") == message()
        assert store.plan("7a").state == "proposed"


def test_a_change_from_the_command_line_at_the_same_moment_is_not_lost(path):
    clock = SlowClock()
    with (closing(Store(path, clock)) as service, closing(Store(path)) as command_line,
          ThreadPoolExecutor(1) as pool):
        add(service)
        clock.slow.set()
        first = pool.submit(service.change_task, 1, by="ou_alex", state="working")
        assert clock.inside.wait(5)                                 # it has read, not yet written
        command_line.change_task(1, by="ou_sam", next="backend address from Sam")
        first.result()
        task = service.task(1)
        assert (task.state, task.next) == ("working", "backend address from Sam")
        assert [who for _, who, _ in service.history(1)] == ["ou_alex", "ou_alex", "ou_sam"]


def test_a_plan_proposed_at_the_same_moment_keeps_the_task_open(path):
    clock = SlowClock()
    with (closing(Store(path)) as service, closing(Store(path, clock)) as other,
          ThreadPoolExecutor(1) as pool):
        add(service)
        clock.slow.set()
        plan = pool.submit(propose, other, 1)
        assert clock.inside.wait(5)                                 # on its way, not yet there
        with pytest.raises(ValueError, match="1a"):
            service.change_task(1, by="ou_alex", state="done")
        assert plan.result().state == "proposed"
        assert service.task(1).state == "planned"


@pytest.mark.parametrize("umask", [0o022, 0])
def test_only_the_owner_can_read_a_new_file(path, umask):
    before = os.umask(umask)
    try:
        with closing(Store(path)) as store:
            add(store)
            assert modes(path) == {"operate.db": 0o600, "operate.db-wal": 0o600,
                                   "operate.db-shm": 0o600}
    finally:
        os.umask(before)


def test_an_existing_file_keeps_its_mode(path):
    Store(path).close()
    path.chmod(0o640)
    with closing(Store(path)) as store:
        add(store)
        assert modes(path) == {"operate.db": 0o640, "operate.db-wal": 0o640,
                               "operate.db-shm": 0o640}


def test_a_file_without_a_version_counts_as_the_first_one(path):
    def version(*new):
        with closing(sqlite3.connect(path)) as db:
            return db.execute("PRAGMA user_version" + "".join(new)).fetchone()

    with closing(Store(path)) as store:
        add(store)
    assert version() == (1,)
    version(" = 0")                                                 # as files were at first
    with closing(Store(path)) as store:
        assert numbers(store.tasks(private=False)) == [1]
    assert version() == (1,)


def test_a_file_of_a_later_version_is_refused_and_not_changed(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version = 2")
        before = path.read_bytes()
        with pytest.raises(ValueError, match="version 2"):
            Store(path)
        assert path.read_bytes() == before


def test_a_new_file_can_be_opened_while_another_process_is_creating_it(path):
    with closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as other:
        other.execute("BEGIN IMMEDIATE")
        done = threading.Timer(0.1, other.execute, ["COMMIT"])
        done.start()
        with closing(Store(path)) as store:
            assert add(store).number == 1
        done.join()


def test_someone_reading_the_file_does_not_hold_up_a_change(store, path):
    add(store)
    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM tasks").fetchone() == (1,)
        assert add(store).number == 2


def test_a_crash_in_the_middle_of_a_change_leaves_what_was_there(path):
    crash = """
import os, signal, sys
from devagent.operate.store import Store
store = Store(sys.argv[1], clock=lambda: os.kill(os.getpid(), signal.SIGKILL))
store.add_plan(7, asked_by="ou_alex", operations=[], files={}, base="c0")
"""
    with closing(Store(path)) as store:
        propose(store, 7)
    killed = subprocess.run([sys.executable, "-c", crash, str(path)],
                            capture_output=True, text=True)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(Store(path)) as store:
        assert [plan.name for plan in store.plans("proposed")] == ["7a"]
        assert store.plan("7b") is None
        assert propose(store, 7).name == "7b"


def test_a_change_waits_only_as_long_as_it_may_for_another_process(tmp_path):
    path = tmp_path / "operate.db"
    with closing(Store(path)) as other, closing(Store(path, wait=.1)) as store:
        other._db.execute("BEGIN IMMEDIATE")
        begun = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            store.set("quiet", 1)
        assert time.monotonic() - begun < 2
        other._db.execute("ROLLBACK")
        store.set("quiet", 1)


def test_a_message_is_kept_as_it_stands_in_the_chat_now(store):
    """A command had its effect at once, and Feishu can deliver a message twice, so neither of them is forgotten."""
    for number, kind in enumerate(("ask", "ignore", "approval", "answer")):
        store.add_message(message(f"om_{number}", created=900.0 + number, text=f"words {number}"), kind)
    store.take_over({"om_0": message("om_0", text="other words"), "om_1": None, "om_2": None})
    kept = ["other words", "words 2", "words 3"]
    assert [each.text for each in store.recent("oc_group")] == kept and store.message("om_0").edited
    assert [each.text for each in store.added(message("om_x", created=800.0))] == kept
    assert store.message("om_1").text == "[recalled]" and not store.add_message(message("om_1"))
    assert [store.kind(f"om_{number}") for number in range(5)] == ["ask", "recalled", "approval", "answer", ""]

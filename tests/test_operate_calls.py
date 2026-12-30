"""How many calls of the model a day and a task have."""

from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from devagent.operate.calls import CHECK, Calls, Paused
from devagent.operate.config import Limits, Person
from devagent.operate.store import Store

PARIS = ZoneInfo("Europe/Paris")


class Clock:
    now = datetime(2027, 1, 15, 12, tzinfo=PARIS).timestamp()

    def __call__(self) -> float:
        return self.now


def settings(**limits):
    return SimpleNamespace(approver=Person("ou_sam", "Sam"), timezone=PARIS, limits=Limits(**limits))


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


def test_a_day_has_60_calls_and_a_task_20(store, clock):
    calls = Calls(store, settings(), clock)
    for _ in range(20):
        calls.spend(7)
    with pytest.raises(Paused, match="20 model calls for one task.* Sam .*`resume 7`"):
        calls.spend(7)
    assert calls.missing(None) == ""
    for _ in range(40):                             # one that was refused is not counted
        calls.spend(None)
    with pytest.raises(Paused, match="60 model calls a day.* Sam .*`resume`"):
        calls.spend(8)
    assert "60 model calls a day" in calls.missing(None)


def test_the_count_survives_a_restart_and_a_new_day_begins_at_midnight(store, path, clock):
    limits = settings(turns_per_day=2, turns_per_task=3)
    Calls(store, limits, clock).spend(7)
    with closing(Store(path, clock)) as reopened:
        calls = Calls(reopened, limits, clock)
        calls.spend(7)
        clock.now = datetime(2027, 1, 15, 23, 59, tzinfo=PARIS).timestamp()
        with pytest.raises(Paused, match="a day"):
            calls.spend(7)
        clock.now += 60
        assert calls.missing(None) == ""
        calls.spend(7)
        with pytest.raises(Paused, match="for one task"):       # a task keeps its count
            calls.spend(7)


def test_the_small_checks_have_a_day_of_their_own_three_times_as_large(store, clock):
    calls = Calls(store, settings(turns_per_day=2), clock)
    for _ in range(6):
        calls.spend(CHECK)
    with pytest.raises(Paused, match="6 small checks a day.* Sam .*`resume`"):
        calls.spend(CHECK)
    assert calls.missing(None) == ""
    clock.now += 86400
    assert calls.missing(CHECK) == ""                # a new day
    for each in (None, None, *[CHECK] * 6):
        calls.spend(each)
    calls.allow_more(None)
    assert calls.missing(None) == calls.missing(CHECK) == ""


def test_a_call_that_failed_counts_for_its_day_and_not_for_its_task(store, clock):
    calls = Calls(store, settings(turns_per_day=4, turns_per_task=1), clock)
    for task in (7, 7, 7, None, *[CHECK] * 12):
        calls.spend(task)
        calls.give_back(task)
    assert "model calls a day" in calls.missing(None) and "small checks a day" in calls.missing(CHECK)
    assert calls.missing(7) == ""
    calls.allow_more(None)
    calls.spend(7)
    calls.allow_more(7)                             # while this call runs
    calls.give_back(7)
    calls.spend(7)
    assert "for one task" in calls.missing(7)


def test_more_calls_are_given_to_the_day_or_to_one_task(store, clock):
    calls = Calls(store, settings(turns_per_day=3, turns_per_task=1), clock)

    def limit(task):
        with pytest.raises(Paused) as caught:
            calls.spend(task)
        return caught.value.task

    calls.spend(7)
    calls.spend(8)
    assert (limit(7), limit(8)) == (7, 8)
    calls.allow_more(7)
    calls.spend(7)
    assert limit(7) is limit(8) is None             # the day
    calls.allow_more(None)
    assert limit(7) == 7
    calls.allow_more(7)
    calls.spend(7)

"""How many calls of the model are made, for each day and for each task."""

from collections.abc import Callable
from datetime import datetime
from threading import Lock

from devagent.operate.config import Config
from devagent.operate.store import Store


CHECK = "checks"                           # in place of a task: whether a message is meant for the bot


class Paused(Exception):
    """No model call is left for this task, or today. The text says why and how it goes on."""

    def __init__(self, text: str, task: int | str | None):
        super().__init__(text)
        self.task = task


class Calls:
    """Counts every call, for the day and, unless it fails, for its task. The count outlives a restart.

    The small checks have a day of their own, three times as large. Somebody who is waited for and talks a lot would
    take the bot away from everybody else otherwise."""

    def __init__(self, store: Store, config: Config, clock: Callable[[], float]):
        self.store, self.config, self.clock = store, config, clock
        self._lock = Lock()                # the approver gives more while a turn is running

    def _used(self, task: int | str | None) -> dict:
        """What was used for this task, or today."""
        today = datetime.fromtimestamp(self.clock(), self.config.timezone).date().isoformat()
        used = self.store.get(_name(task))
        if used is None or task in (None, CHECK) and used["day"] != today:
            used = {"day": today, "count": 0}
        return used

    def missing(self, task: int | str | None) -> str:
        """Why no call is left for this task, or today. Empty when there is one."""
        limits, approver = self.config.limits, self.config.approver.name
        if task is None and self._used(None)["count"] >= limits.turns_per_day:
            return (f"The limit of {limits.turns_per_day:g} model calls a day is reached. "
                    f"{approver} can let me go on with `resume`.")
        if task == CHECK:
            checks = 3 * limits.turns_per_day
            return "" if self._used(CHECK)["count"] < checks else (
                f"The limit of {checks:g} small checks a day is reached. {approver} can let me go on with `resume`.")
        if task is not None and self._used(task)["count"] >= limits.turns_per_task:
            return (f"The limit of {limits.turns_per_task:g} model calls for one task is reached. "
                    f"{approver} can let it go on with `resume {task}`.")
        return ""

    def first_time(self, task: int | str | None) -> bool:
        """Whether nobody asked this today: the approver hears of a limit once a day."""
        today, name = self._used(None)["day"], f"told:{_name(task)}"
        if self.store.get(name) == today:
            return False
        self.store.set(name, today)
        return True

    def today(self) -> str:
        """Why no call is left today, of one kind or the other."""
        return self.missing(None) or self.missing(CHECK)

    def spend(self, task: int | str | None) -> None:
        """Counts a call before it is made. Raises Paused when none is left."""
        with self._lock:
            counted = dict.fromkeys((task,) if task == CHECK else (None, task))
            for each in counted:
                used = counted[each] = self._used(each)
                if reason := self.missing(each):
                    raise Paused(reason, each)
            for each, used in counted.items():
                self.store.set(_name(each), used | {"count": used["count"] + 1})

    def give_back(self, task: int | str | None) -> None:
        """For a call that failed: it counts for the day, and not for its task. An outage would use up the calls of
        the task otherwise."""
        if isinstance(task, int):
            with self._lock:
                used = self._used(task)
                self.store.set(_name(task), used | {"count": max(0, used["count"] - 1)})

    def allow_more(self, task: int | None) -> None:
        with self._lock:
            for each in (None, CHECK) if task is None else (task,):
                self.store.set(_name(each), self._used(each) | {"count": 0})


def _name(task: int | str | None) -> str:
    return f"calls:{task or 'day'}"

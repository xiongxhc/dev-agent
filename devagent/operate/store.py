"""What the chat service remembers: messages, tasks, waits, plans, model sessions, sent messages.

One SQLite file. The threads of the service share one `Store`, the command line opens its own on the
same file. Every SQL statement here is a constant: text from the chat is only ever a bound value.
"""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from math import inf
from pathlib import Path
from string import ascii_lowercase

from devagent.operate.records import (PLAN_STATES, STATES, Message, Plan, Session, Step, Task, Wait,
                                      plan_digest)

# A plan in one of these can still change something, or waits for a decision or an answer.
OPEN_PLAN_STATES = ("proposed", "approved", "running", "waiting")

_CLOSED = ("done", "dropped")
_TASK_FIELDS = ("what", "topic", "who", "state", "next")
_SESSION_FIELDS = ("task", "codex", "turns", "base")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL,
    created REAL NOT NULL, mentions TEXT NOT NULL, parent TEXT, private INTEGER NOT NULL,
    from_bot INTEGER NOT NULL, edited INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_time ON messages (chat_id, created);
CREATE TABLE IF NOT EXISTS tasks (
    number INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, topic TEXT NOT NULL,
    who TEXT NOT NULL, state TEXT NOT NULL, next TEXT NOT NULL, chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL, private INTEGER NOT NULL, asked_by TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, task INTEGER NOT NULL, time REAL NOT NULL, who TEXT NOT NULL,
    change TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS waits (
    task INTEGER NOT NULL, person TEXT NOT NULL, chat_id TEXT NOT NULL, what TEXT NOT NULL,
    until REAL NOT NULL, asked REAL NOT NULL, answered_by TEXT, PRIMARY KEY (task, person)
);
CREATE TABLE IF NOT EXISTS plans (
    name TEXT PRIMARY KEY, task INTEGER NOT NULL, asked_by TEXT NOT NULL, operations TEXT NOT NULL,
    files TEXT NOT NULL, base TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
    created REAL NOT NULL, message_id TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    plan TEXT NOT NULL, step INTEGER NOT NULL, state TEXT NOT NULL, before TEXT NOT NULL,
    result TEXT NOT NULL, started REAL NOT NULL, PRIMARY KEY (plan, step)
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, task INTEGER, codex TEXT,
    turns INTEGER NOT NULL, base TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sent (
    key TEXT NOT NULL, message_id TEXT NOT NULL, session INTEGER, PRIMARY KEY (key, message_id)
);
CREATE TABLE IF NOT EXISTS small_values (name TEXT PRIMARY KEY, value TEXT NOT NULL);
PRAGMA user_version = 1;
"""
_VERSION = 1    # the number above. A change to a table raises both and brings older files along.


def _check(names, allowed: tuple[str, ...], kind: str) -> None:
    for name in names:
        if name not in allowed:
            raise ValueError(f"unknown {kind}: {name}")


def _message(row) -> Message:
    return Message(row["id"], row["chat_id"], row["sender"], row["text"], row["created"],
                   frozenset(json.loads(row["mentions"])), row["parent"], bool(row["private"]),
                   bool(row["from_bot"]), bool(row["edited"]))


def _task(row) -> Task:
    return Task(**{**row, "private": bool(row["private"])})


def _wait(row) -> Wait:
    return Wait(**row)


def _plan(row) -> Plan:
    return Plan(**{**row, "operations": tuple(json.loads(row["operations"])),
                   "files": json.loads(row["files"])})


def _step(row) -> Step:
    return Step(row["step"], row["state"], json.loads(row["before"]), row["result"], row["started"])


def _session(row) -> Session:
    return Session(**row)


class Store:
    def __init__(self, path, clock=time.time, wait: float = 5):
        """`wait` is how many seconds a change waits while another process writes."""
        self._clock = clock
        self._lock = threading.RLock()
        # Only its owner can read a new file. An existing one is not opened here: closing it again
        # would take away the locks SQLite holds on it in this process.
        with suppress(FileExistsError):
            Path(path).touch(mode=0o600, exist_ok=False)
        self._db = sqlite3.connect(path, timeout=wait, isolation_level=None, check_same_thread=False)
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > _VERSION:
            self._db.close()
            raise ValueError(f"{path} was written by a newer program: its tables have version "
                             f"{version}, this program knows version {_VERSION}")
        self._db.row_factory = sqlite3.Row
        # WAL belongs to the file and is switched on once, when it is new. While another process is
        # doing that, SQLite refuses at once instead of waiting, and there is nothing left to do.
        with suppress(sqlite3.OperationalError):
            self._db.execute("PRAGMA journal_mode = WAL")
        # Not every SQLite build does this in WAL mode. A power cut must not lose a started step.
        self._db.execute("PRAGMA synchronous = FULL")
        if version < _VERSION:          # new, or from before files had a version
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _change(self):
        """One transaction, all or nothing. It takes the write lock first, so what it reads is still
        true when it writes, whatever another process does."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield

    def _run(self, sql: str, *values) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, values)

    def _rows(self, sql: str, *values) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return self._db.execute(sql, values).fetchall()
            except OverflowError:       # a number from the chat, larger than any row can have
                return []

    def _one(self, make, sql: str, *values):
        return next(map(make, self._rows(sql, *values)), None)

    # messages

    def add_message(self, m: Message, kind: str = "", reason: str = "") -> bool:
        """False for an ID that is already there; its first text stays. `kind` and `reason` say why
        the bot spoke or stayed silent, for a person who looks it up."""
        return self._run(
            "INSERT INTO messages (id, chat_id, sender, text, created, mentions, parent, private, "
            "from_bot, edited, kind, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO NOTHING",
            m.id, m.chat_id, m.sender, m.text, m.created, json.dumps(sorted(m.mentions)), m.parent,
            m.private, m.from_bot, m.edited, kind, reason).rowcount == 1

    def message(self, id: str) -> Message | None:
        return self._one(_message, "SELECT * FROM messages WHERE id = ?", id)

    def recent(self, chat_id: str, limit: int = 50, after: float = 0.0, until: float = inf) -> list[Message]:
        """The newest messages said after the one time and not after the other, oldest first."""
        rows = self._rows("SELECT * FROM messages WHERE chat_id = ? AND created > ? AND created <= ? "
                          "AND kind != 'recalled' ORDER BY created DESC, rowid DESC LIMIT ?", chat_id, after, until, limit)
        return [_message(row) for row in reversed(rows)]

    def added(self, m: Message) -> list[Message]:
        """All that the same person wrote in that chat after this message. It can take that back, so there is no limit
        that would let it fall out behind what others say."""
        return [_message(row) for row in self._rows(
            "SELECT * FROM messages WHERE chat_id = ? AND sender = ? AND created > ? AND kind != 'recalled' "
            "ORDER BY created, rowid", m.chat_id, m.sender, m.created)]

    def kind(self, id: str) -> str:
        """What a message was by itself when it came."""
        return self._one(lambda row: row[0], "SELECT kind FROM messages WHERE id = ?", id) or ""

    def heard(self, id: str, kind: str, reason: str) -> None:
        """Something is done about a message after all, that is what it was then."""
        self._run("UPDATE messages SET kind = ?, reason = ? WHERE id = ?", kind, reason, id)

    def take_over(self, changes: dict[str, Message | None]) -> None:
        """Keeps these as they stand in the chat now, None is one that was recalled. That one stays without its words,
        because Feishu can deliver a message a second time. A command has had its effect and stays as it was."""
        with self._change():
            for id, now in changes.items():
                if now:
                    self._run("UPDATE messages SET text = ?, edited = 1 WHERE id = ?", now.text, id)
                else:
                    self._run("UPDATE messages SET text = '[recalled]', kind = 'recalled' WHERE id = ? "
                              "AND kind IN ('', 'ask', 'answer', 'followup', 'ignore')", id)

    def said_to(self, person: str, chat_id: str, senders: tuple[str, str], after: float,
                before: float) -> list[Message]:
        """The messages to this person from these two bot accounts in that time, without what the service sent itself.
        That is looked up now: a poll can bring its own post before that is noted."""
        return [_message(row) for row in self._rows(
            "SELECT * FROM messages WHERE chat_id = ? AND from_bot AND sender IN (?, ?) AND created > ? "
            "AND created < ? AND instr(mentions, ?) AND id NOT IN (SELECT message_id FROM sent) ORDER BY created",
            chat_id, *senders, after, before, json.dumps(person))]

    def unheard(self, m: Message) -> list[Message]:
        """What quotes this message or was written after it by the people whom it mentions, if nothing was done about
        it."""
        return [_message(row) for row in self._rows(
            "SELECT * FROM messages WHERE chat_id = ? AND created > ? AND kind = 'ignore' ORDER BY created",
            m.chat_id, m.created) if row["parent"] == m.id or row["sender"] in m.mentions]

    def leave_out(self, messages: list[Message]) -> None:
        """Notes that nothing was done about these after all, `unheard` gives them then."""
        for m in messages:
            self._run("UPDATE messages SET kind = 'ignore', reason = 'not meant for the bot' WHERE id = ?", m.id)

    def last_time(self, chat_id: str) -> float:
        rows = self._rows("SELECT max(created) FROM messages WHERE chat_id = ?", chat_id)
        return rows[0][0] or 0.0

    def prune(self, before: float) -> int:
        """Deletes messages older than this and nothing else."""
        return self._run("DELETE FROM messages WHERE created < ?", before).rowcount

    # tasks

    def add_task(self, what: str, *, who: str, asked_by: str, chat_id: str, message_id: str,
                 by: str, topic: str = "", state: str = "planned", next: str = "",
                 private: bool = False) -> Task:
        _check([state], STATES, "state")
        with self._change():
            now = self._clock()
            number = self._run(
                "INSERT INTO tasks (what, topic, who, state, next, chat_id, message_id, private, "
                "asked_by, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                what, topic, who, state, next, chat_id, message_id, private, asked_by,
                now).lastrowid
            self._note(number, now, by, "added")
            return self.task(number)

    def change_task(self, number: int, *, by: str, **fields) -> Task:
        """A task with an open plan cannot be `done`: an answer the plan waits for would no longer
        count, and the list would hide what the plan has opened. `dropped` rejects a plan that is
        only proposed. One that was approved is for the service to take back. A question without an
        end is over when its task is closed, and does not come back when that is taken up again."""
        _check(fields, _TASK_FIELDS, "field")
        if "state" in fields:
            _check([fields["state"]], STATES, "state")
        with self._change():
            old = self.task(number)
            if old is None:
                raise ValueError(f"no task {number}")
            if fields.get("state") == "done":
                plan = self._one(
                    _plan, "SELECT * FROM plans WHERE task = ? AND state IN (?, ?, ?, ?) "
                    "ORDER BY name LIMIT 1", number, *OPEN_PLAN_STATES)
                if plan:
                    raise ValueError(f"task {number} has the open plan {plan.name} ({plan.state}), "
                                     "`dropped` takes it back")
            if fields.get("state") == "dropped":
                self._run("UPDATE plans SET state = 'rejected' WHERE task = ? "
                          "AND state = 'proposed'", number)
            changes = [f"{name}: {getattr(old, name)!r} -> {value!r}"
                       for name, value in fields.items() if value != getattr(old, name)]
            if changes:
                new, now = replace(old, **fields), self._clock()
                self._run("UPDATE tasks SET what = ?, topic = ?, who = ?, state = ?, next = ?, "
                          "updated = ? WHERE number = ?",
                          new.what, new.topic, new.who, new.state, new.next, now, number)
                if new.state in _CLOSED:
                    self._run("UPDATE waits SET until = ? WHERE task = ? AND until = 9e999", now, number)
                self._note(number, now, by, ", ".join(changes))
            return self.task(number)

    def _note(self, number: int, now: float, by: str, change: str) -> None:
        self._run("INSERT INTO history (task, time, who, change) VALUES (?, ?, ?, ?)",
                  number, now, by, change)

    def task(self, number: int) -> Task | None:
        return self._one(_task, "SELECT * FROM tasks WHERE number = ?", number)

    def tasks(self, *, private: bool, state: str | None = None,
              word: str | None = None) -> list[Task]:
        """The open tasks, or the ones in `state`, by number. Private ones only with `private=True`.
        `word` is looked for in who, topic and what."""
        return [task for task in map(_task, self._rows("SELECT * FROM tasks ORDER BY number"))
                if (private or not task.private)
                and (task.state == state if state else task.state not in _CLOSED)
                and (not word or any(word.casefold() in text.casefold()
                                     for text in (task.who, task.topic, task.what)))]

    def history(self, number: int) -> list[tuple[float, str, str]]:
        """When, who, what changed; oldest first."""
        return [tuple(row) for row in self._rows(
            "SELECT time, who, change FROM history WHERE task = ? ORDER BY id", number)]

    # waits

    def add_wait(self, task: int, person: str, chat_id: str, what: str, until: float) -> None:
        """A task has one question for each person, a new one takes the place of the last."""
        self._run("INSERT OR REPLACE INTO waits (task, person, chat_id, what, until, asked) "
                  "VALUES (?, ?, ?, ?, ?, ?)", task, person, chat_id, what, until, self._clock())

    def wait(self, task: int, person: str) -> Wait | None:
        """The task's last question to this person, also when it is answered or expired."""
        return self._one(_wait, "SELECT * FROM waits WHERE task = ? AND person = ?", task, person)

    def questions(self, task: int) -> list[Wait]:
        """The task's open questions, the oldest first."""
        return [_wait(row) for row in self._rows(
            "SELECT * FROM waits WHERE task = ? AND answered_by IS NULL AND until >= ? ORDER BY rowid",
            task, self._clock())]

    def waits(self, chat_id: str, at: float | None = None) -> dict[str, tuple[int, ...]]:
        """Person -> the tasks that wait for them in this chat, now or `at` the time of a message that is read later.
        A question that was asked after it does not count, but the clocks can be a minute apart, and a question is
        there before its post comes back. A closed task waits for nobody."""
        at = self._clock() if at is None else at
        found: dict[str, tuple[int, ...]] = {}
        for row in self._rows(
                "SELECT person, task FROM waits WHERE chat_id = ? AND answered_by IS NULL "
                "AND until >= ? AND asked - 60 <= ? "
                "AND task NOT IN (SELECT number FROM tasks WHERE state IN (?, ?)) ORDER BY task",
                chat_id, at, at, *_CLOSED):
            found[row["person"]] = found.get(row["person"], ()) + (row["task"],)
        return found

    def answered_with(self, message_id: str) -> Wait | None:
        """The question that this message was noted as the answer to."""
        return self._one(_wait, "SELECT * FROM waits WHERE answered_by = ?", message_id)

    def open_again(self, message_id: str) -> None:
        """This is no answer any more. The question keeps its time, so what was written since can be the answer."""
        self._run("UPDATE waits SET answered_by = NULL WHERE answered_by = ?", message_id)

    def last_answer(self, task: int) -> Wait | None:
        """The last question of a task that was answered."""
        return self._one(_wait, "SELECT * FROM waits WHERE task = ? AND answered_by IS NOT NULL "
                         "ORDER BY asked DESC LIMIT 1", task)

    def unanswered(self, task: int) -> bool:
        """Whether somebody was asked something for this task and never answered, also when that is over."""
        return bool(self._rows("SELECT 1 FROM waits WHERE task = ? AND answered_by IS NULL", task))

    def needless(self) -> list[Wait]:
        """The questions without an answer whose task was closed since. One of a plan has an end of its own."""
        return [_wait(row) for row in self._rows(
            "SELECT * FROM waits WHERE answered_by IS NULL AND until > 0 AND until <= ? "
            "AND task IN (SELECT number FROM tasks WHERE state IN (?, ?))", self._clock(), *_CLOSED)]

    def answer_wait(self, task: int, person: str, message_id: str) -> bool:
        """True for the first answer only. If it came in time is for the caller to know: `waits`
        leaves out what has expired."""
        try:
            return self._run("UPDATE waits SET answered_by = ? WHERE task = ? AND person = ? "
                             "AND answered_by IS NULL", message_id, task, person).rowcount == 1
        except OverflowError:           # a number from the model, larger than any task can have
            return False

    # plans

    def add_plan(self, task: int, *, asked_by: str, operations, files: dict[str, str],
                 base: str, after: str = "") -> Plan:
        """The task's next plan: 7a, then 7b. An earlier one that is still open is replaced. `after` is the plan that
        was open when this one was made. If it has ended since, for example with a rejection, that is a ValueError."""
        operations = list(operations)
        with self._change():
            if after and (state := self.plan(after).state) not in OPEN_PLAN_STATES:
                raise ValueError(f"plan {after} is {state} now, and this one was made before that")
            count = self._rows("SELECT count(*) FROM plans WHERE task = ?", task)[0][0]
            if count == len(ascii_lowercase):
                raise ValueError(f"task {task} has no plan letter left")
            name = f"{task}{ascii_lowercase[count]}"
            self._run("UPDATE plans SET state = 'replaced' WHERE task = ? AND state = 'proposed'",
                      task)
            self._run(
                "INSERT INTO plans (name, task, asked_by, operations, files, base, digest, state, "
                "created) VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?)",
                name, task, asked_by, json.dumps(operations), json.dumps(files), base,
                plan_digest(name, operations, files, base), self._clock())
            return self.plan(name)

    def plan(self, name: str) -> Plan | None:
        return self._one(_plan, "SELECT * FROM plans WHERE name = ?", name)

    def newest_plan(self, task: int) -> Plan | None:
        return self._one(_plan, "SELECT * FROM plans WHERE task = ? ORDER BY name DESC LIMIT 1",
                         task)

    def plan_for_message(self, message_id: str | None) -> Plan | None:
        return self._one(_plan, "SELECT * FROM plans WHERE message_id = ?", message_id)

    def plans(self, state: str) -> list[Plan]:
        return [_plan(row) for row in self._rows(
            "SELECT * FROM plans WHERE state = ? ORDER BY rowid", state)]

    def change_plan(self, name: str, *, state: str | None = None, message_id: str | None = None,
                    was: str | None = None) -> Plan:
        """With `was`, only a plan in that state is changed. Of two approvals at the same time one
        gets a ValueError."""
        if state is not None:
            _check([state], PLAN_STATES, "state")
        with self._change():
            if not self._run("UPDATE plans SET state = coalesce(?, state), "
                             "message_id = coalesce(?, message_id) "
                             "WHERE name = ? AND state = coalesce(?, state)",
                             state, message_id, name, was).rowcount:
                plan = self.plan(name)
                raise ValueError(f"plan {name} is {plan.state}, not {was}" if plan
                                 else f"no plan {name}")
            return self.plan(name)

    # steps of a running plan

    def start_step(self, plan_name: str, index: int, before: dict) -> None:
        """A step starts once: a second start would run it again and lose what undo needs."""
        if not self._run("INSERT INTO steps (plan, step, state, before, result, started) "
                         "VALUES (?, ?, 'started', ?, '', ?) ON CONFLICT (plan, step) DO NOTHING",
                         plan_name, index, json.dumps(before), self._clock()).rowcount:
            raise ValueError(f"step {index} of plan {plan_name} was already started")

    def finish_step(self, plan_name: str, index: int, result: str) -> None:
        self._end_step("UPDATE steps SET state = 'done', result = ? WHERE plan = ? AND step = ? "
                       "AND state = 'started'", plan_name, index, result)

    def undo_step(self, plan_name: str, index: int, result: str) -> None:
        self._end_step("UPDATE steps SET state = 'undone', result = ? WHERE plan = ? AND step = ? "
                       "AND state IN ('started', 'done')", plan_name, index, result)

    def _end_step(self, sql: str, plan_name: str, index: int, result: str) -> None:
        """What was taken back stays so: a later check that passes must not call it done."""
        with self._change():
            if not self._run(sql, result, plan_name, index).rowcount:
                step = self.steps(plan_name).get(index)
                raise ValueError(f"step {index} of plan {plan_name} is already {step.state}" if step
                                 else f"step {index} of plan {plan_name} was never started")

    def steps(self, plan_name: str) -> dict[int, Step]:
        return {row["step"]: _step(row) for row in self._rows(
            "SELECT * FROM steps WHERE plan = ? ORDER BY step", plan_name)}

    # model sessions

    def add_session(self, chat_id: str, task: int | None = None) -> Session:
        return self.session(self._run(
            "INSERT INTO sessions (chat_id, task, turns, base) VALUES (?, ?, 0, '')",
            chat_id, task).lastrowid)

    def session(self, id: int) -> Session | None:
        return self._one(_session, "SELECT * FROM sessions WHERE id = ?", id)

    def session_for_task(self, task: int) -> Session | None:
        return self._one(_session, "SELECT * FROM sessions WHERE task = ? ORDER BY id DESC LIMIT 1",
                         task)

    def change_session(self, id: int, **fields) -> Session:
        _check(fields, _SESSION_FIELDS, "field")
        with self._change():
            old = self.session(id)
            if old is None:
                raise ValueError(f"no session {id}")
            new = replace(old, **fields)
            self._run("UPDATE sessions SET task = ?, codex = ?, turns = ?, base = ? WHERE id = ?",
                      new.task, new.codex, new.turns, new.base, id)
            return self.session(id)

    # messages the bot sent

    def sent(self, key: str) -> str | None:
        """The first message sent under this key, so a retry does not post it twice."""
        return self._one(lambda row: row[0],
                         "SELECT message_id FROM sent WHERE key = ? ORDER BY rowid", key)

    def mark_sent(self, key: str, message_id: str, session: int | None) -> None:
        """A second message under the same key is kept too, people may quote either of them."""
        self._run("INSERT INTO sent (key, message_id, session) VALUES (?, ?, ?) "
                  "ON CONFLICT DO NOTHING", key, message_id, session)

    def session_of_sent(self, message_id: str) -> int | None:
        return self._one(lambda row: row[0], "SELECT session FROM sent WHERE message_id = ?",
                         message_id)

    def is_ours(self, message_id: str) -> bool:
        return bool(self._rows("SELECT 1 FROM sent WHERE message_id = ?", message_id))

    # small values

    def get(self, name: str, default=None):
        rows = self._rows("SELECT value FROM small_values WHERE name = ?", name)
        return json.loads(rows[0][0]) if rows else default

    def set(self, name: str, value) -> None:
        self._run("INSERT OR REPLACE INTO small_values (name, value) VALUES (?, ?)",
                  name, json.dumps(value))

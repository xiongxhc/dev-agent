"""The service: messages in, commands, the clock. The real store, outbox, plans and turns, a chat and a
worker that play given parts, and lanes that wait until the test runs them."""

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from devagent.operate.calls import CHECK
from devagent.operate.config import Config, Extensions, Limits, Person, Repository
from devagent.operate.feishu import FORMATTING_LOST, FeishuError
from devagent.operate.operations import Failed, WaitForAnswer, Waiting
from devagent.operate.outbox import Outbox
from devagent.operate.prompt import MEANT_SCHEMA
from devagent.operate.records import Message
from devagent.operate.service import Service
from devagent.operate.store import Store
from devagent.operate.worker import ACTION_SCHEMA, Turn, WorkerError, action_of

BOT, SAM, ALEX, KIM = Person("ou_bot", "Helper"), Person("ou_sam", "Sam"), "ou_alex", "ou_kim"     # Sam approves
TEAM, OTHER_TEAM, PRIVATE = "oc_team", "oc_other", "oc_private"
WEB = "services/web/web.service"


class Chat:
    """In place of `Feishu`: keeps what was posted, `said` is what a poll finds, and `there` how each message that
    people wrote stands in the chat now."""

    def __init__(self):
        self.posts, self.said, self.there, self.down = [], [], {}, False

    def names(self, chat_id):
        return {ALEX: "Alex", KIM: "Kim", SAM.id: "Sam"}

    def send(self, chat_id, text, *, key, mention=(), reply_to=None):
        for post in self.posts:            # Feishu posts a key only once and gives the same message again
            if post.key == key:
                return post.id
        if self.down:
            raise FeishuError("Feishu gave no usable answer to POST /im/v1/messages (ConnectionError)")
        self.posts.append(SimpleNamespace(id=f"om_bot{len(self.posts) + 1}", chat=chat_id, text=text, key=key,
                                          mention=[person for person, _ in mention], reply_to=reply_to))
        return self.posts[-1].id

    def send_file(self, chat_id, name, data, *, key):
        return self.send(chat_id, f"[file: {name}]", key=key)

    def message(self, message_id):
        return next((each for each in self.said if each.id == message_id), self.there.get(message_id))

    def current(self, message):
        return self.there.get(message.id, message)

    def react(self, message_id, emoji="Typing"):
        return "reaction"

    def unreact(self, message_id, reaction_id):
        pass

    def since(self, chat_id, after):
        return [each for each in self.said if each.chat_id == chat_id and each.created > after][:500]


class Model:
    """In place of `Worker`: gives the next of `answers`. One can be a function that is called for it."""

    def __init__(self):
        self.answers, self.prompts, self.stops, self.folders, self.pruned = [], [], 0, {}, []

    def put(self, id, files):
        self.folders[id] = dict(files)

    def files(self, id):
        return {path[5:]: data for path, data in self.folders[id].items() if path.startswith("repo/")}

    def drop(self, id, session=None):
        del self.folders[id]

    def prune(self, days):
        self.pruned.append(days)

    def turn(self, id, prompt, session=None, schema=ACTION_SCHEMA):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        answer = answer() if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        answer = action_of(answer) if schema is ACTION_SCHEMA else answer
        return Turn(answer, session or f"codex{len(self.prompts)}", 100)

    def stop(self):
        self.stops += 1


class Main:
    """In place of `GitHub`: one commit with one file."""

    def head(self):
        return "c0"

    def snapshot(self, commit, folders):
        return {WEB: b"port=80\n"}

    def differs(self, base, commit, paths):
        return []


class Lanes:
    """In place of the threads. A lane in `held` is busy with something that does not end."""

    def __init__(self):
        self.work, self.held = [], set()

    def __call__(self, lane, function):
        self.work.append((lane, function))

    def run(self):
        while found := next((each for each in self.work if each[0] not in self.held), None):
            self.work.remove(found)
            found[1]()


class World:
    """One service on one data folder. `restart` leaves nothing but the folder, the chat and the worker."""

    def __init__(self, folder, polled=True, **limits):
        repository = Repository("example/web", "main", Path("token"), ("services/",), ("services/",),
                                {"services/": ("tests",)})
        self.config = Config("cli_app", Path("secret"), BOT, "tenant", SAM, {TEAM: "Team", OTHER_TEAM: "Other team"},
                             {}, folder, ZoneInfo("Europe/Paris"), ("worker",), "model", "medium", (repository,), None,
                             Limits(**limits), {})
        self.now, self.count = 1_800_000_000.0, 0
        self.chat, self.model, self.registry = Chat(), Model(), {}
        self.start(polled)

    def start(self, polled=True):
        """`polled`: the first poll, for which everything waits, is back already."""
        def clock():
            return self.now

        self.lanes, self.store = Lanes(), Store(self.config.data / "operate.db", clock)
        outbox = Outbox(self.chat, self.store, bot=BOT, approver=SAM, clock=clock, sleep=lambda seconds: None)
        self.service = Service(self.config, self.store, self.chat, self.model, outbox, self.registry,
                               [(self.config.repositories[0], Main())], Extensions([], {}, None), submit=self.lanes,
                               clock=clock)
        if polled:
            self.service.catch_up()

    def restart(self, polled=True):
        self.store.close()
        self.start(polled)

    def write(self, text, sender=ALEX, chat=TEAM, **fields):
        """A message that is there but not delivered."""
        self.now, self.count = self.now + 1, self.count + 1
        message = Message(f"om_{self.count}", chat, sender, text, **{"created": self.now, "private": chat == PRIVATE,
                                                                     **fields})
        self.chat.there[message.id] = message
        return message

    def say(self, text, *answers, wait=True, **fields):
        """Someone writes and the listener delivers it. The texts that the bot posted after that."""
        before, message = len(self.chat.posts), self.write(text, **fields)
        self.model.answers += answers
        self.service.handle(message)
        if wait:
            self.lanes.run()
            self.now += self.config.limits.pause_seconds
            self.service.tick()
            self.lanes.run()
        return [post.text for post in self.chat.posts[before:]]


def to_bot(**fields):
    return {"mentions": frozenset({BOT.id}), **fields}


def raising(error):
    raise error


def reply(text="Done.", **more):
    return {"action": "reply", "text": text, **more}


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.store.close()


# messages in

def test_a_message_from_elsewhere_is_not_even_stored(world):
    for fields in (to_bot(chat="oc_unknown"), {"chat": PRIVATE}, {"chat": PRIVATE, "sender": KIM}):
        assert world.say("which port?", **fields) == []
        assert world.store.message(f"om_{world.count}") is None
    assert world.model.prompts == []


def test_a_message_that_comes_twice_is_handled_once(world):
    message = world.write("which port?", **to_bot())
    world.model.answers = [reply("Port 80.")]
    for _ in range(3):
        world.service.handle(message)
        world.now += 10
        world.service.tick()
        world.lanes.run()
    assert [post.text for post in world.chat.posts] == ["Port 80."]


def test_a_request_is_read_when_its_author_pauses(world):
    world.say("which port", wait=False, **to_bot())
    world.now += 8
    world.say("does the web service use?", wait=False)
    world.now += 9
    world.service.tick()
    world.lanes.run()
    assert world.chat.posts == []
    world.model.answers, world.now = [reply("Port 80.")], world.now + 1
    world.service.tick()
    assert [lane for lane, _ in world.lanes.work] == ["say", "turn"]        # the sign that it was heard, and the work
    world.lanes.run()
    assert [post.text for post in world.chat.posts] == ["Port 80."]
    assert "which port" in world.model.prompts[0] and "does the web service use?" in world.model.prompts[0]


# stop

STOPPED = "Everything is stopped. Mention me with `resume` and I go on."
TAKES_BACK = "Nothing new starts. I am taking back plan 1a. Mention me with `resume` and I go on."


def fail(*args, **kwargs):
    raise sqlite3.OperationalError("database or disk is full")


def test_stop_works_while_everything_else_is_held_up(world):
    world.lanes.held = {"chat", "turn", "plan", "read"}
    message = world.write("stop", sender=SAM.id)            # the approver needs no mention
    world.service.handle(message)
    assert world.service.halted(None)                       # on the listener's own thread
    world.lanes.run()
    assert world.model.stops == 1
    assert [(post.text, post.reply_to) for post in world.chat.posts] == [(STOPPED, message.id)]
    world.restart()
    assert world.service.halted(None)


@pytest.mark.parametrize("broken", [("_run",), ("_run", "_rows")], ids=["full", "not readable"])
def test_stop_works_when_it_cannot_be_saved(world, monkeypatch, broken):
    message = world.write("stop", sender=SAM.id)
    with monkeypatch.context() as patch:
        for name in broken:
            patch.setattr(world.store, name, fail)
        with pytest.raises(sqlite3.OperationalError):       # so that it comes again
            world.service.handle(message)
        world.lanes.run()
        assert world.service.halted(None) and world.model.stops == 1
        assert world.chat.posts == []                       # a restart would not know of it
    world.service.handle(message)
    world.lanes.run()
    assert [post.text for post in world.chat.posts] == [STOPPED]
    world.restart()
    assert world.service.halted(None)


@pytest.mark.parametrize("error", [WorkerError("The worker took too long and was stopped."), OSError(28, "disk full")])
def test_the_answer_says_when_the_model_could_not_be_stopped(world, error):
    world.model.stop = lambda: raising(error)
    assert world.say("stop", sender=SAM.id) == [
        "Nothing new starts. The model may still be at work. Mention me with `resume` and I go on."]
    assert world.service.halted(None)


def test_a_stop_of_the_worker_that_hangs_is_tried_for_ten_seconds_and_not_ten_times(world, monkeypatch):
    now, tries = [0.0], []

    def hang():
        now[0] += 30
        tries.append(now[0])
        raise WorkerError("The worker took too long and was stopped.")

    def turn():
        world.service.handle(world.write("stop", sender=SAM.id))
        world.lanes.run()
        raise WorkerError("The model was stopped.")

    world.model.stop = hang
    monkeypatch.setattr("devagent.operate.service.time.monotonic", lambda: now[0])
    assert "may still be at work" in world.say("which port?", turn, **to_bot())[0] and len(tries) == 1


def test_only_the_approver_stops_everything(world):
    assert world.say("stop", **to_bot()) == ["Only Sam can stop everything."]
    assert world.say("stop") == []
    assert world.say("stop", chat="oc_unknown", sender=SAM.id) == []
    assert world.say("stop", sender=SAM.id, mentions=frozenset({KIM})) == []         # said to Kim
    assert not world.service.halted(None) and world.model.stops == 0


@pytest.mark.parametrize("text", [
    "please stop", "Stop now!!", "stop everything", "stop all", "Stop, please", "stop please now", "停一下", "暂停。", "停下",
    "请停一下", "请停止", "先停一下", "请先停一下！"])
def test_a_stop_in_other_words_counts_when_it_is_said_to_the_bot(world, text):
    assert world.say(text, sender=SAM.id) == [] and not world.service.halted(None)     # can be said to somebody else
    world.say(text, reply("Only Sam can stop everything."), **to_bot())
    assert not world.service.halted(None)                   # Alex
    assert world.say(text, sender=SAM.id, **to_bot()) == [STOPPED] and world.service.halted(None)


@pytest.mark.parametrize("text", ["please stop 1", "stop 1 please", "Stop task 1.", "stop plan 1a", "stop 1a, please"])
def test_a_stop_of_a_task_in_other_words_counts_too(world, text):
    add_task(world)
    assert world.say(text, sender=SAM.id, **to_bot()) == ["Task 1 is dropped."]
    assert world.say("please stop using port 80", reply("Which one then?"), sender=SAM.id, **to_bot()) == [
        "Which one then?"]


def test_a_stop_in_other_words_that_mentions_somebody_else_stays_as_it_was_written(world):
    both = {"sender": SAM.id, "mentions": frozenset({BOT.id, KIM})}
    assert world.say("please stop", reply("Kim, this is for you."), **both) == ["Kim, this is for you."]
    assert "please stop" in world.model.prompts[-1] and not world.service.halted(None)
    assert world.store.message(f"om_{world.count}").text == "please stop"


APPROVES = "This does not count as a command. To approve, write `approve 1a` and nothing else."


@pytest.mark.parametrize("text, answer", [
    ("approve plan 1a", APPROVES), ("Approved 1a!", APPROVES), ("yes, go ahead with 1a", APPROVES),
    ("同意1a，谢谢", APPROVES), ("I reject 1a", APPROVES.replace("approve", "reject")),
    ("ok, reject 1a", APPROVES.replace("approve", "reject")), ("aprove 1a", APPROVES), ("1a approv", APPROVES),
    ("approve 1a now", APPROVES), ("I agree with 1a", APPROVES), ("好，1a", APPROVES), ("1a 同意吧", APPROVES),
    ("1a needs port 81", None), ("what does 1a do?", None), ("ok, but use port 81 in 1a", None), ("1a ok?", None),
    ("1a approved？", None), ("approve 1a if the page is up", None), ("approve 1a tomorrow", None),
    ("approved 11a", None), ("1ab ok", None), ("approved 1a. " + "Then look at the page and tell us. " * 9, None)])
def test_an_approval_that_misses_the_exact_words_gets_them(world, text, answer):
    open_plans(world, "8080")
    assert world.say(text) == []                            # Alex
    assert world.say(text, sender=SAM.id, mentions=frozenset({KIM})) == []
    assert world.say(text, sender=SAM.id) == ([answer] if answer else [])
    said = world.say(text, *[] if answer else [reply("I see.")], sender=SAM.id, **to_bot())
    assert said == [answer or "I see."] and world.store.plan("1a").state == "proposed"
    assert world.say("ok", sender=SAM.id, parent=world.store.plan("1a").message_id) == [APPROVES]


def open_plans(world, *ports):
    """Plans 1a, 2a and so on wait for approval, each from a request of its own."""
    world.registry["open_port"] = world.port = Port()
    for port in ports:
        world.say(f"publish port {port}", propose(port), **to_bot())
        world.now += 600


EACH = ("This does not count as a command. To approve, write `approve 1a` and `approve 2a`, each in a message of its "
        "own.")
ONE_BY_ONE = "This does not count as a command. Send one message for each plan."


@pytest.mark.parametrize("text, answer", [
    ("approve 1a, 2a", EACH), ("approve 1a and 2a", EACH), ("1a and 2a approved", EACH), ("同意 1a 2a", EACH),
    ("1a和2a，好的", EACH), ("reject 1a/2a", EACH.replace("approve", "reject")),
    ("approve 1a, 2a, 3a, 4a", EACH.replace("2a`,", "2a` and `approve 3a`,")),              # three are enough
    ("approve 1a and 9a", APPROVES), ("approve 1a\nreject 2a", ONE_BY_ONE), ("1a 同意，2a 不同意", ONE_BY_ONE),
    ("approve 8a, reject 9a", None)])
def test_each_plan_that_an_approval_names_gets_its_words(world, text, answer):
    open_plans(world, "8080", "8081", "8082", "8083")
    assert world.say(text, sender=SAM.id) == ([answer] if answer else [])
    assert [plan.name for plan in world.store.plans("proposed")] == ["1a", "2a", "3a", "4a"]


@pytest.mark.parametrize("state", ["expired", "replaced", "rejected", "done"])
def test_a_yes_to_a_plan_that_is_not_open_any_more_gets_the_answer_of_the_exact_word(world, state):
    open_plans(world, "8080", "8081")
    old = world.store.change_plan("1a", state=state).message_id
    exact = world.say("approve", sender=SAM.id, parent=old)
    assert exact[0].startswith("Plan 1a ") and state in exact[0]
    for text in ("approved", "ok", "同意，谢谢", "yes, approve 1a please"):
        assert world.say(text, sender=SAM.id, parent=old) == exact
    for fields in ({}, to_bot()):                           # silence would look like an approval
        assert world.say("approved 1a", sender=SAM.id, **fields) == exact == world.say("approve 1a", sender=SAM.id)
    assert world.say("approved 2a", sender=SAM.id, parent=old) == ["Your message quotes plan 1a but names 2a."]


def test_each_plan_that_an_approval_names_gets_its_answer_also_when_only_some_are_open(world):
    open_plans(world, "8080", "8081", "8082")
    done, rejected = (world.say(f"approve {world.store.change_plan(name, state=state).name}", sender=SAM.id)[0]
                      for name, state in (("1a", "done"), ("2a", "rejected")))
    assert world.say("approve 1a and 2a", sender=SAM.id) == [f"{done} {rejected}"]
    assert world.say("approve 2a, 3a", sender=SAM.id) == [APPROVES.replace("1a", "3a") + f" {rejected}"]
    assert world.say("approve 1a, reject 2a", sender=SAM.id) == [ONE_BY_ONE]


@pytest.mark.parametrize("text", ["approved", "I approve", "同意，谢谢"])
def test_a_yes_to_something_else_never_gets_the_words_for_an_open_plan(world, text):
    """Sam would copy them, and a port would be open that they never agreed to."""
    open_plans(world, "8080")
    expired = world.store.plan("1a").message_id
    world.now += 23 * 3600
    open_plans(world, "8081")
    world.now += 3600
    status(world)
    assert "Plan 1a has expired" in world.say(text, sender=SAM.id, parent=expired)[0]
    asked_by_another_program(world, "@Sam may I merge the change of the docs?", SAM.id)
    quoted = {"sender": SAM.id, "parent": world.chat.said[0].id}
    assert world.say(text, meant("answer", None), reply("I pass it on."), **quoted) == ["I pass it on."]
    assert "may I merge the change" in world.model.prompts[-1]
    own = world.chat.posts[-1].id
    for where in ({"parent": own}, to_bot(), to_bot(chat=OTHER_TEAM), {"chat": PRIVATE}):
        assert world.say(text, reply("To what?"), sender=SAM.id, **where) == ["To what?"]
    assert world.store.plan("2a").state == "proposed" and world.port.log == []


@pytest.mark.parametrize("quotes", [False, True])
def test_a_near_approval_is_the_answer_when_a_task_waits_for_the_approver(world, quotes):
    """Another plan is open, but it was not asked about that one."""
    world.registry["open_port"] = Port()
    world.say("publish port 8080", propose(), **to_bot())
    question = {"action": "wait", "text": "May I change the title?", "person": SAM.id, "updates": []}
    world.say("change the title, but ask Sam first", question, **to_bot(sender=KIM))
    said = {"parent": world.chat.posts[-1].id} if quotes else to_bot()
    assert world.say("approved", meant("answer", 2), reply("I change it."), sender=SAM.id, **said) == ["I change it."]
    assert world.store.plan("1a").state == "proposed"


@pytest.mark.parametrize("text", ["yes, go ahead with 1a", "同意1a，谢谢"])
def test_a_yes_that_names_a_plan_gets_the_words_also_while_a_task_waits_for_the_approver(world, text):
    """No small check is made, it could take this for small talk, and the plan would expire."""
    open_plans(world, "8080")
    add_task(world, "change the title")
    wait_for(world, 2)
    asked = len(world.model.prompts)
    assert world.say(text, sender=SAM.id) == [APPROVES] and len(world.model.prompts) == asked
    assert world.store.wait(2, SAM.id).answered_by is None


@pytest.mark.parametrize("quotes, text", [(False, "approve 1a"), (False, "同意1a"), (True, "approve")])
def test_the_exact_words_approve_a_plan_also_while_its_own_task_waits_for_the_approver(world, quotes, text):
    open_plans(world, "8080")
    wait_for(world, 1)
    parent = world.store.plan("1a").message_id if quotes else None
    assert world.say(text, sender=SAM.id, parent=parent)[0].startswith("Plan 1a is approved")
    assert world.store.wait(1, SAM.id).answered_by is None


def test_the_name_of_another_plan_is_no_answer_to_the_plan_that_is_quoted(world):
    waiting_plan(world)
    wait_for(world, 1)
    said = world.say("approve 2a", sender=SAM.id, parent=world.store.plan("1a").message_id)
    assert said == ["Your message quotes plan 1a but names 2a."] and world.store.wait(1, SAM.id).answered_by is None


@pytest.mark.parametrize("quotes, text", [
    (True, "yes"), (True, "ok, go ahead"), (True, "同意"), (False, "yes, 1a"), (False, "approve 1a")])
@pytest.mark.parametrize("asks", [True, False], ids=["it asks the approver", "it waits for something else"])
def test_a_yes_to_a_plan_that_waits_for_it_is_the_answer(world, asks, quotes, text):
    waiting_plan(world)
    world.store._run("UPDATE plans SET operations = ?", json.dumps(
        [{"name": "open_port", "args": {"port": "8080", "what": "Shall I go on?"}}]))
    add_task(world, "change the title")
    wait_for(world, 1 if asks else 2)
    parent = world.store.plan("1a").message_id if quotes else None
    said = world.say(text, *[meant()] * asks, sender=SAM.id, parent=parent)
    assert said == ([] if asks else ["Plan 1a was already decided, it is waiting."])
    assert (world.store.wait(1 if asks else 2, SAM.id).answered_by is not None) is asks


def test_a_private_plan_is_not_named_to_a_group_that_nearly_approves_it(world):
    world.registry["open_port"] = Port()
    world.say("publish port 8080", propose(), sender=SAM.id, chat=PRIVATE)
    for text in ("approved", "approve plan 1a"):
        assert world.say(text, reply("Which plan?"), sender=SAM.id, **to_bot()) == ["Which plan?"]
    assert world.say("approve plan 1a", sender=SAM.id, chat=PRIVATE) == [APPROVES]
    world.store.change_plan("1a", state="done")
    assert world.say("approved 1a", reply("Which plan?"), sender=SAM.id, **to_bot()) == ["Which plan?"]


def test_an_edited_stop_counts(world):
    assert world.say("stop", sender=SAM.id, edited=True) == [STOPPED]


class Port:
    """A harmless operation. What it changed is outside of the service and survives a restart."""
    name, about, approval, stage, limit = "open_port", "Opens a port. port: its number", "always", 2, 3600
    files = words = ()

    def __init__(self):
        self.log, self.open, self.ready = [], set(), True

    def describe(self, plan, args):
        return f"Open port {args['port']}"

    def check(self, plan, args):
        pass

    def before(self, plan, args):
        return {}

    def run(self, plan, args):
        self.log.append(f"open {args['port']}")
        self.open.add(args["port"])

    def verify(self, plan, args, before):
        if not self.ready:
            raise Waiting("waiting for the port to answer")
        if args["port"] not in self.open:
            raise Failed("the port is not open")
        return "it answers"

    def undo(self, plan, args, before):
        self.log.append(f"close {args['port']}")
        self.open.discard(args["port"])


class Restart(Port):
    """Free for an order of the approver."""
    name, about, approval, words = "restart", "Restarts a service. service: its name", "unless_approver", ("restart",)

    def describe(self, plan, args):
        return f"Restart {args['service']}"

    def run(self, plan, args):
        self.log.append(f"restart {args['service']}")

    def verify(self, plan, args, before):
        return "it runs again"

    def undo(self, plan, args, before):
        raise Failed("a restart cannot be taken back")


def propose(port="8080"):
    return {"action": "propose_plan", "text": f"Publish port {port}", "updates": [],
            "operations": [{"name": "open_port", "args": [{"name": "port", "value": port}]}]}


def waiting_plan(world, **where):
    """Plan 1a, approved and on its way, while the port does not answer yet."""
    world.registry["open_port"] = world.port = Port()
    world.port.ready = False
    world.say("publish port 8080", propose(), **where or to_bot())
    world.store.change_plan("1a", state="approved", was="proposed")
    world.service.plans.run("1a")
    assert world.store.plan("1a").state == "waiting" and world.port.open == {"8080"}


def test_stop_takes_back_a_plan_at_work(world):
    waiting_plan(world)
    said = world.say("stop", sender=SAM.id)
    assert len(said) == 2 and TAKES_BACK in said and all("1a" in text for text in said)     # and how the plan ended
    assert world.port.log == ["open 8080", "close 8080"] and world.store.plan("1a").state == "undone"


def test_stop_does_not_call_a_plan_stopped_that_still_runs(world):
    waiting_plan(world)
    world.lanes.held = {"chat", "turn", "plan"}
    assert world.say("stop", sender=SAM.id) == [TAKES_BACK]
    assert world.port.open == {"8080"}
    world.lanes.held = set()
    world.lanes.run()
    assert world.port.open == set()


@contextmanager
def threads(world):
    """Real threads in place of the lanes, one for each. It ends when all work is done, also what other work left."""
    lanes, left, counting = defaultdict(lambda: ThreadPoolExecutor(1)), Counter(), Lock()

    def count(number):
        with counting:
            left["work"] += number

    def submit(lane, work):
        count(1)
        lanes[lane].submit(lambda: (work(), count(-1)))

    world.service.submit = submit
    yield
    limit = time.monotonic() + 10
    while left["work"] and time.monotonic() < limit:
        time.sleep(.01)
    assert not left["work"]
    for lane in lanes.values():
        lane.shutdown()


def test_a_turn_that_begins_together_with_stop_ends_too(world):
    begun, ended = Event(), []

    def turn():                            # it takes no notice of a stop from right before it
        begun.set()
        limit = time.monotonic() + 5
        while world.model.stops < 2 and time.monotonic() < limit:
            time.sleep(.01)
        ended.append(len(world.chat.posts))
        raise WorkerError("The model was stopped.")

    world.model.answers = [turn]
    with threads(world):
        world.service.handle(world.write("which port?", **to_bot()))
        world.now += 10
        world.service.tick()
        assert begun.wait(5)
        world.service.handle(world.write("stop", sender=SAM.id))
    assert ended == [0] and [post.text for post in world.chat.posts] == [STOPPED]


# errors

def test_an_error_is_logged_without_a_word_from_the_chat_and_told_once(world, caplog):
    def turn():
        raise ValueError("the secret plan")

    assert world.say("the secret plan", turn, **to_bot()) == [
        "Something went wrong on my side (ValueError). Please try again. If it stays like that, Sam can find the "
        "place in my log."]
    [line] = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert re.fullmatch(r"Message om_1: ValueError in test_operate_service.py, line \d+", line)
    assert "secret" not in caplog.text
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]      # and the lane goes on


# resume

GOES_ON = "I go on. What I had not answered yet has to be asked again."
AGAIN = " What waited for that goes on by itself, everything else needs a new message."


def test_resume_lets_it_go_on(world):
    world.say("stop", sender=SAM.id)
    assert world.say("resume", sender=SAM.id, **to_bot()) == [GOES_ON]
    assert not world.service.halted(None)
    world.restart()
    assert not world.service.halted(None)
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]


def test_stop_and_resume_count_in_the_order_in_which_they_were_written(world):
    first, resume, stop = (world.write(text, sender=SAM.id, **to_bot()) for text in ("stop", "resume", "stop"))
    for message, halted in ((stop, True), (resume, True), (first, True)):
        world.service.handle(message)
        world.lanes.run()
        assert world.service.halted(None) is halted
    assert [post.reply_to for post in world.chat.posts] == [stop.id, first.id]
    late, resume = (world.write(text, sender=SAM.id, **to_bot()) for text in ("stop", "resume"))
    stops = world.model.stops
    for message in (resume, late):
        world.service.handle(message)
        world.lanes.run()
        assert not world.service.halted(None)
    assert world.model.stops == stops and world.chat.posts[-1].reply_to == resume.id
    world.restart()
    assert not world.service.halted(None)


def test_only_a_new_message_of_the_approver_resumes(world):
    world.say("stop", sender=SAM.id)
    assert world.say("resume", sender=SAM.id, edited=True, **to_bot()) == [
        "An edited message does not let me go on, send `resume` as a new one."]
    assert world.say("resume", **to_bot()) == ["Only Sam can let me go on."]
    assert world.say("resume", sender=SAM.id) == []         # not addressed to the bot
    assert world.service.halted(None)


def add_task(world, what="publish port 8080", **fields):
    return world.store.add_task(what, **{"who": "Helper", "asked_by": ALEX, "chat_id": TEAM, "message_id": "om_0",
                                         "by": ALEX, **fields}).number


def wait_for(world, task, person=SAM.id, what="Shall I go on?"):
    world.store.add_wait(task, person, TEAM, what, world.now + 7 * 86400)
    world.now += 1


def meant(meaning="answer", task=1):
    return {"meaning": meaning, "task": task, "why": ""}


def test_resume_gives_a_day_or_a_task_its_calls_again(tmp_path):
    world = World(tmp_path, turns_per_day=1, turns_per_task=1)
    by_sam = to_bot(sender=SAM.id)
    world.say("which port?", reply(), **to_bot())
    [paused] = world.say("which port?", **to_bot())
    assert "`resume`" in paused
    assert world.say("resume", **by_sam) == ["I can use the model again today." + AGAIN]
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]
    add_task(world)
    world.service.turns.allow_more(None)
    world.service.turns.calls.spend(1)
    assert world.service.turns.calls.missing(1)
    assert world.say("resume 1", **by_sam) == ["I can use the model for task 1 again." + AGAIN]
    assert not world.service.turns.calls.missing(1)
    world.store.close()


def test_resume_when_there_is_nothing_to_resume(world):
    add_task(world, private=True)
    by_sam = to_bot(sender=SAM.id)
    assert world.say("resume", **by_sam) == ["Nothing is stopped."]
    assert world.say("resume 9", **by_sam) == ["There is no task 9."]
    assert world.say("resume 1", **by_sam) == ["There is no task 1."]        # it is private, this is a group
    world.say("stop", sender=SAM.id)
    for text in ("resume 1", "resume 0"):
        assert world.say(text, **by_sam) == ["Everything is stopped, `resume` without a number lets me go on."]
    assert world.service.halted(None)


@pytest.mark.parametrize("sender, stopped, is_answer", [
    (SAM.id, False, True), (KIM, True, True), (SAM.id, True, False)])
def test_resume_can_be_the_awaited_answer(world, sender, stopped, is_answer):
    add_task(world)
    wait_for(world, 1, sender)
    if stopped:
        world.say("stop", sender=SAM.id)
    world.say("继续", meant(), reply(), sender=sender, **to_bot())
    kind = world.store._rows("SELECT kind FROM messages WHERE id = ?", f"om_{world.count}")[0][0]
    assert kind == ("ask" if is_answer else "resume")
    assert world.service.halted(None) is (stopped and is_answer)
    assert (world.store.wait(1, sender).answered_by is not None) is (is_answer and not stopped)


# stop for one task

@pytest.mark.parametrize("sender", [SAM.id, ALEX], ids=["the approver", "who asked"])
def test_stop_with_a_number_drops_the_task_and_takes_its_plan_back(world, sender):
    waiting_plan(world)
    other = add_task(world, "restart mail")
    said = world.say("stop 1a", sender=sender, **to_bot())      # the plan's name is as good as the number
    assert "Task 1 is dropped. I am taking back plan 1a." in said and len(said) == 2
    assert world.port.log == ["open 8080", "close 8080"]
    assert [world.store.task(number).state for number in (1, other)] == ["dropped", "planned"]
    assert not world.service.halted(None) and world.model.stops == 0


def test_stop_with_a_number_rejects_a_plan_that_waits_for_approval(world):
    world.registry["open_port"] = Port()
    world.say("publish port 8080", propose(), **to_bot())
    assert world.say("stop 1", sender=SAM.id) == ["Task 1 is dropped."]
    assert world.store.plan("1a").state == "rejected"


def test_who_may_not_stop_a_task_changes_nothing(world):
    add_task(world)
    add_task(world, "a private matter", private=True, asked_by=SAM.id)
    world.store.change_task(add_task(world, "restart mail"), by=ALEX, state="done")
    kim, sam = to_bot(sender=KIM), {"sender": SAM.id}
    assert world.say("stop 1", **kim) == ["Only Sam or whoever asked for task 1 can stop it."]
    for number, fields in ((2, kim), (2, sam), (9, sam)):
        assert world.say(f"stop {number}", **fields) == [f"There is no task {number}."]
    assert world.say("stop 3", **sam) == ["Task 3 is done."]
    assert [world.store.task(number).state for number in (1, 2, 3)] == ["planned", "planned", "done"]
    assert not any(world.service.halted(number) for number in (1, 2, 3))
    assert world.say("stop 2", chat=PRIVATE, sender=SAM.id) == ["Task 2 is dropped."]


def test_stop_for_one_task_works_when_it_cannot_be_saved(world, monkeypatch):
    add_task(world)
    message = world.write("stop 1", sender=SAM.id)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "_run", fail)
        with pytest.raises(sqlite3.OperationalError):
            world.service.handle(message)
        assert world.service.halted(1) and not world.service.halted(None)
    world.service.handle(message)
    world.lanes.run()
    assert world.store.task(1).state == "dropped" and world.chat.posts[-1].text == "Task 1 is dropped."
    world.store.change_task(1, by=SAM.id, state="working")      # taken up again
    assert not world.service.halted(1)


def working(world, before=lambda: None, seconds=5):
    """A turn for task 1 of Alex on its real lane, which goes on until the worker is stopped or the time is over."""
    begun = Event()

    def turn():
        before()
        begun.set()
        limit = time.monotonic() + seconds
        while not world.model.stops and time.monotonic() < limit:
            time.sleep(.01)
        return raising(WorkerError("The model was stopped.")) if world.model.stops else reply("Port 80.")

    add_task(world)
    world.store.add_session(TEAM, 1)
    wait_for(world, 1, ALEX)
    world.model.answers = [meant("other"), turn]
    world.service.handle(world.write("go on", **to_bot()))
    world.now += 10
    world.service.tick()
    assert begun.wait(5)


@pytest.mark.parametrize("number, ends", [(1, True), (2, False)])
def test_stop_with_a_number_ends_the_turn_of_this_task_and_no_other(world, number, ends):
    with threads(world):
        working(world, seconds=5 if ends else .5)
        add_task(world, "restart mail")
        world.service.handle(world.write(f"stop {number}", **to_bot()))
    said = sorted(post.text for post in world.chat.posts)
    assert said == sorted([f"Task {number} is dropped."] + ["Port 80."] * (not ends))
    assert bool(world.model.stops) is ends


def test_the_clock_ends_a_turn_that_began_together_with_the_stop_of_its_task(world):
    with threads(world):
        working(world, before=lambda: world.store.change_task(1, by=SAM.id, state="dropped"))
        world.service.tick()
    assert world.model.stops and world.chat.posts == []


# while everything is stopped

def test_while_it_is_stopped_each_chat_hears_it_once_and_so_does_who_is_waited_for(world):
    waits = "I am stopped. Sam can let me go on with `resume`, please write again after that."
    add_task(world)
    wait_for(world, 1, KIM)
    world.say("which port?", wait=False, **to_bot())        # it was not read yet
    assert world.say("stop", sender=SAM.id) == [STOPPED, waits]
    assert world.say("which port?", **to_bot()) == []
    assert world.say("which port?", chat=OTHER_TEAM, **to_bot()) == [waits]
    assert [world.say("port 80", sender=KIM) for _ in range(2)] == [[waits], []]     # nobody else tells Kim
    assert world.model.prompts == []
    world.say("resume", sender=SAM.id, **to_bot())
    world.say("stop", sender=SAM.id)
    assert world.say("port 80", sender=KIM) == [waits]
    world.restart()
    assert world.say("port 80", sender=KIM) == []


# the other commands

def test_an_approval_starts_the_plan_once(world):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    assert (world.chat.posts[-1].key, world.chat.posts[-1].mention) == ("1a", [SAM.id])
    assert len(world.say("approve 1a", **to_bot())) == 1 and world.store.plan("1a").state == "proposed"
    said = world.say("approve 1a", reply("Port 8080 is open."), sender=SAM.id)      # no mention needed
    assert "1a" in said[0] and said[1:] == ["Port 8080 is open."] and world.chat.posts[-1].mention == [ALEX]
    assert len(world.say("approve 1a", sender=SAM.id)) == 1 and world.store.plan("1a").state == "done"
    assert world.port.log == ["open 8080"]


def test_the_quoted_plan_counts_before_the_named_one(world):
    def states():
        return [world.store.plan(name).state for name in ("1a", "2a")]

    world.registry["open_port"] = world.port = Port()
    for port in ("8080", "9090"):
        world.now += 400                                    # each request is a session of its own
        world.say(f"publish port {port}", propose(port), **to_bot())
    first, second = (world.store.plan(name).message_id for name in ("1a", "2a"))
    assert len(world.say("approve 2a", sender=SAM.id, parent=first)) == 1 and states() == ["proposed"] * 2
    [which] = world.say("approve", sender=SAM.id, **to_bot())
    assert "1a" in which and "2a" in which and states() == ["proposed"] * 2
    world.say("reject", sender=SAM.id, parent=first)
    assert states() == ["rejected", "proposed"]
    world.say("approve", reply(), sender=SAM.id, parent=second)
    assert states() == ["rejected", "done"] and world.port.log == ["open 9090"]


def test_an_approval_can_be_the_awaited_answer(world):
    add_task(world)
    wait_for(world, 1)
    assert world.say("同意", meant(), reply("Then I go on."), sender=SAM.id, **to_bot()) == ["Then I go on."]
    assert world.store.wait(1, SAM.id).answered_by == f"om_{world.count}"


def test_the_task_list_holds_no_private_task_in_a_group(world):
    add_task(world)
    add_task(world, "a private matter", private=True, chat_id=PRIVATE)
    world.store.change_task(add_task(world, "restart mail"), by=ALEX, state="done")
    world.store.add_plan(1, asked_by=ALEX, operations=[], files={}, base="c0")
    [shown] = world.say("tasks", **to_bot())
    assert shown.startswith("```\n") and "publish port 8080" in shown and shown.rstrip("`\n").endswith("plan 1a")
    assert "private matter" not in shown and "restart mail" not in shown
    [all_of_them] = world.say("tasks", chat=PRIVATE, sender=SAM.id)
    assert "a private matter" in all_of_them and "publish port 8080" in all_of_them
    assert "restart mail" in world.say("tasks done", **to_bot())[0]
    assert world.say("tasks waiting", **to_bot()) == ["No tasks."]
    assert world.say("tasks matter", reply("Which matter?"), **to_bot()) == ["Which matter?"]       # a sentence
    world.say("stop", sender=SAM.id)
    assert "publish port 8080" in world.say("tasks", **to_bot())[0]


def test_a_long_task_list_is_a_file(world):
    for number in range(100):
        add_task(world, f"{number} " + "x" * 290)
    assert world.say("tasks", **to_bot()) == ["[file: tasks.txt]"]


def test_in_quiet_time_only_a_mention_gets_an_answer(world):
    world.say("which port?", reply(), **to_bot())
    assert world.say("be quiet", **to_bot()) == [
        "I am quiet here for the rest of the day. A mention still reaches me."]
    assert world.store.get(f"quiet:{TEAM}") == datetime(2027, 1, 16, tzinfo=ZoneInfo("Europe/Paris")).timestamp()
    assert world.say("and since when?") == [] and len(world.model.prompts) == 1
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]


@pytest.mark.parametrize("text", [
    "`approve 1a`", "~~stop~~", "```\nstop\n```", f"{FORMATTING_LOST}\napprove 1a", "# 停"])
def test_the_approver_hears_that_a_command_did_not_count(world, text):
    for fields in ({}, to_bot()):
        assert world.say(text, sender=SAM.id, **fields) == [
            "This does not count as a command. Send it again as plain text."]
    assert not world.service.halted(None) and world.say(text) == []
    assert world.say("`ls`", sender=SAM.id) == []


# the clock

def status(world):
    """What the file says after the next half minute."""
    world.now += 30
    world.service.tick()
    world.lanes.run()
    return json.loads((world.config.data / "status.json").read_text())


def test_the_status_file_leaves_private_tasks_out(world):
    world.registry["open_port"] = Port()
    world.say("publish port 8080", propose(), **to_bot())
    world.say("publish port 9090", propose("9090"), chat=PRIVATE, sender=SAM.id)
    assert [task.private for task in world.store.tasks(private=True)] == [False, True]
    assert len(world.store.plans("proposed")) == 2
    assert status(world) == {"time": world.now, "state": "running", "reason": "", "open": 1, "needs_approval": 1}
    assert [path.name for path in world.config.data.iterdir() if "status" in path.name] == ["status.json"]


def test_the_status_is_paused_after_two_failed_requests_in_a_row_and_not_after_one(world):
    broken = WorkerError("The model did not finish this turn.\n" + "x" * 300)
    for states in ("running", "paused"):
        world.say("which port?", broken, **to_bot())
        assert status(world)["state"] == states
    reason = status(world)["reason"]
    assert reason.startswith("The model did not finish this turn. x") and len(reason) == 200
    world.say("which port?", reply(), **to_bot())
    assert status(world)["state"] == "running"


def test_the_status_says_when_the_day_is_used_up_and_when_all_is_stopped(tmp_path):
    world = World(tmp_path, turns_per_day=1)
    world.say("which port?", reply(), **to_bot())
    found = status(world)
    assert found["state"] == "paused" and found["reason"]
    world.say("stop", sender=SAM.id)
    found = status(world)
    assert (found["state"], found["reason"]) == ("stopped", "stopped by Sam")
    world.store.close()


def test_a_waiting_plan_goes_on_by_the_clock(world):
    waiting_plan(world)
    world.port.ready = True
    world.model.answers = [reply("Port 8080 is open.")]
    status(world)
    assert world.store.plan("1a").state == "done" and world.chat.posts[-1].text == "Port 8080 is open."


def test_old_messages_go_once_a_day(world):
    world.say("which port?")
    world.now += 29 * 86400
    status(world)
    assert world.store.message("om_1")
    world.now += 2 * 86400
    status(world)
    assert world.store.message("om_1") is None


def test_the_clock_goes_on_when_the_store_does_not(world, monkeypatch, caplog):
    monkeypatch.setattr(world.store, "_rows", fail)
    world.now += 30
    world.service.tick()
    world.lanes.run()
    assert "OperationalError" in caplog.text


# a restart

class Killed(BaseException):
    """The process ends here. Nothing after it runs, also no `finally` counts, see `die`."""


def restarted(world, *answers, wait=20):
    """What is said after the process came up again."""
    before = len(world.chat.posts)
    world.restart(polled=False)
    world.model.answers = list(answers)
    world.service.start()
    for _ in range(3):
        world.service.tick()
        world.lanes.run()
        world.now += wait
    return [post.text for post in world.chat.posts[before:]]


@pytest.mark.parametrize("before, counts", [(1, True), (60, True), (61, False)])
def test_an_answer_counts_from_a_minute_before_the_question(world, before, counts):
    """The server's clock can be ahead of the chat's, and a question is there before its post has come back."""
    add_task(world)
    world.store.add_wait(1, KIM, TEAM, "Which port?", world.now + 7 * 86400)
    said = world.say("8080", meant(), reply("Port 8080 it is."), sender=KIM, created=world.now - before)
    assert said == (["Port 8080 it is."] if counts else [])


def test_an_answer_in_the_last_hour_of_a_wait_counts_when_it_is_read_later(world):
    world.service.catch_up()
    add_task(world)
    wait_for(world, 1, KIM, "Which port?")
    world.now += 7 * 86400 - 3600
    world.chat.said = [world.write("8080", sender=KIM)]
    world.now += 7200
    assert restarted(world, meant(), reply("Port 8080 it is.")) == ["Port 8080 it is."]


def test_after_a_weekend_an_awaited_answer_counts_and_the_chat_hears_about_the_rest(world):
    world.service.catch_up()
    add_task(world)
    wait_for(world, 1, KIM, "Which port?")
    world.chat.said = [world.write("8080", sender=KIM), world.write("and the web proxy?", **to_bot()),
                       world.write("open it now", sender=SAM.id)]
    world.now += 3 * 86400
    answer, line = sorted(restarted(world, meant(), reply("Port 8080 it is.")), key=len)
    assert answer == "Port 8080 it is." and "I was away from" in line
    assert all(world.store.message(each.id) for each in world.chat.said)
    assert restarted(world) == []


def test_a_message_that_was_only_saved_is_answered_after_a_restart(world):
    world.say("which port", wait=False, **to_bot())
    world.say("does the web service use?", wait=False)
    assert restarted(world, reply("Port 80.")) == ["Port 80."]
    assert "which port" in world.model.prompts[0]
    assert restarted(world) == [] and len(world.model.prompts) == 1


def test_a_message_that_the_model_was_working_on_is_answered_after_a_restart(world):
    with pytest.raises(Killed):
        world.say("which port?", lambda: raising(Killed()), **to_bot())
    assert restarted(world, reply("Port 80.")) == ["Port 80."]


def test_an_answer_that_went_out_is_not_repeated(world, monkeypatch):
    monkeypatch.setattr(world.chat, "unreact", lambda *args: raising(Killed()))
    with pytest.raises(Killed):
        world.say("which port?", reply("Port 80."), **to_bot())
    monkeypatch.undo()
    assert [post.text for post in world.chat.posts] == ["Port 80."] and restarted(world) == []


def test_a_plan_that_went_out_is_not_made_again(world, monkeypatch):
    world.registry["open_port"] = Port()
    monkeypatch.setattr(world.chat, "unreact", lambda *args: raising(Killed()))
    with pytest.raises(Killed):
        world.say("publish port 8080", propose(), **to_bot())
    monkeypatch.undo()
    assert len(world.chat.posts) == 1 and restarted(world) == []


def test_a_command_that_was_only_saved_runs_after_a_restart(world):
    add_task(world)
    for text in ("tasks", "be quiet", "stop"):
        world.say(text, wait=False, sender=SAM.id, **to_bot())
    listed, quiet, stopped = sorted(restarted(world), key=len, reverse=True)
    assert "publish port 8080" in listed and "quiet" in quiet and stopped == STOPPED
    assert restarted(world) == []


@pytest.mark.parametrize("by_plan", [False, True])
def test_an_awaited_answer_that_was_noted_is_not_lost(world, monkeypatch, by_plan):
    waiting_plan(world) if by_plan else add_task(world)
    question = "Shall I go on?"
    if by_plan:                            # the plan goes on by itself
        world.store._run("UPDATE plans SET operations = ?", json.dumps(
            [{"name": "open_port", "args": {"port": "8080", "what": question}}]))
    wait_for(world, 1, ALEX, question)
    noted = world.store.answer_wait
    monkeypatch.setattr(world.store, "answer_wait", lambda *args: noted(*args) and raising(Killed()))
    with pytest.raises(Killed):
        world.say("yes", meant())
    said = restarted(world, *[] if by_plan else [reply("Then I go on.")])
    assert said == ([] if by_plan else ["Then I go on."])


def question(person, text):
    return {"action": "wait", "text": text, "person": person, "updates": []}


def test_a_second_question_of_a_task_leaves_the_first_one_open(world):
    """Kim wants something that Alex has to prepare, and says a little more a minute later."""
    world.registry["open_port"] = Port()
    world.say("connect port 8080 for me", question(ALEX, "Can you open port 8080?"), **to_bot(sender=KIM))
    world.say("use the test host please", meant("other", None), question(KIM, "Which one, a or b?"), sender=KIM)
    assert world.store.task(1).next == "Alex: Can you open port 8080?; Kim: Which one, a or b?"
    world.say("host a", meant(), reply("I go on when Alex has opened the port."), sender=KIM)
    assert (world.store.task(1).state, world.store.task(1).next) == ("waiting", "Alex: Can you open port 8080?")
    assert "Questions of this task that are still open: Alex: Can you open port 8080?" in world.model.prompts[-1]
    world.now += 1800
    [plan] = world.say("done, 8080 is open", meant(), propose())
    assert plan.startswith("Plan 1a") and "still open" not in world.model.prompts[-1]


@pytest.mark.parametrize("answers, state", [
    ([{"action": "search_team", "query": "port 8080", "updates": []}] * 3, "waiting"),
    ([propose()], "needs approval"),
    ([reply("I see.", updates=[dict.fromkeys(("what", "topic", "who", "next")) | {"number": 1, "state": "planned"}])],
     "planned")], ids=["three refused answers", "a plan", "a change on the list"])
def test_a_question_stays_open_whatever_else_becomes_of_its_task(world, answers, state):
    world.registry["open_port"] = Port()
    world.say("connect port 8080 for me", question(ALEX, "Can you open port 8080?"), **to_bot(sender=KIM))
    assert len(world.say("use the test host please", meant("other", None), *answers, sender=KIM)) == 1
    assert world.store.task(1).state == state
    world.now += 1800
    assert world.say("done, 8080 is open", meant(), reply("Thanks, I go on.")) == ["Thanks, I go on."]
    assert "still open" not in world.model.prompts[-1] and world.store.questions(1) == []


def asked_by_another_program(world, text="@Alex can you open port 8790?", person=ALEX):
    """It posts through the same app, and only a poll brings that."""
    world.service.catch_up()
    world.chat.said = [replace(world.write(text, mentions=frozenset({person}), from_bot=True), sender="cli_app")]
    world.now += 120
    assert polled(world) == []


def test_an_answer_to_what_another_program_asked_through_the_bot_is_heard(world):
    asked_by_another_program(world)
    for number in range(60):
        world.say(f"chatter {number}", sender=KIM)
    world.now += 16 * 3600
    assert world.say("lunch?", sender=KIM) == [] and world.say("lunch?", meant("not_for_me", None)) == []
    assert world.say("done, 8790 is open", meant("answer", None), reply("Thanks, I go on.")) == ["Thanks, I go on."]
    check, turn = world.model.prompts[-2:]
    assert re.search(r"\| No task, asked Alex at 20\S+: @Alex can you open port 8790\?", check)
    assert '{"name": "Helper", "id": "cli_app"' in turn and "can you open port 8790?" in turn
    world.now += 600
    assert world.say("lunch?") == []                        # he has answered, so this is not even checked


def test_a_question_back_does_not_end_what_another_program_asked(world):
    asked_by_another_program(world)
    assert world.say("on which host?", meant("other", None), reply("On the test host.")) == ["On the test host."]
    world.now += 3600
    assert world.say("done, 8790 is open", meant("answer", None), BROKEN) == [LATER]
    assert pass_by(world, 8, reply("Thanks, I go on.")) == ["Thanks, I go on."]
    assert "can you open port 8790?" in world.model.prompts[-1]
    world.now += 600
    assert world.say("lunch?") == []


def test_the_small_check_knows_the_last_three_questions_of_other_programs(world):
    world.service.catch_up()
    for name in ("one", "two", "three", "four"):
        world.chat.said.append(replace(world.write(f"@Alex {name}? {name * 5000}", mentions=frozenset({ALEX}),
                                                   from_bot=True), sender="cli_app"))
    assert polled(world) == [] and world.say("done", meant("answer", None), reply()) == ["Done."]
    check = world.model.prompts[-2]
    assert re.findall(r"No task, asked Alex at \S+: @Alex (\w+)\?", check) == ["two", "three", "four"]
    assert all(len(line) < 4100 for line in check.splitlines() if "asked Alex" in line)     # as all background
    assert world.model.prompts[-1].count("@Alex three?") == 1


def test_an_answer_ends_what_another_program_asked_only_when_it_is_the_only_question(world):
    world.service.catch_up()
    for text in ("@Alex is finding 1 real?", "@Alex is finding 2 real?"):
        world.chat.said.append(replace(world.write(text, mentions=frozenset({ALEX}), from_bot=True), sender="cli_app"))
    assert polled(world) == []
    for text in ("finding 1 is real", "finding 2 is not"):  # nobody can tell which one an answer was for
        assert world.say(text, meant("answer", None), reply("Noted.")) == ["Noted."]
        world.now += 360


def test_a_reply_to_one_of_several_questions_of_other_programs_ends_that_one(world):
    world.service.catch_up()
    for number in (1, 2, 3, 4):
        world.chat.said.append(replace(world.write(f"@Alex is finding {number} real?", mentions=frozenset({ALEX}),
                                                   from_bot=True), sender="cli_app"))
    assert polled(world) == []
    for number in (2, 3, 4):
        parent = world.chat.said[number - 1].id
        assert world.say("yes", meant("answer", None), reply("Noted."), parent=parent) == ["Noted."]
        world.now += 360
    assert world.say("the first one too", meant("answer", None), reply("Noted.")) == ["Noted."]
    assert re.findall(r"No task, asked Alex at \S+: @Alex is finding (\d)", world.model.prompts[-2]) == ["1"]
    world.now += 360
    assert world.say("lunch?") == []                        # nothing is open any more


@pytest.mark.parametrize("number, says", [
    (None, 'I took this as the answer to "@Alex can you open port 8790?". Still open for you is task 1: Can you open port '
           '8080?'),
    (1, 'I took this as the answer for task 1. Still open for you is "@Alex can you open port 8790?"'),
    (8790, 'I took this as the answer to "@Alex can you open port 8790?". Still open for you is task 1: Can you open port '
           '8080?')], ids=["the program", "the task", "a number that nobody gave"])
def test_whoever_was_asked_by_a_task_and_by_another_program_hears_what_is_still_open(world, number, says):
    by_a_plan(world)
    asked_by_another_program(world)
    said = world.say("both are open", meant("answer", number), *[reply("Thanks.")] * 2)
    assert says in said and (world.store.plan("1a").state == "done") is (number == 1)
    assert [wait.what for wait in world.store.questions(1)] == ["Can you open port 8080?"] * (number != 1)


def test_an_answer_that_replies_to_another_post_of_the_bot_ends_the_question_all_the_same(world):
    asked_by_another_program(world)
    world.say("which port has web?", reply("Port 80."), sender=KIM, **{"mentions": frozenset({BOT.id})})
    parent = world.chat.posts[-1].id
    assert world.say("8790 is open now", meant("answer", None), reply("Thanks."), parent=parent) == ["Thanks."]
    world.now += 600
    assert world.say("lunch?") == []                        # not even checked


def test_what_is_still_open_is_said_at_the_next_try_too(world):
    ask_alex(world)
    asked_by_another_program(world)
    world.chat.said.append(replace(world.write("@Alex is 8791 open?", mentions=frozenset({ALEX}), from_bot=True),
                                   sender="cli_app"))
    assert polled(world) == [] and world.say("all are open", meant("answer", None), BROKEN) == [LATER]
    thanks, open = pass_by(world, 8, reply("Thanks."))
    assert thanks == "Thanks." and open.startswith("I cannot tell for which task this is the answer. Still open for you is task 1")
    assert open.count("open port 8790") == open.count("is 8791 open") == 1


def test_a_text_that_nobody_can_judge_is_tried_less_often_and_never_forgotten(world):
    """It would cost a call every five minutes for a day. But it can be the answer."""
    ask_alex(world)
    checks = []

    def turn(id, prompt, session=None, schema=ACTION_SCHEMA):
        checks.append("odd words" in about(prompt))
        return raising(BROKEN) if checks[-1] else Turn(meant("not_for_me", None), "small", 10)

    world.model.turn = turn
    world.say("odd words")
    for number in range(30):
        world.say(f"line {number}")
        pass_by(world, 5)
    assert checks.count(True) == 5                          # at once and after 5, 15, 60 and 60 minutes
    world.model.turn = lambda id, prompt, session=None, schema=ACTION_SCHEMA: Turn(
        action_of(reply("Thanks.")) if schema is ACTION_SCHEMA else meant("answer", 1), "small", 10)
    pass_by(world, 60)
    assert world.chat.posts[-1].text == "Thanks." and world.store.get("unfinished") == {}


def test_the_approver_hears_of_the_limit_although_an_answer_could_not_be_read_before(world):
    ask_alex(world)
    assert "I cannot read at the moment" in world.say("done, 8080 is open", BROKEN)[0]
    for _ in range(59):                                     # the question to Alex was the first one
        world.service.turns.calls.spend(None)
    world.say("which port has web?", meant("other", None), **to_bot())
    assert world.chat.posts[-1].mention == [SAM.id] and "The limit of 60" in world.chat.posts[-1].text


@pytest.mark.parametrize("sender, quoted", [(ALEX, False), (ALEX, True), (KIM, True)])
def test_an_answer_that_is_here_before_the_question_of_another_program_is_heard_once(world, sender, quoted):
    world.service.catch_up()
    questions = [replace(world.write(text, mentions=frozenset({ALEX}), from_bot=True), sender="cli_app")
                 for text in ("@Alex can you open port 8790?", "@Alex is it open?")]
    world.now += 60
    parent = questions[0].id if quoted else None
    assert world.say("lunch?", sender=KIM) == []
    assert world.say("done, 8790 is open", sender=sender, parent=parent) == []
    world.chat.said = questions                             # only now a poll brings them
    checks = [meant("answer", None)] if sender == ALEX else []         # Kim was not asked
    assert polled(world, *checks, reply("Thanks, I go on.")) == ["Thanks, I go on."]
    assert world.model.prompts[-1].count('done, 8790 is open"') == 1 and polled(world) == []


def test_an_answer_that_was_taken_for_small_talk_is_heard_when_its_question_arrives(world):
    """Alex was just answered, so the words were judged, but nobody knew yet what they answer."""
    polled(world)
    world.say("which port?", reply("Port 80."), **to_bot())
    question = replace(world.write("@Alex can you open port 8790?", mentions=frozenset({ALEX}), from_bot=True),
                       sender="cli_app")
    assert world.say("done, it is open", meant("not_for_me", None)) == []
    world.chat.said = [question]                            # only now a poll brings it
    assert polled(world, meant("answer", None), reply("Thanks, I go on.")) == ["Thanks, I go on."]


def test_an_answer_that_was_heard_already_is_not_worked_on_again_when_its_question_arrives(world):
    polled(world)
    question = replace(world.write("@Alex can you open port 8790?", mentions=frozenset({ALEX}), from_bot=True),
                       sender="cli_app")
    assert world.say("done, 8790 is open", reply("Thanks."), **to_bot()) == ["Thanks."]
    world.chat.said = [question]                            # only now a poll brings it
    assert polled(world) == [] and len(world.model.prompts) == 1


@pytest.mark.parametrize("text", ["同意", "approve", "不同意", "继续", "停"])
def test_a_bare_yes_or_no_that_is_here_before_the_question_is_an_answer_too(world, text):
    polled(world)
    world.chat.said = [replace(world.write("@Alex may I restart the test host?", mentions=frozenset({ALEX}),
                                           from_bot=True), sender="cli_app")]
    assert world.say(text, parent=world.chat.said[0].id) == []
    assert polled(world, meant("answer", None), reply("I pass it on.")) == ["I pass it on."]


def test_what_another_program_said_can_be_quoted_and_is_over_after_three_days(world):
    asked_by_another_program(world)
    parent = world.chat.said[0].id
    assert world.say("I can do that", reply("Fine."), sender=KIM, parent=parent) == ["Fine."]
    world.now += 3 * 86400
    assert world.say("done, 8790 is open") == []


def test_what_another_app_said_is_neither_a_question_nor_quotable(world):
    """The bot would answer under every other bot of the group."""
    world.service.catch_up()
    world.chat.said = [replace(world.write("@Alex is port 8790 open?", mentions=frozenset({ALEX}), from_bot=True),
                               sender="cli_other")]
    world.now += 120
    assert polled(world) == []
    assert world.say("yes, it is open") == []
    assert world.say("thank you", sender=KIM, parent=world.chat.said[0].id) == [] and world.model.prompts == []


@pytest.mark.parametrize("quoted", [True, False], ids=["a quote", "a mention"])
@pytest.mark.parametrize("person, text", [
    (person, text) for person in (ALEX, SAM.id) for text in ("同意", "approve", "不同意", "继续", "同意 2")] + [
    (ALEX, "停"), (ALEX, "stop"), (ALEX, "任务 都完成了")])
def test_a_bare_yes_or_no_to_what_another_program_asked_is_an_answer(world, person, text, quoted):
    open_plans(world, "8080")
    asked_by_another_program(world, "@you may I restart the test host at 5 pm?", person)
    fields = {"parent": world.chat.said[0].id} if quoted else to_bot()
    assert world.say(text, meant("answer", None), reply("I pass it on."), sender=person, **fields) == ["I pass it on."]
    assert "may I restart the test host at 5 pm?" in world.model.prompts[-1]
    assert world.store.plan("1a").state == "proposed" and not world.service.halted(None)
    world.now += 3600
    assert world.say("lunch?", sender=person) == []         # it is answered, so this is not even checked


def test_a_real_command_stays_one_while_another_program_waits_for_an_answer(world):
    open_plans(world, "8080", "8081")
    asked_by_another_program(world, "@Sam may I restart the test host at 5 pm?", SAM.id)
    world.say("拒绝", sender=SAM.id, parent=world.store.plan("1a").message_id)
    world.say("approve 2a", reply("Port 8081 is open."), **to_bot(sender=SAM.id))
    assert [world.store.plan(name).state for name in ("1a", "2a")] == ["rejected", "done"]
    world.say("stop", sender=SAM.id)
    assert world.say("继续", **to_bot(sender=SAM.id)) == [GOES_ON]
    assert world.say("继续", meant("answer", None), reply("I pass it on."), **to_bot(sender=SAM.id)) == [
        "I pass it on."]                                    # nothing to resume


# an awaited answer is heard, whoever asked, however it is written and whenever it is read

def by_a_task(world):
    ask_alex(world)
    return world.chat.posts[-1].id


def by_a_plan(world):
    waits = {"name": "wait_for_answer", "args": [{"name": "person", "value": ALEX},
                                                 {"name": "what", "value": "Can you open port 8080?"}]}
    world.registry |= {"open_port": Port(), "wait_for_answer": WaitForAnswer(world.store, 7, clock=lambda: world.now)}
    world.say("publish port 8080", propose() | {"operations": [waits, *propose()["operations"]]}, **to_bot(sender=KIM))
    world.say("approve 1a", sender=SAM.id)
    return world.chat.posts[-1].id


def by_a_program(world):
    asked_by_another_program(world, "@Alex Can you open port 8080?")
    return world.chat.said[0].id


def understands(world):
    """A model that knows an answer about port 8080 when it has to judge one, and takes what follows into account."""
    def turn(id, prompt, session=None, schema=ACTION_SCHEMA):
        world.model.prompts.append(prompt)
        if schema is not MEANT_SCHEMA:
            return Turn(action_of(reply("I go on.")), session or f"codex{len(world.model.prompts)}", 100)
        words, _, later = prompt.partition("This was written after that")
        waits, _, people = words.partition("`meaning` is one of these")
        answers = "Can you open port 8080?" in waits and "8080 is open" in people.rstrip().splitlines()[-1]
        task = re.search(r"Task (\d+)", waits)
        found = "not_for_me" if not answers else "other" if "closed it again" in later else "answer"
        return Turn(meant(found, int(task[1]) if answers and task else None), "small", 10)

    world.model.turn = turn


def away(world, seconds):
    """No process runs for a while, then the first polls find what was said."""
    world.now += seconds
    world.restart(polled=False)
    world.registry["wait_for_answer"] = WaitForAnswer(world.store, 7, clock=lambda: world.now)
    world.service.start()
    polled(world)


WAYS = {
    "plainly": lambda question, kims: {}, "to a colleague": lambda question, kims: {"mentions": frozenset({KIM})},
    "as a reply": lambda question, kims: {"parent": question},
    "as a reply for a colleague": lambda question, kims: {"parent": question, "mentions": frozenset({KIM})},
    "as a reply to a colleague": lambda question, kims: {"parent": kims},
    "to the bot": lambda question, kims: to_bot(),
    "to the bot and a colleague": lambda question, kims: {"mentions": frozenset({BOT.id, KIM})}}
HOUR = 3600


@pytest.mark.parametrize("read", ["at once", "16 hours later", "in quiet time", "by a poll", "after a day",
                                  "after six days", "after a day, with other talk", "after a check that failed"])
@pytest.mark.parametrize("written", WAYS)
@pytest.mark.parametrize("asked", [by_a_task, by_a_plan, by_a_program])
def test_an_awaited_answer_is_heard(world, monkeypatch, asked, written, read):
    world.service.catch_up()
    question = asked(world)
    world.say("8080 is still closed for me", sender=KIM)
    how, before = WAYS[written](question, f"om_{world.count}"), len(world.chat.posts)
    understands(world)
    if read == "16 hours later":
        world.now += 16 * HOUR
    if read == "in quiet time":                             # and right after an answer to Alex
        world.store.set(f"quiet:{TEAM}", world.now + 8 * HOUR)
        world.store.set(f"answered:{TEAM}", {ALEX: [world.now, 1]})
    if read in ("at once", "16 hours later", "in quiet time"):
        world.say("done, 8080 is open", **how)
    elif read == "after a check that failed":
        with monkeypatch.context() as patch:
            patch.setattr(world.model, "turn", lambda *args: raising(BROKEN))
            world.say("done, 8080 is open", **how)
        before = len(world.chat.posts)                      # who wrote to the bot was told that it is tried again
        pass_by(world, 6)
    else:
        world.chat.said.append(world.write("done, 8080 is open", **how))
        if read.endswith("other talk"):
            world.now += 2 * HOUR
            world.chat.said.append(world.write("anyone for lunch?"))
        away(world, {"by a poll": 0, "after six days": 6 * 24 * HOUR}.get(read, 25 * HOUR))
    assert [post.text for post in world.chat.posts[before:]] == ["I go on."]
    if asked is not by_a_program:
        assert world.store.questions(1) == [] and [
            world.store.message(id).text for id in world.store.get(f"answer:1:{ALEX}")] == ["done, 8080 is open"]
    assert world.store.get("unfinished") == {} and (asked is not by_a_plan or world.store.plan("1a").state == "done")
    checks = len(world.model.prompts)
    world.now += HOUR
    assert world.say("anyone for a walk?") == [] and len(world.model.prompts) == checks       # nothing is open any more


@pytest.mark.parametrize("asked", [by_a_task, by_a_plan, by_a_program])
def test_who_was_asked_hears_that_an_answer_was_lost(world, asked):
    """A stop, or a day without the model: nothing comes back by itself then. It is said once, most of it is small talk."""
    world.service.catch_up()
    asked(world)
    before = len(world.chat.posts)
    world.say("stop", sender=SAM.id)
    for text in ("done, 8080 is open", "lunch?"):
        world.say(text)
        world.now += 60
    # A plan was taken back by the stop, so nobody waits for its answer any more.
    stopped = [post.text for post in world.chat.posts[before:] if post.text.startswith("I am stopped.")]
    assert len(stopped) == (asked is not by_a_plan)
    if asked is not by_a_plan:
        world.say("resume", **to_bot(sender=SAM.id))
        for text in ("done, 8080 is open", "lunch?"):
            world.say(text, wait=False)
            world.now += 60
        world.model.turn = lambda *args: raising(BROKEN)
        away(world, 25 * HOUR)
        assert [post.text for post in world.chat.posts].count(NOT_READ) == 1 and world.store.get("unfinished") == {}


@pytest.mark.parametrize("others", [0, 60])
@pytest.mark.parametrize("asked", [by_a_task, by_a_plan, by_a_program])
def test_an_answer_that_was_taken_back_before_anybody_read_it_starts_nothing(world, asked, others):
    world.service.catch_up()
    asked(world)
    understands(world)
    world.chat.said.append(world.write("done, 8080 is open"))
    world.now += 60
    world.chat.said.append(world.write("sorry, I closed it again, there is a problem"))
    world.chat.said += [world.write(f"chatter {number}", sender=KIM) for number in range(others)]
    away(world, 25 * HOUR)
    assert all("closed it again" in prompt.partition("This was written after that")[2]
               for prompt in world.model.prompts if prompt.rstrip().endswith("done, 8080 is open"))
    if asked is not by_a_program:
        assert [wait.what for wait in world.store.questions(1)] == ["Can you open port 8080?"]
    assert world.registry.get("open_port", Port()).log == []


@pytest.mark.parametrize("now", [None, "8080 is not open yet"], ids=["recalled", "changed"])
@pytest.mark.parametrize("asked", [by_a_task, by_a_plan, by_a_program])
def test_a_message_counts_as_it_stands_when_the_bot_reads_it(world, asked, now):
    """Feishu tells no bot that somebody has recalled or changed one."""
    asked(world)
    message = world.write("done, 8080 is open")
    world.service.handle(message)
    world.chat.there[message.id] = now and replace(message, text=now, edited=True)
    said = []
    world.model.turn = lambda id, prompt, *more: said.append(about(prompt)) or raising(BROKEN)
    world.now += 10
    world.service.tick()
    world.lanes.run()
    assert said == ([now] if now else []) and world.registry.get("open_port", Port()).log == []
    assert (world.store.get("unfinished") == {}) is (now is None)
    kept = [each.text for each in world.store.recent(TEAM)]             # what every later prompt is made of
    assert "done, 8080 is open" not in kept and (now is None or now in kept)


def reads(world, *messages, **now):
    """These arrive, then their author changes or recalls some of them, and only then the bot reads them."""
    for message in messages:
        world.service.handle(message)
    world.chat.there |= {id: text and replace(world.chat.there[id], text=text, edited=True) for id, text in now.items()}
    before = len(world.chat.posts)
    world.now += 10
    world.service.tick()
    world.lanes.run()
    return [post.text for post in world.chat.posts[before:]]


@pytest.mark.parametrize("first, then, done", [
    ("not yet", "done, 8080 is open", True), ("done, 8080 is open", "sorry, 8080 is closed", False)])
@pytest.mark.parametrize("dies", [False, True], ids=["a call that fails", "a restart"])
def test_what_was_judged_already_is_judged_again_when_it_was_changed(world, dies, first, then, done):
    by_a_plan(world)
    message = world.write(first)
    world.service.handle(message)
    with pytest.MonkeyPatch.context() as patch:              # judged, and it ends before anything is made of that
        patch.setattr(world.service.turns, "_continues", lambda *args: raising(Killed() if dies else BROKEN))
        patch.setattr(world.service.turns, "_session", lambda *args: raising(Killed() if dies else BROKEN))
        world.model.answers = [meant("answer" if "is open" in first else "other", 1)]
        world.now += 10
        with pytest.raises(Killed) if dies else nullcontext():
            world.service.tick()
            world.lanes.run()
    assert world.store.get("unfinished")[message.id]["meant"]
    world.chat.there[message.id] = replace(message, text=then, edited=True)
    if dies:                                                 # once more, right after the new words were taken over
        world.restart(polled=False)
        world.model.answers = [lambda: raising(Killed())]
        world.service.start()
        with pytest.raises(Killed):
            polled(world, *world.model.answers)
        assert world.store.message(message.id).text == then
    if dies:
        world.restart(polled=False)
        world.registry["wait_for_answer"] = WaitForAnswer(world.store, 7, clock=lambda: world.now)
        world.service.start()
    understands(world)
    polled(world) if dies else pass_by(world, 8)
    assert (world.store.plan("1a").state == "done") is done and world.store.get("unfinished") == {}
    assert [wait.what for wait in world.store.questions(1)] == ["Can you open port 8080?"] * (not done)


def test_words_that_were_recalled_are_not_judged_with_the_next_ones(world):
    by_a_plan(world)
    said = []
    world.model.turn = lambda id, prompt, *more: said.append(prompt) or raising(BROKEN)
    recalled = world.write("done, 8080 is open")
    reads(world, recalled, world.write("have fun"), **{recalled.id: None})
    assert "have fun" in said[0] and "8080 is open" not in said[0]


@pytest.mark.parametrize("later, now, opens", [
    ("sorry, I closed it again", None, True), ("hm", "sorry, I closed it again", False)], ids=["recalled", "changed"])
def test_a_taking_back_counts_as_it_stands_too(world, later, now, opens):
    by_a_plan(world)
    understands(world)
    answer = world.write("done, 8080 is open")
    world.now += 60                                         # further apart than the pause, so they are read one by one
    more = world.write(later)
    reads(world, answer, more, **{more.id: now})
    assert (world.registry["open_port"].log == ["open 8080"]) is opens
    assert (world.store.questions(1) == []) is opens


def test_what_is_left_of_a_recalled_request_is_only_what_it_was_by_itself(world):
    request, more = world.write("which port has web?", **to_bot()), world.write("sorry, wrong group")
    world.model.answers = [meant("not_for_me", None)]
    assert reads(world, request, more, **{request.id: None}) == [] and world.model.answers == []
    request, more = world.write("which port has web?", **to_bot()), world.write("sorry, wrong group")
    world.model.answers = [BROKEN]                          # and at every later try
    assert reads(world, request, more, **{request.id: None}) == [] and [*world.store.get("unfinished")] == [more.id]
    assert pass_by(world, 10, meant("not_for_me", None)) == [] and world.model.answers == []
    world.store.set(f"quiet:{TEAM}", world.now + 60)
    request, more = world.write("which port has web?", **to_bot()), world.write("sorry, wrong group")
    world.store.set(f"wrote:{TEAM}", {})
    world.service.handle(request)
    world.store.set(f"wrote:{TEAM}", {})                    # nobody listens to what follows
    assert reads(world, more, **{request.id: None}) == [] and world.store.get("unfinished") == {}
    world.store.set(f"quiet:{TEAM}", 0)
    request, more = world.write("which port has web?", **to_bot()), world.write("and hurry up")
    assert reads(world, request, more, **{request.id: None, more.id: None}) == [] and world.store.get("unfinished") == {}
    request, more = world.write("which port has web?", **to_bot()), world.write("and hurry up")
    world.model.answers = [reply("Port 80.")]
    assert reads(world, request, more, **{more.id: None}) == ["Port 80."] and "hurry up" not in world.model.prompts[-1]
    assert world.store.get("unfinished") == {}


def test_a_request_that_was_changed_into_a_stop_stops_everything(world):
    request = world.write("restart web", **to_bot(sender=SAM.id))
    assert reads(world, request, **{request.id: "please stop"}) == [STOPPED]
    assert world.model.prompts == [] and world.store.get("unfinished") == {}
    assert world.say("resume", **to_bot(sender=SAM.id)) != [] and world.service.halted(None) is False
    world.service.handle(world.chat.there[request.id])      # a poll can find it once more
    world.lanes.run()
    assert world.service.halted(None) is False and world.store.message(request.id).text == "stop"


def test_a_text_that_only_reads_in_another_way_was_not_changed(world):
    """An event and a list can give the same message in two ways."""
    request = world.write("which **port** has web?", **to_bot())
    world.chat.said = [replace(request, text="which port has web?")]
    world.model.answers = [reply("Port 80.")]
    assert reads(world, request) == ["Port 80."] and world.store.message(request.id) == request


def test_an_answer_that_came_before_its_question_and_was_changed_is_heard(world):
    world.service.catch_up()
    question = replace(world.write("@Alex can you open port 8790?", mentions=frozenset({ALEX}), from_bot=True), sender="cli_app")
    world.now += 60
    answer = world.write("one moment")
    assert reads(world, answer) == [] and world.store.kind(answer.id) == "ignore"
    world.chat.there[answer.id] = replace(answer, text="done, 8790 is open", edited=True)
    world.chat.said = [question]                            # only now a poll brings it
    assert polled(world, meant("answer", None), reply("Thanks.")) == ["Thanks."]
    assert about(world.model.prompts[-2]) == "done, 8790 is open"


def test_small_talk_that_nobody_could_judge_is_no_part_of_a_request_that_failed(world):
    world.say("which port has web?", reply("Port 80."), **to_bot())
    world.say("Kim, lunch?", BROKEN)
    world.now += 30
    assert world.say("and which services run?", BROKEN, **to_bot()) == [LATER]
    asked = []
    world.model.turn = lambda id, prompt, *more: asked.append((id, about(prompt))) or raising(BROKEN)
    pass_by(world, 6)
    assert asked == [(0, "Kim, lunch?")]


def test_a_message_counts_as_it_stands_although_the_chat_cannot_be_read(world, monkeypatch):
    monkeypatch.setattr(world.chat, "since", lambda *args: raising(FeishuError("no answer")))
    assert world.say("which port has web?", reply("Port 80."), **to_bot()) == ["Port 80."]
    request = world.write("which port has mail?", **to_bot())
    assert reads(world, request, **{request.id: None}) == [] and world.store.get("unfinished") == {}


def test_a_message_that_was_changed_behind_the_try_of_another_one_is_judged_again(world):
    by_a_plan(world)
    world.say("which port has web?", meant("other", None), BROKEN, **to_bot())
    world.now += 60
    answer = world.write("not yet")
    world.model.answers = [meant("other", 1), BROKEN]
    reads(world, answer)
    world.chat.there[answer.id] = replace(answer, text="done, 8080 is open", edited=True)
    understands(world)
    pass_by(world, 20)
    assert world.registry["open_port"].log == ["open 8080"] and world.store.get("unfinished") == {}


def test_words_that_wait_for_the_lane_count_as_they_stand_in_every_part(world):
    by_a_plan(world)
    understands(world)
    world.lanes.held = {"turn"}
    parts = []
    for text, apart in (("lunch?", 60), ("so", 2), ("done, 8080 is open", 11)):
        parts.append(world.write(text))
        world.service.handle(parts[-1])
        world.now += apart
        world.service.tick()
    world.chat.there[parts[-1].id] = replace(parts[-1], text="sorry, 8080 is closed", edited=True)
    world.lanes.held = set()
    world.lanes.run()
    assert world.registry["open_port"].log == [] and [each.what for each in world.store.questions(1)]


@pytest.mark.parametrize("now", ["done, 8080 is open", None], ids=["a typo", "recalled"])
def test_an_answer_that_was_noted_stays_one_unless_it_is_recalled(world, now):
    ask_alex(world)
    assert world.say("done, 8080 is opne", meant("answer", 1), BROKEN) == [LATER]
    world.chat.there[f"om_{world.count}"] = now and replace(
        world.chat.there[f"om_{world.count}"], text=now, edited=True)
    said = pass_by(world, 8, *[reply("Thanks, I go on.")] * bool(now))
    assert said == ["Thanks, I go on."] * bool(now) and world.model.answers == [] and world.store.get("unfinished") == {}
    assert [wait.what for wait in world.store.questions(1)] == ["Can you open port 8080?"] * (not now)
    if not now:
        assert world.store.task(1).state == "waiting"
        assert world.say("now it is open", meant("answer", 1), reply("Thanks.")) == ["Thanks."]


@pytest.mark.parametrize("fields", [{}, to_bot()], ids=["plainly", "to the bot"])
@pytest.mark.parametrize("minutes", [0, 3, 10])
def test_an_answer_that_was_recalled_and_sent_again_counts(world, fields, minutes):
    """The first one was noted already, and the work on it failed."""
    ask_alex(world)
    assert world.say("done, 8080 is opne", meant("answer", 1), BROKEN) == [LATER]
    world.chat.there[f"om_{world.count}"] = None
    understands(world)
    for _ in range(2 * minutes):                            # what waits for its next try can come first
        world.now += 30
        world.service.handle(world.write("lunch?", sender=KIM))
    said = [*world.say("done, 8080 is open", **fields), *pass_by(world, 20)]
    assert "I go on." in said and world.store.questions(1) == [] and world.store.get("unfinished") == {}
    assert world.store.message(world.store.wait(1, ALEX).answered_by).text == "done, 8080 is open"


@pytest.mark.parametrize("fields", [{}, to_bot()], ids=["plainly", "to the bot"])
@pytest.mark.parametrize("how", ["its check fails", "the process ends in its check", "the first one is on the lane"])
def test_an_answer_that_was_sent_again_counts_although_it_is_not_judged_at_once(world, fields, how):
    """When it came the question was still closed, and whatever happens then has to find out that it is not any more."""
    ask_alex(world)
    world.say("done, 8080 is opne", meant("answer", 1), BROKEN)
    world.chat.there[f"om_{world.count}"] = None
    if how == "the first one is on the lane":
        world.lanes.held = {"turn"}
        pass_by(world, 7)
        world.say("done, 8080 is open", **fields)
        world.lanes.held = set()
    elif how == "its check fails":
        world.say("done, 8080 is open", BROKEN, **fields)
    else:
        with pytest.raises(Killed):
            world.say("done, 8080 is open", lambda: raising(Killed()), **fields)
        world.restart(polled=False)
        world.service.start()
    understands(world)
    pass_by(world, 20)
    assert world.store.questions(1) == [] and world.store.get("unfinished") == {}
    assert world.chat.posts[-1].text == "I go on."


@pytest.mark.parametrize("recalled", ["before", "after"])
def test_an_answer_that_was_sent_again_counts_also_beside_work_at_its_limit(world, recalled):
    """The new one is no part of what failed then, so only the recall shows that a question is open again."""
    ask_alex(world)
    for _ in range(20):
        world.service.turns.calls.spend(1)
    first = f"om_{world.count + 1}"
    assert "The limit of 20" in world.say("done, 8080 is opne", meant("answer", 1))[0]
    world.now += 400                                        # too late for the conversation of the task
    if recalled == "after":                                 # and the new one was judged already, without a question
        assert world.say("done, 8080 is open", BROKEN, **to_bot()) == [LATER]
    world.chat.there[first] = None
    understands(world)
    pass_by(world, 7) if recalled == "after" else world.say("done, 8080 is open", **to_bot())
    assert world.store.questions(1) == [] and len(world.store.get("unfinished")) == 1


def test_a_question_that_was_asked_after_a_request_has_nothing_to_do_with_it(world):
    add_task(world)
    request = world.write("which port has web?", **to_bot())
    world.service.handle(request)
    world.now += 5
    world.store.add_wait(1, ALEX, TEAM, "Can you open port 8080?", float("inf"))
    world.model.answers = [reply("Port 80.")]               # no check comes before it
    assert reads(world) == ["Port 80."]


def test_a_part_of_the_words_that_were_sent_again_is_read_once(world):
    ask_alex(world)
    world.say("done, 8080 is opne", meant("answer", 1), BROKEN)
    world.chat.there[f"om_{world.count}"] = None
    world.now += 60
    world.store.set(f"quiet:{TEAM}", world.now + HOUR)      # so what comes without a mention is only a part
    said = []
    understands(world)
    turn = world.model.turn
    world.model.turn = lambda id, prompt, *more: said.append(about(prompt)) or turn(id, prompt, *more)
    reads(world, world.write("done, 8080 is open", **to_bot()), world.write("have fun"))
    pass_by(world, 10)
    assert said == ["have fun"] * 2                         # the check of both and the work


@pytest.mark.parametrize("gone, answered", [(0, False), (1, True)], ids=["the answer", "the rest"])
@pytest.mark.parametrize("other", [False, True], ids=["at its own try", "at the try of another message"])
def test_of_a_noted_answer_in_two_messages_what_is_left_counts(world, gone, answered, other):
    ask_alex(world)
    if other:
        world.say("which port has web?", meant("other", None), BROKEN, **to_bot())
        world.now += 60
    parts = [world.write("done, 8080 is open"), world.write("have fun")]
    world.model.answers = [meant("answer", 1), BROKEN]
    assert reads(world, *parts) == [LATER]
    world.chat.there[parts[gone].id] = None
    understands(world)
    said = pass_by(world, 20)
    assert (world.store.questions(1) == []) is answered and world.store.get("unfinished") == {}
    assert said.count("I go on.") == answered + other


def test_small_talk_that_was_changed_into_a_taking_back_counts_for_an_answer_that_waits(world):
    by_a_plan(world)
    world.say("done, 8080 is open", BROKEN)
    world.now += 60
    assert world.say("hm", meant("not_for_me", None)) == []
    later = world.chat.there[f"om_{world.count}"]
    world.chat.there[later.id] = replace(later, text="sorry, I closed it again", edited=True)
    understands(world)
    pass_by(world, 20)
    assert world.registry["open_port"].log == [] and world.store.questions(1) != []


def test_a_noted_answer_stays_one_when_the_try_of_another_message_finds_its_new_words(world):
    ask_alex(world)
    world.say("which port has web?", meant("other", None), BROKEN, **to_bot())
    world.now += 60
    world.say("done, 8080 is opne", meant("answer", 1), BROKEN)
    answer = world.chat.there[f"om_{world.count}"]
    world.chat.there[answer.id] = replace(answer, text="done, 8080 is open", edited=True)
    said = pass_by(world, 20, reply("Port 80."), reply("Thanks, I go on."))
    assert said == ["Port 80.", "Thanks, I go on."] and world.store.get("unfinished") == {}


def test_a_recalled_answer_does_not_open_the_question_of_a_plan_that_went_on(world):
    by_a_plan(world)
    world.say("done, 8080 is open, and which services run?", meant("answer_and_more", 1), BROKEN, reply("Port 8080 is open."))
    world.chat.there[f"om_{world.count}"] = None
    pass_by(world, 8)
    assert world.store.plan("1a").state == "done" and world.store.questions(1) == [] and world.store.get("unfinished") == {}


def test_a_recalled_answer_that_waits_for_its_next_try_is_not_judged_with_the_next_words(world):
    by_a_plan(world)
    world.say("done, 8080 is open", BROKEN)
    world.chat.there[f"om_{world.count}"] = None
    world.now += 60
    assert world.say("sorry, wrong group", meant("not_for_me", None)) == []
    assert "8080 is open" not in world.model.prompts[-1] and world.store.get("unfinished") == {}


def test_a_process_that_ends_while_it_takes_over_a_recall_finds_it_again(world, monkeypatch):
    by_a_plan(world)
    recalled, more = world.write("done, 8080 is open"), world.write("have fun")
    monkeypatch.setattr(world.service.inbox, "end", lambda messages: raising(Killed()))
    with pytest.raises(Killed):
        reads(world, recalled, more, **{recalled.id: None})
    world.restart(polled=False)
    world.registry["wait_for_answer"] = WaitForAnswer(world.store, 7, clock=lambda: world.now)
    world.service.start()
    assert polled(world, meant("not_for_me", None)) == [] and "8080 is open" not in world.model.prompts[-1]
    assert world.store.get("unfinished") == {}


def test_a_reply_that_came_before_the_post_it_quotes_and_was_changed_is_answered(world):
    world.service.catch_up()
    notice = replace(world.write("Backup of web failed", from_bot=True), sender="cli_app")
    world.now += 60
    question = world.write("why?", sender=KIM, parent=notice.id)
    assert reads(world, question) == []
    world.chat.there[question.id] = replace(question, text="why did it fail?", edited=True)
    world.chat.said = [notice]                              # only now a poll brings it
    assert polled(world, reply("The disk is full.")) == ["The disk is full."]
    assert about(world.model.prompts[-1]).endswith("why did it fail?")


@pytest.mark.parametrize("dies", [False, True], ids=["a call that fails", "a restart"])
def test_another_wish_beside_the_answer_to_a_plan_is_not_lost(world, dies):
    by_a_plan(world)
    words, more = "done, 8080 is open, and which services run?", meant("answer_and_more", 1)
    if dies:
        with pytest.raises(Killed):
            world.say(words, more, lambda: raising(Killed()))
        world.restart(polled=False)
        world.registry["wait_for_answer"] = WaitForAnswer(world.store, 7, clock=lambda: world.now)
        world.model.answers = [reply("web and mail"), reply("Port 8080 is open.")]
        world.service.start()
        polled(world, *world.model.answers)
    else:
        world.say(words, more, BROKEN, reply("Port 8080 is open."))
        pass_by(world, 10, reply("web and mail"))
    assert {"web and mail", "Port 8080 is open."} <= {post.text for post in world.chat.posts}
    assert world.store.plan("1a").state == "done" and world.store.get("unfinished") == {}


def test_the_turn_for_an_answer_to_another_program_has_the_question(world):
    """Alex had just talked to the bot, so its conversation goes on, and that began before the question."""
    polled(world)
    question = replace(world.write("@Alex can you open port 8790?", mentions=frozenset({ALEX}), from_bot=True),
                       sender="cli_app")
    world.say("which port has web?", reply("Port 80."), **to_bot())
    world.chat.said = [question]
    assert polled(world) == []
    assert world.say("done, it is open", meant("answer", None), reply("Thanks, I go on.")) == ["Thanks, I go on."]
    assert world.model.prompts[-1].count("can you open port 8790?") == 1


def test_a_second_reply_to_one_question_does_not_end_the_other(world):
    world.service.catch_up()
    for port in (8790, 8791):
        world.chat.said.append(replace(world.write(f"@Alex is {port} open?", mentions=frozenset({ALEX}), from_bot=True),
                                       sender="cli_app"))
    assert polled(world) == []
    for text in ("yes", "it is on the test host"):
        world.say(text, meant("answer", None), reply("Noted."), parent=world.chat.said[0].id)
        world.now += 360
    assert world.say("8791 is open now", meant("answer", None), reply("Thanks.")) == ["Thanks."]


def test_an_answer_counts_when_the_polls_bring_its_question_a_day_late(world, monkeypatch):
    """The listener worked all the time, only the list of messages could not be read."""
    world.service.catch_up()
    question = replace(world.write("@Alex Can you open port 8080?", mentions=frozenset({ALEX}), from_bot=True),
                       sender="cli_app")
    assert world.say("done, 8080 is open") == []
    world.now += 30 * HOUR
    understands(world)
    world.chat.said = [question]
    assert polled(world) == ["I go on."]


def test_whom_the_service_itself_mentions_is_not_asked_by_another_program(world):
    world.registry["open_port"] = Port()
    world.say("publish port 8080", propose(), **to_bot())
    assert world.chat.posts[-1].mention == [SAM.id]
    world.chat.said = [replace(world.write("Plan 1a", mentions=frozenset({SAM.id}), from_bot=True), sender="cli_app",
                               id=world.chat.posts[-1].id)]
    polled(world)
    assert world.say("lunch?", sender=SAM.id) == []


@pytest.mark.parametrize("busy", [False, True])
def test_whom_a_stopped_plan_had_asked_hears_only_once_that_it_is_over(world, busy):
    """The end of the plan says it, also when another plan holds up its lane for a while."""
    world.registry |= {"open_port": Port(), "wait_for_answer": WaitForAnswer(world.store, 7, clock=lambda: world.now)}
    ask = {"name": "wait_for_answer", "args": [{"name": "person", "value": ALEX},
                                               {"name": "what", "value": "Is 8080 free?"}]}
    plan = propose()
    world.say("publish port 8080", plan | {"operations": [ask, *plan["operations"]]}, **to_bot(sender=KIM))
    world.say("approve 1a", sender=SAM.id)
    assert world.chat.posts[-1].mention == [ALEX] and "Is 8080 free?" in world.chat.posts[-1].text
    world.lanes.held = {"plan"} if busy else set()
    world.say("stop 1", sender=SAM.id)
    for _ in range(3):
        status(world)
    world.lanes.held = set()
    for _ in range(3):
        status(world)
    assert [post.text for post in world.chat.posts if "need to answer any more" in post.text] == [
        "Plan 1a was stopped.\n\nAlex does not need to answer any more"]


@pytest.mark.parametrize("closed_by", ["stop 1", "the command line", "the model", "who was asked", "their own words"])
def test_who_was_asked_hears_once_that_the_task_is_closed(world, closed_by):
    ask_alex(world)
    if closed_by == "stop 1":
        world.say("stop 1", sender=SAM.id, chat=PRIVATE)
    elif closed_by == "the model":
        world.say("it is done already", {"action": "finish", "text": "Published."}, **to_bot(sender=SAM.id))
    elif closed_by == "their own words":
        world.say("Kim did that already, forget it", meant("other"), {"action": "finish", "text": "Published."})
    else:
        world.store.change_task(1, by=ALEX if closed_by == "who was asked" else SAM.id, state="dropped")
    line = "Task 1 is closed, you do not need to answer any more."
    said = pass_by(world, 3)
    assert said == [line] * (closed_by not in ("who was asked", "their own words")) and pass_by(world, 60) == []
    assert world.store.task(1).state in ("done", "dropped")
    if said:
        assert (world.chat.posts[-1].chat, world.chat.posts[-1].mention) == (TEAM, [ALEX])


def test_the_question_of_a_plan_is_not_told_twice_that_it_is_over(world):
    add_task(world)
    world.store.add_wait(1, ALEX, TEAM, "Free?", world.now + 7 * 86400)     # the end of the plan says it
    world.store.change_task(1, by=SAM.id, state="dropped")
    assert pass_by(world, 3) == []


def test_a_request_shows_that_it_was_heard_before_its_turn(world, monkeypatch):
    signs = []
    monkeypatch.setattr(world.chat, "react", lambda message_id: signs.append(message_id) or f"on {message_id}")
    monkeypatch.setattr(world.chat, "unreact", lambda message_id, reaction: signs.remove(message_id))
    world.lanes.held = {"turn"}                             # somebody else's work takes a quarter of an hour
    world.say("which port?", **to_bot())
    world.say("and mail?", **to_bot(sender=KIM))
    assert signs == ["om_1", "om_2"] and world.model.prompts == []
    world.lanes.held, world.model.answers = {"say"}, [reply(), reply()]
    world.say("and the web proxy?", reply(), **to_bot(sender=SAM.id, chat=OTHER_TEAM))
    assert signs == [] and len(world.model.prompts) == 3
    world.lanes.held = set()
    assert polled(world) == [] and signs == []              # the sign came too late, so it does not come at all


def test_a_sign_ends_with_a_stop_and_small_talk_never_gets_one(world, monkeypatch):
    signs = []
    monkeypatch.setattr(world.chat, "react", lambda message_id: signs.append(message_id) or f"on {message_id}")
    monkeypatch.setattr(world.chat, "unreact", lambda message_id, reaction: signs.remove(message_id))
    ask_alex(world)
    world.lanes.held = {"turn"}
    world.say("lunch?")                                     # it may be the answer, but nobody knows that yet
    world.say("which port?", **to_bot(sender=KIM))
    assert signs == [f"om_{world.count}"]
    world.say("stop", sender=SAM.id)
    world.lanes.held = set()
    world.lanes.run()
    assert signs == [] and len(world.model.prompts) == 1    # only the question to Alex


def test_an_answer_counts_also_after_two_weeks(world):
    ask_alex(world)
    pass_by(world, 60)
    world.now += 14 * 86400
    [plan] = world.say("done, 8080 is open", meant(), propose())
    assert plan.startswith("Plan 1a")


# work that failed

BROKEN = WorkerError("The model did not finish this turn.")
LATER = ("I cannot go on at the moment. The model did not finish this turn. I try again by myself, nobody has to write "
         "again.")


def about(prompt):
    """The last message of those that a prompt is about. What was written later has its own place behind them."""
    before = prompt.partition("This was written after that.")[0]
    return json.loads([line for line in before.splitlines() if line.startswith("{")][-1])["text"]


def pass_by(world, minutes, *answers):
    """What is said while so many minutes pass."""
    before, world.model.answers = len(world.chat.posts), list(answers)
    for _ in range(minutes):
        world.now += 60
        world.service.tick()
        world.lanes.run()
    assert world.model.answers == []
    return [post.text for post in world.chat.posts[before:]]


def ask_alex(world):
    """Sam wants a port published that Alex has to open first, and the bot asks Alex."""
    world.registry["open_port"] = Port()
    question = {"action": "wait", "text": "Can you open port 8080?", "person": ALEX, "updates": []}
    world.say("ask Alex to open port 8080, then publish it", question, **to_bot(sender=SAM.id))


def test_a_call_that_fails_after_the_awaited_answer_is_not_the_end_of_the_work(world):
    ask_alex(world)
    assert world.say("done, 8080 is open", meant(), BROKEN) == [LATER]
    assert pass_by(world, 4) == [] and world.store.wait(1, ALEX).answered_by == "om_2"
    assert world.store.task(1).next == "paused: The model did not finish this turn."
    [plan] = pass_by(world, 4, propose())
    assert plan.startswith("Plan 1a") and world.chat.posts[-1].mention == [SAM.id]
    assert world.say("approve 1a", reply("Port 8080 is open."), sender=SAM.id) == [
        "Plan 1a is approved:\n\n1. Open port 8080", "Port 8080 is open."]
    assert pass_by(world, 16 * 60) == [] and restarted(world) == []
    assert world.registry["open_port"].log == ["open 8080"] and world.store.get("unfinished") == {}


@pytest.mark.parametrize("state", ["rejected", "expired", "undone"])
@pytest.mark.parametrize("dies", [False, True], ids=["a call that fails", "a restart"])
def test_an_awaited_answer_is_not_taken_for_the_one_of_a_plan_that_is_over(world, dies, state):
    """The model asks once more in the words of the old plan, they stand in its session."""
    ask_alex(world)
    words = {"port": "8080", "what": "Can you open port 8080?"}
    world.store.add_plan(1, asked_by=SAM.id, operations=[{"name": "open_port", "args": words}], files={}, base="c0")
    world.store.change_plan("1a", state=state)
    if dies:
        with pytest.raises(Killed):
            world.say("done, 8080 is open", meant(), lambda: raising(Killed()))
        assert restarted(world, reply("I publish it.")) == ["I publish it."]
    else:
        assert world.say("done, 8080 is open", meant(), BROKEN) == [LATER]
        assert pass_by(world, 8, reply("I publish it.")) == ["I publish it."]


def two_questions(world):
    """Tasks 1 and 2 both wait for Alex."""
    world.registry["open_port"] = Port()
    for person, port in ((SAM.id, "8080"), (KIM, "8081")):
        world.say(f"publish port {port}", question(ALEX, f"Can you open port {port}?"), **to_bot(sender=person))


ONE_IS_OPEN = "I took this as the answer for task 1. Still open for you is task 2: Can you open port 8081?"


def test_the_next_try_keeps_to_the_first_judgement_and_closes_no_other_question(world):
    two_questions(world)
    assert world.say("done", meant(), BROKEN) == [ONE_IS_OPEN, LATER]
    assert pass_by(world, 8, reply("I publish it.")) == ["I publish it."]        # one call, without a second check
    assert world.store.wait(2, ALEX).answered_by is None
    assert world.say("8081 is open too", meant("answer", 2), reply("Thanks.")) == ["Thanks."]


def test_what_was_promised_is_not_taken_for_small_talk_at_the_next_try(world):
    world.say("which port?", reply("Port 80."), **to_bot())
    assert world.say("and on the test host?", meant("other", None), BROKEN) == [LATER]
    assert pass_by(world, 8, reply("Port 81.")) == ["Port 81."]


def test_an_answer_to_another_question_is_heard_beside_the_work_that_failed(world, monkeypatch):
    two_questions(world)
    assert world.say("done", meant(), BROKEN) == [ONE_IS_OPEN, LATER]
    assert world.say("8081 is open too", meant("answer", 2), BROKEN) == [LATER]
    assert "Judge only what the sender of the last message wrote" in world.model.prompts[-2]
    tries = []
    with monkeypatch.context() as patch:
        patch.setattr(world.model, "turn", lambda id, prompt, *more: tries.append(prompt) or raising(BROKEN))
        assert pass_by(world, 60) == []
    assert [about(prompt) for prompt in tries] == ["done", "8081 is open too"] * 2     # one call for each try, in turn
    first, second = pass_by(world, 70, propose(), propose("8081"))
    assert first.startswith("Plan 1a") and second.startswith("Plan 2a")


def test_the_next_try_of_an_answer_answers_no_newer_question_of_its_task(world):
    ask_alex(world)
    assert world.say("done, 8080 is open", meant(), BROKEN) == [LATER]
    world.say("ask Alex for the host too", meant("other"), question(ALEX, "Which host?"), sender=SAM.id)
    assert pass_by(world, 8, reply("I wait for the host.")) == ["I wait for the host."]
    assert [wait.what for wait in world.store.questions(1)] == ["Which host?"]


def test_a_request_that_failed_is_not_lost_behind_the_answer_to_a_plan(world):
    waiting_plan(world)
    world.store._run("UPDATE plans SET operations = ?", json.dumps(
        [{"name": "open_port", "args": {"port": "8080", "what": "Shall I go on?"}}]))
    wait_for(world, 1, ALEX)
    assert world.say("which port has mail?", meant("other", None), BROKEN, **to_bot()) == [LATER]
    assert world.say("yes", meant()) == [] and world.store.wait(1, ALEX).answered_by       # the plan goes on
    assert pass_by(world, 8, reply("Port 25.")) == ["Port 25."]


def in_order(world, *texts):
    """Whether the last prompt has the last of them at its end and each one once, in this order."""
    prompt = world.model.prompts[-1]
    places = [prompt.rindex(text) for text in texts]
    return places == sorted(places) and all(prompt.count(f'"text": "{text}"') == 1 for text in texts)


def test_a_new_message_takes_along_what_failed_before(world):
    assert world.say("publish port 8080", BROKEN, **to_bot()) == [LATER]
    assert world.say("lunch, Kim?", mentions=frozenset({KIM})) == []
    assert world.say("which port?", BROKEN, sender=KIM, **to_bot()) == [LATER]
    assert world.say("on the test host, please", reply("I do that."), **to_bot()) == ["I do that."]
    assert in_order(world, "publish port 8080", "on the test host, please")
    assert pass_by(world, 10, reply("Port 80.")) == ["Port 80."]         # only what Kim wrote is left
    assert world.store.get("unfinished") == {}


@pytest.mark.parametrize("fields", [{}, to_bot()], ids=["without a mention", "with a mention"])
@pytest.mark.parametrize("by_clock", [False, True], ids=["the new message", "the clock"])
def test_what_is_written_in_parts_after_a_request_that_failed_is_one_request_with_it(world, by_clock, fields):
    assert world.say("publish port 8080", BROKEN, **to_bot()) == [LATER]
    if by_clock:                                            # it has taken up the request just before
        world.now += 360
        world.service.tick()
        world.lanes.run()
    world.say("on the test host, please", wait=False, **to_bot())
    assert world.say("and call it web2", reply("I do that."), **fields) == ["I do that."]
    assert in_order(world, "publish port 8080", "on the test host, please", "and call it web2")
    assert pass_by(world, 10) == [] and world.store.get("unfinished") == {}


@pytest.mark.parametrize("dies", [False, True], ids=["a call that fails", "a restart"])
def test_a_part_without_a_mention_belongs_to_the_request_also_at_the_next_try(world, dies):
    world.say("publish port 8080", wait=False, **to_bot())
    if dies:
        with pytest.raises(Killed):
            world.say("on the test host, please", lambda: raising(Killed()))
        assert restarted(world, reply("I do that.")) == ["I do that."]
    else:
        assert world.say("on the test host, please", BROKEN) == [LATER]
        assert pass_by(world, 8, reply("I do that.")) == ["I do that."]
    assert in_order(world, "publish port 8080", "on the test host, please")
    assert world.store.get("unfinished") == {}


def test_who_adds_something_in_parts_while_the_model_is_away_is_not_told_so_again(world):
    assert world.say("publish port 8080", BROKEN, **to_bot()) == [LATER]
    world.say("on the test host, please", wait=False, **to_bot())
    assert world.say("and call it web2", BROKEN, **to_bot()) == []
    assert pass_by(world, 20, reply("I do that.")) == ["I do that."]
    assert in_order(world, "publish port 8080", "on the test host, please", "and call it web2")


def test_an_answer_that_could_not_be_checked_is_not_lost_behind_the_next_words(world):
    """Each is judged by itself: the answer is noted, not what came after it."""
    ask_alex(world)
    assert "whether this answers my question for task 1" in world.say("done, 8080 is open", BROKEN)[0]
    assert world.say("lunch?", meant("not_for_me", None)) == []
    assert pass_by(world, 6, meant(), reply("Thanks.")) == ["Thanks."]
    assert world.store.message(world.store.wait(1, ALEX).answered_by).text == "done, 8080 is open"


@pytest.mark.parametrize("asked", ["a task", "a program"])
@pytest.mark.parametrize("fields", [{}, to_bot()], ids=["plainly", "to the bot"])
def test_in_an_outage_each_line_of_whoever_was_asked_costs_one_call(world, monkeypatch, asked, fields):
    """Each one waits for its own next try. If it took the ones before it along, 20 lines would cost 210 calls."""
    world.service.catch_up()
    (by_a_task if asked == "a task" else by_a_program)(world)
    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(world.model, "turn", lambda *args: calls.append(args) or raising(BROKEN))
        for number in range(19):
            world.say(f"line {number}", **fields)
            world.now += 90
        world.say("done, 8080 is open", **fields)
    assert len(calls) <= 20 + 5                             # and the tries of the first ones in half an hour
    understands(world)
    world.now += 3600
    heard = [post.text for post in world.chat.posts]
    pass_by(world, 10)
    assert "I go on." in [post.text for post in world.chat.posts[len(heard):]] and world.store.questions(1) == []


@pytest.mark.parametrize("ask, question", [(by_a_task, "my question for task 1"), (by_a_program, "my question")])
def test_who_was_asked_hears_only_once_that_nobody_can_read_an_answer(world, monkeypatch, ask, question):
    """Most of what they write is small talk, and each of these waits for its own next try."""
    ask(world)
    before = len(world.chat.posts)
    with monkeypatch.context() as patch:
        patch.setattr(world.model, "turn", lambda *args: raising(BROKEN))
        for text in ("done, 8080 is open", "lunch?", "who took my chair?"):
            world.say(text)
            world.now += 600
    [line] = [post.text for post in world.chat.posts[before:]]
    assert line.startswith(f"I cannot read at the moment whether this answers {question}. ")
    assert pass_by(world, 70, meant(), reply("Thanks.")) == ["Thanks."]     # after that nobody waits for the rest
    assert world.store.get("unfinished") == {}


def test_what_one_person_wrote_during_the_work_that_failed_comes_back_together(world):
    def slow():
        world.service.handle(world.write("on the test host, please", **to_bot()))
        world.now += 120
        return BROKEN

    assert world.say("publish port 8080", slow, **to_bot()) == [LATER]
    assert pass_by(world, 1, BROKEN) == [LATER]              # work of its own, a minute later
    assert pass_by(world, 10, reply("I do that.")) == ["I do that."]
    assert in_order(world, "publish port 8080", "on the test host, please")


GIVEN_UP = "I could not finish this. The model did not finish this turn. Mention me and ask again."


def test_an_outage_costs_one_call_for_each_try_and_then_everybody_gets_an_answer(world, monkeypatch):
    for person in (ALEX, KIM, SAM.id):
        assert world.say(f"which port, asks {person}?", BROKEN, **to_bot(sender=person)) == [LATER]
    tries = []
    with monkeypatch.context() as patch:
        patch.setattr(world.model, "turn", lambda id, prompt, *more: tries.append(prompt) or raising(BROKEN))
        assert pass_by(world, 6 * 60) == []
    assert [re.search(r"asks (\w+)", about(prompt))[1] for prompt in tries] == [*(ALEX, KIM, SAM.id) * 3, ALEX]
    assert pass_by(world, 65, reply("Port 80."), reply("Port 81."), reply("Port 82.")) == [
        "Port 80.", "Port 81.", "Port 82."]
    assert sorted(post.reply_to for post in world.chat.posts[-3:]) == ["om_1", "om_2", "om_3"]


def test_an_outage_of_20_hours_uses_up_none_of_the_calls_of_the_task(world, monkeypatch):
    ask_alex(world)
    assert world.say("done, 8080 is open", meant(), BROKEN) == [LATER]
    tries = []
    with monkeypatch.context() as patch:
        patch.setattr(world.model, "turn", lambda id, prompt, *more: tries.append(prompt) or raising(BROKEN))
        assert pass_by(world, 20 * 60) == []
    assert len(tries) > 20 and not any("Decide only whether" in prompt for prompt in tries)
    assert world.store.task(1).next == "paused: The model did not finish this turn."
    [plan] = pass_by(world, 65, propose())
    assert plan.startswith("Plan 1a") and world.store.get("calls:1")["count"] == 1


def test_a_request_that_always_fails_holds_up_nobody_after_an_outage(world, monkeypatch):
    for person in (ALEX, KIM, SAM.id):
        assert world.say(f"which port, asks {person}?", BROKEN, **to_bot(sender=person)) == [LATER]

    def turn(id, prompt, session=None, schema=ACTION_SCHEMA):
        world.model.answers = [BROKEN if "asks ou_alex" in about(prompt) else reply("Port 80.")]
        return Model.turn(world.model, id, prompt, session, schema)

    monkeypatch.setattr(world.model, "turn", turn)
    assert pass_by(world, 15) == ["Port 80.", "Port 80."]
    assert [post.reply_to for post in world.chat.posts[-2:]] == ["om_2", "om_3"]


def test_when_other_work_goes_through_again_nobody_waits_an_hour(world):
    world.say("which port?", BROKEN, **to_bot())
    assert pass_by(world, 100, *[BROKEN] * 3) == []         # the next try is almost an hour away
    assert world.say("is it up?", reply("Yes."), sender=KIM, **to_bot()) == ["Yes."]
    assert pass_by(world, 2, reply("Port 80.")) == ["Port 80."]


def test_what_fails_again_and_again_while_other_work_goes_through_is_given_up(world):
    world.say("publish port 8080", BROKEN, **to_bot())
    said = []
    for _ in range(3):
        assert world.say("which port?", reply("Port 80."), sender=KIM, **to_bot()) == ["Port 80."]
        said += pass_by(world, 10, BROKEN)
    assert said == [GIVEN_UP] and world.chat.posts[-1].reply_to == "om_1"
    assert pass_by(world, 24 * 60) == restarted(world) == [] and world.store.get("unfinished") == {}


def test_after_a_day_it_is_given_up(world, monkeypatch):
    monkeypatch.setattr(world.model, "turn", lambda *args: raising(BROKEN))
    assert world.say("which port?", **to_bot()) == [LATER] and pass_by(world, 23 * 60) == []
    assert pass_by(world, 3 * 60) == [GIVEN_UP] and world.store.get("unfinished") == {}


@pytest.mark.parametrize("hours, said", [(2, LATER), (25, GIVEN_UP)])
def test_a_first_failure_long_after_the_request_is_said_too(world, hours, said):
    world.say("publish port 8080", wait=False, **to_bot())  # and the process is down for so long
    world.now += hours * 3600
    assert restarted(world, BROKEN) == [said] and world.chat.posts[-1].reply_to == "om_1"
    assert hours < 24 or world.store.get("unfinished") == {}


NOT_READ = ("I could not read whether this is the answer to my question. The model did not finish this turn. If it is, "
            "mention me and write it again.")


def test_an_awaited_answer_that_nobody_could_check_for_a_day_gets_a_word(world):
    ask_alex(world)
    world.say("done, 8080 is open", wait=False)             # and the process is down for more than a day
    world.now += 25 * 3600
    assert restarted(world, BROKEN) == [NOT_READ] and world.chat.posts[-1].reply_to == f"om_{world.count}"
    assert world.store.get("unfinished") == {}


def test_small_talk_that_could_not_be_checked_for_a_day_gets_no_word(world, monkeypatch):
    world.say("which port?", reply("Port 80."), **to_bot())
    monkeypatch.setattr(world.model, "turn", lambda *args: raising(BROKEN))
    assert world.say("thanks") == pass_by(world, 26 * 60) == [] and world.store.get("unfinished") == {}


@pytest.mark.parametrize("by", ["a new day", "resume"])
def test_an_answer_at_the_limit_of_the_day_waits_for_new_calls_and_not_for_a_person(tmp_path, by):
    world = World(tmp_path, turns_per_day=1)
    ask_alex(world)
    assert world.say("done, 8080 is open", meant()) == [
        "The limit of 1 model calls a day is reached. Sam can let me go on with `resume`. I go on by myself as soon as "
        "I have calls again, at the latest tomorrow."]
    assert world.chat.posts[-1].mention == [SAM.id]
    calls = len(world.model.prompts)
    assert pass_by(world, 14 * 60) == [] and len(world.model.prompts) == calls       # not one call to find out
    if by == "resume":
        assert world.say("resume", **to_bot(sender=SAM.id)) == ["I can use the model again today." + AGAIN]
    [plan] = pass_by(world, 3 if by == "resume" else 65, propose())
    assert plan.startswith("Plan 1a") and world.store.get("unfinished") == {}
    world.store.close()


def test_resume_gives_the_small_checks_again_too(tmp_path):
    world = World(tmp_path, turns_per_day=5)
    ask_alex(world)
    for _ in range(15):
        world.service.turns.calls.spend(CHECK)
    [said] = world.say("done, 8080 is open")
    assert "The limit of 15 small checks a day is reached. Sam can let me go on with `resume`. I look at it" in said
    found = status(world)
    assert found["state"] == "paused" and "15 small checks" in found["reason"]
    assert world.say("继续", sender=SAM.id, **to_bot()) == ["I can use the model again today." + AGAIN]
    assert pass_by(world, 3, meant(), propose())[0].startswith("Plan 1a") and status(world)["state"] == "running"
    world.store.close()


def at_its_limit(tmp_path):
    """Task 1 has used up its calls when the awaited answer comes."""
    world = World(tmp_path, turns_per_task=1)
    add_task(world)
    world.store.add_session(TEAM, 1)
    world.service.turns.calls.spend(1)
    wait_for(world, 1, ALEX)
    [said] = world.say("port 81", meant())
    assert said.startswith("The limit of 1 model calls for one task is reached. Sam can let it go on with `resume 1`.")
    return world


def test_a_task_at_its_limit_waits_for_its_own_resume_and_holds_up_nothing_else(tmp_path):
    world = at_its_limit(tmp_path)
    world.now += 600
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]
    assert pass_by(world, 60) == []
    world.say("resume 1", sender=SAM.id, **to_bot())
    assert pass_by(world, 3, reply("Port 81 then.")) == ["Port 81 then."]
    world.store.close()


def test_a_task_that_gets_no_more_calls_for_a_day_is_given_up(tmp_path):
    world = at_its_limit(tmp_path)
    assert pass_by(world, 23 * 60) == []
    [said] = pass_by(world, 65)
    assert said.startswith("I could not finish this. The limit of 1 model calls for one task is reached. Sam can let ")
    assert said.endswith("`resume 1`. Mention me and ask again.") and world.store.get("unfinished") == {}
    world.store.close()


IS_STOPPED = "I am stopped. Sam can let me go on with `resume`, please write again after that."


def test_a_stop_ends_what_waits_for_its_next_try_and_each_person_hears_it(world):
    for person in (ALEX, KIM):
        world.say("which port?", BROKEN, **to_bot(sender=person))
    calls = len(world.model.prompts)
    world.say("stop", sender=SAM.id, chat=PRIVATE)
    assert pass_by(world, 3) == [IS_STOPPED, IS_STOPPED]
    assert [post.reply_to for post in world.chat.posts[-2:]] == ["om_1", "om_2"]
    assert world.say("resume", sender=SAM.id, chat=PRIVATE) == [GOES_ON]
    assert pass_by(world, 120) == [] and len(world.model.prompts) == calls and world.store.get("unfinished") == {}


def test_what_waits_for_its_next_try_goes_on_when_the_stop_is_over_before_that(world):
    world.say("which port?", BROKEN, **to_bot())
    world.say("stop", sender=SAM.id)
    world.say("resume", sender=SAM.id, **to_bot())
    assert pass_by(world, 10, reply("Port 80.")) == ["Port 80."]


@pytest.mark.parametrize("failed", [[BROKEN], [meant(), BROKEN]], ids=["the check", "the turn"])
@pytest.mark.parametrize("chat", [TEAM, PRIVATE])
def test_a_dropped_task_takes_what_waits_for_it_along(world, chat, failed):
    ask_alex(world)
    world.say("done, 8080 is open", *failed)
    calls = len(world.model.prompts)
    assert world.say("stop 1", sender=SAM.id, chat=chat) == ["Task 1 is dropped."]
    line = "Sam stopped task 1 before this was finished. Please ask again if it is still needed."
    closed = ["Task 1 is closed, you do not need to answer any more."] * (len(failed) == 1)     # not read yet
    assert pass_by(world, 120) == closed + [line] * (chat != TEAM)     # in the same chat the answer to it is enough
    assert len(world.model.prompts) == calls and world.store.get("unfinished") == {}


@pytest.mark.parametrize("second", [1, 30, 35, 40, 50])
def test_a_new_wish_right_after_the_stop_of_a_task_is_not_lost_with_the_old_one(world, monkeypatch, second):
    """The clock takes up the old one before, after or while the new one is in its pause."""
    ask_alex(world)
    world.say("done, 8080 is open", meant(), BROKEN)
    world.say("stop 1", sender=SAM.id)

    def turn(id, prompt, session=None, schema=ACTION_SCHEMA):
        world.model.answers = [meant("other", None) if schema is MEANT_SCHEMA else reply("Port 80.")]
        return Model.turn(world.model, id, prompt, session, schema)

    monkeypatch.setattr(world.model, "turn", turn)
    for now in range(90):
        if now == second:
            world.service.handle(replace(world.write("then tell me the port", **to_bot()), created=world.now))
        world.now += 1
        world.service.tick()
        world.lanes.run()
    assert [post.text for post in world.chat.posts][3:] == ["Port 80."] and world.store.get("unfinished") == {}


def test_a_restart_in_between_changes_nothing(world):
    ask_alex(world)
    assert world.say("done, 8080 is open", meant(), BROKEN) == [LATER]
    assert restarted(world) == []                           # it is a minute later now
    assert pass_by(world, 6, BROKEN) == []
    world.restart()
    world.service.start()
    [plan] = pass_by(world, 20, propose())
    assert plan.startswith("Plan 1a") and world.store.get("unfinished") == {}


# polls

def polled(world, *answers):
    before, world.model.answers = len(world.chat.posts), list(answers)
    for seconds in (120, 10, 10):
        world.now += seconds
        world.service.tick()
        world.lanes.run()
    return [post.text for post in world.chat.posts[before:]]


def test_what_one_person_wrote_hours_apart_are_two_requests_after_a_gap(world):
    world.service.catch_up()
    world.chat.said = [world.write("which port has web?", **to_bot())]
    world.now += 2 * HOUR
    world.chat.said.append(world.write("and which services run?", **to_bot()))
    assert restarted(world, reply("Port 80."), reply("web and mail")) == ["Port 80.", "web and mail"]
    first, second = world.model.prompts
    assert (about(first), about(second)) == ("which port has web?", "and which services run?")
    assert "and which services run?" in first.partition("This was written after that.")[2]


def order(service="web"):
    return {"action": "propose_plan", "text": f"Restart {service}", "updates": [],
            "operations": [{"name": "restart", "args": [{"name": "service", "value": service}]}]}


@pytest.mark.parametrize("how", ["it was recalled", "it was changed", "changed at once", "another one behind 60 lines",
                                 "to somebody else in between", "a reply to somebody else", "without a mention"])
def test_only_an_order_to_the_bot_that_still_stands_starts_at_once(world, how):
    world.registry["restart"], by_sam = Restart(), to_bot(sender=SAM.id)
    world.say("how is web?", reply("It hangs."), **by_sam)
    world.say("Sam, what do I do about web?", sender=KIM)
    if how == "a reply to somebody else":
        by_sam |= {"parent": f"om_{world.count}", "mentions": frozenset()}
    if how == "without a mention":                          # it is heard for some minutes, and a model says for whom it is
        by_sam["mentions"] = frozenset()
    message = world.write("restart web", **by_sam)
    world.service.handle(message)
    if how == "to somebody else in between":
        world.service.handle(world.write("tell me first when your call is over", sender=SAM.id, mentions=frozenset({KIM})))
        world.service.handle(world.write("please", **by_sam))

    def slow():
        if how == "it was recalled":
            world.chat.there[message.id] = None
        if how == "it was changed":
            world.chat.there[message.id] = replace(message, text="restart web tonight", edited=True)
        if how == "changed at once":                        # Feishu does not mark that
            world.chat.there[message.id] = replace(message, text="restart web tonight")
        if how == "another one behind 60 lines":
            for text, sender in [("wait, not yet", SAM.id), *((f"line {number}", KIM) for number in range(60))]:
                world.service.handle(world.write(text, sender=sender, mentions=frozenset({ALEX})))
        return order()

    world.model.answers = [meant("other", None)] * ("mentions" in by_sam and not by_sam["mentions"]) + [slow]
    world.now += 10
    world.service.tick()
    world.lanes.run()
    assert "approve 1a" in world.chat.posts[-1].text and world.registry["restart"].log == []


@pytest.mark.parametrize("comes", ["only the chat has it", "while the chat is asked"])
def test_later_words_count_although_nobody_has_brought_them(world, monkeypatch, comes):
    world.registry["restart"] = Restart()
    ask, more = world.chat.message, []

    def slow(message_id):
        if not more:
            more.append(world.write("wait, not yet", sender=SAM.id, mentions=frozenset({ALEX})))
            world.service.handle(more[0])
        return ask(message_id)

    def answer():
        if comes == "only the chat has it":
            world.chat.said = [world.write("wait, not yet", sender=SAM.id, mentions=frozenset({ALEX}))]
        else:
            monkeypatch.setattr(world.chat, "message", slow)
        return order()

    assert "approve 1a" in world.say("restart web", answer, **to_bot(sender=SAM.id))[-1]
    assert world.registry["restart"].log == []


def test_later_words_count_behind_more_than_one_list_can_hold(world):
    """A list has the oldest 500 messages."""
    world.registry["restart"] = Restart()
    world.chat.said = [world.write(f"line {number}", sender=KIM) for number in range(520)]

    def answer():
        world.chat.said.append(world.write("wait, not yet", sender=SAM.id, mentions=frozenset({ALEX})))
        return order()

    assert "approve 1a" in world.say("restart web", answer, **to_bot(sender=SAM.id))[-1]
    assert world.registry["restart"].log == []


@pytest.mark.parametrize("then", ["wait, not yet", None, "recalled"])
@pytest.mark.parametrize("dies", [False, True], ids=["a busy lane", "a restart"])
def test_an_order_is_looked_at_again_before_its_plan_begins(world, dies, then):
    world.registry["restart"] = Restart()
    world.lanes.held = {"plan"}
    assert world.say("restart web", order(), **to_bot(sender=SAM.id)) == []
    assert world.store.plan("1a").state == "approved"
    if then == "recalled":
        world.chat.there[f"om_{world.count}"] = None
    elif then:
        world.say(then, sender=SAM.id, mentions=frozenset({ALEX}))
    if dies:
        world.restart(polled=False)
        world.service.start()
    world.lanes.held = set()
    said = " ".join(polled(world, *[reply("It runs again.")] * (not then)))
    assert world.registry["restart"].log == ["restart web"] * (not then)
    assert (world.store.plan("1a").state, "Plan 1a was not started, because after the order" in said) == (
        ("undone", True) if then else ("done", False))


@pytest.mark.parametrize("fails", ["at the proposal", "before the begin"])
def test_while_the_chat_cannot_be_read_no_order_starts_anything(world, monkeypatch, fails):
    world.registry["restart"], read = Restart(), world.chat.since
    refuse = lambda *args: raising(FeishuError("no answer"))
    if fails == "at the proposal":
        monkeypatch.setattr(world.chat, "since", refuse)
        assert "approve 1a" in world.say("restart web", order(), **to_bot(sender=SAM.id))[0]
        return
    world.lanes.held = {"plan"}
    world.say("restart web", order(), **to_bot(sender=SAM.id))
    world.lanes.held = set()
    monkeypatch.setattr(world.chat, "since", refuse)
    assert polled(world) == [] and world.registry["restart"].log == []
    monkeypatch.setattr(world.chat, "since", read)
    assert "It runs again." in polled(world, reply("It runs again."))[0] and world.registry["restart"].log == ["restart web"]


def test_later_words_hold_up_nothing_that_has_begun(world):
    world.registry["restart"] = Restart()
    world.registry["restart"].verify = lambda *args: raising(Waiting("web does not answer yet"))
    world.say("restart web", order(), **to_bot(sender=SAM.id))
    world.say("thanks", sender=SAM.id, mentions=frozenset({ALEX}))
    del world.registry["restart"].verify
    assert polled(world, reply("It runs again.")) == ["Plan 1a, asked by Sam, ran without approval: Restart web.\n\nIt runs again."]


def test_later_words_hold_up_nothing_that_needs_no_order(world):
    """A pull request, for example, is free for the approver whatever the words are."""
    world.registry["open_port"] = Port()
    world.registry["open_port"].approval = "unless_approver"
    world.lanes.held = {"plan"}
    assert world.say("web needs port 8080", propose(), **to_bot(sender=SAM.id)) == []
    world.say("thanks", sender=SAM.id, mentions=frozenset({ALEX}))
    world.lanes.held = set()
    polled(world, reply("Port 8080 is open."))
    assert world.registry["open_port"].log == ["open 8080"]


def test_the_posts_of_the_service_itself_hold_up_no_order(world):
    world.registry["restart"] = Restart()
    world.say("how is web?", reply("It hangs."), **to_bot(sender=SAM.id))
    world.chat.said = [Message(world.chat.posts[-1].id, TEAM, "cli_app", "It hangs.", world.now, frozenset({SAM.id}), from_bot=True)]
    world.say("restart web", order(), reply("It runs again."), **to_bot(sender=SAM.id))
    assert world.registry["restart"].log == ["restart web"]


def test_an_order_of_which_a_part_is_gone_is_none(world):
    world.registry["restart"] = Restart()
    world.say("restart web", order(), reply("It runs again."), **to_bot(sender=SAM.id))
    order_of = world.service.turns.context.order
    assert order_of([f"om_{world.count}"]) == "restart web"
    assert order_of([f"om_{world.count}", "om_gone"]) == order_of(["om_gone"]) == order_of([]) == ""


@pytest.mark.parametrize("quotes", ["a colleague", "another program", "the bot"])
def test_an_order_that_quotes_words_of_others_needs_approval(world, quotes):
    """They can hold a condition, and another program acts on its answer by itself."""
    world.registry["restart"] = Restart()
    asked_by_another_program(world, "@Sam What shall I do, restart web or leave it?", person=SAM.id)
    world.say("can somebody restart web at 8, not before?", sender=KIM)
    parent = {"a colleague": f"om_{world.count}", "another program": world.chat.said[0].id}.get(quotes)
    if quotes == "the bot":
        world.say("how is web?", meant("other", None), reply("It hangs."), **to_bot(sender=SAM.id))
        parent = world.chat.posts[-1].id
    answers = [meant("other", None), order(), reply("It runs again.")]
    said = world.say("restart web", *answers[:2 + (quotes == "the bot")], parent=parent, **to_bot(sender=SAM.id))
    assert (world.registry["restart"].log == ["restart web"]) is (quotes == "the bot")
    assert ("approve 1a" in said[-1]) is (quotes != "the bot")


@pytest.mark.parametrize("meaning, minutes, starts", [("answer", 90, False), ("other", 2, False), ("other", 90, True)])
def test_an_order_that_can_be_for_another_program_needs_approval(world, meaning, minutes, starts):
    """That program restarts web by itself. A notice of another program holds up an order for an hour at most."""
    world.registry["restart"] = Restart()
    asked_by_another_program(world, "@Sam What shall I do, restart web or leave it?", person=SAM.id)
    world.now += minutes * 60
    world.say("restart web", meant(meaning, None), order(), *[reply("It runs again.")] * starts, **to_bot(sender=SAM.id))
    assert world.registry["restart"].log == ["restart web"] * starts
    assert ("approve 1a" in world.chat.posts[-1].text) is not starts


@pytest.mark.parametrize("asked, account, person, chat", [
    (True, "cli_app", None, PRIVATE), (False, "cli_other", None, PRIVATE), (True, "cli_app", SAM.id, TEAM),
    (False, "cli_app", KIM, TEAM)])
def test_an_order_right_after_the_post_of_another_program_needs_approval(world, asked, account, person, chat):
    """No poll has brought it yet. In private it is for the approver without a mention too."""
    world.registry["restart"] = Restart()
    world.say("tasks", sender=SAM.id, chat=chat, **{"mentions": frozenset({BOT.id})})
    world.chat.said = [replace(world.write("restart web, or leave it?", chat=chat, from_bot=True,
                                           mentions=frozenset({person} - {None})), sender=account)]
    world.say("restart web", order(), *[reply("It runs again.")] * (not asked), chat=chat, **to_bot(sender=SAM.id))
    assert world.registry["restart"].log == ["restart web"] * (not asked)


def test_an_order_that_was_taken_back_before_anybody_read_it_needs_approval(world):
    """Two requests, so the first one alone reads like an order that still stands."""
    world.registry["restart"] = Restart()
    world.service.catch_up()
    world.chat.said = [world.write("restart web", **to_bot(sender=SAM.id))]
    world.now += 600
    world.chat.said.append(world.write("no, leave it", **to_bot(sender=SAM.id)))
    plan, answer = restarted(world, order(), reply("I leave it."))
    assert "approve 1a" in plan and answer == "I leave it." and world.registry["restart"].log == []
    world.store.change_plan("1a", state="rejected")
    assert world.say("restart web", order(), reply("It runs again."), **to_bot(sender=SAM.id))[-1].endswith("It runs again.")
    assert world.registry["restart"].log == ["restart web"]


@pytest.mark.parametrize("asked", [None, by_a_task, by_a_program], ids=["a request", "an answer", "to a program"])
@pytest.mark.parametrize("apart, heard", [(200, True), (400, False)])
def test_what_was_added_within_minutes_is_heard_also_after_a_gap(world, asked, apart, heard):
    """As if the bot had been there: five minutes long nobody needs a mention."""
    world.service.catch_up()
    if asked:
        asked(world)
    fields, before = {} if asked else to_bot(), len(world.chat.posts)
    world.chat.said += [world.write("8080 is open", **fields)]
    world.now += apart
    world.chat.said += [world.write("on the test host, please")]
    world.now += 3 * HOUR
    answers = [meant("answer", 1 if asked is by_a_task else None)] * bool(asked) + [reply("I go on.")]
    more = [meant("other", None), reply("On the test host then.")]
    assert restarted(world, *answers, *more * heard) == ["I go on."] + ["On the test host then."] * heard
    assert world.model.answers == [] and before + 1 + heard == len(world.chat.posts)


@pytest.mark.parametrize("fails", [False, True])
def test_who_waits_for_an_answer_can_add_something_without_a_mention(world, fails):
    def slow():
        world.service.handle(world.write("on the test host, please"))
        world.now += 60
        return BROKEN if fails else reply("I do that.")

    said = world.say("publish port 8080", slow, **to_bot())
    assert said == ([LATER] if fails else ["I do that."])
    if fails:                                               # both come back as one request
        assert pass_by(world, 1, meant("other", None), BROKEN) == [LATER]
        assert pass_by(world, 10, reply("I do that there.")) == ["I do that there."]
    else:
        assert pass_by(world, 1, meant("other", None), reply("I do that there.")) == ["I do that there."]
    assert in_order(world, *["publish port 8080"] * fails, "on the test host, please")


def test_what_was_said_before_the_first_start_is_background(tmp_path):
    world = World(tmp_path, polled=False)
    world.registry["open_port"] = world.port = Port()
    add_task(world)
    world.store.add_plan(1, asked_by=ALEX, operations=[], files={}, base="c0")
    world.chat.said = [world.write(text, created=world.now - ago, **fields) for ago, text, fields in (
        (6 * 86400, "which port?", to_bot()), (3600, "approve 1a", {"sender": SAM.id}),
        (60, "stop", {"sender": SAM.id}))]
    world.now += 1
    assert polled(world) == [] and world.model.prompts == [] and not world.service.halted(None)
    assert world.store.plan("1a").state == "proposed"
    world.say("and mail?", reply(), **to_bot())
    assert "which port?" in world.model.prompts[0] and "approve 1a" in world.model.prompts[0]
    world.store.close()


def test_a_lost_message_is_answered_although_a_newer_one_came(world):
    polled(world)
    world.chat.said = [world.write("which port?", **to_bot())]
    world.say("good morning", sender=KIM)
    assert polled(world, reply("Port 80.")) == ["Port 80."] and not world.service.failed
    assert polled(world) == []


def test_the_status_says_when_a_message_waits_for_more_than_an_hour(world):
    world.now -= 60000
    late = world.write("which port?", **to_bot())
    world.now += 60000                                     # written long ago, but the service has it only now
    world.lanes.held = {"turn"}                            # something there does not come to an end
    world.service.handle(late)
    assert status(world)["state"] == "running"
    world.now += 3600
    now = status(world)
    assert now["state"] == "paused" and now["reason"] == "A message has been waiting since 15 Jan 09:00"
    world.lanes.held.clear()
    world.model.answers = [reply("Port 80.")]
    world.lanes.run()
    assert status(world)["state"] == "running"


@pytest.mark.parametrize("chat, name", [(TEAM, "The group Team"), (PRIVATE, "The private chat")])
def test_a_chat_that_cannot_be_read_shows_in_the_status_and_the_log(world, monkeypatch, caplog, chat, name):
    world.say("hi", reply("Hello."), sender=SAM.id, chat=PRIVATE)
    since = world.chat.since
    monkeypatch.setattr(world.chat, "since", lambda id, after: raising(
        FeishuError("Feishu refused it with code 230027", 230027)) if id == chat else since(id, after))
    for _ in range(4):
        world.service.catch_up()
    assert status(world)["state"] == "running"
    world.service.catch_up()
    assert status(world)["state"] == "paused" and status(world)["reason"] == f"{name} cannot be read"
    assert "230027" in caplog.text
    monkeypatch.undo()
    world.service.catch_up()
    assert status(world)["state"] == "running"


def test_the_status_names_what_hurts_most(world, monkeypatch):
    service = world.service
    reasons = {"pause": (type(service.turns), "No model.\n" + "x" * 300), "deaf": (type(service.inbox), "only polling"),
               "unread": (service.inbox, lambda names: "a group"), "waiting": (service.inbox, lambda zone: "a message")}
    for name, (owner, reason) in reasons.items():
        monkeypatch.setattr(owner, name, reason)
    monkeypatch.setattr(service.outbox, "waiting", lambda: 1.0)
    world.say("stop", sender=SAM.id)
    assert status(world)["state"] == "stopped"
    world.say("resume", sender=SAM.id, **to_bot())
    first = status(world)["reason"]
    assert first.startswith("No model. x") and len(first) == 200
    reasons["chat"] = service.outbox, None
    for name, nothing, next_one in (("pause", "", "the chat takes no messages"), ("chat", lambda: None, "a message"),
                                    ("waiting", lambda zone: "", "a group"),
                                    ("unread", lambda names: "", "only polling")):
        monkeypatch.setattr(reasons[name][0], "waiting" if name == "chat" else name, nothing)
        now = status(world)
        assert (now["state"], now["reason"]) == ("paused", next_one)


def test_what_was_written_while_the_process_was_away_is_answered(world):
    polled(world)
    world.chat.said = [world.write("which port?", **to_bot())]
    world.now += 3600
    world.restart()
    assert polled(world, reply("Port 80.")) == ["Port 80."] and not world.service.inbox.dead


def test_a_message_that_could_not_be_saved_is_no_sign_of_a_dead_connection(world, monkeypatch):
    polled(world)
    message = world.write("which port?", **to_bot())
    world.chat.said = [message]
    with monkeypatch.context() as broken:
        broken.setattr(world.store, "add_message", lambda *_: raising(sqlite3.OperationalError("disk full")))
        with pytest.raises(sqlite3.OperationalError):
            world.service.handle(message)
    assert polled(world, reply("Port 80.")) == ["Port 80."] and not world.service.inbox.dead


def test_what_the_last_process_left_is_known_before_the_listener_brings_more(world, monkeypatch):
    """Otherwise a message that comes in this moment is handed on twice."""
    order = []
    monkeypatch.setattr(world.service.inbox, "unfinished", lambda: order.append("left") or [])
    monkeypatch.setattr("devagent.operate.service.time.sleep", lambda seconds: None)

    def listen(on_message):
        order.append("listen")
        world.service.failed = "the end of this test"

    world.chat.listen = listen
    world.service.run()
    assert order == ["left", "listen"]


def missed(world):
    """A message that only a poll finds."""
    polled(world)
    world.chat.said = [world.write("which port?", **to_bot())]
    assert polled(world, reply("Port 80.")) == ["Port 80."]


def test_a_lost_connection_does_not_end_the_process_in_the_middle_of_an_operation(world):
    """The plan has waited for its first step, so in the store it is still `waiting` while the second one runs."""
    world.registry["open_port"] = world.port = Port()
    world.port.ready, run, seen = False, world.port.run, []

    def slowly(plan, args):
        world.service.catch_up()                            # the poll has a lane of its own
        seen.append(world.service.failed)
        run(plan, args)

    steps = [*propose()["operations"], *propose("9090")["operations"]]
    world.say("publish both ports", propose() | {"operations": steps}, **to_bot())
    world.say("approve 1a", sender=SAM.id)
    missed(world)
    world.service.catch_up()
    assert not world.service.failed                         # no hurry, a poll brings every message
    world.now, world.port.ready, world.port.run = world.now + 3600, True, slowly
    assert world.store.plan("1a").state == "waiting"
    world.lanes.held = {"read", "turn"}
    status(world)
    assert seen == [""] and world.port.log == ["open 8080", "open 9090"] and world.store.plan("1a").state == "done"
    world.service.catch_up()
    assert "connection" in world.service.failed and "which port" not in world.service.failed


def test_a_lost_connection_does_not_end_the_process_in_the_middle_of_a_turn(world):
    seen = []

    def turn():
        world.service.catch_up()
        seen.append(world.service.failed)
        return reply("Port 80.")

    missed(world)
    world.now += 3600
    assert world.say("which port?", turn, sender=KIM, **to_bot())[-1:] == ["Port 80."] and seen == [""]


def test_nothing_begins_after_the_decision_to_end_and_the_next_process_does_it(world):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    missed(world)
    world.now += 3600
    world.service.catch_up()
    assert world.service.failed
    prompts = len(world.model.prompts)
    world.say("approve 1a", sender=SAM.id)
    world.say("and mail?", sender=KIM, **to_bot())
    assert world.port.log == [] and len(world.model.prompts) == prompts
    restarted(world, *[reply("Done.")] * 3)
    assert world.port.log == ["open 8080"] and len(world.model.prompts) > prompts


@pytest.mark.parametrize("listen, why", [
    (lambda on_message: raising(ImportError("no such module")), "ImportError"),
    (lambda on_message: None, "without an error")])
def test_a_listener_that_ends_leaves_the_polls_and_a_new_process_comes_after_an_hour(world, caplog, listen, why):
    for state in ("running", "paused"):                     # the second time a new process did not help either
        world.chat.listen = listen
        world.service.catch_up()
        world.service._listen()
        assert not world.service.failed and f"The listener ended ({why})" in caplog.text
        world.chat.said = [world.write(f"which port, {state}?", **to_bot())]
        assert polled(world, reply("Port 80.")) == ["Port 80."]
        found = status(world)
        assert (found["state"], found["reason"]) == (state, "" if state == "running" else
                                                     f"Messages arrive only by polling. The listener ended ({why})")
        for _ in range(35):
            polled(world)
        assert f"The listener ended ({why})" in world.service.failed
        world.restart()
    assert "only by polling" in status(world)["reason"]


def test_the_status_says_when_the_connection_fails_twice_in_a_day(world):
    """A second listener with the same app takes messages away, and a new process does not help."""
    for state in ("running", "paused"):
        missed(world)
        world.now += 3600
        world.service.catch_up()
        assert world.service.failed
        world.restart()
        assert status(world)["state"] == state
    assert "second listener" in status(world)["reason"]
    world.now += 86400
    assert status(world)["state"] == "running"


def test_the_status_is_quiet_again_an_hour_after_the_listener_works_again(world):
    for _ in range(2):
        missed(world)
        world.now += 3600
        world.service.catch_up()
        world.restart()
    assert world.say("which port?", reply("Port 80."), **to_bot()) == ["Port 80."]
    assert status(world)["state"] == "paused"               # a second listener leaves some messages to this one
    world.now += 3600
    assert status(world)["state"] == "running"


def test_the_status_does_not_wait_for_the_second_end(world):
    missed(world)
    world.now += 3600
    world.service.catch_up()
    world.restart()
    missed(world)                                          # the new process has the same trouble at once
    assert status(world)["state"] == "paused" and not world.service.failed


def test_a_second_listener_does_not_end_the_process_again_and_again(world):
    """For two hours it takes every message, and a turn of ten minutes is at work when the first hour ends."""
    ends = begun = asked = 0

    def half_a_minute():
        world.now += 30
        if world.now % 180 < 30:
            world.chat.said.append(world.write("hello", sender=KIM))
        world.service.tick()
        world.lanes.run()

    def long_turn():
        nonlocal begun
        begun += 1
        for _ in range(20):
            half_a_minute()
        return reply("Port 80.")

    polled(world)
    end = world.now + 7200
    while world.now < end:
        if not asked and world.now > end - 3900:
            asked = 1
            world.model.answers = [long_turn] * 9
            world.chat.said.append(world.write("which port?", **to_bot()))
            world.now += 1
        half_a_minute()
        if world.service.failed:
            ends += 1
            world.now += 10
            world.restart()
            world.service.start()
    assert (ends, begun) == (1, 1) and [post.text for post in world.chat.posts] == ["Port 80."]
    assert "second listener" in status(world)["reason"]


def test_a_poll_finds_what_the_approver_wrote_in_private(world):
    world.say("which port?", reply(), chat=PRIVATE, sender=SAM.id)
    assert world.store.get("private_chat") == PRIVATE
    world.restart()
    polled(world)
    world.chat.said = [world.write("and mail?", chat=PRIVATE, sender=SAM.id, private=False)]
    assert polled(world, reply("Port 25.")) == ["Port 25."]
    assert world.store.message(f"om_{world.count}").private


def test_a_stop_that_a_poll_finds_late(world):
    polled(world)
    stop, resume = (world.write(text, sender=SAM.id, **to_bot()) for text in ("stop", "resume"))
    world.service.handle(resume)
    world.chat.said = [stop]
    assert polled(world) == ["Nothing is stopped."] and not world.service.halted(None) and world.model.stops == 0
    world.chat.said = [world.write("stop", sender=SAM.id)]
    assert polled(world) == [STOPPED] and world.service.halted(None)


def test_a_stop_in_other_words_counts_also_after_more_than_a_day_away(world):
    polled(world)
    world.chat.said = [world.write("please stop", sender=SAM.id, **to_bot())]
    world.now += 2 * 86400
    assert polled(world) == [STOPPED] and world.service.halted(None)


def test_one_chat_that_cannot_be_read_does_not_hide_the_others(world, monkeypatch, caplog):
    polled(world)
    since = world.chat.since
    monkeypatch.setattr(world.chat, "since", lambda chat, after: raising(FeishuError("no")) if chat == TEAM
                        else since(chat, after))
    world.chat.said = [world.write("which port?", chat=OTHER_TEAM, **to_bot())]
    assert polled(world, reply("Port 80.")) == ["Port 80."] and "Chat oc_team cannot be read" in caplog.text


class Script(Model):
    """A model that always says the same to the same."""

    def turn(self, id, prompt, session=None, schema=ACTION_SCHEMA):
        question = {"name": "wait_for_answer", "args": [{"name": "person", "value": ALEX},
                                                        {"name": "what", "value": "Free?"}]}
        plan = propose()
        self.answers = [meant() if schema is MEANT_SCHEMA else
                        {"action": "finish", "text": "Port 8080 is open."} if "it answers" in prompt else
                        plan | {"operations": [question, *plan["operations"]]}]
        return super().turn(id, prompt, session, schema)


class Stumbles(Model):
    """Asks Alex first. When he has answered, one call with this format fails."""

    def __init__(self, schema):
        super().__init__()
        self.schema = schema

    def turn(self, id, prompt, session=None, schema=ACTION_SCHEMA):
        opened = "8080 is open" in prompt
        if opened and schema is self.schema:
            self.schema = None
            raise BROKEN
        self.answers = [meant() if schema is MEANT_SCHEMA else
                        {"action": "finish", "text": "Port 8080 is open."} if "it answers" in prompt else
                        propose() if opened else
                        {"action": "wait", "text": "Can you open port 8080?", "person": ALEX}]
        return super().turn(id, prompt, session, schema)


PLANNED = ("publish port 8080", to_bot()), ("approve 1a", {"sender": SAM.id}), ("yes", {})
ASKED = ("ask Alex, then publish it", to_bot()), ("done, 8080 is open", {}), ("approve 1a", {"sender": SAM.id})


def lived(folder, dies_at, model=Script, said=PLANNED, rounds=4):
    """The world after these messages, when the process dies right before its step number `dies_at`. A step is a write
    to the store, a post, a call of the model or an operation."""
    world = World(folder)
    world.model, world.steps = model(), 0
    world.registry |= {"open_port": Port(), "wait_for_answer": None}

    def counted(target, name):
        real = getattr(target, name)

        def step(*args, **kwargs):
            world.steps += 1
            if world.steps == dies_at:
                raise Killed
            return real(*args, **kwargs)
        setattr(target, name, step)

    def begin():
        world.restart()
        world.registry["wait_for_answer"] = WaitForAnswer(world.store, 7, clock=lambda: world.now)
        counted(world.store, "_run")

    def survive(action):
        while True:
            try:
                return action()
            except Killed:                 # Feishu brings a message again that nobody took
                begin()
                world.service.start()

    for target, name in ((world.chat, "send"), (world.model, "turn"), (world.registry["open_port"], "run")):
        counted(target, name)
    begin()
    for text, fields in said:
        message = world.write(text, **fields)
        survive(lambda: world.service.handle(message))
        for _ in range(rounds):
            world.now += 15
            survive(lambda: (world.service.tick(), world.lanes.run()))
    return world


def test_nothing_runs_or_is_said_twice_wherever_the_process_dies(tmp_path):
    def outcome(dies_at):
        folder = tmp_path / str(dies_at)
        folder.mkdir()
        world = lived(folder, dies_at)
        said = [post.key for post in world.chat.posts]
        assert len(set(said)) == len(said) and world.registry["open_port"].log.count("open 8080") <= 1
        state = world.store.plan("1a").state
        world.store.close()
        return state, said, world.steps

    state, said, steps = outcome(None)
    assert state == "done" and len(said) == 4 and steps > 50
    ends = [outcome(number)[:2] for number in range(1, steps + 1)]
    assert [found for found in ends if found[0] == "done" and found[1] != said] == []
    # A step that was noted as started and never ran is not repeated, and people hear how the plan ended.
    undone = [keys for state, keys in ends if state != "done"]
    assert 1 <= len(undone) <= 2 and all("1a:report" in keys for keys in undone)
    assert {state for state, _ in ends} == {"done", "undone"}


@pytest.mark.parametrize("schema", [MEANT_SCHEMA, ACTION_SCHEMA], ids=["the check", "the turn"])
def test_a_call_that_fails_loses_nothing_wherever_the_process_dies(tmp_path, schema):
    def outcome(dies_at):
        folder = tmp_path / str(dies_at)
        folder.mkdir()
        world = lived(folder, dies_at, lambda: Stumbles(schema), ASKED, rounds=30)
        said = [post.key for post in world.chat.posts]
        assert len(set(said)) == len(said) and world.registry["open_port"].log.count("open 8080") <= 1
        assert world.store.get("unfinished") == {}
        state = world.store.plan("1a").state
        world.store.close()
        return state, said, world.steps

    state, said, steps = outcome(None)
    assert said.pop(1).startswith("later:om_2" if schema is ACTION_SCHEMA else f"later:{TEAM}:{ALEX}:")
    assert (state, said) == ("done", ["om_1:answer", "1a", "om_3:answer", "1a:report"]) and steps > 80
    for number in range(1, steps + 1):
        state, keys, _ = outcome(number)
        # When it dies before it said that it tries again, the next try can be faster.
        keys = [key for key in keys if not key.startswith("later:")]
        assert keys == ["om_1:answer", "1a", "om_3:answer", "1a:report"], number
        assert state in ("done", "undone")


def test_a_message_from_before_the_question_is_not_its_answer(world):
    add_task(world)
    early, early_to_bot = world.write("yes"), world.write("yes", **to_bot())
    world.now += 61                        # nearer than a minute it may be the answer
    wait_for(world, 1, ALEX)
    for message, answers in ((early, []), (early_to_bot, [reply("Yes to what?")])):
        world.service.handle(message)
        assert polled(world, *answers) == [answer["text"] for answer in answers]
        assert world.store.wait(1, ALEX).answered_by is None
    assert world.say("yes", meant(), reply("Then I go on.")) == ["Then I go on."]
    assert world.store.wait(1, ALEX).answered_by == f"om_{world.count}"


def test_nobody_else_can_hold_up_the_stop_of_the_approver(world):
    world.say("stop", wait=False, **to_bot())
    assert [lane for lane, _ in world.lanes.work] == ["chat"]


@pytest.mark.parametrize("sender", [SAM.id, ALEX], ids=["the approver", "who asked"])
def test_a_stop_for_a_task_that_fails_counts_until_the_next_process_makes_it_good(world, monkeypatch, sender):
    add_task(world)
    monkeypatch.setattr(world.store, "change_task", fail)
    assert "went wrong" in world.say("stop 1", sender=sender, **to_bot())[0]
    world.say("stop 1", sender=KIM, **to_bot())             # who may not stop it, changes nothing about that
    assert world.service.halted(1) and world.store.task(1).state == "planned"
    restarted(world)
    assert world.store.task(1).state == "dropped" and world.store.get("unfinished") == {}


@pytest.fixture
def stuck(world, monkeypatch):
    """Plan 1a could not be taken back. `stuck.undo()` makes the port reachable again."""
    waiting_plan(world)
    monkeypatch.setattr(world.port, "undo", lambda *args: raising(Failed("the port cannot be reached")))
    world.say("stop 1", sender=SAM.id)
    assert (world.store.plan("1a").state, world.store.task(1).state) == ("stuck", "waiting")
    return monkeypatch


def test_a_task_with_a_stuck_plan_leaves_the_list_only_when_it_is_taken_back(world, stuck):
    assert world.say("stop 1", sender=SAM.id)[-1] == "Plan 1a is still stuck, so task 1 stays on the list."
    assert (world.store.plan("1a").state, world.store.task(1).state) == ("stuck", "waiting")
    assert not world.service.halted(1)
    stuck.undo()
    status(world)
    assert world.port.open == {"8080"}                      # the clock does not try it
    assert world.say("stop 1", sender=KIM, **to_bot()) == ["Only Sam or whoever asked for task 1 can stop it."]
    assert world.say("stop 1", sender=SAM.id)[-1] == "Task 1 is dropped."
    assert (world.store.plan("1a").state, world.store.task(1).state) == ("undone", "dropped")
    assert world.port.open == set()


@pytest.mark.parametrize("works", [True, False], ids=["taken back", "still stuck"])
@pytest.mark.parametrize("sender", [SAM.id, ALEX], ids=["the approver", "who asked"])
@pytest.mark.parametrize("state", ["proposed", "approved"])
def test_nothing_newer_of_the_task_goes_forward_beside_a_stuck_plan(world, stuck, state, sender, works):
    world.say("publish port 9090", propose("9090"), **to_bot(parent=world.store.plan("1a").message_id))
    world.lanes.held = {"plan"}                             # busy, and the approved plan waits there for its turn
    if state == "approved":
        world.say("approve 1b", sender=SAM.id)
    assert world.store.plan("1b").state == state
    world.say("stop 1", sender=sender, **to_bot())
    world.lanes.held = set()
    if works:
        stuck.undo()
    world.lanes.run()
    status(world)
    assert "open 9090" not in world.port.log and world.store.plan("1b").state in ("rejected", "undone")
    assert world.store.plan("1a").state in (("undone", "replaced") if works else ("stuck",))
    assert world.store.task(1).state == ("dropped" if works else "waiting")
    assert world.store.get("unfinished") == {}


def test_a_new_try_for_a_stuck_plan_outlives_a_restart(world, stuck):
    world.lanes.held = {"plan"}
    world.say("stop 1", sender=SAM.id)
    stuck.undo()
    restarted(world)
    assert (world.store.plan("1a").state, world.store.task(1).state) == ("undone", "dropped")


def test_only_what_leads_to_something_is_kept_for_a_restart(world):
    world.say("good morning", wait=False)
    assert world.store.get("unfinished", {}) == {}
    world.say("which port?", reply(), **to_bot())
    assert world.store.get("unfinished") == {}


def test_a_message_from_the_listener_and_a_poll_at_once_is_taken_once(world):
    taken, both = [], Barrier(2)
    world.service._dispatch = lambda m, decision, new: taken.append(m.id)
    messages = [world.write("which port?", **to_bot()) for _ in range(30)]

    def bring(_):
        for message in messages:
            both.wait()
            world.service._take(message)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(bring, range(2)))
    assert sorted(taken) == sorted(message.id for message in messages)


def test_while_it_is_stopped_small_talk_after_an_answer_gets_silence(world):
    world.say("which port?", reply("Port 80."), **to_bot())
    world.say("stop", sender=SAM.id)
    assert world.say("thanks") == []


def test_regular_work_never_waits_twice_on_a_lane(world):
    world.lanes.held = {"read", "plan", "chat", "say", "turn"}
    for _ in range(10):
        world.now += 300
        world.service.tick()
    assert sorted(lane for lane, _ in world.lanes.work) == ["chat", "plan", "read", "read", "say", "turn", "turn"]
    world.lanes.held = set()
    world.lanes.run()
    world.now += 300
    world.service.tick()
    assert sorted(lane for lane, _ in world.lanes.work) == ["chat", "plan", "read", "say", "turn", "turn"]


def test_regular_work_on_two_lanes_may_have_the_same_name(world):
    def look_after():
        pass

    for lane in ("plan", "turn"):
        world.service._regularly(lane, 30, look_after)
    assert [lane for lane, _ in world.lanes.work] == ["plan", "turn"]


def test_a_message_that_cannot_be_saved_is_handled_when_it_comes_again(world, monkeypatch):
    message = world.write("which port?", **to_bot())
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "_run", fail)
        with pytest.raises(sqlite3.OperationalError):
            world.service.handle(message)
    assert polled(world) == [] and world.model.prompts == []
    world.service.handle(message)
    assert polled(world, reply("Port 80.")) == ["Port 80."]


def test_what_two_people_write_at_the_same_time_keeps_the_rights_of_each(world):
    world.registry["open_port"] = world.port = Port()
    world.port.approval = "unless_approver"                 # the approver would not be asked
    world.say("which port?", wait=False, sender=SAM.id, **to_bot())
    world.say("publish port 8080", wait=False, **to_bot())
    assert polled(world, reply("Port 80."), propose())[0] == "Port 80." and world.port.log == []
    assert (world.store.plan("1a").asked_by, world.store.plan("1a").state) == (ALEX, "proposed")
    assert world.say("publish port 9090", propose("9090"), reply("Port 9090 is open."), sender=SAM.id, **to_bot()) == [
        "Plan 2a, asked by Sam, ran without approval: Open port 9090.\n\nPort 9090 is open."]
    assert world.port.log == ["open 9090"]


def test_while_a_plan_waits_others_get_their_answers(world):
    waiting_plan(world)
    assert world.say("which port?", reply("Port 80."), sender=KIM, **to_bot()) == ["Port 80."]
    assert world.store.plan("1a").state == "waiting"


def test_a_stuck_plan_changes_nothing_about_stopping_everything(world, stuck):
    world.lanes.held = {"plan", "chat", "turn"}
    assert world.say("stop", sender=SAM.id) == [STOPPED] and world.service.halted(None)
    assert world.store.task(1).state == "waiting"


def test_an_error_after_a_message_was_saved_is_logged_and_does_not_raise(world, monkeypatch, caplog):
    add_task(world)
    monkeypatch.setattr(world.store, "plans", fail)
    world.say("stop 1", sender=SAM.id)
    assert "OperationalError" in caplog.text and world.service.halted(1)
    restarted(world)
    assert world.store.task(1).state == "dropped"


def test_a_newer_plan_at_work_is_taken_back_beside_a_stuck_one(world, stuck):
    stuck.undo()
    undo = world.port.undo
    stuck.setattr(world.port, "undo", lambda plan, args, before: raising(Failed("the port cannot be reached"))
                  if args["port"] == "8080" else undo(plan, args, before))
    world.say("publish port 9090", propose("9090"), **to_bot(parent=world.store.plan("1a").message_id))
    world.say("approve 1b", sender=SAM.id)
    assert world.store.plan("1b").state == "waiting" and world.port.open == {"8080", "9090"}
    world.say("stop 1", sender=SAM.id)
    status(world)
    assert [world.store.plan(name).state for name in ("1a", "1b")] == ["stuck", "undone"]
    assert world.port.open == {"8080"}
    assert (world.store.task(1).state, world.store.task(1).next) == ("waiting", "Sam: plan 1a is stuck")


def test_who_may_not_stop_a_task_does_not_hold_it_up_either(world, stuck):
    world.lanes.held = {"plan"}
    world.say("stop 1", sender=KIM, **to_bot())
    assert not world.service.halted(1)


# requests that a `stop` cuts off

CUT_OFF = "Sam stopped me before this was finished. Please ask again after `resume`."


def cut_off_by(world, text, chat, sender=SAM.id):
    """A turn of the model in which somebody writes this."""
    def turn():
        world.service.handle(world.write(text, sender=sender, chat=chat, **to_bot()))
        raise WorkerError("The model was stopped.")
    return turn


def heard(world):
    return [(post.chat, post.text, post.reply_to) for post in world.chat.posts]


def test_who_is_cut_off_from_another_chat_hears_it_once(world):
    world.say("which port?", cut_off_by(world, "stop", PRIVATE), **to_bot())
    assert heard(world) == [(TEAM, CUT_OFF, "om_1"), (PRIVATE, STOPPED, "om_2")]
    assert restarted(world) == []


def test_a_stop_in_the_same_chat_says_enough(world):
    world.say("which port?", cut_off_by(world, "stop", TEAM), **to_bot())
    assert heard(world) == [(TEAM, STOPPED, "om_2")]


def test_a_request_that_waited_for_its_turn_is_cut_off_too(world):
    world.say("which port?", wait=False, **to_bot())
    world.say("and mail?", wait=False, sender=KIM, chat=OTHER_TEAM, **to_bot())
    assert polled(world, cut_off_by(world, "stop", TEAM)) == [CUT_OFF, STOPPED]
    assert heard(world)[0] == (OTHER_TEAM, CUT_OFF, "om_2") and len(world.model.prompts) == 1


@pytest.mark.parametrize("sender, name, chat", [
    (SAM.id, "Sam", PRIVATE), (SAM.id, "Sam", TEAM), (ALEX, "Alex", OTHER_TEAM)])
def test_who_is_cut_off_by_a_stop_for_the_task_hears_that(world, sender, name, chat):
    add_task(world)
    world.store.add_session(TEAM, 1)
    wait_for(world, 1, ALEX)
    world.say("another port, please", meant("other"), cut_off_by(world, "stop 1", chat, sender))
    line = (TEAM, f"{name} stopped task 1 before this was finished. Please ask again if it is still needed.", "om_1")
    assert sorted(heard(world)) == sorted([line] * (chat != TEAM) + [(chat, "Task 1 is dropped.", "om_2")])


def test_a_stop_for_everything_cuts_off_the_work_for_a_task_as_well(world):
    add_task(world)
    world.store.add_session(TEAM, 1)
    wait_for(world, 1, ALEX)
    world.say("another port, please", meant("other"), cut_off_by(world, "stop", PRIVATE))
    assert heard(world) == [(TEAM, CUT_OFF, "om_1"), (PRIVATE, STOPPED, "om_2")]


def test_a_request_after_resume_has_nothing_to_do_with_the_old_stop(world):
    world.registry["open_port"] = Port()
    world.say("which port?", cut_off_by(world, "stop", PRIVATE), **to_bot())
    world.say("resume", sender=SAM.id, chat=PRIVATE)
    world.say("publish port 8080", propose(), **to_bot())
    assert world.chat.posts[-1].key == "1a" and [text for _, text, _ in heard(world)].count(CUT_OFF) == 1


def test_an_answer_that_came_before_the_stop_is_enough(world):
    world.say("which port?", reply("Port 80."), **to_bot())
    world.say("stop", sender=SAM.id, chat=PRIVATE)
    assert [text for _, text, _ in heard(world)] == ["Port 80.", STOPPED]


def test_a_process_that_dies_before_it_said_so_leaves_that_to_the_next(world, monkeypatch):
    monkeypatch.setattr(world.chat, "send", lambda *args, **kwargs: raising(Killed()))
    with pytest.raises(Killed):
        world.say("which port?", cut_off_by(world, "stop", PRIVATE), **to_bot())
    monkeypatch.undo()
    said = restarted(world)
    assert len(said) == 2 and STOPPED in said and any(post.reply_to == "om_1" for post in world.chat.posts)


def test_a_slow_line_in_another_chat_does_not_make_the_answer_to_stop_wrong(world, monkeypatch):
    send = world.chat.send

    def slow(chat, text, **kwargs):
        time.sleep(1.2 * (chat == TEAM))
        return send(chat, text, **kwargs)

    monkeypatch.setattr(world.chat, "send", slow)
    world.model.answers = [cut_off_by(world, "stop", PRIVATE)]
    with threads(world):
        world.service.handle(world.write("which port?", **to_bot()))
        world.now += 10
        world.service.tick()
    assert {(chat, text) for chat, text, _ in heard(world)} == {(TEAM, CUT_OFF), (PRIVATE, STOPPED)}


# when the chat takes no messages

def test_what_somebody_waits_for_is_said_when_the_chat_works_again(world):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    world.chat.down = True
    assert world.say("approve 1a", reply("Port 8080 is open."), sender=SAM.id) == [] and world.port.log == ["open 8080"]
    assert world.say("which port?", lambda: raising(ValueError()), sender=KIM, **to_bot()) == []
    assert world.say("`stop 1`", sender=SAM.id) == []
    world.chat.down = False
    said = polled(world)
    assert any("1a" in text for text in said) and any("went wrong" in text for text in said)
    assert any("plain text" in text for text in said) and polled(world) == []


def test_a_line_for_a_request_that_was_cut_off_is_kept_too(world):
    world.chat.down = True
    world.say("which port?", cut_off_by(world, "stop", PRIVATE), **to_bot())
    world.chat.down = False
    [said] = polled(world)
    assert CUT_OFF in said                                  # that all is stopped may be wrong by now


@pytest.mark.parametrize("text", ["tasks", "stop", "resume", "stop 1", "be quiet"])
def test_what_is_only_true_at_that_moment_is_not_said_later(world, text):
    add_task(world)
    world.chat.down = True
    world.say(text, sender=SAM.id, **to_bot())
    world.chat.down = False
    assert polled(world) == []


def test_the_status_says_when_a_text_has_waited_for_ten_minutes(world):
    world.chat.down = True
    world.say("`stop`", sender=SAM.id)
    world.now += 500
    assert status(world)["state"] == "running"
    world.now += 100
    assert status(world) | {"time": 0} == {"time": 0, "state": "paused", "reason": "the chat takes no messages",
                                           "open": 0, "needs_approval": 0}
    world.chat.down = False
    assert [status(world)["state"] for _ in range(3)][-1] == "running"


# the awaited answer and the time

def test_a_task_list_that_one_message_cannot_hold_is_a_file(world):
    for number in range(20):
        add_task(world, f"{number} " + "写一个很长的说明" * 30)       # 6 bytes a sign on the way
    [said] = world.say("tasks", **to_bot())
    assert said == "[file: tasks.txt]"


def test_a_request_in_the_queue_is_answered_when_the_stop_is_over_before_its_turn(world):
    world.lanes.held = {"turn"}
    world.say("which port?", **to_bot())                    # it has not begun
    for text in ("stop", "resume"):
        world.say(text, sender=SAM.id, chat=PRIVATE)
    world.lanes.held = set()
    assert polled(world, reply("Port 80.")) == ["Port 80."]


# nothing runs before the first poll is back

def slowly_restarted(world, *answers):
    """A new process whose first poll takes longer than all else. What it says after that."""
    world.restart(polled=False)
    before, prompts, world.model.answers = len(world.chat.posts), len(world.model.prompts), list(answers)
    world.service.start()
    world.lanes.held = {"read"}
    for _ in range(3):
        world.now += 15
        world.service.tick()
        world.lanes.run()
    assert (len(world.chat.posts), len(world.model.prompts)) == (before, prompts)
    world.lanes.held = set()
    world.lanes.run()
    return [post.text for post in world.chat.posts[before:]]


@pytest.mark.parametrize("approved", ["before the process ended", "and only saved"])
def test_a_stop_from_while_it_was_down_counts_before_anything_runs(world, approved):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    if approved == "and only saved":
        world.say("approve 1a", wait=False, sender=SAM.id)
    else:
        world.store.change_plan("1a", state="approved", was="proposed")
    world.chat.said = [world.write("stop", sender=SAM.id)]
    assert slowly_restarted(world) and world.service.halted(None)
    assert world.port.log == [] and world.store.plan("1a").state in ("proposed", "undone")


def test_nothing_is_lost_that_came_before_the_first_poll_was_back(world):
    waiting_plan(world)
    world.port.ready = True
    world.say("which port?", wait=False, **to_bot())
    said = slowly_restarted(world, reply("Port 8080 is open."), reply("Port 80."))
    assert sorted(said) == ["Port 80.", "Port 8080 is open."] and world.store.plan("1a").state == "done"


def test_a_first_poll_that_fails_holds_up_nothing(world, monkeypatch):
    waiting_plan(world)
    world.port.ready = True
    monkeypatch.setattr(world.chat, "since", lambda *args: raising(FeishuError("no")))
    assert slowly_restarted(world, reply("Port 8080 is open.")) == ["Port 8080 is open."]


def test_stop_works_before_the_first_poll_is_back(world):
    world.restart(polled=False)
    world.lanes.held = {"read"}
    assert world.say("stop", sender=SAM.id) == [STOPPED] and world.model.stops == 1


# no answer stands in front of the next `stop`

def test_an_answer_that_does_not_go_out_does_not_hold_up_the_next_stop(world, monkeypatch):
    waiting_plan(world)
    add_task(world, "restart mail")
    add_task(world, "restart the web service")
    world.lanes.held = {"say"}                              # a post that takes a minute
    world.say("stop 2", sender=SAM.id)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "change_task", fail)
        world.say("stop 3", sender=SAM.id)                  # and an error, which is told as well
    before = len(world.chat.posts)
    world.say("stop", sender=SAM.id)
    assert world.model.stops == 1 and world.port.open == set() and world.store.task(2).state == "dropped"
    assert all("Plan 1a" in post.text for post in world.chat.posts[before:])
    world.lanes.held = set()
    said = polled(world)
    assert "Task 2 is dropped." in said and any("went wrong" in text for text in said) and TAKES_BACK in said


@pytest.mark.parametrize("text", ["stop", "stop 1", "which port?"])
def test_an_answer_that_waits_on_its_lane_outlives_a_restart(world, text):
    add_task(world)
    world.lanes.held = {"say"}
    if text == "which port?":
        world.say(text, lambda: raising(ValueError()), **to_bot())
    else:
        world.say(text, sender=SAM.id)
    assert world.chat.posts == []
    said = restarted(world, reply("Port 80."))
    assert said == [{"stop": STOPPED, "stop 1": "Task 1 is dropped."}.get(text, "Port 80.")]
    assert restarted(world) == [] and world.store.get("unfinished") == {}


def test_stop_does_not_wait_for_the_store(world):
    message = world.write("stop", sender=SAM.id)
    with ThreadPoolExecutor(1) as pool:
        with world.store._lock:                             # another lane writes, and that takes long
            handled = pool.submit(world.service.handle, message)
            limit = time.monotonic() + 3
            while not world.service.halted(None) and time.monotonic() < limit:
                time.sleep(.01)
            assert world.service.halted(None) and not handled.done()
        handled.result()
    assert world.store.get("stopped") == message.created


def test_a_stop_that_comes_again_does_nothing_more(world):
    message = world.write("stop 1", sender=SAM.id)
    add_task(world)
    world.service.handle(message)
    world.lanes.run()
    world.store.change_task(1, by=SAM.id, state="working")  # taken up again
    world.service.handle(message)
    world.lanes.run()
    assert not world.service.halted(1) and world.store.task(1).state == "working"


# what a `stop` has named stays stopped

@pytest.mark.parametrize("stop", ["stop", "stop 1"])
def test_a_plan_that_is_taken_back_does_not_go_on_after_resume(world, stop):
    waiting_plan(world)
    world.port.ready = True
    world.lanes.held = {"plan"}                             # it has something else to do
    assert "taking back plan 1a" in world.say(stop, sender=SAM.id)[0]
    if stop == "stop":
        world.say("resume", sender=SAM.id, **to_bot())
    else:                                                   # who asked for it takes it up again
        world.store.change_task(1, by=ALEX, state="working")
    assert not world.service.halted(1)
    world.lanes.held = set()
    world.lanes.run()
    assert world.store.plan("1a").state == "undone" and world.port.open == set()


@pytest.mark.parametrize("chat", [TEAM, PRIVATE])
def test_a_private_plan_is_only_named_in_private(world, chat):
    waiting_plan(world, chat=PRIVATE, sender=SAM.id)
    before = len(world.chat.posts)
    world.say("stop", sender=SAM.id, chat=chat)
    assert world.store.plan("1a").state == "undone"
    said = {where: " ".join(post.text for post in world.chat.posts[before:] if post.chat == where)
            for where in (TEAM, PRIVATE)}
    assert said[TEAM] == ("Nothing new starts. Mention me with `resume` and I go on." if chat == TEAM else "")
    assert "I am taking back plan 1a." in said[PRIVATE]


# a `stop` ends what it is for and nothing later

def test_a_stop_that_is_still_in_the_queue_does_not_end_the_next_turn(world):
    waiting, stops = [], []

    def of_alex():
        world.lanes.held = {"stop"}                         # the worker needs a moment to stop
        world.service.handle(world.write("stop 1", sender=SAM.id))
        for _ in range(30):
            world.now += 1
            world.service.tick()
        waiting.append([lane for lane, _ in world.lanes.work].count("stop"))
        raise WorkerError("The model was stopped.")

    def of_kim():
        world.lanes.held = set()
        world.lanes.run()
        stops.append(world.model.stops)
        return reply("Port 80.")

    add_task(world)
    world.store.add_session(TEAM, 1)
    wait_for(world, 1, ALEX)
    world.say("another port, please", wait=False)
    world.say("which port?", wait=False, sender=KIM, **to_bot())
    said = polled(world, meant("other"), of_alex, of_kim)
    assert "Port 80." in said and "Task 1 is dropped." in said and len(said) == 2
    assert stops == [0] and waiting[0] <= 4                 # not one more every second


def test_a_stop_that_waits_in_the_queue_is_nothing_any_more_after_resume(world):
    world.lanes.held = {"stop"}
    world.say("stop", sender=SAM.id)
    world.say("resume", sender=SAM.id, **to_bot())
    world.lanes.held = set()
    world.lanes.run()
    assert world.model.stops == 0


def test_a_stop_that_worked_ends_the_ones_before_it(world, monkeypatch):
    add_task(world)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "change_task", fail)     # the store is locked for a moment
        assert "went wrong" in world.say("stop 1", sender=SAM.id)[0]
    assert world.say("stop 1", sender=SAM.id) == ["Task 1 is dropped."]
    world.store.change_task(1, by=SAM.id, state="working")  # an hour later it is taken up again
    assert not world.service.halted(1) and world.store.get("unfinished") == {}
    assert restarted(world) == [] and world.store.task(1).state == "working"


def test_a_stop_beside_a_stuck_plan_that_meets_an_error_is_not_forgotten(world, stuck):
    with stuck.context() as patch:
        patch.setattr(world.service.plans, "run", fail)
        assert "went wrong" in world.say("stop 1", sender=SAM.id)[0]
    assert world.service.halted(1)
    stuck.undo()
    restarted(world)
    assert (world.store.plan("1a").state, world.store.task(1).state) == ("undone", "dropped")


def test_a_stop_of_who_asked_counts_at_once(world):
    waiting_plan(world)
    world.port.ready = True
    world.lanes.held = {"chat"}                             # it is busy with a post
    world.say("stop 1", **to_bot())
    assert world.service.halted(1)
    status_plan = world.store.plan("1a").state
    world.now += 30
    world.service.tick()
    world.lanes.run()
    assert (status_plan, world.store.plan("1a").state) == ("waiting", "undone")


def test_a_stop_in_a_group_does_not_touch_a_private_task(world):
    add_task(world, private=True, asked_by=SAM.id, chat_id=PRIVATE)
    world.lanes.held = {"stop"}
    world.service.handle(world.write("stop 1", sender=SAM.id))
    assert not world.service.halted(1)
    world.lanes.held = set()
    world.lanes.run()
    assert [post.text for post in world.chat.posts] == ["There is no task 1."]


# small things about commands

def test_a_message_that_is_changed_into_stop_stops(world):
    said = world.write("stpo", sender=SAM.id)
    world.service.handle(said)
    world.chat.said = [replace(said, text="stop", edited=True)]
    assert polled(world) == [STOPPED] and world.service.halted(None) and polled(world) == []
    world.say("resume", sender=SAM.id, **to_bot())
    assert polled(world) == [] and not world.service.halted(None)


@pytest.mark.parametrize("state", ["dropped", "done"])
def test_resume_for_a_task_that_is_over_says_so(world, state):
    add_task(world)
    world.store.change_task(1, by=SAM.id, state=state)
    assert world.say("resume 1", sender=SAM.id, **to_bot()) == [
        f"Task 1 is {state}. Tell me what you want of it and I take it up again."]


def test_an_approval_from_before_a_stop_has_to_be_sent_again(world):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    lost = world.write("approve 1a", sender=SAM.id)
    for text in ("stop", "resume"):
        world.say(text, sender=SAM.id, **to_bot())
    world.chat.said = [lost]
    [answer] = polled(world)
    assert "send it again" in answer and world.store.plan("1a").state == "proposed"
    world.say("approve 1a", reply(), sender=SAM.id)
    assert world.port.log == ["open 8080"]


@pytest.mark.parametrize("text", ["**stop**", "*stop*", "_stop_", "<u>stop</u>", "- stop", "1. stop", "* **stop**"])
def test_a_command_in_bold_or_in_a_list_gets_a_word(world, text):
    assert "plain text" in world.say(text, sender=SAM.id)[0] and not world.service.halted(None)


@pytest.mark.parametrize("text", ["**please stop**", "*Stop, please*", "- 请停一下", "`stop plan 1a`"])
def test_a_stop_in_other_words_with_formatting_gets_the_same_word(world, text):
    assert world.say(text, sender=SAM.id) == []             # can be said to somebody else
    assert "plain text" in world.say(text, sender=SAM.id, **to_bot())[0] and not world.service.halted(None)


def test_an_option_with_a_number_is_an_answer(world):
    add_task(world)
    wait_for(world, 1, ALEX, "Option 1 or 2?")
    world.store.mark_sent("question", "om_q", None)
    assert world.say("同意 2", meant(), reply("Option 2 it is."), parent="om_q") == ["Option 2 it is."]


def test_an_approval_as_a_reply_to_the_plan_is_no_answer_to_another_question(world):
    world.registry["open_port"] = world.port = Port()
    world.say("publish port 8080", propose(), **to_bot())
    add_task(world)
    wait_for(world, 2)
    plan = world.store.plan("1a").message_id
    assert world.say("approved", sender=SAM.id, parent=plan) == [APPROVES]
    world.say("同意", reply(), sender=SAM.id, parent=plan)
    assert world.port.log == ["open 8080"] and world.store.wait(2, SAM.id).answered_by is None


def test_a_resume_that_cannot_be_saved_lets_nothing_go_on(world, monkeypatch):
    world.say("stop", sender=SAM.id)
    save = world.store.set
    monkeypatch.setattr(world.store, "set", lambda name, value: fail() if name == "resumed" else save(name, value))
    world.say("resume", sender=SAM.id, **to_bot())
    assert world.service.halted(None)


def test_an_error_under_small_talk_is_told_once_for_each_question(world):
    add_task(world)
    wait_for(world, 1, KIM)
    error = OSError("too many open files")
    said = [world.say(f"see you at {hour}", lambda: raising(error), sender=KIM) for hour in range(3)]
    assert [len(texts) for texts in said] == [1, 0, 0]
    world.now += 86400
    wait_for(world, 1, KIM, "And the port?")
    assert len(world.say("see you", lambda: raising(error), sender=KIM)) == 1
    assert len(world.say("which port?", lambda: raising(error), sender=ALEX, **to_bot())) == 1      # as before


@pytest.mark.parametrize("texts, halted", [(["stop"], True), (["stop", "resume"], False), (["resume", "stop"], True)])
def test_a_stop_counts_at_any_age(world, texts, halted):
    """They were written while the process was away for days, and are ordered by the time they were written."""
    waiting_plan(world)
    world.port.ready = True
    world.chat.said = [world.write(text, sender=SAM.id, **to_bot()) for text in texts]
    world.now += 3 * 86400
    slowly_restarted(world, reply("Port 8080 is open."))
    polled(world)
    assert world.service.halted(None) is halted and world.store.plan("1a").state == "undone"


def test_an_old_stop_from_a_poll_does_not_take_the_place_of_a_newer_one(world):
    old, resume, new = (world.write(text, sender=SAM.id, **to_bot()) for text in ("stop", "resume", "stop"))
    world.service.handle(resume)
    world.lanes.run()
    inside = Event()

    class Slow(dict):
        """The thread of the poll loses its turn right after it has compared the times."""
        def __setitem__(self, task, m):
            if m is old:
                inside.set()
                time.sleep(.2)
            super().__setitem__(task, m)

    world.service._stops = Slow()
    with ThreadPoolExecutor(1) as poll:
        found = poll.submit(world.service._take, old)
        assert inside.wait(5)
        world.service.handle(new)
        found.result()
    assert world.service.halted(None) and world.store.get("stopped") == new.created


def test_an_approval_in_the_moment_in_which_the_plan_appears(world):
    """Feishu shows the plan, but its answer has not come back yet."""
    world.registry["open_port"] = Port()
    add_task(world)
    world.store.add_plan(1, asked_by=ALEX, operations=[], files={}, base="c0")
    [answer] = world.say("approve 1a", sender=SAM.id)
    assert "in a moment" in answer and world.store.plan("1a").state == "proposed"


# a question that the chat does not take

def asked_in_vain(world, hours):
    """The model asks Kim something, and the chat takes nothing for so long. What sort of message Kim's next one is."""
    world.chat.down = True
    question = {"action": "wait", "text": "Which port?", "person": KIM, "updates": []}
    assert world.say("publish the web service", question, **to_bot()) == []
    assert world.store.waits(TEAM) == {KIM: (1,)}
    for _ in range(3):
        world.now += hours * 1200
        status(world)
    world.chat.down = False
    for _ in range(3):
        status(world)
    world.say("port 80", *[meant(), reply("Port 80, thanks.")] * (hours < 24), sender=KIM)
    return world.store._rows("SELECT kind FROM messages WHERE id = ?", f"om_{world.count}")[0][0]


def test_nobody_waits_for_the_answer_to_a_question_that_was_given_up(world):
    assert asked_in_vain(world, hours=25) == "ignore"        # it is no answer any more
    task = world.store.task(1)
    assert task.state == "planned" and "Which port?" in task.next and world.store.waits(TEAM) == {}
    assert not any("Which port?" in post.text for post in world.chat.posts)


def test_a_question_that_goes_out_after_an_hour_still_waits_for_its_answer(world):
    assert asked_in_vain(world, hours=1) == "answer"
    question, answer = (post.text for post in world.chat.posts)
    assert question.endswith("\n\nWhich port?") and answer == "Port 80, thanks."
    assert world.store.wait(1, KIM).answered_by == f"om_{world.count}"


@pytest.mark.parametrize("lane", ["turn", "plan"])
def test_work_waits_while_the_end_of_the_process_is_decided(world, lane):
    deciding, begun = Event(), []

    def why():
        deciding.set()
        time.sleep(.2)
        return "the connection is lost"

    end = Thread(target=world.service._end, args=(why,))
    end.start()
    assert deciding.wait(5)
    world.service._on(lane, lambda: begun.append(lane))
    world.lanes.run()
    end.join()
    assert begun == [] and world.service.failed == "the connection is lost"


def test_who_is_waited_for_hears_later_that_everything_was_stopped(world):
    """Nothing else would tell Kim, and the bot would go on waiting for her."""
    add_task(world)
    wait_for(world, 1, KIM)
    world.say("stop", sender=SAM.id)
    world.chat.down = True
    assert world.say("port 80", sender=KIM) == []
    world.chat.down = False
    [said] = polled(world)
    assert "I am stopped." in said and world.chat.posts[-1].reply_to == f"om_{world.count}"


@pytest.mark.parametrize("over", ["stop 1", "done"])
def test_nobody_is_asked_for_a_task_that_is_over(world, over):
    world.chat.down = True
    question = {"action": "wait", "text": "Which port?", "person": KIM, "updates": []}
    world.say("publish the web service", question, **to_bot())
    if over == "done":
        world.store.change_task(1, by=SAM.id, state="done")
    else:
        world.say(over, sender=SAM.id)
    world.chat.down = False
    for _ in range(4):
        status(world)
    assert not any("Which port?" in post.text for post in world.chat.posts)
    assert world.store.task(1).state == ("done" if over == "done" else "dropped")


def test_what_people_wrote_is_deleted_here_and_at_the_worker(world):
    old = world.write("which port?")
    world.store.add_message(old)
    world.now += 31 * 86400
    world.lanes.held = {"turn"}                             # the worker is at work, so that has to wait
    status(world)
    assert world.store.message(old.id) is None and world.model.pruned == []
    world.lanes.held = set()
    for _ in range(3):                                      # once a day
        status(world)
    assert world.model.pruned == [30]


def test_a_stop_is_over_when_only_the_note_of_its_answer_failed(world, monkeypatch):
    add_task(world)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "mark_sent", fail)       # locked for a moment, right after the post
        assert world.say("stop 1", sender=SAM.id) == ["Task 1 is dropped."]
    assert world.store.get("unfinished") == {}
    world.store.change_task(1, by=SAM.id, state="working")  # taken up again, and days later the service restarts
    restarted(world)
    assert world.store.task(1).state == "working"


def test_a_request_stays_open_when_nobody_could_be_told_that_it_failed(world, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(world.service.turns, "batch", fail)
        patch.setattr(world.service.outbox, "post", fail)
        assert world.say("which port?", **to_bot()) == []
    assert restarted(world, reply("Port 80.")) == ["Port 80."] and world.store.get("unfinished") == {}


def test_a_stop_that_is_answered_with_still_stuck_ends_the_failed_ones_before_it(world, stuck):
    with stuck.context() as patch:
        patch.setattr(world.service.plans, "run", fail)
        world.say("stop 1", sender=SAM.id)
    assert world.service.halted(1)
    assert "still stuck" in world.say("stop 1", sender=SAM.id)[-1]
    assert not world.service.halted(1) and world.store.get("unfinished") == {}


def test_the_answer_to_a_stop_does_not_come_after_the_resume(world):
    world.lanes.held = {"say"}                              # it stands behind a post that takes a minute
    world.say("stop", sender=SAM.id)
    assert world.say("resume", sender=SAM.id, **to_bot()) == [GOES_ON]
    world.lanes.held = set()
    assert polled(world) == [] and world.store.get("unfinished") == {}


def test_a_late_stop_does_not_count_for_a_task_that_was_taken_up_again(world):
    polled(world)
    add_task(world)
    lost = world.write("stop 1", sender=SAM.id)
    world.say("stop 1", sender=SAM.id)
    world.now += 120
    world.store.change_task(1, by=SAM.id, state="working")
    world.say("good morning", sender=KIM)
    world.chat.said = [lost]
    [said] = polled(world)
    assert "taken up again" in said and world.store.task(1).state == "working" and not world.service.halted(1)
    assert world.say("stop 1", sender=SAM.id) == ["Task 1 is dropped."]


def test_a_stuck_plan_does_not_take_a_task_up_again(world, stuck):
    """It puts the task back on the list by itself, and the same `stop` can come again after a restart."""
    [first] = [m for m in world.store.recent(TEAM) if m.text == "stop 1"]
    long_before = replace(first, created=first.created - 120)
    assert "taken up" not in world.service._may_not_stop(long_before, 1)
    world.store.change_task(1, by=SAM.id, state="dropped")
    world.store.change_task(1, by=BOT.id, state="waiting")  # and so does the bot after another try
    assert "taken up" not in world.service._may_not_stop(long_before, 1)

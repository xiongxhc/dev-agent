"""From a question in the chat to a finished task: the real service, store and launcher, and a codex that follows a
script. Only the chat, the repository and the operation are made up."""

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from devagent.operate.config import Config, Extensions, Limits, Person, Repository
from devagent.operate.lanes import threads
from devagent.operate.operations import Failed, WaitForAnswer
from devagent.operate.outbox import Outbox
from devagent.operate.records import Message
from devagent.operate.service import Service
from devagent.operate.store import Store
from devagent.operate.worker import Worker

BOT, SAM, ALEX, TEAM = Person("ou_bot", "Helper"), Person("ou_sam", "Sam"), "ou_alex", "oc_team"
LAUNCHER = Path(__file__).parents[1] / "devagent/operate/launcher.py"
# Arguments: the launcher, its settings, a home folder of its own, and then the call.
START = """import os, runpy, sys
from pathlib import Path
os.environ["HOME"] = sys.argv[3]
main = runpy.run_path(sys.argv[1])["main"]
sys.exit(main(sys.argv[4:], settings=Path(sys.argv[2]), stdin=sys.stdin.buffer, stdout=sys.stdout.buffer))
"""
CODEX = f"""#!{sys.executable}
import json, sys, time, uuid
from pathlib import Path
if "exec" not in sys.argv:
    sys.exit()
prompt, schema = sys.stdin.read(), json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())
stumble = Path(sys.argv[0]).with_name("stumble")
if stumble.exists():
    stumble.unlink()
    sys.exit("no connection")
if "take your time" in prompt:
    Path(sys.argv[0]).with_name("began").touch()
    time.sleep(60)
if "meaning" in schema["properties"]:
    answer = {{"meaning": "answer" if "it is free" in prompt.rpartition("what people wrote")[2] else "other", "task": 1,
              "why": ""}}
elif "it answers" in prompt:
    answer = {{"action": "finish", "text": "Port 8080 is open."}}
else:
    port = Path("repo/services/web/web.service").read_text().strip()
    args = {{"wait_for_answer": {{"person": "ou_alex", "what": "Is port 8080 free?"}}, "open_port": {{"port": "8080"}}}}
    answer = {{"action": "propose_plan", "text": f"Publish port 8080 instead of {{port}}", "operations": [
        {{"name": name, "args": [{{"name": key, "value": value}} for key, value in each.items()]}}
        for name, each in args.items()]}}
session = sys.argv[-2] if "resume" in sys.argv else str(uuid.uuid4())
for event in ({{"type": "thread.started", "thread_id": session}},
              {{"type": "item.completed", "item": {{"type": "agent_message", "text": json.dumps(answer)}}}},
              {{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}):
    print(json.dumps(event))
"""


class Port:
    """A harmless operation. What it did outlives the service."""
    name, about, approval, stage, limit = "open_port", "Opens a port. port: its number", "always", 2, 60
    files = words = ()

    def __init__(self):
        self.ran = []

    def describe(self, plan, args):
        return f"Open port {args['port']}"

    def check(self, plan, args):
        pass

    def before(self, plan, args):
        return {}

    def run(self, plan, args):
        self.ran.append(args["port"])

    def verify(self, plan, args, before):
        if not self.ran:
            raise Failed("the port is not open")
        return "it answers"

    def undo(self, plan, args, before):
        self.ran.append("undone")


@pytest.fixture(scope="session")
def codex(tmp_path_factory):
    """The install folder of Codex. macOS holds a new program back at its first start, so it starts here once."""
    program = tmp_path_factory.mktemp("codex") / "bin/codex"
    program.parent.mkdir()
    program.write_text(CODEX)
    program.chmod(0o755)
    subprocess.run([program], check=True)
    return program.parents[1]


class Town:
    """The chat, the repository and the time. They go on when the service dies."""

    def __init__(self, folder, codex):
        settings, home, root = folder / "worker.json", folder / "home", folder / "root"
        for path in (home, root):
            path.mkdir()
        settings.write_text(json.dumps({"root": str(root), "codex": str(codex), "hidden": [], "turn_seconds": 20}))
        repository = Repository("example/web", "main", folder / "token", ("services/",), ("services/",),
                                {"services/": ("tests",)})
        self.config = Config("cli_app", folder / "secret", BOT, "tenant", SAM, {TEAM: "Team"}, {}, folder,
                             ZoneInfo("Europe/Paris"), (sys.executable, "-I", "-c", START, str(LAUNCHER), str(settings),
                                                        str(home)), "model", "low", (repository,), None, Limits(), {})
        self.now, self.posts, self.port, self.count = 1_800_000_000.0, [], Port(), 0
        self.start()

    # the chat and the repository

    def names(self, chat_id):
        return {ALEX: "Alex", SAM.id: "Sam"}

    def send(self, chat_id, text, *, key, mention=(), reply_to=None):
        self.posts.append(SimpleNamespace(text=text, key=key, mention=[person for person, _ in mention]))
        return f"om_bot{len(self.posts)}"

    def since(self, chat_id, after):
        return []

    def message(self, message_id):
        return None

    def current(self, message):
        return message

    def react(self, message_id):
        return None

    def unreact(self, message_id, reaction_id):
        pass

    def head(self):
        return "c0"

    def snapshot(self, commit, folders):
        return {"services/web/web.service": b"port=80\n"}

    # the service

    def start(self):
        def clock():
            return self.now

        self.work, self.store = [], Store(self.config.data / "operate.db", clock)
        worker = Worker(self.config.worker_command, model=self.config.model, effort=self.config.effort)
        outbox = Outbox(self, self.store, bot=BOT, approver=SAM, clock=clock, sleep=lambda seconds: None)
        operations = {each.name: each for each in (WaitForAnswer(self.store, 7, clock=clock), self.port)}
        self.service = Service(self.config, self.store, self, worker, outbox, operations,
                               [(self.config.repositories[0], self)], Extensions([], {}, None),
                               submit=lambda lane, work: self.work.append(work), clock=clock)
        self.service.start()

    def say(self, text, sender=ALEX, mentions=(), killed=False, rounds=8):
        """Someone writes, and the service works until it has nothing to do. When it is killed, that happens before
        every single piece of its work: the piece is lost, and another process begins."""
        before, self.now, self.count = len(self.posts), self.now + 1, self.count + 1
        self.service.handle(Message(f"om_{self.count}", TEAM, sender, text, self.now, frozenset(mentions)))
        for _ in range(rounds):
            if killed:
                self.kill()
            self.now += 15
            self.service.tick()
            if killed and self.work:
                self.kill()
                self.now += 15
                self.service.tick()
            while self.work:
                self.work.pop(0)()
        return self.posts[before:]

    def kill(self):
        self.store.close()
        self.start()


@pytest.mark.parametrize("killed", [False, True], ids=["", "killed in every step"])
def test_from_the_question_to_the_answer(tmp_path, codex, killed):
    town = Town(tmp_path, codex)
    [plan] = town.say("publish port 8080", mentions=[BOT.id], killed=killed)
    assert (plan.key, plan.mention) == ("1a", [SAM.id])
    assert all(part in plan.text for part in ("instead of port=80", "Is port 8080 free?", "Open port 8080"))
    assert town.port.ran == [] and town.store.task(1).state == "needs approval"
    _, question = town.say("approve 1a", SAM.id, killed=killed)
    assert "Is port 8080 free?" in question.text and question.mention == [ALEX]
    assert town.say("not yet, I am looking", SAM.id, killed=killed) == [] and town.port.ran == []
    [answer] = town.say("yes, it is free", killed=killed)
    assert (answer.text, answer.mention) == ("Port 8080 is open.", [ALEX]) and town.port.ran == ["8080"]
    assert (town.store.task(1).state, town.store.plan("1a").state) == ("done", "done")
    assert len({post.key for post in town.posts}) == len(town.posts) == 4
    town.store.close()


@pytest.mark.parametrize("killed", [False, True], ids=["", "killed in every step"])
def test_a_codex_that_fails_is_asked_again(tmp_path, codex, killed):
    town, stumble = Town(tmp_path, codex), codex / "bin/stumble"
    stumble.touch()
    later, plan = town.say("publish port 8080", mentions=[BOT.id], killed=killed, rounds=30)
    assert "I try again by myself" in later.text and plan.key == "1a"
    town.say("approve 1a", SAM.id, killed=killed)
    stumble.touch()
    later, answer = town.say("yes, it is free", killed=killed, rounds=30)
    assert "I look at it again" in later.text and answer.text == "Port 8080 is open." and town.port.ran == ["8080"]
    assert len({post.key for post in town.posts}) == len(town.posts) and town.store.get("unfinished") == {}
    town.store.close()


def test_stop_ends_a_real_turn_at_once(tmp_path, codex):
    town = Town(tmp_path, codex)
    town.service.submit, began = threads(), codex / "bin/began"
    town.service.handle(Message("om_1", TEAM, ALEX, "take your time", town.now, frozenset({BOT.id})))
    town.now += 15
    town.service.tick()
    until(began.exists)
    begun = time.monotonic()
    town.service.handle(Message("om_2", TEAM, SAM.id, "stop", town.now))
    until(lambda: town.posts)
    assert town.posts[0].text.startswith("Everything is stopped.") and time.monotonic() - begun < 5
    lock = tmp_path / "root/lock"
    assert lock.read_bytes() == b""                          # the launcher names no process group any more
    time.sleep(.2)
    assert len(town.posts) == 1 and town.store.get("unfinished") == {}


def until(condition):
    limit = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < limit, "waited too long"
        time.sleep(.02)

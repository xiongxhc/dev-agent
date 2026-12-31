"""The commands for the task list, always on a real SQLite file."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from devagent.operate.__main__ import main, registry
from devagent.operate.config import Extensions, load
from devagent.operate.feishu import Chat, FeishuError
from devagent.operate.github import GitHub
from devagent.operate.operations import Failed, Waiting
from devagent.operate.service import Service
from devagent.operate.store import Store
from devagent.operate.tasklist import render
from devagent.operate.worker import WorkerError


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "app": {"id": "cli_1", "secret_file": "/keys/app"},
        "bot": {"id": "ou_helper", "name": "Helper"},
        "tenant": "tenant_1",
        "approver": {"id": "ou_sam", "name": "Sam"},
        "groups": {"oc_team": "Team"},
        "data": str(tmp_path / "state" / "data"),
        "timezone": "Europe/Paris",
        "worker": {"command": ["worker"], "model": "model-1"},
        "repositories": [{"slug": "example/web", "token_file": "/keys/web", "readable": ["web/"],
                          "editable": ["web/"], "checks": {"web/": ["tests"]}}],
    }))
    return path


@pytest.fixture
def run(config, capsys):
    def run(*args) -> tuple[int, str, str]:
        code = main(["--config", str(config), *args])
        return code, *capsys.readouterr()
    return run


@pytest.fixture
def store(run, tmp_path):
    """What the service sees. The first command makes the file."""
    run("tasks")
    with closing(Store(tmp_path / "state" / "data" / "operate.db")) as opened:
        yield opened


def test_a_new_task_belongs_to_the_approver_and_is_in_the_list_of_the_chat(run, store):
    assert run("task", "add", "Test the page on a phone") == (0, "1\n", "")
    [task] = store.tasks(private=False)
    assert (task.what, task.who, task.asked_by) == ("Test the page on a phone", "Sam", "ou_sam")
    assert (task.topic, task.state, task.next, task.private) == ("", "planned", "", False)
    assert [(who, change) for _, who, change in store.history(1)] == [("ou_sam", "added")]


def test_a_new_task_with_every_option(run, store):
    run("task", "add", "First")
    assert run("task", "add", "Write a note", "--topic", "Docs", "--who", "Alex",
               "--state", "working", "--private") == (0, "2\n", "")
    task = store.task(2)
    assert (task.what, task.topic, task.who) == ("Write a note", "Docs", "Alex")
    assert (task.state, task.private) == ("working", True)
    assert [task.number for task in store.tasks(private=False)] == [1]


def test_tasks_prints_the_list_and_marks_private_tasks(run, store):
    run("task", "add", "Test the page", "--topic", "Web")
    run("task", "add", "Write a note", "--private")
    assert run("tasks") == (0, "Web\n"
                               "  1  Test the page                 Sam         planned\n"
                               "Other\n"
                               "  2  Write a note (private)        Sam         planned\n", "")
    assert run("tasks", "private") == (0, "No tasks\n", "")
    assert store.task(2).what == "Write a note"


@pytest.mark.parametrize("words, numbers", [
    ([], [1, 2, 3]),
    (["open"], [1, 2, 3]),
    (["planned"], [1]),
    (["needs", "approval"], [2]),
    (["needs approval"], [2]),
    (["等待"], [3]),
    (["done"], [4]),
    (["alex"], [1, 3]),
    (["voice", "calls"], [3]),
])
def test_tasks_takes_the_words_of_the_chat(run, store, words, numbers):
    run("task", "add", "Test the page", "--who", "Alex")
    run("task", "add", "Publish port 8080", "--state", "needs approval")
    run("task", "add", "Test settings", "--topic", "Voice calls", "--who", "Alex",
        "--state", "waiting")
    run("task", "add", "Write a note", "--state", "done")
    expected = render([store.task(number) for number in numbers], {})
    assert run("tasks", *words) == (0, expected + "\n", "")


def test_tasks_shows_the_plan_that_waits_for_approval(run, store):
    run("task", "add", "Publish port 8080")
    run("task", "add", "Test settings")
    for number, state in [(1, None), (1, None), (2, "approved")]:
        plan = store.add_plan(number, asked_by="ou_alex", operations=[], files={}, base="c0")
        store.change_plan(plan.name, state=state)
    run("task", "change", "2", "--next", "a look at the page")
    _, out, _ = run("tasks")
    assert [line.split("planned")[1].strip() for line in out.splitlines()[1:]] == \
        ["plan 1b", "a look at the page"]


def test_an_empty_list_says_so(run):
    assert run("tasks", "waiting") == (0, "No tasks\n", "")


def test_change_sets_what_is_given_and_nothing_else(run, store):
    run("task", "add", "Test the page", "--topic", "Web", "--who", "Alex")
    assert run("task", "change", "1", "--state", "waiting", "--next", "an answer from Alex") == \
        (0, "", "")
    task = store.task(1)
    assert (task.what, task.topic, task.who) == ("Test the page", "Web", "Alex")
    assert (task.state, task.next) == ("waiting", "an answer from Alex")
    assert store.history(1)[-1][1:] == (
        "ou_sam", "state: 'planned' -> 'waiting', next: '' -> 'an answer from Alex'")
    run("task", "change", "1", "--what", "Test it", "--topic", "", "--who", "Sam", "--next", "")
    task = store.task(1)
    assert (task.what, task.topic, task.who, task.next) == ("Test it", "", "Sam", "")


@pytest.mark.parametrize("args, problem", [
    (["task", "change", "7", "--state", "done"], "no task 7"),
    (["task", "change", "99999999999999999999", "--state", "done"], "no task 99999999999999999999"),
    (["task", "change", "1", "--state", "finished"], "unknown state: finished"),
    (["task", "add", "Write a note", "--state", "finished"], "unknown state: finished"),
    (["task", "add", ""], "a task needs a text"),
    (["task", "add", " \n"], "a task needs a text"),
    (["task", "change", "1", "--what", ""], "a task needs a text"),
    (["task", "change", "1", "--what", " ", "--state", "done"], "a task needs a text"),
    (["tasks", "waiting?"], "not a filter: waiting?"),
    (["tasks", "one", "two", "three"], "not a filter: one two three"),
])
def test_a_wrong_value_is_one_line_and_changes_nothing(run, store, args, problem):
    run("task", "add", "Test the page")
    assert run(*args) == (1, "", f"error: {problem}\n")
    assert [(task.number, task.state) for task in store.tasks(private=True)] == [(1, "planned")]


def propose(store, *states):
    """One plan for task 1 in each of these states: 1a, 1b."""
    for state in states:
        plan = store.add_plan(1, asked_by="ou_alex", operations=[], files={}, base="c0")
        store.change_plan(plan.name, state=state)


@pytest.mark.parametrize("states, plan", [
    (["proposed"], "1a (proposed)"),
    (["approved"], "1a (approved)"),
    (["running"], "1a (running)"),
    (["waiting"], "1a (waiting)"),
    (["waiting", "rejected"], "1a (waiting)"),
])
def test_a_task_with_an_open_plan_is_not_done(run, store, states, plan):
    run("task", "add", "Publish port 8080")
    propose(store, *states)
    before = store.task(1), store.history(1)
    assert run("task", "change", "1", "--state", "done", "--next", "") == (
        1, "", f"error: task 1 has the open plan {plan}, `dropped` takes it back\n")
    assert (store.task(1), store.history(1)) == before
    assert run("task", "change", "1", "--next", "Alex is on it") == (0, "", "")
    assert run("task", "change", "1", "--state", "dropped") == (0, "", "")
    assert store.task(1).state == "dropped"


def test_a_task_is_done_when_its_plans_have_ended(run, store):
    run("task", "add", "Publish port 8080")
    propose(store, "done", "undone", "stuck", "rejected", "replaced", "expired")
    run("task", "add", "Test the page")
    store.add_plan(2, asked_by="ou_alex", operations=[], files={}, base="c0")
    assert run("task", "change", "1", "--state", "done") == (0, "", "")
    assert store.task(1).state == "done"


def test_a_wrong_configuration_is_one_line(run, config):
    config.write_text(json.dumps({**json.loads(config.read_text()), "tenant": ""}))
    assert run("tasks") == (1, "", "error: tenant is empty\n")
    config.unlink()
    code, out, err = run("tasks")
    assert (code, out, err.count("\n")) == (1, "", 1)
    assert err.startswith("error: the file cannot be read: ")


def test_a_data_folder_that_is_a_file_is_one_line(run, tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "data").touch()
    code, out, err = run("tasks")
    assert (code, out, err.count("\n")) == (1, "", 1)
    assert err.startswith("error: ") and str(tmp_path / "state" / "data") in err


def test_a_damaged_store_is_one_line(run, tmp_path):
    (tmp_path / "state" / "data").mkdir(parents=True)
    (tmp_path / "state" / "data" / "operate.db").write_text("no database" * 100)
    assert run("task", "add", "Test the page") == (1, "", "error: file is not a database\n")


def test_only_its_owner_can_open_the_data_folder(store, tmp_path):
    assert stat.S_IMODE((tmp_path / "state" / "data").stat().st_mode) == 0o700


def test_the_commands_run_as_a_module(config):
    def python(*args):
        done = subprocess.run([sys.executable, "-m", "devagent.operate", "--config", config, *args],
                              capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout, done.stderr

    assert python("task", "add", "语音通话") == (0, "1\n", "")
    assert python("tasks") == (0, "Other\n  1  语音通话                      Sam         planned\n", "")
    assert python("task", "change", "7", "--state", "done") == (1, "", "error: no task 7\n")


# serve and check

OPERATION = """
class Restart:
    name, about, approval, stage, limit, files = "{name}", "Restarts a service", "unless_approver", 2, 60, ()
    words = {words}
    describe = check = before = run = verify = {undo} = lambda self, *args: None

def build(config, store):
    return {{"operations": [Restart()], "looks": {{}}, "search_team": None}}
"""


class Outside:
    """In place of the worker, Feishu and GitHub: what each of them says about its own state."""

    def __init__(self):
        self.worker, self.feishu, self.tenants, self.stopped, self.listened = [], None, {"oc_team": "tenant_1"}, 0, 0
        self.closed, self.told, self.off = set(), [], ""
        self.name, self.people = "Team", {"ou_sam": "Sam", "ou_alex": "Alex"}
        self.github = None

    def __call__(self, *args, **kwargs):
        return self

    def check(self):
        return self.worker

    def stop(self):
        self.stopped += 1

    def verify(self):
        if self.feishu:
            raise FeishuError(self.feishu)

    def clock(self):
        return self.off

    def head(self):
        if self.github:
            raise self.github
        return "c0"

    def listen(self, on_message):
        self.listened += 1

    def since(self, chat_id, after):
        if chat_id in self.closed:
            raise FeishuError("Feishu refused it with code 230027", 230027)
        return []

    def names(self, chat_id):
        return self.people

    def send(self, chat_id, text, *, key, mention=(), reply_to=None):
        self.told.append((chat_id, text))
        return f"om_{len(self.told)}"

    def chats(self):
        return [Chat(chat, self.name, tenant) for chat, tenant in self.tenants.items()]


@pytest.fixture
def outside(monkeypatch):
    listen = Service._listen

    def listen_and_end(service):
        listen(service)
        service.failed = service.inbox.dead                    # a dead connection has an hour otherwise

    monkeypatch.setattr(Service, "_listen", listen_and_end)
    outside = Outside()
    for name in ("Worker", "Feishu", "GitHub"):
        monkeypatch.setattr(f"devagent.operate.__main__.{name}", outside)
    return outside


@pytest.fixture
def installed(config, tmp_path, outside):
    """The configuration of a service that can start. `installed(key=value)` changes the file."""
    keys = [tmp_path / name for name in ("app.key", "web.key")]
    for key in keys:
        key.write_text("secret\n")
        key.chmod(0o600)

    def change(**changes):
        found = json.loads(config.read_text())
        found["app"]["secret_file"], found["repositories"][0]["token_file"] = map(str, keys)
        config.write_text(json.dumps(found | changes))
    change()
    return change


def extension(tmp_path, name="restart", undo="undo", words='["restart"]'):
    path = tmp_path / "extensions.py"
    path.write_text(OPERATION.format(name=name, undo=undo, words=words))
    return str(path)


def twice(tmp_path):
    """Two operations that the same order would start."""
    path = Path(extension(tmp_path))
    text = path.read_text().replace("[Restart()]", "[Restart(), Other()]")
    path.write_text(text + '\n\nclass Other(Restart):\n    name, words = "restart_host", ["Restart", "boot"]\n')


GROUP, APPROVER = "Group oc_team is 'Team', named 'Team' in the settings.", "The approver ou_sam is 'Sam' there."
PRIVATE = ("The approver has not written to the bot in private yet. Please do that once, for example `tasks`: problems "
           "are told there.")


def test_check_says_that_all_is_well(run, installed, tmp_path):
    installed(extensions=extension(tmp_path))
    assert run("check") == (0, f"{GROUP}\n{APPROVER}\n{PRIVATE}\nNothing speaks against starting.\n", "")


@pytest.mark.parametrize("change, said", [
    ({"name": "Lunch\x1b[1A"}, [
        "Group oc_team is 'Lunch\\x1b[1A', named 'Team' in the settings. Is that the right one?", APPROVER]),
    ({"people": {"ou_sam": "Kim"}}, [
        GROUP, "The approver ou_sam is 'Kim' there. The settings say 'Sam'. Is that the right one?"]),
    ({"people": {"ou_alex": "Alex"}}, [
        GROUP, "The approver ou_sam is in none of the groups. The settings say 'Sam'. Is that the right one?"]),
    ({"people": {}}, [GROUP, "The members of 'Team' cannot be read, the app needs the right im:chat.members:read."]),
    ({"tenants": {}}, ["The bot is not in the group oc_team, named 'Team' in the settings."]),
], ids=["group", "approver", "nobody", "no right", "not in it"])
def test_check_shows_who_stands_behind_the_ids_and_it_holds_up_nothing(run, installed, outside, store, change, said):
    """A wrong ID would give somebody else the say, or read another group."""
    store.set("private_chat", "oc_private")
    vars(outside).update(change)
    assert run("check") == (0, "\n".join([*said, "Nothing speaks against starting.\n"]), "")


@pytest.mark.parametrize("wrong", [Failed("GitHub answered 404 to GET /repos/example/web"), Waiting("no answer")])
def test_check_asks_each_repository_once_and_serve_starts_without(run, installed, outside, store, wrong):
    """Otherwise the first request finds the wrong name. But an outage of GitHub is no reason to stay away."""
    store.set("private_chat", "oc_private")
    outside.github = wrong
    code, out, _ = run("check")
    assert (code, out.splitlines()[-1]) == (1, f"The repository example/web, branch main: {wrong}")
    run("serve")
    assert outside.listened == 1


@pytest.mark.parametrize("change, said", [
    (lambda key, found: found.update(branch="a b"), "repositories[0]: not a branch name: 'a b'"),
    (lambda key, found: key.write_text("two words"), "repositories[0]: {key} does not hold a token"),
    (lambda key, found: key.rename(key.with_suffix(".old")).__class__ and key.symlink_to(key.with_suffix(".old")),
     "repositories[0]: Too many levels of symbolic links")], ids=["branch", "key", "link"])
def test_what_github_cannot_use_is_one_line(run, installed, config, tmp_path, monkeypatch, change, said):
    monkeypatch.setattr("devagent.operate.__main__.GitHub", GitHub)
    key, found = tmp_path / "web.key", json.loads(config.read_text())
    change(key, found["repositories"][0])
    config.write_text(json.dumps(found))
    assert run("check") == (1, f"{said.format(key=key)}\n", "")


def test_check_says_nothing_about_groups_while_feishu_does_not_answer(run, installed, outside, store):
    store.set("private_chat", "oc_private")

    def silent():
        raise FeishuError("Feishu gave no answer")
    outside.verify = outside.chats = silent
    assert run("check") == (1, "Feishu gave no answer\n", "")


@pytest.mark.parametrize("command", ["check", "serve"])
@pytest.mark.parametrize("change, said", [
    (lambda outside, tmp_path: outside.worker.append("The model is not logged in."), "The model is not logged in."),
    (lambda outside, tmp_path: setattr(outside, "feishu", "This app's bot is not the configured one"),
     "This app's bot is not the configured one"),
    (lambda outside, tmp_path: outside.tenants.update(oc_team="tenant_2"), "tenant is not the one of the group Team"),
    (lambda outside, tmp_path: outside.closed.add("oc_team"),
     "The group Team cannot be read. Feishu refused it with code 230027"),
    (lambda outside, tmp_path: (tmp_path / "app.key").chmod(0o640),
     "app.secret_file can be read by others, its mode must be 600"),
    (lambda outside, tmp_path: (tmp_path / "app.key").write_text(" \n"), "app.secret_file is empty"),
    (lambda outside, tmp_path: (tmp_path / "web.key").unlink(), "repositories[0].token_file cannot be read"),
    (lambda outside, tmp_path: extension(tmp_path, name="merge_pull_request"),
     "extensions: there are two operations with the name merge_pull_request"),
    (lambda outside, tmp_path: extension(tmp_path, undo="other"), "extensions: restart has no undo"),
    (lambda outside, tmp_path: extension(tmp_path, words='("restart")'), "extensions: restart.words must be a list"),
    (lambda outside, tmp_path: twice(tmp_path), "extensions: restart and restart_host both have the word restart"),
], ids=["login", "bot", "tenant", "not readable", "mode", "empty", "missing", "same name", "no undo", "no list", "same word"])
def test_nothing_starts_with_a_problem(run, installed, outside, tmp_path, command, change, said):
    installed(extensions=extension(tmp_path))
    change(outside, tmp_path)
    code, out, err = run(command)          # `check` also says what it found, before the problem
    assert (code, err) == (1, "") and out.splitlines()[-1 if command == "check" else 0:] == [said]
    assert outside.listened == 0


def test_serve_stops_what_was_left_over_and_ends_when_the_listener_does(run, installed, outside, tmp_path, caplog):
    assert run("serve")[0] == 1
    assert (outside.stopped, outside.listened) == (1, 1) and "The listener ended" in caplog.text
    assert run("check")[0] == 0 and outside.stopped == 1       # it may run beside the service


def test_a_wrong_clock_is_named_and_does_not_keep_the_service_away(run, installed, outside, caplog):
    outside.off = "The clock here is 12 seconds ahead of the one of Feishu"
    assert run("check") == (1, f"{GROUP}\n{APPROVER}\n{PRIVATE}\n{outside.off}\n", "")
    run("serve")
    assert outside.listened == 1 and outside.off in caplog.text and outside.told == []


def test_a_refused_start_is_told_once_a_day_in_the_private_chat(run, installed, outside, store, monkeypatch):
    outside.worker = ["The model is not logged in.", "The key is ghp_" + "a1B2" * 9]
    run("serve")
    assert outside.told == []                                  # nobody has written to the bot in private yet
    store.set("private_chat", "oc_sam")
    run("check")
    assert outside.told == []                                  # it says so on the screen
    run("serve")
    run("serve")
    first, second = outside.told
    assert first == ("oc_sam", "I cannot start. The model is not logged in.")
    assert "ghp_" not in second[1]
    outside.worker = []
    outside.closed.add("oc_team")
    run("serve")
    assert outside.told[2][1].startswith("I cannot start. The group Team cannot be read.")


def test_an_outage_of_the_chat_is_not_told_in_the_chat(run, installed, outside, store):
    """It would arrive when the outage is over, and seconds later the service runs."""
    store.set("private_chat", "oc_sam")
    outside.feishu = away = "Feishu gave no usable answer to GET /bot/v3/info (ConnectionError)"
    assert run("serve") == (1, f"{away}\n", "") and outside.told == []


def test_a_second_process_on_the_same_data_does_not_start(run, installed, outside, tmp_path):
    run("tasks")
    with open(tmp_path / "state/data/serve.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run("serve") == (1, "Another process already serves this data folder.\n", "")
    assert (outside.stopped, outside.listened) == (0, 0)       # nor does it end the first one's turn


def test_serve_does_not_start_when_the_worker_cannot_be_stopped(run, installed, outside, monkeypatch):
    monkeypatch.setattr(outside, "stop", lambda: raising(WorkerError("The worker could not be stopped.")))
    assert run("serve") == (1, "The worker could not be stopped.\n", "") and outside.listened == 0


def raising(error):
    raise error


def test_an_error_in_the_extensions_file_keeps_its_traceback(run, installed, tmp_path):
    (tmp_path / "extensions.py").write_text("def build(config, store):\n    return 1 / 0\n")
    installed(extensions=str(tmp_path / "extensions.py"))
    with pytest.raises(ZeroDivisionError):
        run("check")


def test_a_pull_request_waits_for_its_checks_as_long_as_the_limit_says(installed, outside, config, tmp_path):
    installed(limits={"check_minutes": 2}, other_groups={"Other team": "oc_other"})
    loaded = load(config)
    with closing(Store(tmp_path / "operate.db")) as store:
        found = registry(loaded, store, SimpleNamespace(post=None), [(loaded.repositories[0], outside)],
                         Extensions([], {}, None))
    assert list(found) == ["wait_for_answer", "message_group", "open_pull_request", "merge_pull_request"]
    assert found["open_pull_request"].limit == 120 and "Other team" in found["message_group"].about


def test_the_service_does_not_wait_long_for_a_lock_of_the_store(run, installed, monkeypatch):
    waits = []

    def store(path, **options):
        waits.append(options["wait"])
        return Store(path, **options)

    monkeypatch.setattr("devagent.operate.__main__.Store", store)
    run("tasks")
    run("check")
    assert waits == [5, 1]


def test_the_service_lives_in_the_time_zone_of_its_configuration(run, installed, monkeypatch):
    """Whatever the machine is set to: its log, and the words of a program that it starts."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    installed(timezone="Asia/Tokyo")
    run("serve")
    assert (os.environ["TZ"], time.localtime(0).tm_hour) == ("Asia/Tokyo", 9)
    monkeypatch.undo()
    time.tzset()

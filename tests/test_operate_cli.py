"""The commands for the task list, always on a real SQLite file."""

import json
import stat
import subprocess
import sys
from contextlib import closing

import pytest

from devagent.operate.__main__ import main
from devagent.operate.store import Store
from devagent.operate.tasklist import render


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
    (["proposed"], "1a, it is proposed"),
    (["approved"], "1a, it is approved"),
    (["running"], "1a, it is running"),
    (["waiting"], "1a, it is waiting"),
    (["waiting", "rejected"], "1a, it is waiting"),
])
def test_a_task_with_an_open_plan_is_not_done(run, store, states, plan):
    run("task", "add", "Publish port 8080")
    propose(store, *states)
    before = store.task(1), store.history(1)
    assert run("task", "change", "1", "--state", "done", "--next", "") == (
        1, "", f"error: task 1 has the open plan {plan}. --state dropped takes it back\n")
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

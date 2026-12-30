"""The configuration file of the chat service, and the file with the parts of one installation."""

import copy
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from devagent.operate.config import (Config, ConfigError, Extensions, Limits, Person, Repository,
                                     load, load_extensions)

GONE = object()
FULL = {
    "app": {"id": "cli_1", "secret_file": "/keys/app"},
    "bot": {"id": "ou_helper", "name": "Helper"},
    "tenant": "tenant_1",
    "approver": {"id": "ou_sam", "name": "Sam"},
    "groups": {"oc_team": "Team"},
    "other_groups": {"Support": "oc_support"},
    "data": "/data",
    "timezone": "Europe/Paris",
    "worker": {"command": ["sudo", "worker"], "model": "model-1", "effort": "high"},
    "repositories": [
        {"slug": "example/web", "branch": "develop", "token_file": "/keys/web",
         "readable": ["docs/", "services/"], "editable": ["services/web/"],
         "checks": {"services/web/": ["tests", "lint"]}},
        {"slug": "example/handbook", "token_file": "/keys/handbook", "readable": ["guides/"]},
    ],
    "extensions": "/etc/extensions.py",
    "limits": {"plan_hours": 1, "wait_days": 2, "check_minutes": 3, "keep_days": 4,
               "turns_per_task": 5, "turns_per_day": 6, "follow_up_minutes": 7,
               "pause_seconds": 0.5},
}


def changed(*changes) -> dict:
    """The full file with other values. Each change is a key, written as the errors name it, and its
    value, or GONE."""
    raw = copy.deepcopy(FULL)
    for key, value in changes:
        *way, last = [int(part) if part.isdigit() else part
                      for part in re.findall(r"[^.\[\]]+", key)]
        at = raw
        for part in way:
            at = at[part]
        if value is GONE:
            del at[last]
        else:
            at[last] = value
    return raw


@pytest.fixture
def read(tmp_path):
    def read(raw) -> Config:
        path = tmp_path / "config.json"
        path.write_text(json.dumps(raw))
        return load(path)
    return read


@pytest.fixture
def error(read):
    def error(*changes) -> str:
        with pytest.raises(ConfigError) as caught:
            read(changed(*changes))
        return str(caught.value)
    return error


def test_a_file_with_every_key(read):
    assert read(FULL) == Config(
        app_id="cli_1", secret_file=Path("/keys/app"), bot=Person("ou_helper", "Helper"),
        tenant="tenant_1", approver=Person("ou_sam", "Sam"), groups={"oc_team": "Team"},
        other_groups={"Support": "oc_support"}, data=Path("/data"),
        timezone=ZoneInfo("Europe/Paris"), worker_command=("sudo", "worker"), model="model-1",
        effort="high", repositories=(
            Repository("example/web", "develop", Path("/keys/web"), ("docs/", "services/"),
                       ("services/web/",), {"services/web/": ("tests", "lint")}),
            Repository("example/handbook", "main", Path("/keys/handbook"), ("guides/",), (), {})),
        extensions=Path("/etc/extensions.py"), limits=Limits(1, 2, 3, 4, 5, 6, 7, 0.5), raw=FULL)


def test_what_is_left_out_has_a_default(read):
    config = read(changed(*[(key, GONE) for key in (
        "other_groups", "worker.effort", "repositories[0].branch", "extensions", "limits")]))
    assert config.other_groups == {}
    assert config.effort == "medium"
    assert config.repositories[0].branch == "main"
    assert config.extensions is None
    assert config.limits == Limits() == Limits(24, 7, 30, 30, 20, 60, 5, 10)
    assert read(changed(("limits", {"plan_hours": 2}))).limits == Limits(plan_hours=2)


@pytest.mark.parametrize("key", [
    "app", "app.id", "app.secret_file", "bot", "bot.id", "bot.name", "tenant", "approver",
    "approver.id", "approver.name", "groups", "data", "timezone", "worker", "worker.command",
    "worker.model", "repositories", "repositories[0].slug", "repositories[0].token_file",
    "repositories[1].readable"])
def test_a_missing_key(error, key):
    assert error((key, GONE)) == f"{key} is missing"


@pytest.mark.parametrize("key", [
    "group", "app.secret", "bot.nmae", "approver.role", "worker.modle",
    "repositories[1].token", "limits.plan_days"])
def test_an_unknown_key(error, key):
    assert error((key, "x")) == f"{key} is not known"


@pytest.mark.parametrize("key, value, kind", [
    ("app", "cli_1", "an object"),
    ("app.id", 1, "text"),
    ("app.secret_file", ["/keys/app"], "text"),
    ("bot", None, "an object"),
    ("approver", ["ou_sam"], "an object"),
    ("approver.id", ["ou_sam"], "text"),
    ("tenant", True, "text"),
    ("groups", ["oc_team"], "an object"),
    ("groups.oc_team", 1, "text"),
    ("other_groups", "oc_support", "an object"),
    ("data", 1, "text"),
    ("timezone", None, "text"),
    ("worker.command", "sudo worker", "a list"),
    ("worker.command[1]", 1, "text"),
    ("worker.effort", None, "text"),
    ("repositories", {"slug": "example/web"}, "a list"),
    ("repositories[1]", "example/handbook", "an object"),
    ("repositories[0].slug", 1, "text"),
    ("repositories[0].token_file", {}, "text"),
    ("repositories[0].readable", "docs/", "a list"),
    ("repositories[0].editable", "services/web/", "a list"),
    ("repositories[0].checks", ["tests"], "an object"),
    ("repositories[0].checks.services/web/", "tests", "a list"),
    ("extensions", None, "text"),
    ("limits", [], "an object"),
])
def test_a_wrong_type(error, key, value, kind):
    assert error((key, value)) == f"{key} must be {kind}"


@pytest.mark.parametrize("part, name", [
    ('"tenant": "tenant_1"', "tenant"),
    ('"id": "ou_sam"', "id"),
    ('"oc_team": "Team"', "oc_team"),
    ('"editable": ["services/web/"]', "editable"),
    ('"services/web/": ["tests", "lint"]', "services/web/"),
])
def test_a_key_that_is_there_twice(tmp_path, part, name):
    path, text = tmp_path / "config.json", json.dumps(FULL)
    assert text.count(part) == 1
    path.write_text(text.replace(part, f"{part}, {part}"))
    with pytest.raises(ConfigError) as caught:
        load(path)
    assert str(caught.value) == f"{name} is there twice"


def test_the_file_is_one_object(read):
    with pytest.raises(ConfigError, match="^the file must be an object$"):
        read([FULL])


@pytest.mark.parametrize("key, value", [
    ("approver.id", ""), ("approver.id", " "), ("approver.name", ""), ("bot.id", ""),
    ("bot.name", ""), ("tenant", ""), ("groups", {}), ("groups.oc_team", ""),
    ("worker.command", []), ("worker.effort", ""), ("repositories[0].branch", "")])
def test_an_empty_value(error, key, value):
    assert error((key, value)) == f"{key} is empty"


def test_an_empty_chat_id(error):
    assert error(("groups", {"": "Team"})) == "a key in groups is empty"


@pytest.mark.parametrize("key, value, problem", [
    ("approver.id", "Sam", "approver.id must look like ou_..."),
    ("approver.id", "ou_", "approver.id must look like ou_..."),
    ("bot.id", "cli_1", "bot.id must look like ou_..."),
    ("groups", {"Team": "oc_team"}, "a key in groups must look like oc_..."),
    ("groups", {"oc_team ": "Team"}, "a key in groups must look like oc_..."),
    ("other_groups", {"oc_support": "Support"},
     "other_groups.oc_support must look like oc_..."),
])
def test_an_id_has_its_form(error, key, value, problem):
    assert error((key, value)) == problem


def test_an_optional_list_or_object_can_be_empty(read):
    config = read(changed(("other_groups", {}), ("limits", {}), ("repositories[1].editable", []),
                          ("repositories[1].checks", {})))
    assert config.other_groups == {}
    assert config.limits == Limits()
    assert config.repositories[1].editable == ()


def test_the_approver_and_the_bot_are_different_accounts(error):
    assert error(("approver.id", "ou_helper")) == "approver.id is the account of the bot"


@pytest.mark.parametrize("number", [0, -1, "5", True, None, float("inf"), float("nan")])
def test_a_limit_is_a_positive_number(error, number):
    assert error(("limits.plan_hours", number)) == "limits.plan_hours must be a positive number"


@pytest.mark.parametrize("name", ["Mars/Base", "Europe", "../Paris", "/etc/localtime"])
def test_an_unknown_time_zone(error, name):
    assert error(("timezone", name)) == "timezone is not a known time zone"


# paths

def test_a_path_can_start_with_the_home_folder(read, monkeypatch):
    monkeypatch.setenv("HOME", "/home/sam")
    config = read(changed(("app.secret_file", "~/keys/app"), ("data", "~/data"),
                          ("repositories[0].token_file", "~/keys/web"),
                          ("extensions", "~/more.py")))
    assert config.secret_file == Path("/home/sam/keys/app")
    assert config.data == Path("/home/sam/data")
    assert config.repositories[0].token_file == Path("/home/sam/keys/web")
    assert config.extensions == Path("/home/sam/more.py")
    assert config.raw["data"] == "~/data"


@pytest.mark.parametrize("key", ["app.secret_file", "data", "repositories[1].token_file",
                                 "extensions"])
@pytest.mark.parametrize("value", ["keys/app", "./app", "~no-such-user/app"])
def test_any_other_path_is_absolute(error, key, value):
    assert error((key, value)) == f"{key} must be an absolute path or start with ~"


@pytest.mark.parametrize("key", ["app.secret_file", "repositories[0].token_file"])
@pytest.mark.parametrize("value", ["s3cret", "~s3cret", " ", ["s3cret"], {"s3cret": "s3cret"}])
def test_a_key_in_place_of_the_path_to_its_file_is_not_repeated(error, key, value):
    text = error((key, value))
    assert text.startswith(key)
    assert "s3cret" not in text


@pytest.mark.parametrize("content", [None, b"", b'{"app": ', b"\xff\xfe"])
def test_a_file_that_cannot_be_read(tmp_path, content):
    path = tmp_path / "config.json"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ConfigError, match="^the file cannot be read: "):
        load(path)


def test_effort_is_a_word_that_the_launcher_takes(error, read):
    """The launcher refuses any other one, and everybody who asks would hear that."""
    assert error(("worker.effort", "meduim")) == "worker.effort must look like low, medium, high or xhigh"
    assert read(changed(("worker.effort", "xhigh"))).effort == "xhigh"


# repositories

@pytest.mark.parametrize("slug", [
    "web", "example/", "/web", "example/web/docs", "example/..", "example/.", "example/web?",
    "exämple/web", "example/wéb", "https://example.com/web"])
def test_a_slug_is_owner_and_name(error, slug):
    assert error(("repositories[0].slug", slug)) == "repositories[0].slug must look like owner/name"


def test_the_last_part_of_a_slug_is_there_once(error):
    assert error(("repositories[1].slug", "sam/web")) == \
        "repositories[1].slug has the same last part as another one"


@pytest.mark.parametrize("folder", ["services/web", "/services/web/", "services//web/", "/", "./",
                                    "services/../keys/", "../services/", "services/**/",
                                    "services/we?/"])
def test_an_editable_folder_is_written_in_one_way(error, folder):
    assert error(("repositories[0].editable[0]", folder)) == \
        "repositories[0].editable[0] must look like services/web/"
    assert error(("repositories[0].checks", {folder: ["tests"]})) == \
        "a key in repositories[0].checks must look like services/web/"


@pytest.mark.parametrize("place", ["/docs/", "./docs/", "docs//web/", "docs/../keys/", "../docs",
                                   "docs/..", ".", "/", "docs/*", "docs/?.md"])
def test_a_readable_place_that_no_file_can_be_in(error, place):
    assert error(("repositories[0].readable[0]", place)) == \
        "repositories[0].readable[0] must look like docs/ or README.md"


def test_folders_and_single_files_can_be_readable(read):
    places = ["docs", "docs/web/", "README.md", ".github/workflows/", "web/[id]/"]
    config = read(changed(("repositories[1].readable", places)))
    assert config.repositories[1].readable == tuple(places)


@pytest.mark.parametrize("readable", ["services/web/", "services/", "services"])
@pytest.mark.parametrize("checked", ["services/web/", "services/"])
def test_an_editable_folder_can_lie_below_what_is_readable_and_checked(read, readable, checked):
    config = read(changed(("repositories[0].readable", [readable]),
                          ("repositories[0].checks", {checked: ["tests"]})))
    assert config.repositories[0].editable == ("services/web/",)


@pytest.mark.parametrize("readable", ["docs/", "service", "services/web/api/", "services/web.md"])
def test_an_editable_folder_that_cannot_be_read(error, readable):
    assert error(("repositories[0].readable", [readable])) == \
        "repositories[0].editable[0] is not below a readable folder"


@pytest.mark.parametrize("checks", [{}, {"services/web/": []}, {"services/web/api/": ["tests"]}])
def test_an_editable_folder_without_a_named_check(error, checks):
    assert error(("repositories[0].checks", checks)) == \
        "repositories[0].checks names no check for editable[0]"


def test_checks_for_folders_around_and_in_an_editable_one(read):
    checks = {"services/": ["lint"], "services/web/": ["tests"], "services/web/db/": ["migrations"]}
    config = read(changed(("repositories[0].checks", checks)))
    assert config.repositories[0].checks == {folder: (name,) for folder, [name] in checks.items()}


@pytest.mark.parametrize("folder", ["service/web/db/", "services/web-old/", "docs/"])
def test_a_check_for_a_folder_where_nothing_can_be_edited(error, folder):
    checks = {"services/web/": ["tests"], folder: ["migrations"]}
    assert error(("repositories[0].checks", checks)) == \
        f"repositories[0].checks.{folder} neither holds an editable folder nor lies in one"
    assert error(("repositories[1].checks", {folder: ["tests"]})) == \
        f"repositories[1].checks.{folder} neither holds an editable folder nor lies in one"


@pytest.mark.parametrize("changes", [
    [("repositories[0].editable", GONE)],
    [("repositories[0].editable", [])],
    [("repositories[1].editable", ["guides/"]), ("repositories[1].checks", {"guides/": ["tests"]})],
    [("repositories", [])],
])
def test_exactly_one_repository_can_be_edited(error, changes):
    assert error(*changes) == "repositories must have exactly one with editable"


# the parts of one installation

PARTS = """
class Restart:
    name = "restart_service"
    about = "Restarts the web service."

def look(argument):
    return f"looked at {argument}"

def build(config, store):
    return {"operations": [Restart()], "looks": {"port": ("Open?", look)}, "search_team": None}
"""


@pytest.fixture
def extend(tmp_path):
    def extend(code, raw=None, store=None) -> Extensions:
        path = tmp_path / "extensions.py"
        path.write_text(code)
        return load_extensions(path, raw, store)
    return extend


def test_without_a_file_there_are_no_extensions():
    assert load_extensions(None, FULL, None) == Extensions([], {}, None)


def test_the_file_adds_its_parts(extend):
    found = extend(PARTS)
    assert [operation.name for operation in found.operations] == ["restart_service"]
    description, look = found.looks["port"]
    assert description == "Open?"
    assert look("8080") == "looked at 8080"
    assert found.search_team is None


def test_build_gets_the_configuration_and_the_store(extend):
    store = object()
    found = extend("def build(*given):\n"
                   "    return {'operations': [], 'looks': {}, 'search_team': lambda _: given}",
                   FULL, store)
    assert found.search_team("") == (FULL, store)


def test_the_file_can_hold_a_dataclass(extend):
    assert extend("from __future__ import annotations\n"
                  "from dataclasses import dataclass\n"
                  "@dataclass\n"
                  "class Service:\n"
                  "    name: str\n" + PARTS).looks


@pytest.mark.parametrize("old, new, problem", [
    ("def build(", "def make(", " is missing"),
    ("def build(", "build = 1\ndef make(", " is missing"),
    ("return {", "{", " must be an object"),
    ('"operations": [Restart()], ', "", ".operations is missing"),
    (', "search_team": None', "", ".search_team is missing"),
    ('"search_team"', '"search_team": None, "search"', ".search is not known"),
    ("[Restart()]", "Restart()", ".operations must be a list"),
    ("[Restart()]", "[Restart(), Restart()]", ".operations has restart_service twice"),
    ("[Restart()]", "[Restart(), look]", ".operations[1].name is missing"),
    ('"restart_service"', "7", ".operations[0].name must be text"),
    ('"restart_service"', '" "', ".operations[0].name is empty"),
    ("    about", "    text", ".operations.restart_service.about is missing"),
    ('"Restarts the web service."', "None", ".operations.restart_service.about must be text"),
    ('"Restarts the web service."', '""', ".operations.restart_service.about is empty"),
    ('{"port": ("Open?", look)}', "[look]", ".looks must be an object"),
    ('("Open?", look)', "look", ".looks.port must be a description and a function"),
    ('("Open?", look)', "(look, look)", ".looks.port must be a description and a function"),
    ('("Open?", look)', '("Open?", "x")', ".looks.port must be a description and a function"),
    ('("Open?", look)', '("Open?",)', ".looks.port must be a description and a function"),
    ("None}", '"notes"}', ".search_team must be a function or None"),
])
def test_parts_that_do_not_fit(extend, old, new, problem):
    assert PARTS.count(old) == 1
    with pytest.raises(ConfigError) as caught:
        extend(PARTS.replace(old, new))
    assert str(caught.value) == f"extensions.build{problem}"


@pytest.mark.parametrize("name", ["none.py", "extensions.txt", "folder.py"])
def test_the_extensions_are_a_python_file(tmp_path, name):
    (tmp_path / "extensions.txt").write_text(PARTS)
    (tmp_path / "folder.py").mkdir()
    with pytest.raises(ConfigError, match="^extensions is not a Python file$"):
        load_extensions(tmp_path / name, FULL, None)


def test_the_examples_of_the_readme_load(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    text = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    for name, language in [("config.json", "json"), ("extensions.py", "python")]:
        [example] = re.findall(rf"^```{language}\n(.*?)^```$", text, re.M | re.S)
        (tmp_path / name).write_text(example)
    config = load(tmp_path / "config.json")
    assert config.raw.keys() == FULL.keys()
    assert config.limits == Limits()
    found = load_extensions(tmp_path / "extensions.py", config.raw, None)
    assert [operation.about for operation in found.operations] == [
        "Restarts a service that is running. service: one of web, worker."]
    _, look = found.looks["service"]
    assert look("web; reboot") == "There is no such service. Known: web, worker"

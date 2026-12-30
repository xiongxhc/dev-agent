"""The configuration file of the chat service, and the file with the parts of one installation."""

import json
import math
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, fields
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zoneinfo import ZoneInfo

from devagent.operate.launcher import EFFORTS


class ConfigError(Exception):
    """The text names the key and never repeats a value of the file: someone may have written a
    secret where the path to its file belongs."""


@dataclass(frozen=True)
class Person:
    id: str                                # account ID as this app sees it
    name: str


@dataclass(frozen=True)
class Repository:
    slug: str                              # owner/name
    branch: str
    token_file: Path
    readable: tuple[str, ...]              # folders and single files
    editable: tuple[str, ...]              # folders with a / at the end, in one repository only
    checks: dict[str, tuple[str, ...]]     # folder -> names of the checks its changes have to pass


@dataclass(frozen=True)
class Limits:
    plan_hours: float = 24                 # how long a plan can be approved
    wait_days: float = 7                   # how long a plan waits for an answer
    check_minutes: float = 30              # how long a pull request waits for its checks
    keep_days: float = 30                  # how long messages are kept
    turns_per_task: float = 20
    turns_per_day: float = 60
    follow_up_minutes: float = 5           # how long after an answer no mention is needed
    pause_seconds: float = 10              # how long someone writes nothing before the bot reads it


@dataclass(frozen=True)
class Config:
    app_id: str
    secret_file: Path
    bot: Person
    tenant: str
    approver: Person
    groups: dict[str, str]                 # chat ID -> name
    other_groups: dict[str, str]           # name -> chat ID, the bot can only write there
    data: Path                             # folder
    timezone: ZoneInfo
    worker_command: tuple[str, ...]
    model: str
    effort: str
    repositories: tuple[Repository, ...]
    extensions: Path | None
    limits: Limits
    raw: dict                              # the whole file, for the extensions


def _typed(kind: type, value, key: str):
    if not isinstance(value, kind):
        names = {str: "text", list: "a list", dict: "an object"}
        raise ConfigError(f"{key} must be {names[kind]}")
    return value


def _text(value, key: str) -> str:
    if not _typed(str, value, key).strip():
        raise ConfigError(f"{key} is empty")
    return value


def _like(pattern: str, example: str) -> Callable[..., str]:
    def read(value, key: str) -> str:
        if not re.fullmatch(pattern, _text(value, key)):
            raise ConfigError(f"{key} must look like {example}")
        return value
    return read


def _path(value, key: str) -> Path:
    path = Path(os.path.expanduser(_text(value, key)))
    if not path.is_absolute():
        raise ConfigError(f"{key} must be an absolute path or start with ~")
    return path


def _timezone(value, key: str) -> ZoneInfo:
    try:
        return ZoneInfo(_text(value, key))
    except (KeyError, ValueError, OSError):        # OSError: the name of a folder with time zones
        raise ConfigError(f"{key} is not a known time zone") from None


def _positive(value, key: str) -> float:
    if type(value) not in (int, float) or not 0 < value < math.inf:
        raise ConfigError(f"{key} must be a positive number")
    return value


# owner/name on GitHub. It becomes a part of addresses, so nothing in it may lead to another one.
REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.\.?$)[A-Za-z0-9._-]+"

# What the file holds. A function reads one value and [x] is a list of x. {f: x} with a function f
# is an object with any keys that f accepts. A pair is optional, its second part is the default.
_ACCOUNT = _like(r"ou_[A-Za-z0-9_-]+", "ou_...")
_CHAT = _like(r"oc_[A-Za-z0-9_-]+", "oc_...")
_PERSON = {"id": _ACCOUNT, "name": _text}
_EFFORT = _like("|".join(EFFORTS), "low, medium, high or xhigh")
_FOLDER = _like(r"((?!\.\.?/)[^/*?]+/)+", "services/web/")
_FILE = {
    "app": {"id": _text, "secret_file": _path},
    "bot": _PERSON,
    "tenant": _text,
    "approver": _PERSON,
    "groups": {_CHAT: _text},
    "other_groups": ({_text: _CHAT}, {}),
    "data": _path,
    "timezone": _timezone,
    "worker": {"command": [_text], "model": _text, "effort": (_EFFORT, "medium")},
    "repositories": [{
        "slug": _like(REPOSITORY, "owner/name"),
        "branch": (_text, "main"),
        "token_file": _path,
        "readable": [_like(r"((?!\.\.?(/|$))[^/*?]+(/|$))+", "docs/ or README.md")],
        "editable": ([_FOLDER], ()),
        "checks": ({_FOLDER: [_text]}, {}),
    }],
    "extensions": (_path, None),
    "limits": ({limit.name: (_positive, limit.default) for limit in fields(Limits)}, {}),
}


def _read(shape, value, key: str):
    """The value in this shape, checked and converted."""
    if callable(shape):
        return shape(value, key)
    if isinstance(shape, list):
        return tuple(_read(shape[0], item, f"{key}[{i}]")
                     for i, item in enumerate(_typed(list, value, key)))
    _typed(dict, value, key or "the file")
    inside = f"{key}." if key else ""
    first, part = next(iter(shape.items()))
    if callable(first):
        return {first(name, f"a key in {key}"): _read(part, item, inside + name)
                for name, item in value.items()}
    for name in value:
        if name not in shape:
            raise ConfigError(f"{inside}{name} is not known")
    found = {}
    for name, part in shape.items():
        part, *default = part if isinstance(part, tuple) else (part,)
        if name in value:
            found[name] = _read(part, value[name], inside + name)
        elif default:
            found[name] = default[0]
        else:
            raise ConfigError(f"{inside}{name} is missing")
    return found


def _once(pairs: list[tuple[str, object]]) -> dict:
    """An object of the file. Of two equal keys the last one would win without a word."""
    found = {}
    for name, value in pairs:
        if name in found:
            raise ConfigError(f"{name} is there twice")
        found[name] = value
    return found


def load(path) -> Config:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_once)
    except (OSError, ValueError) as error:
        raise ConfigError(f"the file cannot be read: {error}") from None
    found = _read(_FILE, raw, "")
    app, worker = found["app"], found["worker"]
    config = Config(
        app_id=app["id"], secret_file=app["secret_file"], bot=Person(**found["bot"]),
        tenant=found["tenant"], approver=Person(**found["approver"]), groups=found["groups"],
        other_groups=found["other_groups"], data=found["data"], timezone=found["timezone"],
        worker_command=worker["command"], model=worker["model"], effort=worker["effort"],
        repositories=tuple(Repository(**each) for each in found["repositories"]),
        extensions=found["extensions"], limits=Limits(**found["limits"]), raw=raw)
    _check(config)
    return config


def _check(config: Config) -> None:
    """The rules that are not about the form of a single value."""
    for key, part in (("groups", config.groups), ("worker.command", config.worker_command)):
        if not part:
            raise ConfigError(f"{key} is empty")
    if config.approver.id == config.bot.id:
        raise ConfigError("approver.id is the account of the bot")
    if sum(bool(repository.editable) for repository in config.repositories) != 1:
        raise ConfigError("repositories must have exactly one with editable")
    names = [repository.slug.partition("/")[2] for repository in config.repositories]
    for i, repository in enumerate(config.repositories):
        key = f"repositories[{i}]"
        if names[i] in names[:i]:          # the worker gets a folder with this name
            raise ConfigError(f"{key}.slug has the same last part as another one")
        for checked in repository.checks:
            if not any(folder.startswith(checked) or checked.startswith(folder)
                       for folder in repository.editable):
                raise ConfigError(f"{key}.checks.{checked} neither holds an editable folder "
                                  "nor lies in one")
        readable = tuple(place.rstrip("/") + "/" for place in repository.readable)
        for j, folder in enumerate(repository.editable):
            if not folder.startswith(readable):
                raise ConfigError(f"{key}.editable[{j}] is not below a readable folder")
            if not any(checks and folder.startswith(above)
                       for above, checks in repository.checks.items()):
                raise ConfigError(f"{key}.checks names no check for editable[{j}]")


@dataclass(frozen=True)
class Extensions:
    """What one installation adds to the service."""
    operations: list
    looks: dict                            # name -> (description, function of one string)
    search_team: Callable[[str], str] | None


def _member(operation, member: str, key: str) -> str:
    if not hasattr(operation, member):
        raise ConfigError(f"{key}.{member} is missing")
    return _text(getattr(operation, member), f"{key}.{member}")


def _operations(value, key: str) -> list:
    names = []
    for i, operation in enumerate(_typed(list, value, key)):
        name = _member(operation, "name", f"{key}[{i}]")
        _member(operation, "about", f"{key}.{name}")
        if name in names:
            raise ConfigError(f"{key} has {name} twice")
        names.append(name)
    return value


def _look(value, key: str) -> tuple:
    if not (isinstance(value, tuple) and len(value) == 2
            and isinstance(value[0], str) and callable(value[1])):
        raise ConfigError(f"{key} must be a description and a function")
    return value


def _search(value, key: str) -> Callable[[str], str] | None:
    if not (value is None or callable(value)):
        raise ConfigError(f"{key} must be a function or None")
    return value


_PARTS = {"operations": _operations, "looks": {_text: _look}, "search_team": _search}


def load_extensions(path: Path | None, raw: dict, store) -> Extensions:
    """Runs the file, which is the operator's own code. An error inside it is raised as it is."""
    if path is None:
        return Extensions([], {}, None)
    spec = spec_from_file_location("devagent_operate_extensions", path)
    if spec is None or not path.is_file():
        raise ConfigError("extensions is not a Python file")
    module = sys.modules[spec.name] = module_from_spec(spec)       # where a dataclass looks for it
    spec.loader.exec_module(module)
    if not callable(getattr(module, "build", None)):
        raise ConfigError("extensions.build is missing")
    return Extensions(**_read(_PARTS, module.build(raw, store), "extensions.build"))

"""The chat service on the command line: starts it, checks what it needs, reads and changes its task list."""

import argparse
import fcntl
import logging
import os
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from devagent.operate.config import Config, ConfigError, Extensions, Repository, load, load_extensions
from devagent.operate.feishu import Feishu, FeishuError
from devagent.operate.github import GitHub
from devagent.operate.lanes import failure, threads
from devagent.operate.operations import (Failed, MergePullRequest, MessageGroup, OpenPullRequest, Operation, Waiting,
                                         WaitForAnswer)
from devagent.operate.outbox import Outbox
from devagent.operate.records import STATES
from devagent.operate.service import Service
from devagent.operate.store import Store
from devagent.operate.tasklist import parse_filter, render
from devagent.operate.worker import Worker, WorkerError

_FIELDS = ("what", "topic", "who", "state", "next")
_MEMBERS = ("name", "about", "approval", "words", "stage", "limit", "files", "describe", "check", "before", "run",
            "verify", "undo")


def _tasks(args, config: Config, store: Store) -> None:
    words = " ".join(args.filter)
    chosen = parse_filter(f"tasks {words}")
    if chosen is None:
        raise ValueError(f"not a filter: {words}")
    plans = {plan.task: plan.name for plan in store.plans("proposed")}
    found = [replace(task, what=f"{task.what} (private)") if task.private else task
             for task in store.tasks(private=True, **chosen)]
    print(render(found, plans) or "No tasks")


def _add(args, config: Config, store: Store) -> None:
    if not args.text.strip():
        raise ValueError("a task needs a text")
    approver = config.approver
    print(store.add_task(args.text, who=args.who or approver.name, asked_by=approver.id,
                         chat_id="", message_id="", by=approver.id, topic=args.topic,
                         state=args.state, private=args.private).number)


def _change(args, config: Config, store: Store) -> None:
    given = {name: getattr(args, name) for name in _FIELDS if getattr(args, name) is not None}
    if "what" in given and not args.what.strip():
        raise ValueError("a task needs a text")
    store.change_task(args.number, by=config.approver.id, **given)


def registry(config: Config, store: Store, outbox: Outbox, sources: list,
             extensions: Extensions) -> dict[str, Operation]:
    """Every operation by its name. One of the extensions never takes the place of another without a word, and one
    that lacks something would only show it after a live change."""
    repository, github = next(source for source in sources if source[0].editable)
    pull_request = OpenPullRequest(github, repository.editable, repository.checks)
    pull_request.limit = config.limits.check_minutes * 60
    found = {}
    for operation in (WaitForAnswer(store, config.limits.wait_days), MessageGroup(outbox.post, config.other_groups),
                      pull_request, MergePullRequest(github, repository.checks), *extensions.operations):
        for member in _MEMBERS:
            if not hasattr(operation, member):
                raise ConfigError(f"extensions: {operation.name} has no {member}")
            if member in ("words", "files") and isinstance(getattr(operation, member), str):
                # ("restart") is a text, and every message has one of its letters
                raise ConfigError(f"extensions: {operation.name}.{member} must be a list")
        if operation.name in found:
            raise ConfigError(f"extensions: there are two operations with the name {operation.name}")
        for other in found.values():       # "restart web" would be an order for either of them
            if same := {word.casefold() for word in operation.words} & {word.casefold() for word in other.words}:
                raise ConfigError(f"extensions: {other.name} and {operation.name} both have the word {min(same)}")
        found[operation.name] = operation
    return found


def _key(path: Path, name: str) -> str:
    """The key in a file. What is wrong with it names the place in the configuration."""
    try:
        mode, key = path.stat().st_mode, path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        raise ConfigError(f"{name} cannot be read") from None
    if mode & 0o077:
        raise ConfigError(f"{name} can be read by others, its mode must be 600")
    if not key:
        raise ConfigError(f"{name} is empty")
    return key


def _github(i: int, repository: Repository) -> GitHub:
    try:
        return GitHub(repository.slug, repository.token_file, branch=repository.branch)
    except (ValueError, OSError) as error:
        raise ConfigError(f"repositories[{i}]: {getattr(error, 'strerror', None) or error}") from None


def _heads(config: Config) -> list[str]:
    """What GitHub says against each repository: its name, its branch, the key, the network. `serve` does not ask,
    because an outage there is no reason to stay away."""
    problems = []
    for i, repository in enumerate(config.repositories):
        try:
            _github(i, repository).head()
        except (Failed, Waiting) as error:
            problems.append(f"The repository {repository.slug}, branch {repository.branch}: {error}")
    return problems


class _Outage(str):
    """A problem that is over as soon as the chat can be told of it: Feishu gave no answer, so there is no code."""


def _refused(error: FeishuError, what: str = "") -> str:
    return (str if error.code else _Outage)(f"{what}{error}")


def _outside(config: Config, feishu: Feishu) -> list[str]:
    """What Feishu says against starting. With a wrong tenant every message would be dropped without a word."""
    try:
        feishu.verify()
        tenants = {chat.id: chat.tenant for chat in feishu.chats()}
    except FeishuError as error:
        return [_refused(error)]
    problems = [f"tenant is not the one of the group {name}" for chat_id, name in config.groups.items()
                if tenants.get(chat_id, "") not in ("", config.tenant)]
    for chat_id, name in config.groups.items():        # without the right to read, only mentions would arrive
        try:
            feishu.since(chat_id, time.time() - 60)
        except FeishuError as error:
            problems.append(_refused(error, f"The group {name} cannot be read. "))
    return problems


def _prepare(config: Config, store: Store, worker: Worker, submit=None) -> tuple[Service | None, list[str]]:
    """The service, and what speaks against starting it. Only without anything in the list it is safe."""
    try:
        secret = _key(config.secret_file, "app.secret_file")
        for i, repository in enumerate(config.repositories):
            _key(repository.token_file, f"repositories[{i}].token_file")
        feishu = Feishu(config.app_id, secret, bot=config.bot.id, tenant=config.tenant)
        sources = [(each, _github(i, each)) for i, each in enumerate(config.repositories)]
        outbox = Outbox(feishu, store, bot=config.bot, approver=config.approver)
        extensions = load_extensions(config.extensions, config.raw, store)
        operations = registry(config, store, outbox, sources, extensions)
    except ConfigError as error:
        return None, [str(error)]
    service = Service(config, store, feishu, worker, outbox, operations, sources, extensions, submit=submit)
    return service, [*worker.check(), *_outside(config, feishu)]


def _behind(config: Config, service: Service) -> list[str]:
    """Who and what the IDs in the settings are. A wrong one gives somebody else the say or reads another group, and
    nothing else shows it. It is no problem that keeps the service from starting: people rename groups."""
    feishu, approver, said, members, wrong = service.feishu, config.approver, [], {}, " Is that the right one?"
    try:
        chats = {chat.id: chat.name for chat in feishu.chats()}
    except FeishuError:
        return []                          # it is among the problems
    for chat_id, name in config.groups.items():
        if chat_id not in chats:
            said.append(f"The bot is not in the group {chat_id}, named {name!r} in the settings.")
            continue
        said.append(f"Group {chat_id} is {chats[chat_id]!r}, named {name!r} in the settings."
                    + wrong * (chats[chat_id] != name))
        members |= (found := feishu.names(chat_id))
        if not found:
            said.append(f"The members of {name!r} cannot be read, the app needs the right im:chat.members:read.")
    if members:
        there = members.get(approver.id)
        said.append(f"The approver {approver.id} is {f'{there!r} there' if there else 'in none of the groups'}."
                    + f" The settings say {approver.name!r}.{wrong}" * (there != approver.name))
    if not service.store.get("private_chat"):
        said.append("The approver has not written to the bot in private yet. Please do that once, for example `tasks`: "
                    "problems are told there.")
    return said


def _tell(service: Service, problems: list[str]) -> None:
    """Says in the private chat why nothing starts, each problem once a day."""
    today, chat_id = datetime.now(service.config.timezone).date(), service.store.get("private_chat")
    for problem in problems if chat_id else ():
        if isinstance(problem, _Outage):
            continue
        service.outbox.post(chat_id, f"I cannot start. {problem}", key=f"refused:{today}:{problem}")


def _worker(config: Config) -> Worker:
    return Worker(config.worker_command, model=config.model, effort=config.effort)


def _check(args, config: Config, store: Store) -> int:
    with closing(store):
        service, problems = _prepare(config, store, _worker(config))
        if service and (wrong := service.feishu.clock()):
            problems.append(wrong)
        behind = _behind(config, service) if service else []
        problems += _heads(config) if service else []
    print("\n".join([*behind, *(problems or ["Nothing speaks against starting."])]))
    return 1 if problems else 0


def _serve(args, config: Config, store: Store) -> int:
    os.environ["TZ"] = config.timezone.key             # also for every program that this one starts
    time.tzset()
    lock = open(config.data / "serve.lock", "w")       # held until the process ends, in whatever way
    service, problems = None, []
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker = _worker(config)
        worker.stop()                      # a turn that the last process left behind
        service, problems = _prepare(config, store, worker, threads())
    except BlockingIOError:
        problems = ["Another process already serves this data folder."]
    except WorkerError as error:
        problems = [str(error)]
    if problems:
        print("\n".join(problems), flush=True)
        if service:
            failure(lambda: _tell(service, problems), "The private chat")
        store.close()
        return 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if wrong := service.feishu.clock():    # a bot that stays silent for it would be worse
        logging.warning("%s", wrong)
    service.run()
    logging.error("%s", service.failed)
    return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m devagent.operate", description=__doc__)
    parser.add_argument("--config", required=True, metavar="FILE", help="the configuration file")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the service, if nothing speaks against it")
    serve.set_defaults(run=_serve)
    check = commands.add_parser("check", help="print what speaks against starting the service")
    check.set_defaults(run=_check)

    tasks = commands.add_parser("tasks", help="print the task list, private tasks included")
    tasks.add_argument("filter", nargs="*", help="a state or one or two words, as in the chat")
    tasks.set_defaults(run=_tasks)

    task = commands.add_parser("task", help="add or change a task")
    actions = task.add_subparsers(dest="action", required=True)
    states = f"one of: {', '.join(STATES)}"

    add = actions.add_parser("add", help="add a task and print its number")
    add.add_argument("text")
    add.add_argument("--topic", default="")
    add.add_argument("--who", help="the approver if left out")
    add.add_argument("--state", default="planned", help=states)
    add.add_argument("--private", action="store_true", help="keep it out of every group")
    add.set_defaults(run=_add)

    change = actions.add_parser("change", help="change what is given and nothing else")
    change.add_argument("number", type=int)
    for name in _FIELDS:
        change.add_argument(f"--{name}", help=states if name == "state" else None)
    change.set_defaults(run=_change)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    small = args.run not in (_serve, _check)
    try:
        config = load(args.config)
        config.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The service saves on the listener's thread, and Feishu waits only 3 seconds for it.
        store = Store(config.data / "operate.db", wait=5 if small else 1)
        if small:
            with closing(store):
                args.run(args, config, store)
            return 0
    except (ConfigError, ValueError, OSError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return args.run(args, config, store)   # an error in the extensions file keeps its traceback


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)                         # the lanes can still be at work, the next process goes on from there

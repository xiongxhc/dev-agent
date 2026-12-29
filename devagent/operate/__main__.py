"""The chat service on the command line: reads and changes its task list."""

import argparse
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace

from devagent.operate.config import Config, ConfigError, load
from devagent.operate.records import STATES
from devagent.operate.store import Store
from devagent.operate.tasklist import parse_filter, render

_FIELDS = ("what", "topic", "who", "state", "next")
_OPEN = ("proposed", "approved", "running", "waiting")         # a plan that can still do something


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
    if args.state == "done":
        for plan in [plan for state in _OPEN for plan in store.plans(state)]:
            if plan.task == args.number:
                raise ValueError(f"task {plan.task} has the open plan {plan.name}, it is "
                                 f"{plan.state}. --state dropped takes it back")
    store.change_task(args.number, by=config.approver.id, **given)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m devagent.operate", description=__doc__)
    parser.add_argument("--config", required=True, metavar="FILE", help="the configuration file")
    commands = parser.add_subparsers(dest="command", required=True)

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
    try:
        config = load(args.config)
        config.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(Store(config.data / "operate.db")) as store:
            args.run(args, config, store)
    except (ConfigError, ValueError, OSError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

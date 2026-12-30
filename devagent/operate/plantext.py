"""What people read of a plan: what it does, its changes, how it ended."""

import difflib
import re
from collections.abc import Iterable

from .operations import Operation
from .outbox import key_in, size
from .records import Plan, Task

_NO_BREAK = "\\ No newline at end of file"
_LINES, _DIFF = 60, 10_000                 # lines and size of a diff. A longer one is a file.
_REASON = 300                              # signs of how a stuck plan ended, in the next one's message


# Printable for Python, but nobody sees them: fillers and what only changes the look of another sign.
_HIDDEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
                     "\U000e0100-\U000e01ef]")


_BLANKS = re.compile(r"[ \t]{20,}")


def plain_lines(text: str) -> str:
    return "\n".join(map(plain, text.splitlines()))


def _seen(text: str) -> str:
    """The text with every sign written out that cannot be seen, such as one that turns the direction of
    the text: what is approved is what people read."""
    return "".join(sign if (sign.isprintable() or sign == "\t") and not _HIDDEN.match(sign)
                   else sign.encode("unicode_escape").decode() for sign in text)


def _line(text: str) -> str:
    """The text as one line. A title or a note with a line break could look like more of the plan."""
    return _seen(" ".join(text.split()))


def plain(text: str) -> str:
    """One line that Markdown shows exactly as it is stored: a link with its address, `__main__.py` with
    its underscores. An account ID stays whole, it becomes a name later."""
    text = re.sub(r"(?<!\bou)_|[\\`*\[\]<>~&]", r"\\\g<0>", _line(text))
    return re.sub(r"^(\d*)([-+#=.)])", r"\1\\\2", text)


def _visible(text: str) -> list[str]:
    """The lines of a file, with a note as Git has it when the last one has no line break."""
    lines = [_seen(line) for line in text.removesuffix("\n").split("\n")] if text else []
    return lines + [_NO_BREAK] * (bool(text) and not text.endswith("\n"))


def _diff(path: str, before: bytes | None, after: str) -> tuple[str, list[str]]:
    """The file with the number of its changed lines, and the changes."""
    old = (before or b"").decode(errors="backslashreplace")
    names = "/dev/null" if before is None else f"a/{path}", f"b/{path}"
    lines = list(difflib.unified_diff(_visible(old), _visible(after), *names, lineterm=""))
    lines = lines or [f"--- {names[0]}", f"+++ {names[1]}"]     # a new file that is empty
    # A long run of blanks would push what comes after it out of sight.
    lines = [_BLANKS.sub(lambda run: f"<{len(run[0])} blanks>", line) if line[0] in "+-" else line for line in lines]
    signs = [line[0] for line in lines[2:] if line[1:] != _NO_BREAK]
    return f"{plain(path)} (+{signs.count('+')} -{signs.count('-')})", lines


def _code(diff: str) -> str:
    """The diff as a block that nothing in it can end."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", diff)), default=0))
    return f"{fence}diff\n{diff}\n{fence}"


def _still_open(outcome: str) -> str:
    """How a stuck plan ended, for the message of the next one. A long reason or one that holds a key
    would keep every new plan of the task from being shown."""
    parts = []
    for part in re.split(r"\n(?=Undone: |Still open: |Nothing )", outcome):
        kind = key_in(part)
        parts.append(f"(left out, something in it looks like {kind})" if kind else
                     plain_lines(part[:_REASON] + " ..." * (len(part) > _REASON)))
    return "\n".join(parts)


def numbered(lines: Iterable[str]) -> str:
    """What the operations do, one line for each."""
    return "\n".join(f"{number}. {plain(line)}" for number, line in enumerate(lines, start=1))


def asked_by(plan: Plan, task: Task) -> str:
    """Who wanted it first, and whose message led to this plan when that was somebody else: an answer, or a wish of
    their own. The rights are always those of the second one."""
    return f"asked by {task.asked_by}" + f", after a message of {plan.asked_by}" * (plan.asked_by != task.asked_by)


def describe(plan: Plan, task: Task, before: dict[str, bytes], registry: dict[str, Operation]) -> tuple[str, str]:
    """What the plan does, and its changes."""
    lines = [registry[item["name"]].describe(plan, item["args"]) for item in plan.operations]
    text = [f"Plan {plan.name}, {asked_by(plan, task)}: {plain(task.what)}",
            numbered(lines)]
    changes = [_diff(path, before.get(path), after) for path, after in plan.files.items()]
    if changes:
        text.append(f"Files: {', '.join(name for name, _ in changes)}")
    return "\n\n".join(text), "\n".join(line for _, lines in changes for line in lines)


def proposal(plan: Plan, text: str, diff: str, notes: str, old: list[str], stuck: dict[str, str],
             hours: float) -> tuple[str, str]:
    """The message that asks for approval, and the changes when they need a file of their own.
    `stuck` holds how each plan ended that could not be taken back."""
    long = diff.count("\n") >= _LINES or size(diff) > _DIFF
    parts = [f"Plan {name} is stuck:\n{_still_open(outcome)}" for name, outcome in stuck.items()]
    parts.append(text)
    parts += [f"Replaces plan {name}, which is taken back." for name in old]
    if notes:
        parts.append(f"Second check: {notes}")
    parts.append(f"To approve within {hours:g} hours: approve {plan.name}")
    if diff:
        parts.append(f"The changes are in the file {plan.name}.diff" if long else _code(diff))
    return "\n\n".join(parts), diff if long else ""

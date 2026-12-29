"""The task list as text, and the messages that ask for it."""

import re
import unicodedata

from devagent.operate.records import STATES, Task

# Least width of what, who and state, so the columns stay in place while tasks come and go.
_COLUMNS = (30, 12, 17)

_STATE_WORDS = {**{state: state for state in STATES}, "计划": "planned", "进行中": "working",
                "待批准": "needs approval", "等待": "waiting", "完成": "done"}
# A word ends in a letter or a digit: "tasks waiting?" is a question for the model, not a filter.
_FILTER = re.compile(r"(?:tasks|task\s+list|任务|任务列表)(?:\s+(\S*\w(?:\s+\S*\w)?))?", re.IGNORECASE)


def _line(text: str) -> str:
    """One line. In a terminal a control character could delete the line of another task."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).split())


def _width(text: str) -> int:
    """Columns on the screen: a wide character takes two."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def render(tasks: list[Task], plans: dict[int, str]) -> str:
    """The list in groups by topic. `plans` gives the plan to show in place of a next step."""
    groups: dict[str, list[list[str]]] = {}
    for task in tasks:
        last = f"plan {plans[task.number]}" if task.number in plans else task.next
        groups.setdefault(_line(task.topic) or "Other", []).append(
            [str(task.number), *map(_line, (task.what, task.who, task.state, last))])
    rows = [row for group in groups.values() for row in group]
    digits = max([len(row[0]) for row in rows], default=0)
    widths = [max([least] + [_width(row[column]) + 3 for row in rows])
              for column, least in enumerate(_COLUMNS, start=1)]
    lines = []
    for topic in sorted(groups, key=lambda name: name == "Other"):     # the others keep their order
        lines.append(topic)
        for number, *cells, last in groups[topic]:
            padded = [cell + " " * (width - _width(cell)) for cell, width in zip(cells, widths)]
            lines.append(f"  {number:>{digits}}  {''.join(padded)}{last}".rstrip())
    return "\n".join(lines)


def parse_filter(text: str) -> dict | None:
    """What a whole message asks of the list, as arguments for `Store.tasks`. `{}` is the open list,
    None is a message that does not ask for it."""
    match = _FILTER.fullmatch(text.strip())
    if match is None:
        return None
    words = _line(match[1] or "open").removeprefix("@")        # a mention names a person
    if words.lower() == "open":
        return {}
    state = _STATE_WORDS.get(words.lower())
    return {"state": state} if state else {"word": words}

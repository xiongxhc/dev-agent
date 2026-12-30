"""Commands in the chat, and whether an approval counts."""

import re
import unicodedata
from dataclasses import dataclass

from .records import Message, Plan, plan_digest

_KINDS = {"approve": "approve", "批准": "approve", "同意": "approve",
          "reject": "reject", "拒绝": "reject", "不同意": "reject",
          "stop": "stop", "停止": "stop", "停": "stop",
          "resume": "resume", "继续": "resume"}
_COMMAND = rf"({'|'.join(_KINDS)})(?:\s*([0-9]{{1,6}}[a-z]?))?"


@dataclass(frozen=True)
class Command:
    kind: str                              # approve, reject, stop, resume
    name: str | None                       # 7a for a plan, 7 for a task, None when left out


def says(pattern: str, text: str) -> re.Match | None:
    """Matches when this is the whole message. Case, full-width characters and a final . or ! make
    no difference. A ? does, it turns a command into a question."""
    text = unicodedata.normalize("NFKC", text).lower().strip()
    return re.fullmatch(rf"(?:{pattern})(?:\s*(?:[.。]|!+))?", text)


def parse_command(text: str) -> Command | None:
    found = says(_COMMAND, text)
    return Command(_KINDS[found[1]], found[2]) if found else None


def looks_like_a_plan(text: str) -> bool:
    """Whether words of the model could pass for the message of a plan: a line begins as only that one does, they
    say how a plan is approved, or name one at the start of a line and ask for approval. The approver could read
    them and approve something else."""
    words = re.sub(r"[^\w\s]|_", "", unicodedata.normalize("NFKC", text)).lower()
    name = r"[0-9]{1,6}\s*[a-z](?![a-z0-9])"
    approve = "|".join(word for word, kind in _KINDS.items() if kind == "approve")
    begins = rf"^\s*plan\s*{name}"
    return bool(re.search(rf"{begins}\s+asked\s+by\b|(?:{approve})\s*{name}", words, re.M)
                or re.search(begins, words, re.M) and re.search(rf"(?<![a-z])(?:{approve})(?![a-z])", words))


def refusal(command: Command, message: Message, plan: Plan | None, *, approver: str, now: float,
            shown: float | None, hours: float = 24) -> str | None:
    """Why this approval or rejection does not count, None when it does.

    `plan` is the one that the quoted message shows, or if it shows none, the one that the command
    names. Looked up by name first, `approve 8a` in reply to plan 7a would count for 8a.
    `shown` is when the plan's message went out, None when it did not. A message can be read long
    after it was written, so an approval by name counts only when the plan was there before it. A
    reply always comes after what it quotes, and a rejection starts nothing.
    """
    if message.sender != approver:         # first, so that nobody else learns which plans exist
        return f"Only {approver} can {command.kind} a plan."       # the account becomes a name on its way out
    if message.edited:
        return f"An edited message cannot {command.kind} a plan, send it again as a new one."
    quoted = plan is not None and message.parent is not None and message.parent == plan.message_id
    if command.name is None and not quoted:
        return f"Say which plan: write its name after {command.kind}, or reply to the plan itself."
    if quoted and command.name not in (None, plan.name):
        return f"Your message quotes plan {plan.name} but names {command.name}."
    if plan is None or command.name not in (None, plan.name):
        return f"There is no plan {command.name}."
    if plan.state == "replaced":
        return f"Plan {plan.name} was replaced by a newer one."
    if plan.state not in ("proposed", "expired"):
        return f"Plan {plan.name} was already decided, it is {plan.state}."
    if plan.state == "expired" or now - plan.created > hours * 3600:
        return (f"Plan {plan.name} has expired, it was valid for {hours:g} hours. Mention me and ask again if it is "
                "still needed.")
    if command.kind == "approve" and not quoted:
        if shown is None:
            return (f"Plan {plan.name} has not been shown yet, so it cannot be approved. If it appears in a "
                    "moment, send that again.")
        if message.created < shown:
            return f"Plan {plan.name} was shown after you wrote that, send it again."
    if plan.digest != plan_digest(plan.name, plan.operations, plan.files, plan.base):
        return f"Plan {plan.name} has changed since it was shown."
    return None

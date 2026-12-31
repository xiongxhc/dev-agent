"""Carrying out an approved plan, and the operations every installation has.

What belongs to one server, such as restarting a service, is written against `Operation` and comes
in through the registry.
"""

import re
import time
import traceback
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path
from threading import Lock
from typing import NamedTuple, Protocol

from devagent.operate.approval import looks_like_a_plan
from devagent.operate.records import Plan, Rejected
from devagent.operate.store import Store

# Two threads that go on with the same plan would check and undo each other's half-done steps.
_ONE_AT_A_TIME = Lock()

# What can stand around an order, and between the names in it. Any other word can turn it around, put it off or be about
# something else: "not", "tonight", "if", "the log of".
_BEFORE = r"(?:(?:please|pls|just|now|can you|could you|请你?|帮我|麻烦|现在|马上|立即|立刻)[, ]*)*"
_AFTER = (r"(?:[, ]*(?:please|pls|right now|now|immediately|asap|again|thanks|thank you|谢谢|现在|马上|立即|立刻|一下|下|吧))*")
_AND = r" ?(?:, ?and |,|、|和| and | & ) ?"


class Failed(Exception):
    """An operation did not do what it should. The text is the reason, fit for the chat."""


class Waiting(Exception):
    """Something is not finished yet. The text says what is missing, fit for the chat."""


class Operation(Protocol):
    name: str
    about: str                             # goes into the model's instructions: what it does, and
                                           # every argument with its possible values
    approval: str                          # "never", "unless_approver", "always"
    words: Iterable[str]                   # with "unless_approver": it is free only when the approver wrote an order
                                           # and nothing else, one of these words and what its one argument says,
                                           # such as "restart web". Empty when any words will do
    stage: int                             # 0 anywhere, 1 pull request, 2 live change, 3 merge,
                                           # 4 message
    limit: float                           # seconds it may wait, after that it has failed
    files: Iterable[str]                   # the changed files that it carries out, as paths or folders

    def describe(self, plan: Plan, args: dict) -> str:
        """One line for the plan message."""

    def check(self, plan: Plan, args: dict) -> None:
        """Raises Rejected when it cannot be done, also for odd arguments: a model wrote them, see
        `needs`. Raises Waiting when nobody can tell right now, then it is asked again later,
        without a limit. Changes nothing. Asked for the proposal and again right before it runs."""

    def before(self, plan: Plan, args: dict) -> dict:
        """What undo needs, as JSON can hold it."""

    def run(self, plan: Plan, args: dict) -> None:
        """Starts the work and returns. Called at most once. Whatever it raises is a failure."""

    def verify(self, plan: Plan, args: dict, before: dict) -> str:
        """The result in one line. Raises Failed, or Waiting while the work is not finished. After a
        restart nobody knows how far run came, so this has to find out from what is there and what
        was there in `before`."""

    def undo(self, plan: Plan, args: dict, before: dict) -> None:
        """Back to the state in `before`, also when run came only half way or undo runs again.
        Raises Failed when something is not as it was."""


OVER = "does not need to answer any more"       # behind the account of whom a plan that is taken back had asked


class Outcome(NamedTuple):
    state: str                             # done, waiting, undone, stuck
    text: str


def check_plan(plan: Plan, registry: dict[str, Operation]) -> None:
    """Raises Rejected for a plan that cannot be carried out as it is. Changes nothing."""
    found = _operations(plan, registry)
    for operation, args in found:
        try:
            operation.check(plan, args)
        except Exception as error:
            raise Rejected(f"{operation.name}: {_reason(error)}") from None
    lost = [path for path in plan.files if not any(inside(path, operation.files) for operation, _ in found)]
    if lost:                               # people would approve a change that never comes
        raise Rejected(f"no operation of this plan carries out the change of {', '.join(lost)}. Add "
                       f"{OpenPullRequest.name} or take the change back")


def needs_approval(plan: Plan, registry: dict[str, Operation], *, asked: str | None) -> bool:
    """`asked` holds the approver's own words when the plan comes from them, and is None for everybody else."""
    found = _operations(plan, registry)
    limited = [operation for operation, _ in found if operation.approval != "never"]
    if asked is None or any(operation.approval != "unless_approver" for operation in limited):
        return bool(limited)
    # With another operation beside it the plan is not what was ordered: a question first can put it off for days.
    return any(operation.words for operation in limited) and not (
        all(operation.words for operation, _ in found) and _is_order(asked, found))


def _is_order(text: str, wanted: list[tuple[Operation, dict]]) -> bool:
    """Whether this is an order for all of these and nothing else, such as "please restart web and mail now".

    It has to have this form. Looking for words that turn it around would miss the next one: a model reads what people
    mean, so its mistake or a text that it was given could turn "do not restart web" into a restart of web."""
    words, args = wanted[0][0].words, [args for _, args in wanted]
    if any(operation is not wanted[0][0] for operation, _ in wanted) or any(len(each) != 1 for each in args):
        return False                       # nothing says which word or which value belongs to what
    names = sorted({value for each in args for value in each.values()}, key=len, reverse=True)
    name = "|".join(rf"`{_term(each)}`|{_term(each)}" for each in names)
    kind = "|".join(["服务", *(f"{re.escape(key)}s?" for key in args[0])])
    all = rf"(?:the )?(?:{name})(?:{_AND}(?:the )?(?:{name}))*(?: ?(?:{kind}))?"
    english, chinese = ("|".join(_term(word) for word in words if word.isascii() is english) or "(?!)"
                        for english in (True, False))
    order = rf"(?:{english}) {all}|(?:{chinese})(?: ?一?下)? ?{all}|(?:把 ?)?{all} ?(?:{chinese})"
    # The sign after a mention is left when the mention is gone: "@bot, restart web".
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold()).strip(" ,:")
    said = [re.sub("[-_ `]", "", each) for each in re.findall(name, text)]
    return bool(re.fullmatch(rf"{_BEFORE}(?:{order}){_AFTER} ?[.。!]*", text)) and sorted(said) == sorted(
        re.sub("[-_ ]", "", each.casefold()) for each in names)


def _term(text: str) -> str:
    """A pattern for a name as people write it, "web-proxy" also as "web proxy", and not inside of another word."""
    parts = re.split(r"[-_\s]+", unicodedata.normalize("NFKC", text).casefold())
    return r"(?<![a-z0-9])" * parts[0][:1].isascii() + r"[-_ ]?".join(map(re.escape, parts)) + (
        r"(?![a-z0-9])" * parts[-1][-1:].isascii())


def _operations(plan: Plan, registry: dict[str, Operation]) -> list[tuple[Operation, dict]]:
    """The plan's operations and their arguments. An argument is one line of visible text: a line
    break or a hidden sign could change what a person sees when approving."""
    if not plan.operations:
        raise Rejected("the plan has no operation")
    found, stage = [], 0
    for item in plan.operations:
        if not isinstance(item, dict) or item.keys() != {"name", "args"}:
            raise Rejected("an operation has a name and args and nothing else")
        operation, args = _known(item["name"], registry), item["args"]
        if not isinstance(args, dict) or not all(
                isinstance(value, str) and value.strip() and value.isprintable()
                for value in args.values()):
            raise Rejected(f"every argument of {operation.name} must be one line of plain text")
        if operation.stage and operation.stage < stage:
            raise Rejected(f"{operation.name} is too late, the order is: pull request, live "
                           "changes, merge, messages")
        if (operation, args) in found:
            raise Rejected(f"{operation.name} is there twice with the same arguments")
        stage = max(stage, operation.stage)
        found.append((operation, args))
    return found


def _known(name, registry: dict[str, Operation]) -> Operation:
    if not isinstance(name, str) or name not in registry:
        raise Rejected(f"there is no operation {name!r:.80}")
    return registry[name]


def step_line(plan: Plan, registry: dict[str, Operation], index: int) -> str:
    """A step as the plan message shows it."""
    name, args = plan.operations[index]["name"], plan.operations[index]["args"]
    try:
        return registry[name].describe(plan, args)
    except Exception:       # a text is never the reason why something stays as it is
        return name


def _reason(error: Exception) -> str:
    """What can be said in the chat. The text of an unexpected error may hold a key."""
    if isinstance(error, (Rejected, Failed, Waiting)):
        return str(error)
    last = traceback.extract_tb(error.__traceback__)[-1]
    return f"unexpected {type(error).__name__} in {Path(last.filename).name}, line {last.lineno}"


def carry_out(plan: Plan, registry: dict[str, Operation], store: Store, *,
              clock: Callable[[], float] = time.time,
              stopped: Callable[[], bool] = lambda: False,
              held: Callable[[], str] = lambda: "") -> Outcome:
    """Goes on with an approved plan as far as it can. Call it again while it is waiting and after a
    restart: a step that was started is never run again, only verified or undone. A plan that is
    being taken back is only taken back further.

    `held` says why no other step may start now, empty when one may. The step that was started is
    still checked to its end."""
    key = f"undo {plan.name}"
    with _ONE_AT_A_TIME:
        undone = [step.result for step in store.steps(plan.name).values() if step.state == "undone"]
        reason = store.get(key) or next(iter(undone), None)
        if reason is None:
            try:
                return _go_on(plan, registry, store, clock, stopped, held)
            except Exception as error:
                reason = _reason(error)
                # Noted before the first undo, otherwise the next call goes forward from steps that
                # are called done and were taken back.
                try:
                    store.set(key, reason)
                except Exception:
                    kept = [step_line(plan, registry, index) for index in store.steps(plan.name)]
                    return Outcome("stuck", "\n".join([
                        reason, "Nothing was undone, because it cannot be noted",
                        f"Still in place: {'; '.join(reversed(kept))}" if kept
                        else "Nothing had changed yet"]))
        return _undo(plan, registry, store, reason)


def _go_on(plan: Plan, registry, store: Store, clock, stopped, held) -> Outcome:
    def heed_stop():
        if stopped():
            raise Failed("stopped")

    lines = []
    for index, (operation, args) in enumerate(_operations(plan, registry)):
        line, step = step_line(plan, registry, index), store.steps(plan.name).get(index)
        if step is None or step.state != "done":
            try:
                if step is None:
                    heed_stop()
                    if reason := held():
                        return Outcome("waiting", reason)
                    try:
                        operation.check(plan, args)
                        before = operation.before(plan, args)
                    except Waiting as error:        # nothing has started, it can be asked again
                        return Outcome("waiting", str(error))
                    heed_stop()
                    store.start_step(plan.name, index, before)
                    step = store.steps(plan.name)[index]
                    operation.run(plan, args)
                heed_stop()
                try:
                    result = operation.verify(plan, args, step.before)
                except Waiting as error:
                    if clock() - step.started < operation.limit:
                        return Outcome("waiting", str(error))
                    raise Failed(f"waited too long, {error}") from None
                store.finish_step(plan.name, index, result)
            except Exception as error:
                raise Failed(f"{line}: {_reason(error)}") from None
        lines.append(f"{line}: {store.steps(plan.name)[index].result}")
    return Outcome("done", "\n".join(lines))


def _undo(plan: Plan, registry, store: Store, reason: str) -> Outcome:
    """Takes back every step that was started, last one first. After a merge everything stays: what
    is live and what is in the repository would differ otherwise."""
    steps = store.steps(plan.name)
    merges = {MergePullRequest.name, *(name for name in registry if registry[name].stage == 3)}
    if any(step.state == "done" and plan.operations[index]["name"] in merges
           for index, step in steps.items()):
        return Outcome("stuck", f"{reason}\nNothing was undone, because the merge is done")
    undone, still_open, merged, not_merged, over = [], [], False, False, []
    for index, step in sorted(steps.items(), reverse=True):
        name, args = plan.operations[index]["name"], plan.operations[index]["args"]
        line = step_line(plan, registry, index)
        try:
            operation = _known(name, registry)
            if step.state != "undone":
                if merged:      # its undo may have closed the pull request already
                    raise Failed("see the merge" if operation.stage == 1
                                 else "left as it is because of the merge")
                operation.undo(plan, args, step.before)
                store.undo_step(plan.name, index, reason)
            if name in merges:
                not_merged = True
            elif name != WaitForAnswer.name:
                undone.append(line)
            elif step.state == "started":  # not answered yet
                over.append(f"{args['person']} {OVER}")
        except Exception as error:
            still_open.append(f"{line} ({_reason(error)})")
            merged = merged or name in merges       # it is, or nobody knows
    text = [reason]
    text += over
    if not_merged:
        text.append("Nothing was merged")
    if undone:
        text.append(f"Undone: {'; '.join(undone)}")
    if still_open:
        text.append(f"Still open: {'; '.join(still_open)}")
    if not steps:
        text.append("Nothing had changed yet")
    return Outcome("stuck" if still_open else "undone", "\n".join(text))


# what every installation has

def needs(args: dict, **longest: int) -> None:
    """Raises Rejected unless there are exactly these arguments and none is longer."""
    if args.keys() != longest.keys():
        raise Rejected(f"the arguments must be: {', '.join(longest) or 'none'}")
    for name, value in args.items():
        if len(value) > longest[name]:
            raise Rejected(f"{name} is longer than {longest[name]} characters")


class WaitForAnswer:
    """Waits until one person has answered in the task's chat. The service stores the answer."""
    name, approval, words, stage, files = "wait_for_answer", "never", (), 0, ()
    about = ("Waits until one person has answered in this chat, the rest of the plan goes on after "
             "that. person: the account ID, what: the question in one line.")

    def __init__(self, store: Store, days: float, *, clock: Callable[[], float] = time.time):
        self.store, self.clock, self.limit = store, clock, days * 86400

    def describe(self, plan: Plan, args: dict) -> str:
        return f"Wait for {args['person']}: {args['what']}"

    def check(self, plan: Plan, args: dict) -> None:
        needs(args, person=100, what=500)
        if not re.fullmatch(r"ou_[A-Za-z0-9_-]+", args["person"]):
            raise Rejected("person must be an account ID that starts with ou_")
        if looks_like_a_plan(args["what"]):
            raise Rejected("only the plan's own message may say this")
        if not self._chat(plan):
            raise Rejected("the task has no chat in which somebody could answer")

    def before(self, plan: Plan, args: dict) -> dict:
        wait = self.store.wait(plan.task, args["person"])
        return {"until": wait and wait.until}

    def run(self, plan: Plan, args: dict) -> None:
        self._wait(plan, args, self.clock() + self.limit)

    def verify(self, plan: Plan, args: dict, before: dict) -> str:
        if not self._is_ours(plan, args, before):
            raise Failed("the question is gone or another question took its place")
        if self.store.wait(plan.task, args["person"]).answered_by is None:
            raise Waiting(f"waiting for {args['person']}: {args['what']}")
        return "answered"

    def undo(self, plan: Plan, args: dict, before: dict) -> None:
        if self._is_ours(plan, args, before):
            self._wait(plan, args, 0)       # over since long ago, so nobody's words answer it

    def _wait(self, plan: Plan, args: dict, until: float) -> None:
        self.store.add_wait(plan.task, args["person"], self._chat(plan), args["what"], until)

    def _chat(self, plan: Plan) -> str:
        """A task that was added on the command line has none of its own, only its session has."""
        session = self.store.session_for_task(plan.task)
        return self.store.task(plan.task).chat_id or (session.chat_id if session else "")

    def _is_ours(self, plan: Plan, args: dict, before: dict) -> bool:
        """A task has one question for each person. The model can ask something else in the meantime, and an
        earlier plan can have asked the same."""
        wait = self.store.wait(plan.task, args["person"])
        return wait is not None and wait.until != before["until"] and wait.what == args["what"]


class MessageGroup:
    """Posts one message in another group. `send(chat ID, text, key=...)` gives the message's ID, or
    None when nothing went out, and posts only once for a key."""
    name, approval, words, stage, limit, files = "message_group", "always", (), 4, 0, ()

    def __init__(self, send: Callable, groups: dict[str, str]):
        self.send, self.groups, self._sent = send, groups, set()
        self.about = ("Posts one message in another group, it cannot be taken back. "
                      f"group: one of {', '.join(groups)}, text: the whole message in one line.")

    def describe(self, plan: Plan, args: dict) -> str:
        return f"Tell the group {args['group']}: {args['text']}"

    def check(self, plan: Plan, args: dict) -> None:
        needs(args, group=100, text=2000)
        if args["group"] not in self.groups:
            raise Rejected(f"the groups are: {', '.join(self.groups) or 'none'}")
        account = re.search(r"\bou_[\w-]+", args["text"], re.A)
        if account:         # it becomes a name only for the members of a chat
            raise Rejected(f"write the person's name instead of {account[0]}")

    def before(self, plan: Plan, args: dict) -> dict:
        return {}

    def run(self, plan: Plan, args: dict) -> None:
        if not self.send(self.groups[args["group"]], args["text"], key=self._key(plan, args)):
            raise Failed("the message was not sent")
        self._sent.add(self._key(plan, args))

    def verify(self, plan: Plan, args: dict, before: dict) -> str:
        if self._key(plan, args) not in self._sent:
            raise Failed("cut off while sending, look in the group whether it is there")
        return "sent"

    def undo(self, plan: Plan, args: dict, before: dict) -> None:
        raise Failed("a message cannot be taken back, look in the group whether it is there")

    def _key(self, plan: Plan, args: dict) -> str:
        return f"{plan.name} {self.name} {args['group']} {args['text']}"


def inside(path: str, folders: Iterable[str]) -> bool:
    """Whether the path is one of these folders or files, or below one."""
    return any(path == folder or path.startswith(folder.rstrip("/") + "/") for folder in folders)


class _PullRequest:
    """What opening and merging have in common: one branch for each plan, and the approved files."""

    def __init__(self, github, checks: dict[str, Iterable[str]]):
        self.github, self.checks = github, checks

    def before(self, plan: Plan, args: dict) -> dict:
        return {}

    def _branch(self, plan: Plan) -> str:
        return f"dev-agent/{plan.name}"

    def _named(self, plan: Plan) -> list[str]:
        """The checks that have to pass: those of every folder that holds one of the files."""
        named = set()
        for path in plan.files:
            found = {name for folder, names in self.checks.items() if inside(path, [folder])
                     for name in names}
            if not found:
                raise Rejected(f"no check is named for {path}")
            named |= found
        return sorted(named)

    def _hold(self, plan: Plan, commit: str) -> bool:
        return self.github.contents(commit, plan.files) == {
            path: text.encode() for path, text in plan.files.items()}

    def _is_approved(self, plan: Plan, commit: str) -> bool:
        """Whether merging it changes the plan's files to the approved text and nothing else. When
        someone has pushed to the branch, its checks say nothing about what was approved."""
        return self.github.changes(commit) == sorted(plan.files) and self._hold(plan, commit)

    def _unchanged(self, plan: Plan) -> None:
        changed = self.github.differs(plan.base, self.github.head(), plan.files)
        if changed:
            raise Rejected(f"changed on the main branch since: {', '.join(changed)}")


class OpenPullRequest(_PullRequest):
    """Puts the plan's files on a branch, opens a pull request and waits for its named checks."""
    name, approval, words, stage, limit = "open_pull_request", "unless_approver", (), 1, 30 * 60
    about = ("Opens a pull request with all the files you changed and waits until its checks have "
             "passed. title: what it changes, in one line.")

    def __init__(self, github, editable: Iterable[str], checks: dict[str, Iterable[str]]):
        super().__init__(github, checks)
        self.files = editable              # all that a plan can change

    def describe(self, plan: Plan, args: dict) -> str:
        checks = ", ".join(self._named(plan))
        return f"Open the pull request \"{args['title']}\" (has to pass: {checks})"

    def check(self, plan: Plan, args: dict) -> None:
        needs(args, title=200)
        if not plan.files:
            raise Rejected("the plan has no files")
        for path in plan.files:
            if not path.isprintable() or "\\" in path or {"", ".", ".."} & set(path.split("/")):
                raise Rejected(f"not a usable path: {path!r:.200}")
            if not inside(path, self.files):
                raise Rejected(f"outside the folders that may be changed: {path}")
        self._named(plan)
        if self.github.taken(self._branch(plan)):
            raise Rejected(f"GitHub already has something named {self._branch(plan)}")
        self._unchanged(plan)

    def run(self, plan: Plan, args: dict) -> None:
        self.github.publish(self._branch(plan), plan.files, args["title"])
        self.github.open(self._branch(plan), args["title"],
                         f"Plan {plan.name} of the chat service.")

    def verify(self, plan: Plan, args: dict, before: dict) -> str:
        pull = self.github.find(self._branch(plan))
        if pull is None:
            raise Waiting("waiting for GitHub to show the pull request")
        if pull.state != "open":
            what = "merged" if pull.merged else "closed"
            raise Failed(f"pull request {pull.number} was {what} by hand")
        named, states = self._named(plan), self.github.checks(pull.commit)
        bad = [f"{name} {states[name]}" for name in named
               if states.get(name) in ("failed", "skipped")]
        if bad:
            raise Failed(f"pull request {pull.number}: {', '.join(bad)}")
        missing = [name for name in named if states.get(name) != "success"]
        if missing:
            raise Waiting(f"pull request {pull.number} waits for: {', '.join(missing)}")
        self._unchanged(plan)       # these two come last, they ask GitHub for a lot
        if not self._is_approved(plan, pull.commit):
            raise Failed(f"pull request {pull.number} has not exactly the approved files")
        return f"pull request {pull.number}, passed: {', '.join(named)}"

    def undo(self, plan: Plan, args: dict, before: dict) -> None:
        self.github.close(self._branch(plan))


class MergePullRequest(_PullRequest):
    """Merges the pull request of the same plan: the commit that was checked and no other."""
    name, approval, words, stage, limit, files = "merge_pull_request", "always", (), 3, 10 * 60, ()
    about = ("Merges the pull request that open_pull_request opens in the same plan, if its checks "
             "have passed. It takes no arguments.")

    def describe(self, plan: Plan, args: dict) -> str:
        return f"Merge the pull request (has to pass: {', '.join(self._named(plan))})"

    def check(self, plan: Plan, args: dict) -> None:
        needs(args)
        if all(item["name"] != OpenPullRequest.name for item in plan.operations):
            raise Rejected(f"needs {OpenPullRequest.name} in the same plan")
        if self.github.find(self._branch(plan)) is not None:    # None for a plan nobody started
            self._ready(plan)

    def run(self, plan: Plan, args: dict) -> None:
        pull = self._ready(plan)
        if pull.merged:
            return
        title = next(item["args"]["title"] for item in plan.operations
                     if item["name"] == OpenPullRequest.name)
        try:
            self.github.merge(pull.number, pull.commit, title)
        except Waiting:
            pass            # the answer is lost, verify sees whether it is merged

    def verify(self, plan: Plan, args: dict, before: dict) -> str:
        pull = self.github.find(self._branch(plan))
        if pull is None or pull.state == "open":
            if self._landed(plan):
                return "the approved files are on the main branch, GitHub does not show it yet"
            raise Waiting("waiting for GitHub to merge the pull request")
        if not pull.merged:
            raise Failed(f"pull request {pull.number} was closed by hand")
        if not self._hold(plan, pull.merge_commit):
            raise Failed("the merged files are not the approved ones")
        return f"pull request {pull.number} is merged as {pull.merge_commit[:12]}"

    def undo(self, plan: Plan, args: dict, before: dict) -> None:
        self.github.close(self._branch(plan))       # first, so that no merge can follow
        closed = "the pull request is closed now"
        if self._landed(plan):
            raise Failed(f"the approved files are on the main branch, {closed}")
        # Somebody can have written over what was merged, then only the change itself shows.
        if self.github.differs(plan.base, self.github.head(), plan.files):
            raise Failed(f"the main branch has changed, look whether it was merged, {closed}")

    def _landed(self, plan: Plan) -> bool:
        """GitHub can answer a merge with an error, carry it out and leave the pull request open.
        Right before the merge main had the old files, so the approved ones came with it."""
        return self._hold(plan, self.github.head())

    def _ready(self, plan: Plan):
        """The pull request when it can be merged now, or when someone has already merged it."""
        pull = self.github.find(self._branch(plan))
        if pull is None or (pull.state != "open" and not pull.merged):
            raise Rejected("there is no open pull request for this plan")
        if not pull.merged:
            if not self._is_approved(plan, pull.commit):
                raise Rejected(f"pull request {pull.number} has not exactly the approved files")
            states = self.github.checks(pull.commit)
            missing = [name for name in self._named(plan) if states.get(name) != "success"]
            if missing:
                raise Rejected(f"not passed: {', '.join(missing)}")
            self._unchanged(plan)
        return pull

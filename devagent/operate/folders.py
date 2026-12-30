"""The files a session works on: copies of the repositories, and what the model changed in them.

`Session.base` is the commit of the repository that can be changed. The model sees it as `repo/`.
"""

from difflib import unified_diff
from functools import lru_cache
from itertools import takewhile
from string import ascii_lowercase

from devagent.operate.config import Repository
from devagent.operate.github import GitHub
from devagent.operate.records import Plan, Rejected, Session
from devagent.operate.store import OPEN_PLAN_STATES, Store
from devagent.operate.worker import NoFolder, Worker, changed_files


def session_of(store: Store, plan: str) -> int | None:
    """The session that this plan came from. It is stored with the plan's message, before the plan itself, so it is
    known also when the process ended right after that."""
    return store.get(f"message:{plan}", {}).get("session")


class Folders:
    def __init__(self, store: Store, worker: Worker, sources: list[tuple[Repository, GitHub]]):
        self.store, self.worker = store, worker
        self._sources = {"repo" if repository.editable else f"reference/{repository.slug.partition('/')[2]}":
                         (repository, github) for repository, github in sources}
        self.editable = self._sources["repo"][0].editable
        self._files = lru_cache(maxsize=8)(self._read)     # a commit is needed again for the comparison

    def _read(self, place: str, commit: str) -> dict[str, bytes]:
        repository, github = self._sources[place]
        return github.snapshot(commit, repository.readable)

    def _head(self, place: str = "repo") -> str:
        return self._sources[place][1].head()

    def ready(self, session: Session) -> tuple[Session, str]:
        """The session with files in its folder, and what the model has to hear about them.

        A change lives as long as the work it was made for. So the folder gets the newest files when that is
        over, and also when it has none and when the main branch moved on and the model has changed nothing."""
        stopped = self._stopped()          # one that is written while this runs still counts
        head, plan, told = self._head(), self._plan(session), ""
        why = self._over(session) if session.base else ""
        if why and (changes := self._left(session, plan)):
            told = f"{why} Your folder has the newest files of the main branch again. {changes}"
        elif session.base and not self._stays(session, head):
            told = "Your folder has the newest files of the main branch now, without changes of yours."
        if told or not session.base:
            self.note(session, told)       # first, so the model hears it also when this is cut off
            session = self._fill(session, head)
        if told or why:
            ended = plan and plan.state not in OPEN_PLAN_STATES        # the end of an open one is still to come
            self.remember(session, over=None, gone=plan.name if ended else None, stopped=stopped)
        return session, told

    def note(self, session: Session, text: str) -> None:
        """Keeps something that the model has to know for the next prompt of this session."""
        if text:
            name = f"note:{session.id}"
            self.store.set(name, f"{self.store.get(name, '')}\n{text}".strip())

    def _stopped(self) -> float:
        """When the approver last wrote stop."""
        return self.store.get("stopped", 0.0)

    def _over(self, session: Session, begins: bool = True) -> str:
        """Why the work is over that the changes in the folder were made for. Empty while it goes on. A task that is
        done counts when other work `begins`: files that are proposed together with its end belong to the plan."""
        since = self._since(session)
        if plan := self._ended(session):
            return f"Plan {plan.name} is {plan.state}."
        if since.get("over") and (since["dropped"] or begins and session.task is None):
            return f"Task {since['over']} was closed."
        if since.get("stopped", 0.0) != self._stopped():
            return "The work was stopped."
        return ""

    def _left(self, session: Session, plan: Plan | None) -> str:
        """The changes in the folder, those of a plan that has ended apart from the rest. Empty without any."""
        planned = plan.files if plan and self._ended(session) else {}
        try:
            files = self._changed(session)
        except NoFolder:
            files = planned
        except Rejected:                   # something is among them that no plan can have
            return "What you had changed cannot be shown."
        before = self._files("repo", session.base)
        rest = {path: text for path, text in files.items() if planned.get(path) != text}
        planned = {path: text for path, text in planned.items() if path in files}
        said = [f"The plan had changed:\n{_diff(before, planned)}"] if planned else []
        if rest:                           # also a second change to a file of the plan
            beside = "This was not in the plan and is gone too" if planned else "You had changed"
            since = before | {path: text.encode() for path, text in planned.items()}
            said.append(f"{beside}:\n{_diff(since, rest)}")
        return "\n".join(said)

    def _since(self, session: Session) -> dict:
        """What is known about the folder: when it was filled the last stop was at `stopped`. Its changes were made for
        the task `over`, which was closed since, and was it `dropped`. The changes of the plan `gone` are taken out.
        `mixed`: somebody other than the approver had a turn. That stays, the model remembers what they asked for."""
        return self.store.get(f"folder:{session.id}", {})

    def _plan(self, session: Session) -> Plan | None:
        """The last plan with files from this folder, of the session's task or of the closed one before it."""
        found = None
        for task in filter(None, (self._since(session).get("over"), session.task)):
            for plan in takewhile(bool, (self.store.plan(f"{task}{letter}") for letter in ascii_lowercase)):
                if plan.files and session_of(self.store, plan.name) == session.id:
                    found = plan
        return found

    def _ended(self, session: Session) -> Plan | None:
        """The plan that took the changes in this folder, when it is no longer open."""
        plan = self._plan(session)
        gone = not plan or plan.name == self._since(session).get("gone") or plan.state in OPEN_PLAN_STATES
        return None if gone else plan

    def remember(self, session: Session, **what) -> None:
        self.store.set(f"folder:{session.id}", self._since(session) | what)

    def mixed(self, session: Session) -> bool:
        """Whether a change in this session can come from somebody other than the approver."""
        return self._since(session).get("mixed", False)

    def _stays(self, session: Session, head: str) -> bool:
        """Whether the folder is the newest one or holds work of the model."""
        try:
            return self.worker.files(session.id) != self._files("repo", session.base) or session.base == head
        except Rejected:                   # a link or another file that only the model can have made
            return True
        except NoFolder:                   # that happens when filling it is cut off
            return False

    def _fill(self, session: Session, base: str, changes: dict[str, str] | None = None) -> Session:
        files = {}
        for place in self._sources:
            commit = base if place == "repo" else self._head(place)
            files |= {f"{place}/{path}": data for path, data in self._files(place, commit).items()}
        files |= {f"repo/{path}": text.encode() for path, text in (changes or {}).items()}
        stopped = self._stopped()
        self.worker.put(session.id, files)
        self.remember(session, stopped=stopped)
        return self.store.change_session(session.id, base=base)

    def changes(self, session: Session) -> tuple[dict[str, bytes], dict[str, str]]:
        """All files as they were, and the ones the model changed. Raises Rejected when they cannot be used."""
        changed = self._changed(session)
        if changed and (why := self._over(session, begins=False)):         # since the model began to work
            raise Rejected(f"{why} The folder still holds changes from before, so the new ones have to be made again.")
        return self._files("repo", session.base), changed

    def _changed(self, session: Session) -> dict[str, str]:
        return changed_files(self._files("repo", session.base), self.worker.files(session.id), self.editable)

    def split(self, session: Session, task: int, files: dict[str, str]) -> tuple[Session, dict[str, str]]:
        """A session of its own for separate work, with those of the changed files that are not in this session's
        plan. The folder here has only the changes of its plan again. Raises Rejected for a file of both."""
        plan = self._plan(session)
        taken = plan.files if plan and plan.state in OPEN_PLAN_STATES else {}
        # On another commit the plan's old text would take back what the main branch changed since.
        kept = taken if plan and plan.base == session.base else {}
        moved = {path: text for path, text in files.items() if kept.get(path) != text}
        if shared := sorted(moved.keys() & taken.keys()):
            raise Rejected(f"{', '.join(shared)} is in plan {plan.name} as well, which is still open. Separate work "
                           "cannot change it now.")
        new = self._fill(self.store.add_session(session.chat_id, task), session.base, moved)
        self.remember(new, mixed=self.mixed(session))
        if moved:
            self._fill(session, session.base, kept)
        return new, moved

    def renew(self, session: Session, files: dict[str, str]) -> tuple[Session, str]:
        """When one of these changed files is another one on the main branch now: the session with the newest
        files, and what the model had changed. Otherwise the session as it is, and an empty text."""
        head = self._head()
        if not self._sources["repo"][1].differs(session.base, head, files):
            return session, ""
        diff = _diff(self._files("repo", session.base), files)
        return self._fill(session, head), diff


def _diff(before: dict[str, bytes], files: dict[str, str]) -> str:
    return "\n".join(line for path, text in files.items() for line in unified_diff(
        before.get(path, b"").decode(errors="replace").splitlines(), text.splitlines(), path, path, lineterm=""))

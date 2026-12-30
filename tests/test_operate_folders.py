"""The files a session works on: which commit they come from, and what the model changed in them."""

from contextlib import closing
from pathlib import Path

import pytest

from devagent.operate.config import Repository
from devagent.operate.folders import Folders
from devagent.operate.records import Rejected
from devagent.operate.store import Store
from devagent.operate.worker import NoFolder, WorkerError

WEB, OTHER, GUIDE = "services/web/web.service", "services/web/other.txt", "guides/start.md"
OLD, NEW = b"[Service]\nport=80\n", b"[Service]\nport=8080\n"


class Main:
    """In place of `GitHub`: the main branch of a repository, each commit with all its files."""

    def __init__(self, files):
        self.commits, self.read = [files], []

    def push(self, **files):
        self.commits.append(self.commits[-1] | {name: data for name, data in files.items()})

    def head(self):
        return f"c{len(self.commits) - 1}"

    def _files(self, commit):
        return self.commits[int(commit[1:])]

    def snapshot(self, commit, folders):
        self.read.append(commit)
        return {path: data for path, data in self._files(commit).items() if path.startswith(tuple(folders))}

    def differs(self, base, commit, paths):
        return [path for path in paths if self._files(base).get(path) != self._files(commit).get(path)]


class Disk:
    """In place of `Worker`, only its folders."""

    def __init__(self):
        self.folders, self.odd = {}, set()

    def put(self, id, files):
        self.folders[id] = dict(files)

    def files(self, id):
        if id in self.odd:
            raise Rejected("services/link is a link or a special file. Only regular files are allowed.")
        if id not in self.folders:
            raise NoFolder("The worker has no folder for this.")
        return {path[5:]: data for path, data in self.folders[id].items() if path.startswith("repo/")}

    def write(self, id, path, data):
        self.folders[id][f"repo/{path}"] = data


def repository(slug, readable, editable=()):
    return Repository(slug, "main", Path("token"), readable, editable, {name: ("tests",) for name in editable})


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "operate.db")) as opened:
        yield opened


@pytest.fixture
def web():
    return Main({WEB: OLD, OTHER: b"map\n", "private/notes.txt": b"not readable\n"})


@pytest.fixture
def disk():
    return Disk()


@pytest.fixture
def sources(web):
    return [(repository("example/handbook", ("guides/",)), Main({GUIDE: b"Start here\n"})),
            (repository("example/web", ("services/", "docs/"), ("services/",)), web)]


@pytest.fixture
def folders(store, disk, sources):
    return Folders(store, disk, sources)


def planned(store, session, state="proposed", files={WEB: NEW.decode()}):
    """The session, now with a task whose next plan has these files and is in this state."""
    if not session.task:
        task = store.add_task("Publish port 8080", who="Helper", asked_by="ou_alex", chat_id="oc_team",
                              message_id="om_1", by="ou_alex")
        session = store.change_session(session.id, task=task.number)
    plan = store.add_plan(session.task, asked_by="ou_alex", operations=[], files=files, base=session.base)
    store.set(f"message:{plan.name}", {"session": session.id})
    store.change_plan(plan.name, state=state)
    return session


def test_a_new_session_gets_the_readable_files_of_every_repository(store, disk, folders):
    session, told = folders.ready(store.add_session("oc_team"))
    assert disk.folders == {session.id: {f"repo/{WEB}": OLD, f"repo/{OTHER}": b"map\n",
                                         f"reference/handbook/{GUIDE}": b"Start here\n"}}
    assert (session.base, told) == ("c0", "") and store.session(session.id) == session


def test_the_folder_stays_while_the_main_branch_does(store, disk, web, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    assert folders.ready(session) == (session, "")
    assert disk.files(session.id)[WEB] == NEW
    assert web.read == ["c0"]


def test_when_the_main_branch_moved_on_only_the_models_work_stays(store, disk, web, folders):
    unchanged, changed, deleted, odd = (folders.ready(store.add_session("oc_team"))[0] for _ in range(4))
    disk.write(changed.id, WEB, b"[Service]\nport=81\n")
    del disk.folders[deleted.id][f"repo/{OTHER}"]
    disk.odd.add(odd.id)
    web.push(**{WEB: NEW})
    session, told = folders.ready(unchanged)
    assert session.base == "c1" == store.session(session.id).base and "newest files" in told
    assert disk.files(session.id) == {WEB: NEW, OTHER: b"map\n"}
    for session in (changed, deleted, odd):
        assert folders.ready(session) == (session, "")
    assert disk.files(changed.id)[WEB] == b"[Service]\nport=81\n"


def test_a_folder_that_cannot_be_read_now_stays_as_it_is(store, disk, web, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    files = disk.files

    def slow(id):
        disk.files = files
        raise WorkerError("The worker took too long and was stopped.")

    for stopped in (0.0, -1.0):                                   # also when it would be filled again
        disk.files = slow
        folders.remember(session, stopped=stopped)
        with pytest.raises(WorkerError, match="too long"):
            folders.ready(session)
        assert disk.files(session.id)[WEB] == NEW


def test_a_folder_that_is_gone_is_filled_again(store, disk, web, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    del disk.folders[session.id]                                  # filling it was cut off
    session, told = folders.ready(session)
    assert disk.files(session.id) == {WEB: OLD, OTHER: b"map\n"} and "without changes of yours" in told


@pytest.mark.parametrize("state", ["done", "undone", "stuck", "rejected", "replaced", "expired"])
def test_a_plan_that_has_ended_takes_its_changes_with_it(store, disk, web, folders, state):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    disk.write(session.id, "services/web/more.txt", b"written after the plan\n")
    session = planned(store, session, state)
    again, told = folders.ready(session)
    assert disk.files(session.id) == {WEB: OLD, OTHER: b"map\n"} and again == session     # also on the same commit
    planned_part, _, rest = told.partition("was not in the plan")
    assert f"Plan 1a is {state}" in told and "-port=80\n+port=8080" in planned_part
    assert "more.txt" not in planned_part and "+written after the plan" in rest and WEB not in rest
    assert folders.ready(session) == (session, "")
    disk.write(session.id, WEB, NEW)
    session = planned(store, session, state)
    web.push(**{WEB: b"[Service]\nport=80\nuser=web\n"})
    _, told = folders.ready(session)
    assert "+port=8080" in told and "user=web" not in told        # measured against the files the plan came from
    disk.write(session.id, WEB, NEW)
    store.set("stopped", 7.0)
    assert "You had changed:" in folders.ready(session)[1]        # that plan is over and out since long ago


@pytest.mark.parametrize("state", ["proposed", "approved", "running", "waiting"])
def test_an_open_plan_keeps_its_changes_in_the_folder(store, disk, web, folders, state):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    session = planned(store, session, state)
    web.push(**{OTHER: b"another map\n"})
    assert folders.ready(session) == (session, "") and disk.files(session.id)[WEB] == NEW


def test_a_session_never_forgets_that_somebody_else_had_a_turn(store, disk, web, folders, sources):
    session, other = (folders.ready(store.add_session("oc_team"))[0] for _ in range(2))
    folders.remember(session, mixed=True)
    session = planned(store, session)
    disk.write(session.id, WEB, NEW)
    assert folders.mixed(session) and not folders.mixed(other)
    assert Folders(store, disk, sources).mixed(session)                                   # also after a restart
    web.push(**{WEB: b"[Service]\nport=80\nuser=web\n"})
    session, _ = folders.renew(session, {WEB: NEW.decode()})
    assert folders.mixed(session)
    disk.write(session.id, WEB, NEW)
    store.change_plan("1a", state="rejected")
    session, told = folders.ready(session)
    assert "Plan 1a is rejected" in told and folders.mixed(session)       # the files are new, the model remembers


def test_a_file_that_is_not_utf_8_does_not_break_its_session(store, disk, web, folders):
    web.push(**{WEB: b"caf\xe9\n"})
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    session = planned(store, session, "rejected")
    session, told = folders.ready(session)
    assert "+port=8080" in told and "-caf\ufffd" in told and disk.files(session.id)[WEB] == b"caf\xe9\n"


def test_separate_work_does_not_take_back_what_the_main_branch_changed(store, disk, web, folders):
    session = planned(store, folders.ready(store.add_session("oc_team"))[0], "waiting")
    disk.write(session.id, WEB, NEW)
    web.push(**{WEB: b"[Service]\nport=80\nuser=web\n"})
    session, _ = folders.renew(session, {WEB: NEW.decode()})
    new, moved = folders.split(session, 7, {"services/web/note.txt": "Port\n"})
    assert moved == {"services/web/note.txt": "Port\n"} and store.session(new.id).task == 7
    assert disk.files(session.id)[WEB] == disk.files(new.id)[WEB] == b"[Service]\nport=80\nuser=web\n"


def test_a_plan_whose_changes_are_not_in_the_folder_any_more_ends_without_a_note(store, disk, folders):
    session = planned(store, folders.ready(store.add_session("oc_team"))[0], "rejected")
    assert folders.ready(session) == (session, "")


def test_a_second_change_to_a_file_of_the_plan_is_told_apart_from_the_plan(store, disk, folders):
    session = planned(store, folders.ready(store.add_session("oc_team"))[0], "done")
    disk.write(session.id, WEB, NEW + b"user=web\n")
    planned_part, _, rest = folders.ready(session)[1].partition("was not in the plan")
    assert "+port=8080" in planned_part and "user=web" not in planned_part
    assert "+user=web" in rest and "+port=8080" not in rest


def test_only_a_plan_from_this_folder_counts(store, disk, folders):
    session, other = (folders.ready(store.add_session("oc_team"))[0] for _ in range(2))
    session = planned(store, session, "rejected")
    other = store.change_session(other.id, task=session.task)
    for each in (session, other):
        disk.write(each.id, WEB, NEW)
    assert folders.ready(other) == (other, "")
    planned(store, session, "rejected", files={})                 # a plan without files took none
    assert "Plan 1a is rejected" in folders.ready(session)[1]


def test_after_a_stop_a_folder_without_changes_stays_and_says_nothing(store, disk, web, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    store.set("stopped", 5.0)
    assert folders.ready(session) == (session, "")
    disk.write(session.id, WEB, NEW)
    assert folders.ready(session) == (session, "") and disk.files(session.id)[WEB] == NEW      # made after the stop
    disk.write(session.id, WEB, OLD)
    store.set("stopped", 6.0)
    web.push(**{OTHER: b"another map\n"})
    session, told = folders.ready(session)
    assert session.base == "c1" and told.endswith("without changes of yours.") and "stopped" not in told


def test_what_no_plan_can_have_is_taken_out_too(store, disk, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.odd.add(session.id)
    folders.remember(session, stopped=-1.0)
    session, told = folders.ready(session)
    assert "The work was stopped" in told and "cannot be shown" in told
    disk.odd.clear()
    disk.write(session.id, WEB, NEW)
    assert folders.ready(session) == (session, "")               # what is made after the stop stays


def test_separate_work_can_change_a_file_of_a_plan_that_has_ended(store, disk, folders):
    session = planned(store, folders.ready(store.add_session("oc_team"))[0], "rejected")
    session, _ = folders.ready(session)
    assert folders.split(session, 7, {WEB: NEW.decode()})[1] == {WEB: NEW.decode()}


def test_changes_are_measured_against_the_commit_the_files_came_from(store, disk, web, folders, sources):
    session, _ = folders.ready(store.add_session("oc_team"))
    web.push(**{OTHER: b"another map\n"})
    disk.write(session.id, WEB, NEW)
    before = {WEB: OLD, OTHER: b"map\n"}
    assert folders.changes(session) == (before, {WEB: NEW.decode()})
    assert web.read == ["c0"]                           # kept in memory
    assert Folders(store, disk, sources).changes(session) == (before, {WEB: NEW.decode()})     # after a restart
    disk.write(session.id, "docs/new.md", b"x")
    with pytest.raises(Rejected, match="docs/new.md is outside"):
        folders.changes(session)


def test_a_file_that_changed_on_the_main_branch_gives_a_fresh_folder_and_the_old_change(store, disk, web, folders):
    session, _ = folders.ready(store.add_session("oc_team"))
    disk.write(session.id, WEB, NEW)
    files = {WEB: NEW.decode()}
    assert folders.renew(session, files) == (session, "")
    web.push(**{OTHER: b"another map\n"})
    assert folders.renew(session, files) == (session, "")
    assert disk.files(session.id)[WEB] == NEW
    web.push(**{WEB: b"[Service]\nport=80\nuser=web\n"})
    session, diff = folders.renew(session, files)
    assert session.base == "c2" and disk.files(session.id)[WEB] == b"[Service]\nport=80\nuser=web\n"
    assert "-port=80\n+port=8080" in diff and WEB in diff
    assert folders.renew(session, {}) == (session, "")

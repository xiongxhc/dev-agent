"""The launcher as a real process, with a fake codex and a temporary root."""

import hashlib
import io
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).parents[1] / "devagent/operate/launcher.py"
START = """import runpy, sys
from pathlib import Path
main = runpy.run_path(sys.argv[1])["main"]
sys.exit(main(sys.argv[3:], settings=Path(sys.argv[2]), stdin=sys.stdin.buffer, stdout=sys.stdout.buffer))
"""
SESSION = "01a2c12e-6174-7350-a6b0-354b3ee25975"
REQUEST = {"prompt": "Which port?", "schema": {"type": "object"}, "model": "gpt-5.6-luna", "effort": "low"}


def pack(*members, mode=0o644):
    """A tar of (name, content) pairs, or of (name, type, target) for everything that is not a file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content, *target in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if target:
                info.type, info.linkname = content, target[0]
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def names(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        return {os.path.normpath(member.name): member for member in tar if not member.isdir()}


def tree(folder):
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*")
            if path.is_file() and path.name != "lock"}


class Box:
    """One installation in a temporary folder."""

    user = None                                              # who runs the launcher, None: who runs the tests

    def __init__(self, folder, program):
        self.home, self.root, self.codex = folder / "home", folder / "root", folder / "codex"
        for path in (self.home, self.root, self.codex / "bin"):
            path.mkdir(parents=True)
        (self.codex / "bin/codex").symlink_to(program)
        self.settings, self.before = folder / "worker.json", ""      # before: code that runs ahead of the launcher
        self.configure()

    def configure(self, **changes):
        self.settings.write_text(json.dumps(
            {"root": str(self.root), "codex": str(self.codex), "hidden": [], "turn_seconds": 20, **changes}))

    def fake(self, code):
        """What codex does from now on."""
        (self.codex / "code.py").write_text(code)

    def start(self, *argv):
        return subprocess.Popen(
            [sys.executable, "-I", "-c", self.before + START, str(LAUNCHER), str(self.settings), *argv],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, user=self.user,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", "KEY": "not for Codex"})

    def run(self, *argv, stdin=b""):
        process = self.start(*argv)
        out, err = process.communicate(stdin, timeout=30)
        return process.returncode, out, err.decode()

    def turn(self, *argv, **changes):
        return self.run("turn", *argv, stdin=json.dumps({**REQUEST, **changes}).encode())


@pytest.fixture(scope="session")
def program(tmp_path_factory):
    """The codex of all tests, it runs the code beside it. macOS holds a new program back at its first
    start, sometimes for minutes, so there is only one and it starts here, where no time limit runs."""
    path = tmp_path_factory.mktemp("codex") / "codex"
    path.write_text(f"#!{sys.executable}\nimport json, os, signal, subprocess, sys, time\nfrom pathlib import Path\n"
                    "home, code = Path(os.environ['HOME']), Path(sys.argv[0]).parents[1] / 'code.py'\n"
                    "if code.exists(): exec(code.read_text())\n")
    path.chmod(0o755)
    subprocess.run([path], check=True)
    return path


@pytest.fixture
def box(tmp_path, program):
    return Box(tmp_path, program)


@pytest.fixture
def task(box):
    box.run("put", "7", stdin=pack(("repo/settings.toml", b"port = 8080")))
    return box


def until(condition, seconds=10):
    limit = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < limit, "waited too long"
        time.sleep(0.02)
    return value


def number_in(path):
    """The process ID a fake wrote into a file, once it is there."""
    return int(until(lambda: path.exists() and path.read_text()))


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    stat = Path(f"/proc/{pid}/stat")                         # in a container without an init a zombie stays
    return stat.exists() and ") Z " in stat.read_text()


@pytest.mark.parametrize("argv", [
    [], ["run", "7"], ["put"], ["put", ""], ["put", "1234567"], ["put", "-1"], ["put", "../7"], ["put", "7\n"],
    ["put", "٧"], ["put", "7", SESSION], ["get", "7/work"], ["turn"], ["turn", "7", "--last"],
    ["turn", "7", SESSION + "\n"], ["turn", "7", SESSION.replace("a", "*")], ["turn", "7", SESSION, "x"],
    ["drop", "7", "*"], ["drop", "."], ["stop", "7"], ["check", "7"],
    ["prune"], ["prune", "-1"], ["prune", "30", "7"],
])
def test_a_call_that_is_not_known_is_refused_before_a_file_is_read(box, argv):
    box.settings.unlink()
    assert box.run(*argv, stdin=json.dumps(REQUEST).encode())[0] == 2
    assert list(box.root.iterdir()) == []


@pytest.mark.parametrize("change", [
    {"model": ""}, {"model": "a b"}, {"model": "a\n"}, {"model": "--yolo"}, {"model": "a" * 101}, {"model": None},
    {"effort": "ultra"}, {"effort": ["low"]}, {"prompt": None}, {"prompt": "\ud800"}, {"schema": "{}"},
])
def test_a_turn_with_a_bad_request_touches_nothing(box, change):
    assert box.turn("7", **change)[0] == 2
    assert list(box.root.iterdir()) == []


def test_the_file_runs_alone_as_it_is_installed(tmp_path):
    copy = tmp_path / "dev-agent-worker"
    copy.write_bytes(LAUNCHER.read_bytes())
    done = subprocess.run([sys.executable, "-I", str(copy), "stop", "now"], capture_output=True, timeout=30)
    assert (done.returncode, done.stdout) == (2, b"")
    assert copy.read_text().startswith("#!/usr/bin/python3 -I\n")


def test_put_replaces_the_folder_and_get_returns_the_repo(box):
    assert box.run("put", "7", stdin=pack(("repo/old.txt", b"old"), ("note.txt", b"n")))[0] == 0
    code, _, err = box.run("put", "7", stdin=pack(("repo/docs/a b.md", b"text"), ("reference/x/c.py", b"pass")))
    assert (code, err) == (0, "")
    assert tree(box.root) == {"7/work/repo/docs/a b.md": b"text", "7/work/reference/x/c.py": b"pass"}
    code, out, err = box.run("get", "7")
    assert (code, err, list(names(out))) == (0, "", ["docs/a b.md"])
    assert box.run("get", "8")[:2] == (2, b"") and not (box.root / "8").exists()


def test_put_takes_only_regular_files(box, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("secret")
    data = pack(("link", tarfile.SYMTYPE, str(secret)), ("hard", tarfile.LNKTYPE, str(secret)),
                ("folder", tarfile.SYMTYPE, str(tmp_path)), ("folder/inside", b"x"), ("empty", tarfile.DIRTYPE, ""),
                ("device", tarfile.CHRTYPE, ""), ("pipe", tarfile.FIFOTYPE, ""), ("last", b"y"))
    assert box.run("put", "7", stdin=data)[0] == 0
    assert sorted(path.name for path in (box.root / "7/work").iterdir()) == ["folder", "last"]
    assert not (tmp_path / "inside").exists() and secret.read_text() == "secret"


def test_a_file_in_the_tar_brings_no_special_rights(box):
    assert box.run("put", "7", stdin=pack(("repo/tool", b"x"), mode=0o6777))[0] == 0
    assert (box.root / "7/work/repo/tool").stat().st_mode & 0o7777 == 0o755


@pytest.mark.parametrize("data", [
    pack(("a", b"1"), ("/absolute", b"2")), pack(("a", b"1"), ("../outside", b"2")), pack(("a/../../b", b"2")),
    pack(("a/../b", b"2")), pack(("..", tarfile.DIRTYPE, "")), pack(("a", b"1" * 3000))[:2000], b"", b"no tar" * 200,
])
def test_a_tar_that_cannot_be_used_changes_nothing(box, data):
    assert box.run("put", "7", stdin=data)[0] == 2
    assert [path.name for path in box.root.iterdir()] == ["lock"]
    box.run("put", "7", stdin=pack(("repo/a", b"before")))
    assert box.run("put", "7", stdin=data)[0] == 2
    assert tree(box.root) == {"7/work/repo/a": b"before"}


def test_get_sends_a_link_as_a_link(box, tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "login").write_text("do not send")
    box.run("put", "7", stdin=pack(("repo/a", b"1")))
    repo = box.root / "7/work/repo"
    (repo / "file").symlink_to(secret / "login")
    (repo / "folder").symlink_to(secret)
    os.link(repo / "a", repo / "b")
    os.mkfifo(repo / "pipe")
    code, out, _ = box.run("get", "7")
    found = names(out)
    assert code == 0 and found["file"].issym() and found["folder"].issym() and found["b"].islnk()
    assert found["pipe"].isfifo() and "folder/login" not in found and b"do not send" not in out
    repo.rename(repo.with_name("moved"))
    assert names(box.run("get", "7")[1]) == {}
    repo.symlink_to(secret)
    code, out, _ = box.run("get", "7")
    assert code == 0 and names(out)["."].issym() and b"do not send" not in out


def test_get_stops_after_50_mb(box):
    box.run("put", "7", stdin=pack(("repo/a", b"1")))
    os.truncate(box.root / "7/work/repo/a", 10**12)
    code, out, err = box.run("get", "7")
    assert (code, err) == (1, "more than 50 MB\n") and 50_000_000 < len(out) < 50_100_000


def test_put_replaces_a_folder_that_a_model_locked_and_nested(box):
    box.run("put", "7", stdin=pack(("repo/a/b", b"1")))
    work = box.root / "7/work"
    subprocess.run([sys.executable, "-c", "import os\nfor _ in range(1100): os.mkdir('d'); os.chdir('d')"],
                   cwd=work, check=True)
    (work / "repo/a").chmod(0o500)
    (work / "repo").chmod(0)
    work.chmod(0)
    code, _, err = box.run("put", "7", stdin=pack(("repo/new", b"2")))
    assert (code, err, tree(box.root)) == (0, "", {"7/work/repo/new": b"2"})
    assert list((box.root / "7").iterdir()) == [work] and not (box.root / "old").exists()


def test_put_has_the_new_folder_in_place_before_it_deletes_the_old_one(task):
    task.before = "import os\nos.unlink = lambda *_, **__: os._exit(9)\n"          # killed at the first file
    assert task.run("put", "7", stdin=pack(("repo/new", b"2")))[0] == 9
    assert tree(task.root / "7") == {"work/repo/new": b"2"}


@pytest.mark.parametrize("call", ["put", "drop"])
def test_what_a_killed_call_left_is_deleted_by_the_next_one(task, call):
    left = task.root / "old/some/repo"
    left.mkdir(parents=True)
    (left / "file").touch()
    left.chmod(0)
    assert task.run(call, "8", stdin=pack(("repo/a", b"1")))[0] == 0
    assert not (task.root / "old").exists()

SHOW = """
print(json.dumps({"args": sys.argv[1:], "folder": os.getcwd(), "prompt": sys.stdin.read(), "env": dict(os.environ),
                  "leader": os.getpid() == os.getpgrp(),
                  "schema": json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())}))
"""


@pytest.mark.parametrize("session", [None, SESSION])
def test_a_turn_starts_codex_exactly_as_tested(task, session):
    task.fake(SHOW)
    work, extra = str(task.root / "7/work"), [session] if session else []
    code, out, err = task.turn("7", *extra, prompt="Grüße\n" + "x" * 1_000_000)
    seen = json.loads(out)
    assert (code, err, seen["folder"], seen["leader"]) == (0, "", os.path.realpath(work), True)
    assert seen["prompt"] == "Grüße\n" + "x" * 1_000_000 and seen["schema"] == {"type": "object"}
    env = {name: value for name, value in seen["env"].items() if name != "__CF_USER_TEXT_ENCODING"}
    assert env == {"HOME": str(task.home), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    schema = seen["args"][-2 - len(extra)]
    assert not schema.startswith(work) and seen["args"] == [
        "exec", *(["resume"] if session else []), "--json", "--skip-git-repo-check", "-m", "gpt-5.6-luna",
        "-c", 'default_permissions="w"',
        "-c", f'permissions.w.filesystem={{":minimal"="read","{task.codex}"="read","{work}"="write"}}',
        "-c", "permissions.w.network.enabled=false",
        "-c", 'approval_policy="never"', "-c", 'model_reasoning_effort="low"', "-c", 'web_search="disabled"',
        "-c", "project_doc_max_bytes=0", "--disable", "apps", "--disable", "plugins", "--disable", "view_image",
        "--disable", "browser_use", "--disable", "computer_use", "--disable", "image_generation",
        "--disable", "multi_agent", "--disable", "memories", "--output-schema", schema, *extra, "-"]


def test_a_turn_passes_on_what_codex_says_and_its_exit_code(task):
    task.fake("print('{}'); print('no rollout found', file=sys.stderr); sys.exit(1)")
    assert task.turn("7", SESSION) == (1, b"{}\n", "no rollout found\n")
    assert task.turn("8")[0] == 2 and not (task.root / "8").exists()


# A child that ignores every signal it can, in the group of codex.
CHILD = """
child = subprocess.Popen([sys.executable, "-c", '''
import signal, time
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(number, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(60)'''], stdout=subprocess.PIPE, **options)
child.stdout.readline()
(home / "child").write_text(str(child.pid))
"""


def test_nothing_is_left_after_a_turn_that_went_well(task):
    task.fake("options = {}" + CHILD)
    assert task.turn("7")[0] == 0
    until(lambda: gone(number_in(task.home / "child")))


def test_nothing_is_left_after_a_turn_that_took_too_long(task):
    task.configure(turn_seconds=5)              # enough for two interpreters to start on a busy machine
    task.fake("options = {}" + CHILD + "print('started', flush=True); time.sleep(60)")
    assert task.turn("7") == (124, b"started\n", "took too long\n")
    until(lambda: gone(number_in(task.home / "child")))
    assert (task.root / "lock").read_bytes() == b""


def test_what_was_not_used_for_a_month_is_deleted(task):
    """Also a session whose number nobody has learned, because its first turn was stopped."""
    for name in ("8", "9"):
        task.run("put", name, stdin=pack(("repo/a", b"a")))
    (task.root / "9/schema.json").write_text("{}")           # its last turn was today
    folder, long_ago = task.home / ".codex/sessions/2026/11", time.time() - 31 * 86400
    folder.mkdir(parents=True)
    files = [folder / f"rollout-2026-11-01T10-00-00-{SESSION[:-1]}{end}.jsonl" for end in "123"]
    for path in files:
        path.write_text("what people wrote")
    for path in (task.root / "7", task.root / "9", *files[:2]):
        os.utime(path, (long_ago, long_ago))
    task.fake("""
with open(home / "deleted", "a") as file: print(*sys.argv[1:], file=file)
sys.exit(sys.argv[-1].endswith("1"))""")                     # one that Codex cannot delete keeps no other
    assert task.run("prune", "30") == (1, b"", "Codex could not delete the session, only its file is gone\n")
    assert sorted(path.name for path in task.root.iterdir()) == ["8", "9", "lock"]
    assert list(folder.iterdir()) == files[2:]
    assert sorted((task.home / "deleted").read_text().split("\n")[:2]) == [
        f"delete --force {SESSION[:-1]}{end}" for end in "12"]
    assert task.run("prune", "30") == (0, b"", "")


HANGS = """
import runpy, sys
def run_path(path, real=runpy.run_path):                     # deleting a session takes too long here
    names = real(path)["main"].__globals__
    def drop(root, task, session, *rest):
        print("tried", file=sys.stderr, flush=True)
        raise names["End"](124, "took too long")
    names["_drop"] = drop
    return names
runpy.run_path = run_path
"""


def test_a_codex_that_hangs_holds_up_the_deletion_only_once(task):
    """Every session would take a minute, and no turn could begin in all that time."""
    folder, long_ago = task.home / ".codex/sessions", time.time() - 31 * 86400
    folder.mkdir(parents=True)
    for end in "123":
        (folder / f"rollout-{SESSION[:-1]}{end}.jsonl").touch()
        os.utime(folder / f"rollout-{SESSION[:-1]}{end}.jsonl", (long_ago, long_ago))
    task.before = HANGS
    assert task.run("prune", "30") == (124, b"", "tried\ntook too long\n")


DISK = """
import os, runpy
from pathlib import Path
from types import SimpleNamespace
def run_path(path, real=runpy.run_path):                     # a turn may take 1 MB here
    found = real(path)
    found["main"].__globals__["SPACE"] = 1_000_000
    return found
def statvfs(path):                                           # {0}/other is what another program writes
    used = sum(each.stat().st_size for each in Path({0!r}).rglob("*") if each.is_file())
    return SimpleNamespace(f_bavail={1} - used, f_frsize=1)
runpy.run_path, os.statvfs = run_path, statvfs
"""


def small_disk(task, free=10_000_000):
    """Gives the path at which another program writes."""
    task.before = DISK.format(str(task.root.parent), free)
    return str(task.root.parent / "other")


@pytest.mark.parametrize("free, takes, place, left", [
    (10_000_000, 1_100_000, "big", {"repo/settings.toml"}), (10_000_000, 1_100_000, "repo/big", None),
    (800_000, 500_000, "big", {"repo/settings.toml"})], ids=["beside", "among its files", "nearly full before"])
def test_a_turn_that_fills_the_disk_ends_and_gives_the_space_back(task, free, takes, place, left):
    small_disk(task, free)
    task.fake(f"open({place!r}, 'wb').write(bytes({takes})); time.sleep(60)")
    assert task.turn("7") == (123, b"", "used too much space on the disk\n")
    if left is None:                                         # among its files, so no other call would see it
        assert task.run("get", "7")[0] == 2 and not (task.root / "7/work").exists()
    else:
        assert set(tree(task.root / "7/work")) == left


def test_what_another_program_takes_ends_no_turn_and_costs_no_file(task):
    other = small_disk(task)
    task.fake(f"""
Path("repo/new").write_text("b")
for size in (1_300_000, 2_600_000): Path({other!r}).write_bytes(bytes(size)); time.sleep(.5)
Path("repo/new").write_text("c")""")
    assert task.turn("7") == (0, b"", "")
    assert tree(task.root / "7/work")["repo/new"] == b"c"


def test_a_turn_ends_with_its_files_when_the_disk_is_nearly_full(task):
    """Also when nobody can see who takes the space: a file that is open and deleted is in no folder."""
    other = small_disk(task)
    task.fake(f"Path('repo/new').write_text('b'); Path({other!r}).write_bytes(bytes(9_500_000)); time.sleep(60)")
    assert task.turn("7") == (122, b"", "the disk is nearly full\n")
    assert tree(task.root / "7/work")["repo/new"] == b"b"


@pytest.mark.parametrize("leaves, code", [
    ("Path('log').mkdir(); Path('log/big').write_bytes(bytes(600_000))", 0),
    ("Path('log').mkdir(); Path('log/big').write_bytes(bytes(3_000_000)); time.sleep(60)", 123),
    ("Path('tmp/x').mkdir(parents=True); os.chmod('tmp/x', 0)", 0),
    ("Path('repo/x').mkdir(); os.chmod('repo/x', 0)", 0)],
    ids=["much beside", "too much beside", "locked beside", "locked among its files"])
def test_no_folder_that_a_turn_leaves_costs_its_changes(task, leaves, code):
    """A test that takes rights away and is broken off leaves a locked folder."""
    small_disk(task)
    task.fake(f"Path('repo/new').write_text('b'); {leaves}")
    assert task.turn("7")[0] == code and os.listdir(task.root / "7/work") == ["repo"]
    code, data, _ = task.run("get", "7")
    assert code == 0 and {"new", "settings.toml"} <= {name.removeprefix("./") for name in names(data)}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_a_file_that_a_turn_locked_is_still_named_when_it_is_read(task):
    small_disk(task)
    task.fake("os.chmod('repo/settings.toml', 0)")
    assert task.turn("7")[0] == 0
    code, _, said = task.run("get", "7")
    assert code == 1 and "PermissionError" in said           # what the controller tells the model about


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_a_folder_that_cannot_be_measured_is_the_doing_of_the_turn(task):
    other = small_disk(task)
    task.fake(f"Path('repo/a').mkdir(); os.chmod('repo/a', 0); Path({other!r}).write_bytes(bytes(1_300_000)); "
              "time.sleep(60)")
    assert task.turn("7")[0] == 123 and (task.root / "7/work/repo/a").exists()     # no model runs any more: it is small


def test_what_a_turn_leaves_beside_its_files_is_deleted(task):
    task.fake("""
Path("reference/web").mkdir(parents=True); Path("log/deep").mkdir(parents=True)
for name in ("reference/web/a", "repo/new", "log/deep/a", "note"): Path(name).write_text("x" * 100)
Path("link").symlink_to("/etc")""")
    assert task.turn("7") == (0, b"", "")
    assert sorted(os.listdir(task.root / "7/work")) == ["reference", "repo"]
    assert set(tree(task.root / "7/work")) == {"repo/settings.toml", "repo/new", "reference/web/a"}
    assert not (task.root / "old").exists() and Path("/etc").exists()


RUNNING = "options = {}" + CHILD + "print('started', flush=True); time.sleep(60)"


def begin(box, *argv):
    """Starts a turn and returns when its codex and the stubborn child run."""
    process = box.start("turn", *argv)
    process.stdin.write(json.dumps(REQUEST).encode())
    process.stdin.close()
    process.stdin = None
    assert process.stdout.readline() == b"started\n"
    return process


def test_what_codex_leaves_running_cannot_go_on_writing(task):
    """The child waits until codex is gone, then it fills the pipe they share for ever."""
    task.fake("""
code = "import os, sys; sys.stdin.read()\\nwhile True: os.write(1, b'x' * 1_000_000)"
subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE)
print("started", flush=True); time.sleep(1)""")
    launcher, size = begin(task, "7"), 0
    while size < 1_000_000 and (data := launcher.stdout.read1(30_000)):
        size += len(data)
        time.sleep(0.005)                                    # slowly, so that there is always more to read
    launcher.stdout.close()
    assert size < 1_000_000 and launcher.wait(timeout=10) == 0


def test_stop_ends_the_turn_and_only_then_the_next_one_starts(task):
    task.fake(RUNNING)
    first = begin(task, "7")
    assert task.turn("7") == (75, b"", "another call is running\n")
    assert task.run("stop") == (0, b"", "")
    until(lambda: gone(number_in(task.home / "child")))
    assert first.wait(timeout=10) == 137
    task.fake("print('next')")
    assert task.turn("7") == (0, b"next\n", "")


@pytest.mark.parametrize("call", ["put", "get", "drop"])
def test_nobody_touches_a_folder_while_a_turn_runs(task, call):
    task.fake(RUNNING)
    launcher = begin(task, "7")
    assert task.run(call, "7", stdin=pack(("repo/new", b"2"))) == (75, b"", "another call is running\n")
    assert launcher.poll() is None and "7/work/repo/settings.toml" in tree(task.root)
    task.run("stop")
    launcher.wait(timeout=10)


@pytest.mark.parametrize("call", [["stop"], ["get", "7"], ["drop", "7"]], ids=["stop", "get", "drop"])
def test_what_an_ended_launcher_left_beside_the_files_is_deleted_by_the_next_call(task, call):
    """A stop ends it together with its turn, before it can do that itself."""
    task.fake("Path('log').mkdir(); Path('log/a').write_text('a'); Path('repo/new').write_text('b'); "
              "print('started', flush=True); time.sleep(60)")
    launcher = begin(task, "7")
    launcher.kill()
    launcher.wait()
    assert task.run(*call)[0] == 0 and not (task.root / "turn").exists()
    if call != ["drop", "7"]:
        assert os.listdir(task.root / "7/work") == ["repo"] and tree(task.root / "7/work")["repo/new"] == b"b"


def test_a_turn_after_an_ended_launcher_says_when_its_folder_had_to_go(task):
    """The tidying before it can delete just this folder, and then the caller has to fill a new one."""
    small_disk(task)
    task.fake("Path('repo/big').write_bytes(bytes(600_000)); print('started', flush=True); time.sleep(60)")
    launcher = begin(task, "7")
    launcher.kill()
    launcher.wait()
    task.fake("")
    assert task.turn("7") == (2, b"", "no such task\n")


def test_stop_without_a_turn_is_fine(box):
    assert box.run("stop") == (0, b"", "")


@pytest.mark.parametrize("call", ["turn", "stop", "put", "get", "drop"])
def test_what_a_killed_launcher_left_is_ended_by_the_next_call(task, call):
    task.fake(RUNNING)
    launcher = begin(task, "7")
    launcher.kill()
    launcher.wait()
    child = number_in(task.home / "child")
    assert not gone(child)
    task.fake("print('next')")
    argv, stdin = [call, "7"][:1 if call == "stop" else 2], pack(("repo/a", b"1"))
    assert (task.turn("7") if call == "turn" else task.run(*argv, stdin=stdin))[0] == 0
    until(lambda: gone(child))
    assert (task.root / "lock").read_bytes() == b""


@pytest.mark.skipif(os.geteuid() == 0, reason="root is always refused")
def test_a_folder_is_touched_only_when_killed_processes_are_gone(task):
    """A killed process may still finish a system call. The stand-ins note what happens in which order, and
    the signal to every process of the user is only noted. With them this runs on a Mac too."""
    notes, left = task.home / "notes", subprocess.Popen(["sleep", "60"], start_new_session=True)
    (task.root / "lock").write_text(str(left.pid))
    task.configure(user=pwd.getpwuid(os.geteuid()).pw_name)
    task.before = f"""
import os, runpy, selectors, socket, subprocess, sys, tarfile, tempfile
def note(text):
    with open({str(notes)!r}, "a") as file: print(text, file=file)
def kill(target, number, real=os.kill):
    note(f"end {{target}}")
    if target != -1: real(target, number)
def listdir(path=".", real=os.listdir):
    note(f"look into {{path}}")
    return [] if path == "/proc" else real(path)
os.kill, os.listdir, sys.platform = kill, listdir, "linux"
"""
    assert task.run("get", "7")[0] == 0 and left.wait(timeout=10) == -9
    assert notes.read_text().splitlines()[:4] == [
        f"end -{left.pid}", "end -1", "look into /proc", f"look into {task.root / '7/work/repo'}"]


def test_a_launcher_that_is_told_to_end_ends_its_turn(task):
    task.fake(RUNNING)
    launcher = begin(task, "7")
    launcher.terminate()
    assert launcher.wait(timeout=10) == 143
    until(lambda: gone(number_in(task.home / "child")))


def test_a_signal_while_codex_is_starting_leaves_nothing(task):
    task.fake("time.sleep(60)")
    task.before = f"""
import subprocess, sys
class Interrupted(subprocess.Popen):
    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        open({str(task.home / "codex")!r}, "w").write(str(self.pid))
        sys.exit(143)
subprocess.Popen = Interrupted
"""
    assert task.turn("7")[0] == 143
    until(lambda: gone(number_in(task.home / "codex")))
    assert (task.root / "lock").read_bytes() == b""


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_turn_that_writes_without_end_is_ended(task, stream):
    task.fake(f"while True: sys.{stream}.write('x' * 1_000_000)")
    code, out, err = task.turn("7")
    assert code == 1 and err.endswith("more than 50 MB\n") and 50_000_000 < len(out) + len(err) < 50_200_000


def test_a_child_that_left_the_group_does_not_hold_up_the_turn(task):
    task.fake("""
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
(home / "child").write_text(str(child.pid)); print("done")""")
    begun = time.monotonic()
    try:
        assert task.turn("7") == (0, b"done\n", "")
        assert time.monotonic() - begun < 30
    finally:
        os.kill(number_in(task.home / "child"), 9)           # without a user of its own nobody else can


# Runs ahead of the launcher where a test names a user: a mistake there must not end what this account runs.
GUARD = """
import os, sys
def kill(target, number, real=os.kill):
    if target == -1: sys.exit("this would have ended every process of the user")
    real(target, number)
os.kill = kill
"""


@pytest.mark.parametrize("call", ["put 7", "turn 7", "get 7", f"drop 7 {SESSION}", "stop", "check"])
def test_settings_for_another_user_refuse_every_call(task, call):
    task.fake("(home / 'started').touch()")
    (task.home / ".codex/sessions").mkdir(parents=True)
    (task.home / f".codex/sessions/{SESSION}.jsonl").touch()
    left = subprocess.Popen(["sleep", "60"], start_new_session=True)      # as if a killed launcher had left it
    try:
        (task.root / "lock").write_text(str(left.pid))
        before = sorted(task.root.rglob("*")), sorted(task.home.rglob("*")), tree(task.root)
        task.before = GUARD
        for name in ("somebody-else", "root", "", None):                  # root is refused even by its own name
            task.configure(user=name)
            launcher = task.start(*call.split())
            assert launcher.wait(timeout=30) == 2                         # stdin is still open: it was not read
            assert launcher.communicate() == (b"", b"the settings are for another user\n")
        assert before == (sorted(task.root.rglob("*")), sorted(task.home.rglob("*")), tree(task.root))
        with pytest.raises(subprocess.TimeoutExpired):
            left.wait(timeout=0.2)
    finally:
        left.kill()
        left.wait()


@pytest.mark.skipif(os.geteuid() == 0, reason="root is always refused")
def test_settings_for_this_user_are_accepted(box):
    box.before = GUARD
    box.configure(user=pwd.getpwuid(os.geteuid()).pw_name)
    assert box.run("put", "7", stdin=pack(("repo/a", b"1"))) == (0, b"", "")


@pytest.fixture
def own(program):
    """An installation under a user that runs nothing else and has no name of its own on this machine."""
    with tempfile.TemporaryDirectory() as folder:
        os.chmod(folder, 0o755)
        box = Box(Path(folder), shutil.copy(program, f"{folder}/program"))
        box.user = 61234
        box.configure(user="spare")
        box.before = "import pwd\npwd.getpwuid = lambda uid: pwd.struct_passwd(('spare', '', uid, uid, '', '', ''))\n"
        for path in (box.home, box.root):
            os.chown(path, box.user, box.user)
        yield box


spare_user = pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="needs root on Linux")


@spare_user
@pytest.mark.parametrize("end", ["success", "stop", "killed launcher"])
def test_with_a_user_of_its_own_not_even_a_detached_child_is_left(own, end):
    own.run("put", "7", stdin=pack(("repo/a", b"1")))
    detached = "options = {'start_new_session': True}" + CHILD
    if end == "success":
        own.fake(detached)
        assert own.turn("7")[0] == 0
    else:
        own.fake(detached + "print('started', flush=True); time.sleep(60)")
        launcher = begin(own, "7")
        if end == "stop":
            assert own.run("stop") == (0, b"", "")
        else:
            launcher.kill()
        launcher.wait(timeout=10)
        child = number_in(own.home / "child")
        own.fake("print('next')")
        assert own.turn("7") == (0, b"next\n", "")
        until(lambda: gone(child))
    until(lambda: gone(number_in(own.home / "child")))


STRANGER = "this user runs other processes, the end of a turn would end them\n"


@spare_user
def test_a_turn_does_not_start_beside_a_stranger_and_spares_it(own):
    """A container on the same machine can have a user with the same number."""
    own.run("put", "7", stdin=pack(("repo/a", b"1")))
    own.fake("print('ran')")
    stranger = subprocess.Popen(["sleep", "60"], user=own.user)
    try:
        assert own.turn("7") == (2, b"", STRANGER) and stranger.poll() is None
        assert own.run("drop", "8", SESSION)[0] == 0 and stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()
    assert own.turn("7") == (0, b"ran\n", "")


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="needs an ordinary user on Linux")
def test_a_turn_does_not_start_for_a_user_who_does_more_than_that(task):
    task.before = GUARD
    task.configure(user=pwd.getpwuid(os.geteuid()).pw_name)               # who runs at least these tests
    task.fake("(home / 'started').touch()")
    assert task.turn("7") == (2, b"", STRANGER) and not (task.home / "started").exists()


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_the_time_limit_holds_when_nobody_reads(task, stream):
    task.configure(turn_seconds=5)
    task.fake(RUNNING.removesuffix("time.sleep(60)")
              + f"\nwhile True: print('x' * 1000, file=sys.{stream}, flush=True)")
    launcher = begin(task, "7")                              # reads the first line and then no more
    assert launcher.wait(timeout=20) == 124
    until(lambda: gone(number_in(task.home / "child")))
    assert (task.root / "lock").read_bytes() == b""


def test_the_time_limit_holds_for_get_when_nobody_reads(box):
    box.run("put", "7", stdin=pack(("repo/a", b"x" * 400_000)))           # more than a pipe holds
    box.configure(turn_seconds=1)
    assert box.start("get", "7").wait(timeout=20) == 124


def test_the_time_limit_holds_for_a_call_that_waits_for_its_input(box):
    box.configure(turn_seconds=1)
    assert box.start("put", "7").wait(timeout=20) == 124
    assert not (box.root / "7").exists() and not (box.root / "old").exists()


def test_a_turn_ends_when_nobody_reads_it_any_more(task):
    task.fake(RUNNING.removesuffix("time.sleep(60)") + "\nwhile True: print('x' * 1000, flush=True)")
    launcher = begin(task, "7")
    launcher.stdout.close()
    assert launcher.wait(timeout=15) != 0
    until(lambda: gone(number_in(task.home / "child")))


def test_drop_deletes_the_folder_and_the_session(task):
    day = task.home / ".codex/sessions/2026/12/29"
    day.mkdir(parents=True)
    for name in (f"{SESSION}.jsonl", f"{SESSION}.jsonl.zst", "11111111-2222-3333-4444-555555555555.jsonl"):
        (day / f"rollout-2026-12-29T10-00-00-{name}").write_text("x")
    assert task.run("drop", "7")[0] == 0
    assert [path.name for path in task.root.iterdir()] == ["lock"] and len(list(day.iterdir())) == 3
    task.fake("(home / 'args').write_text(json.dumps(sys.argv[1:]))")
    assert task.run("drop", "7", SESSION) == (0, b"", "")
    assert json.loads((task.home / "args").read_text()) == ["delete", "--force", SESSION]
    assert [path.name[-42:-6] for path in day.iterdir()] == ["11111111-2222-3333-4444-555555555555"]
    assert (task.root / "lock").read_bytes() == b""          # otherwise a later call ends whoever has this number then


# A codex whose sandbox refuses every path of the test but the given ones, and every connection but the given kinds.
CHECKED = """
if sys.argv[1:] == ["--version"]: print("codex-cli 0.167.0")
elif sys.argv[1:] == ["login", "status"]: sys.exit(0 if (home / ".codex/auth.json").exists() else 1)
elif sys.argv[1] == "sandbox":
    end = sys.argv.index("--")
    (home / "sandbox").write_text(json.dumps([os.getcwd(), sys.argv[2:end]]))
    command = sys.argv[end + 1:]
    script = command.index("-c") + 1
    command[script] = f'''
import sys
def guard(event, args):
    if event in ("open", "os.listdir"):
        path = str(args[0])
        if path.startswith({BOX!r}) and not path.startswith(tuple({OPEN!r})): raise PermissionError(13, "hidden")
    if event == "socket.connect" and type(args[1]) not in {KINDS}: raise PermissionError(13, "no network")
sys.addaudithook(guard)
''' + command[script]
    os.execv(command[0], command)
"""


def checked(box, *, reachable=(), kinds="()"):
    opened = [str(path) for path in reachable]
    box.fake(f"BOX, OPEN, KINDS = {str(box.root.parent)!r}, {opened!r}, {kinds!r}\n" + CHECKED)
    code, out, err = box.run("check")
    assert (code, err) == (0, "") and not [path for path in box.root.iterdir() if path.is_dir()]
    found = json.loads(out)
    assert found.pop("launcher") == hashlib.sha256(LAUNCHER.read_bytes()).hexdigest()
    return found


@pytest.fixture
def secrets(box):
    """Hidden paths of every kind, each of them there. A socket needs a short path."""
    (box.home / ".codex").mkdir()
    (box.home / ".codex/auth.json").write_text("{}")
    folder = box.root.parent / "keys"
    folder.mkdir()
    (folder / "key").write_text("k")
    with tempfile.TemporaryDirectory(dir="/tmp") as short, socket.socket(socket.AF_UNIX) as server:
        server.bind(f"{short}/s")
        box.configure(hidden=[str(folder), str(folder / "key"), f"{short}/s", "/no/such/path"])
        yield {"folder": folder, "key": folder / "key", "socket": f"{short}/s", "server": server}


def test_check_finds_nothing_when_the_sandbox_holds(box, secrets):
    assert checked(box) == {"version": "codex-cli 0.167.0", "login": True, "problems": []}
    folder, args = json.loads((box.home / "sandbox").read_text())
    folder = folder.replace(os.path.realpath(box.root), str(box.root))
    assert args == [
        "-c", 'default_permissions="w"',
        "-c", f'permissions.w.filesystem={{":minimal"="read","{box.codex}"="read","{folder}"="write"}}',
        "-c", "permissions.w.network.enabled=false"]


def test_check_reports_every_leak(box, secrets):
    key, folder = str(secrets["key"]), str(secrets["folder"])
    assert checked(box, reachable=[key])["problems"] == [f"the sandbox can reach {key}"]
    assert checked(box, reachable=[folder])["problems"] == [f"the sandbox can reach {path}" for path in (folder, key)]
    assert checked(box, kinds="(str,)")["problems"] == [f"the sandbox can reach {secrets['socket']}"]
    secrets["server"].listen()                               # before this its server was down, which counts too
    assert checked(box, kinds="(str,)")["problems"] == [f"the sandbox can reach {secrets['socket']}"]
    assert checked(box, reachable=[box.root])["problems"] == ["the sandbox can reach another task's folder"]
    assert checked(box, reachable=[box.home])["problems"] == ["the sandbox can reach the Codex login"]
    assert checked(box, kinds="(tuple,)")["problems"] == ["the sandbox has a network"]


def test_check_reports_a_missing_login(box):
    assert checked(box) == {"version": "codex-cli 0.167.0", "login": False, "problems": []}


def test_check_reports_a_test_that_did_not_run(box):
    box.fake("print('no user namespace', file=sys.stderr); sys.exit(1)")
    code, out, _ = box.run("check")
    assert (code, json.loads(out)["problems"]) == (0, ["the sandbox test did not run: no user namespace"])
    (box.codex / "bin/codex").unlink()
    result = json.loads(box.run("check")[1])
    assert not result["login"] and result["problems"][0].startswith("the sandbox test did not run: ")


def test_check_says_when_the_network_cannot_be_tested(box):
    box.before = "import socket\nsocket.create_server = lambda address: (s := socket.socket(), s.bind(address))[0]\n"
    assert checked(box)["problems"] == ["network test not possible"]


def test_what_a_killed_drop_left_is_ended_by_the_next_call(task):
    task.fake("options = {}" + CHILD + "time.sleep(60)")
    launcher = task.start("drop", "7", SESSION)
    child = number_in(task.home / "child")
    launcher.kill()
    launcher.wait()
    assert not gone(child) and task.run("stop") == (0, b"", "")
    until(lambda: gone(child))
    assert (task.root / "lock").read_bytes() == b""


@spare_user
@pytest.mark.parametrize("end", ["success", "killed launcher"])
def test_a_turn_starts_after_a_drop_that_left_a_process(own, end):
    own.run("put", "8", stdin=pack(("repo/a", b"1")))
    own.fake("options = {'start_new_session': True}" + CHILD + ("" if end == "success" else "time.sleep(60)"))
    launcher = own.start("drop", "7", SESSION)
    child = number_in(own.home / "child")
    if end == "killed launcher":
        launcher.kill()
    assert launcher.wait(timeout=20) == (0 if end == "success" else -9)
    own.fake("print('ran')")
    assert own.turn("8") == (0, b"ran\n", "")
    until(lambda: gone(child))


def test_drop_says_when_codex_could_not_delete_the_session(task):
    saved = task.home / f".codex/sessions/2026/12/29/rollout-2026-12-29T10-00-00-{SESSION}.jsonl"
    saved.parent.mkdir(parents=True)
    saved.touch()
    task.fake("sys.exit(1)")                                 # it also does that for a session it does not know
    assert task.run("drop", "7", SESSION) == (1, b"", "Codex could not delete the session, only its file is gone\n")
    assert not saved.exists() and not (task.root / "7").exists()
    assert task.run("drop", "7", SESSION) == (0, b"", "")

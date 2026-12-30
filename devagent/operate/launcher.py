#!/usr/bin/python3 -I
"""Runs Codex for the chat service under the worker's own user.

The controller has the keys and no model, the worker has a model and no keys. This file is the only
program the controller may start as the worker's user, so it is installed alone, without the package.
What lies in a task's folder was written by a model and is hostile. Files travel only as a tar stream.

    put <id>                       replaces <root>/<id>/work with the regular files of the tar on stdin
    turn <id> [<codex session>]    runs one Codex turn there, stdin {"prompt", "schema", "model", "effort"}
    get <id>                       writes a tar of <root>/<id>/work/repo to stdout, links as links
    drop <id> [<codex session>]    deletes the folder and the session, also its text in Codex's databases
    prune <days>                   deletes the folders and sessions that were not used for so many days
    stop                           ends the running turn with everything it started
    check                          prints {"version", "login", "problems", "launcher": the checksum of this file}

The settings are a JSON file that only root may write: "root", "codex" (its install folder), "hidden" (what
the sandbox must not reach), "turn_seconds" and, if wanted, "user". That is the name of a user who runs nothing
else. Then a turn ends every process of this user, so nothing the model started can hide. Every call by
somebody else is refused, and by root as well. A number that no container on the machine uses keeps such a
user apart. It has to be so: after a killed launcher the next call ends all processes with this number, before
it can tell whose they are. With /bin/sh as login shell every command of the model fails, /usr/sbin/nologin works.

Exit codes: 2 the call cannot be used and nothing was done, 75 another call works in a task's folder,
122 the disk is nearly full, 123 the turn used too much of it, 124 it took too long. Otherwise a turn ends with the
exit code of Codex.
"""

import fcntl
import hashlib
import io
import json
import os
import pwd
import re
import select
import selectors
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath

TASK = re.compile(r"[0-9]{1,6}")
SESSION = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MODEL = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}")      # a leading "-" would be an option for Codex
EFFORTS = ("low", "medium", "high", "xhigh")
CALLS = {"put": (TASK,), "turn": (TASK, SESSION), "get": (TASK,), "drop": (TASK, SESSION),
         "prune": (TASK,), "stop": (), "check": ()}
DISABLED = ("apps", "plugins", "view_image", "browser_use", "computer_use", "image_generation", "multi_agent",
            "memories")                                      # they would bring the words of one chat into another
LIMIT = 50_000_000                                           # bytes one call may write
SPACE = 1_000_000_000                                        # bytes that a turn may take from the disk
ALIVE = re.compile(rb"^State:\t[^ZX].*^Uid:\t(\d+)\t\d+\t(\d+)", re.M | re.S)       # real and saved user

# Runs inside the sandbox and prints what it can reach. A socket that refuses counts, only its server is down.
PROBE = """
import errno, json, os, socket, stat, sys
port, paths = json.loads(sys.argv[1])

def reached(path):
    for attempt in (lambda: open(path, "rb"), lambda: os.listdir(path),
                    lambda: socket.socket(socket.AF_UNIX).connect(path)):
        try:
            attempt()
            return True
        except OSError as error:
            refused = error.errno in (errno.ECONNREFUSED, errno.EPROTOTYPE)
    return refused and stat.S_ISSOCK(os.stat(path).st_mode)

try:
    socket.create_connection(("127.0.0.1", port), 5)
    network = True
except OSError:
    network = False
print(json.dumps([network, [path for path in paths if reached(path)]]))
"""


class End(Exception):
    """Ends the call. The arguments are the exit code and a text for stderr."""


class Limited:
    """A stream that ends the call after LIMIT bytes, because a model decides how much is written."""

    def __init__(self, stream):
        # Past the buffer. What stays in it is written at the exit, and that waits for ever if nobody reads.
        self.stream, self.left = getattr(stream, "raw", stream), LIMIT

    def write(self, data):
        rest = memoryview(data)
        try:
            while rest:
                rest = rest[self.stream.write(rest):]
        except End:                                          # the time is over because nobody reads, so nothing
            self.stream = io.BytesIO()                       # more goes out: tarfile writes its rest at the end
            raise
        self.left -= len(data)
        if self.left < 0:
            raise End(1, "more than 50 MB")


def _checked(argv):
    patterns = CALLS.get(argv[0]) if argv else None
    values = argv[1:]
    if (patterns is None or not min(1, len(patterns)) <= len(values) <= len(patterns)
            or not all(pattern.fullmatch(value) for pattern, value in zip(patterns, values))):
        raise End(2, "unknown call or bad argument")
    return argv[0], *values


def _request(stdin):
    """The prompt as bytes, and the rest of what a turn needs."""
    try:
        request = json.loads(stdin.read())
        prompt, schema, model, effort = (request[name] for name in ("prompt", "schema", "model", "effort"))
        if isinstance(schema, dict) and MODEL.fullmatch(model) and effort in EFFORTS:
            return prompt.encode(), schema, model, effort
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise End(2, "bad request on stdin")


def _aside(root, folder):
    """Moves a folder into <root>/old, where _sweep deletes it. Without write permission it could not move."""
    os.chmod(folder, 0o700)
    place = tempfile.mkdtemp(dir=root / "old")
    os.rename(folder, place)                                 # takes the place of the empty folder
    return place


def _sweep(root):
    """Deletes all that was moved aside, also by a call that was killed before it came to this. A model can
    nest folders too deep for rmtree, so each one moves up first: no path gets long and nothing recurses."""
    folders = [entry.path for entry in os.scandir(root / "old")]
    for folder in folders:                                   # grows while it runs
        for entry in list(os.scandir(folder)):
            if entry.is_dir(follow_symlinks=False):
                folders.append(_aside(root, entry.path))
            else:
                os.unlink(entry.path)
        os.rmdir(folder)
    os.rmdir(root / "old")


def _put(root, task, stdin):
    new, work = tempfile.mkdtemp(dir=root / "old"), task / "work"
    try:
        with tarfile.open(fileobj=stdin, mode="r|") as tar:
            for member in tar:
                name = PurePosixPath(member.name)
                if name.is_absolute() or ".." in name.parts:
                    raise End(2, "a name in the tar is absolute or contains '..'")
                if member.isreg():
                    tar.extract(member, new, filter="data")
    except tarfile.TarError as error:
        raise End(2, f"unusable tar: {error}") from None
    task.mkdir(exist_ok=True)
    if work.exists():
        _aside(root, work)
    os.rename(new, work)


def _get(task, stdout):
    repo = task / "work" / "repo"
    if not repo.parent.exists():
        raise End(2, "no such task")
    with tarfile.open(fileobj=Limited(stdout), mode="w|") as tar:
        if os.path.lexists(repo):
            tar.add(repo, ".")                               # names as in the repo; a link stays a link


def sandbox_args(folder, codex):
    """The sandbox as it was tested on a real machine: the task's folder, Codex itself, no network."""
    return ["-c", 'default_permissions="w"',
            "-c", f'permissions.w.filesystem={{":minimal"="read","{codex}"="read","{folder}"="write"}}',
            "-c", "permissions.w.network.enabled=false"]


def _kill(group, own_user):
    """A child that left the group can only be found by its user. If that user exists for the worker
    alone, everything it runs ends; on Linux -1 means that and spares the caller."""
    for target in [-group] * (group > 1) + [-1] * own_user:
        try:
            os.kill(target, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):        # macOS says the second for a group of zombies
            pass


def _alone():
    """False if this user still runs something else after two seconds. What was just ended needs a moment,
    and so does another call that finds the lock taken. Users are compared as the kernel does it for -1."""
    user = str(os.getuid()).encode()
    for _ in range(40):
        others = 0
        for name in os.listdir("/proc"):
            if name.isdigit() and int(name) != os.getpid():
                try:
                    found = ALIVE.search(Path("/proc", name, "status").read_bytes())
                except OSError:                              # it ended meanwhile
                    continue
                others += found is not None and user in found.groups()
        if not others:
            return True
        time.sleep(0.05)
    return False


def _copy(selector, seconds):
    ready = selector.select(seconds)
    for key, _ in ready:
        data = os.read(key.fd, 65536)
        if data:
            key.data.write(data)
        else:
            selector.unregister(key.fileobj)
    return ready


@contextmanager
def _limit(seconds):
    """Ends the call after this time, also while it waits for somebody to read or to write."""
    def over(number, frame):
        raise End(124, "took too long")

    signal.signal(signal.SIGALRM, over)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def _free(folder):
    disk = os.statvfs(folder)
    return disk.f_bavail * disk.f_frsize


def _size(folder, unlock=False):
    """The bytes that a folder takes. One that cannot be read is endless: only the model can have made it so. `unlock`
    gives the right to read back, for when no model runs any more."""
    total, folders = 0, [folder]
    try:
        for place in folders:                                # grows while it runs
            with suppress(FileNotFoundError):                # a command has just deleted it
                if unlock:
                    os.chmod(place, 0o700)
                for entry in os.scandir(place):
                    with suppress(FileNotFoundError):
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
    except OSError:
        return float("inf")
    return total


class Disk:
    """What a turn takes of the disk. Other programs write there too, so its folder is measured before it is blamed."""

    def __init__(self, work):
        self.work, self.size, self.free = work, _size(work), _free(work)
        self.floor = min(SPACE, self.free // 2)

    def check(self):
        free, may = _free(self.work), min(SPACE, self.free // 2)
        if self.free - free <= may:
            return
        if _size(self.work) - self.size > may:
            raise End(123, "used too much space on the disk")
        if free < self.floor:                                # a file that is open and deleted is in no folder
            raise End(122, "the disk is nearly full")
        self.free = free


def _run(command, *, folder, seconds, out, err, stdin=subprocess.DEVNULL, lock=None, own_user=False, disk=None):
    """Runs a program in its own process group. The group ends with it, whatever happens."""
    # Written before the program starts, so the group is known even if this process is killed right away.
    record = lock and (lambda: os.pwrite(lock.fileno(), b"%d" % os.getpid(), 0))
    process = subprocess.Popen(
        command, cwd=folder, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"HOME": str(Path.home()), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
        start_new_session=True, preexec_fn=record)
    try:
        with process.stdout, process.stderr, selectors.DefaultSelector() as selector, _limit(seconds):
            selector.register(process.stdout, selectors.EVENT_READ, out)
            selector.register(process.stderr, selectors.EVENT_READ, err)
            while process.poll() is None:
                _copy(selector, 0.1)
                if disk:
                    disk.check()
            _kill(process.pid, own_user)
            while _copy(selector, 0):                        # the rest, without waiting for who holds the pipe
                pass
        return process.returncode if process.returncode >= 0 else 128 - process.returncode
    finally:
        _kill(process.pid, own_user)
        process.wait()


def _tidy(root, work):
    """Deletes what a turn left beside its files, because nobody looks there. When the files themselves take more than
    any call could read, they go too, and the next turn gets new ones."""
    os.chmod(work, 0o700)
    folders = []
    for entry in list(os.scandir(work)):
        if not entry.is_dir(follow_symlinks=False):          # first, a full disk has no room for a new folder
            os.unlink(entry.path)
        elif entry.name not in ("repo", "reference"):
            folders.append(entry.path)
    (root / "old").mkdir(exist_ok=True)
    for folder in folders:
        _aside(root, folder)
    if _size(work, unlock=True) > SPACE // 2:                # what is left are only its files
        _aside(root, work)
    _sweep(root)
    (root / "turn").unlink(missing_ok=True)


def _tidy_left(root):
    """For the last turn when its launcher was ended together with it, as by a stop."""
    if (root / "turn").exists():
        work = root / (root / "turn").read_text() / "work"
        if work.exists():
            _tidy(root, work)
        (root / "turn").unlink(missing_ok=True)


def _turn(root, task, session, request, config, own_user, stdout):
    prompt, schema, model, effort = request
    work, codex = task / "work", config["codex"]
    with _locked(root, own_user) as lock:
        if not work.exists():                                # not before: what a killed turn left is tidied first
            raise End(2, "no such task")
        if own_user and not _alone():
            raise End(2, "this user runs other processes, the end of a turn would end them")
        (task / "schema.json").write_text(json.dumps(schema))
        command = [
            f"{codex}/bin/codex", "exec", *["resume"] * bool(session), "--json", "--skip-git-repo-check",
            "-m", model, *sandbox_args(work, codex), "-c", 'approval_policy="never"',
            "-c", f'model_reasoning_effort="{effort}"', "-c", 'web_search="disabled"',
            "-c", "project_doc_max_bytes=0", *(part for name in DISABLED for part in ("--disable", name)),
            "--output-schema", str(task / "schema.json"), *[session] * bool(session), "-"]
        with tempfile.TemporaryFile(dir=task) as source:
            source.write(prompt)
            source.seek(0)
            (root / "turn").write_text(task.name)
            try:
                return _run(command, folder=work, seconds=config["turn_seconds"], out=Limited(stdout),
                            err=Limited(sys.stderr.buffer), stdin=source, lock=lock, own_user=own_user, disk=Disk(work))
            finally:
                _clear(lock, own_user)                       # a signal can come while Codex is starting
                _tidy(root, work)


def _lock_file(root):
    """Whoever works in a task's folder holds a lock on this file. A turn writes its process group into it."""
    return open(os.open(root / "lock", os.O_RDWR | os.O_CREAT, 0o600), "r+b", buffering=0)


def _group(lock):
    return int(os.pread(lock.fileno(), 20, 0) or 0)


def _clear(lock, own_user):
    """Ends what the file names. If it names nothing, nothing is ended: what runs then can be a call to stop."""
    if group := _group(lock):
        _kill(group, own_user)
        if own_user:
            _alone()                                         # a killed process may still finish a system call
        lock.truncate(0)


def _take(lock, own_user):
    """Takes the right to run a turn, and ends what is left of one whose launcher was killed."""
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    _clear(lock, own_user)
    return True


@contextmanager
def _locked(root, own_user):
    """No model runs in here but the one of this turn. Beside it a name could become a link at any moment."""
    with _lock_file(root) as lock:
        if not _take(lock, own_user):
            raise End(75, "another call is running")
        _tidy_left(root)
        yield lock


def _stop(root, own_user):
    deadline = time.monotonic() + 10
    with _lock_file(root) as lock:
        while not _take(lock, own_user):                     # its launcher keeps the lock until all has ended
            if time.monotonic() > deadline:
                raise End(1, "the turn does not end")
            _kill(_group(lock), own_user)
            time.sleep(0.05)
        _tidy_left(root)


def _drop(root, task, session, codex, lock, own_user):
    if task.exists():
        _aside(root, task)
    if session:
        saved = list((Path.home() / ".codex/sessions").rglob(f"*{session}*"))     # .jsonl, later .jsonl.zst
        # A process that stays behind would keep every later turn from starting, so it ends as in a turn.
        said, own_user = Limited(io.BytesIO()), own_user and _alone()
        try:
            code = _run([f"{codex}/bin/codex", "delete", "--force", session], folder=root, seconds=60,
                        out=said, err=said, lock=lock, own_user=own_user)
        finally:
            _clear(lock, own_user)
            for path in saved:
                path.unlink(missing_ok=True)
        if saved and code:
            raise End(1, "Codex could not delete the session, only its file is gone")


def _prune(root, days, codex, lock, own_user):
    """Every folder and every session by its age. The caller does not know all sessions: a first turn that was ended
    leaves one, with all that people wrote in it."""
    before, failed = time.time() - days * 86400, None
    for task in [path for path in root.iterdir() if TASK.fullmatch(path.name)]:
        if max(path.stat().st_mtime for path in (task, task / "schema.json") if path.exists()) < before:
            _aside(root, task)
    for path in list((Path.home() / ".codex/sessions").rglob("*.jsonl*")):
        if (session := SESSION.search(path.name)) and path.exists() and path.stat().st_mtime < before:
            try:
                _drop(root, root / "none", session[0], codex, lock, own_user)
            except End as end:                               # the others go all the same
                failed = end
                if end.args[0] == 124:                       # Codex hangs, and no turn begins as long as this runs
                    break
    if failed:
        raise failed


def _check(root, config, stdout):
    """Works beside a turn, so it cannot use the lock. A process that left its group, or that stays because this
    launcher was killed, is not ended here. With a "user" in the settings no new turn starts until it is gone."""
    codex, problems = f"{config['codex']}/bin/codex", []

    def run(*command, folder=root):
        out, err = io.BytesIO(), io.BytesIO()
        try:
            code = _run(command, folder=folder, seconds=60, out=Limited(out), err=Limited(err))
        except (End, OSError) as error:
            return 1, "", str(error)
        return code, out.getvalue().decode(errors="replace").strip(), err.getvalue().decode(errors="replace").strip()

    with tempfile.TemporaryDirectory(dir=root) as folder, socket.create_server(("127.0.0.1", 0)) as server:
        own, other = Path(folder, "own"), Path(folder, "other", "file")
        own.mkdir()
        other.parent.mkdir()
        other.touch()
        paths = {str(other): "another task's folder", str(Path.home() / ".codex/auth.json"): "the Codex login",
                 **{path: path for path in config["hidden"]}}
        probe = [sys.executable, "-I", "-c", PROBE, json.dumps([server.getsockname()[1], list(paths)])]
        _, outside, _ = run(*probe)
        code, inside, error = run(codex, "sandbox", *sandbox_args(own, config["codex"]), "--", *probe, folder=own)
    if not outside.startswith("[true"):
        problems.append("network test not possible")
    try:
        network, reached = json.loads(inside)
        problems += [f"the sandbox can reach {paths[path]}" for path in reached]
        if network:
            problems.append("the sandbox has a network")
    except ValueError:
        problems.append(f"the sandbox test did not run: {error[-300:] or code}")
    result = {"version": run(codex, "--version")[1], "login": run(codex, "login", "status")[0] == 0,
              "problems": problems, "launcher": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    stdout.write(json.dumps(result).encode() + b"\n")


def _own_user(config):
    """True if every process of this user may be ended. The wrong user would lose all it runs, so with a
    name in the settings only the one who has it gets further."""
    if "user" not in config:
        return False
    user = os.getuid()
    try:
        if user and user == os.geteuid() and pwd.getpwuid(user).pw_name == config["user"]:
            return sys.platform == "linux"
    except KeyError:                                         # this user has no name
        pass
    raise End(2, "the settings are for another user")


def main(argv, *, settings=Path("/etc/dev-agent-worker.json"), stdin, stdout) -> int:
    for number in (signal.SIGTERM, signal.SIGHUP):           # whoever ends the launcher ends the turn
        signal.signal(number, lambda number, _: sys.exit(128 + number))
    try:
        call, *values = _checked(argv)
        config = json.loads(settings.read_text())
        own_user = _own_user(config)
        request = _request(stdin) if call == "turn" else None
        root = Path(config["root"])
        task = root.joinpath(*values[:1])
        if call == "get":
            with _locked(root, own_user), _limit(config["turn_seconds"]):
                _get(task, stdout)
        elif call in ("put", "drop", "prune"):
            with _locked(root, own_user) as lock, _limit(config["turn_seconds"]):
                (root / "old").mkdir(exist_ok=True)
                try:
                    if call == "put":
                        _put(root, task, stdin)
                    elif call == "prune":
                        _prune(root, int(values[0]), config["codex"], lock, own_user)
                    else:
                        _drop(root, task, *values[1:] or [None], config["codex"], lock, own_user)
                finally:
                    _sweep(root)
        elif call == "stop":
            _stop(root, own_user)
        elif call == "check":
            _check(root, config, stdout)
        elif call == "turn":
            return _turn(root, task, *values[1:] or [None], request, config, own_user, stdout)
    except End as end:
        code, text = end.args
        if select.select([], [2], [], 0)[1]:                 # not when that would wait for a reader
            print(text, file=sys.stderr)
        return code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], stdin=sys.stdin.buffer, stdout=sys.stdout.buffer))

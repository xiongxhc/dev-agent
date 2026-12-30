"""The controller's side of the worker.

The worker runs a model as another Linux user. Everything that comes back from it counts as hostile
until it is checked here. Files travel as a tar that is read in memory and never unpacked to disk.
"""

import hashlib
import io
import json
import os
import re
import selectors
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path, PurePosixPath

from devagent.operate.records import STATES, Rejected

LIMIT = 50_000_000                         # bytes of one tar
TALK_LIMIT = 10_000_000                    # bytes of everything else, as JSON takes many times its size in memory
CHANGE_LIMIT = 200_000                     # bytes of all changed files together
GRACE = 5                                  # seconds a killed launcher gets to end


def pack(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", encoding="utf-8") as archive:
        for name, content in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def _long_name(records: bytes) -> str | None:
    """The name in an extended header. A record is its own length, a blank, `key=value` and a line break."""
    name = None
    if len(records) > 10_000:
        raise ValueError
    while records:
        length = int(records.split(b" ", 1)[0])
        key, _, value = records[:length].partition(b" ")[2].partition(b"=")
        if key not in (b"path", b"linkpath", b"mtime", b"uid", b"gid", b"uname", b"gname", b"hdrcharset"):
            raise ValueError
        if key == b"path":
            name = value[:-1].decode("utf-8", "surrogateescape")
        records = records[length:]
    return name


def _entries(data: bytes) -> Iterator[tuple[str, bytes, bytes]]:
    """Name, type and content of everything in a tar, read as strictly as the launcher writes it. tarfile itself reads
    more kinds of headers, and with some of them a small tar can take all the memory."""
    at, long_name = 0, None
    while (head := data[at:at + 512]).strip(b"\0"):
        entry = tarfile.TarInfo.frombuf(head, "utf-8", "surrogateescape")
        content = data[at + 512:at + 512 + entry.size]
        if len(content) != entry.size:
            raise ValueError
        at += 512 * (1 + -(-entry.size // 512))
        if entry.type == tarfile.XHDTYPE:
            long_name = _long_name(content)
        else:
            yield long_name or entry.name, entry.type, content
            long_name = None
    if len(data) - at < 1024 or data[at:].strip(b"\0"):
        raise ValueError                   # cut off, or something behind the end


def unpack(data: bytes) -> dict[str, bytes]:
    """The files of a tar that someone else wrote. A reason names a path only after it was checked."""
    if len(data) > LIMIT:
        raise Rejected("The files are larger than 50 MB together.")
    files, damaged = {}, Rejected("The files came back damaged.")
    try:
        for name, kind, content in _entries(data):
            path = PurePosixPath(name)
            name = str(path)
            if path.is_absolute() or ".." in path.parts:
                raise Rejected("A file name is absolute or contains '..'.")
            if not name.isprintable() or _hidden(name):
                raise Rejected(f"The file name {ascii(name)[:200]} is not UTF-8 or has characters that nobody can see. "
                               "Give the file a plain name.")
            if len(path.parts) > 50:
                raise Rejected("A folder under repo/ is more than 50 deep. Remove it.")
            if kind == tarfile.DIRTYPE:
                continue
            if kind not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                raise Rejected(f"{name} is a link or a special file. Only regular files are allowed.")
            if name in files:
                raise Rejected(f"{name} is there twice.")
            if name == ".":
                raise damaged
            files[name] = content
    except (tarfile.TarError, ValueError):
        raise damaged from None
    for name in files:
        if any(str(folder) in files for folder in PurePosixPath(name).parents):
            raise Rejected(f"{name} is below another file.")
    return files


# Every pattern has one possible start per run of characters, and the search at the start of each line has a window, so
# hostile text cannot make it slow.
_BLOCK = ("a private key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY.*?(?:-----END|\Z)", re.S))
_TOKENS = [(kind, re.compile(pattern)) for kind, pattern in (
    ("a GitHub token", r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,}"),
    ("a GitLab token", r"glpat-[\w-]{16,}"),
    ("an API key", r"(?<![A-Za-z0-9])sk-[\w-]{20,}"),
    ("a Slack token", r"xox[a-z]-[\w-]{10,}"),
    ("an AWS key", r"AKIA[A-Z0-9]{16}"),
    ("a JSON web token", r"(?<![\w-])eyJ[\w-]{8,}+\.[\w-]{8,}+\.[\w-]{8,}"),
    ("the address of a web hook", r"/bot/v\d/hook/(?=[\w-]*[1-9])[\w-]{16,}"
                                  r"|hooks\.slack\.com/\w+/(?=[\w/-]*[1-9])[\w/-]{16,}"),
)]
# Not looked for over two lines: an address at the end of a line and an @ on the next one are nothing special.
# The same word as user and password is no secret, local databases are set up like that.
_ADDRESS = ("an address with a password", re.compile(r"""://(?!([^\s/:@"']+):\1@)[^\s/:@"']*:
                (?![$<{*]|%s|\d{1,5}(?![A-Za-z0-9_.~!$&*+=%@-])) [^\s/@"']+@""", re.X))
# A path, the path of a file, a gap to fill, an address.
_NO_KEY = re.compile(r"~?/[^+=]*|[\w.-]+(/[\w.-]+)+\.[a-z]{2,10}|%s.*|[a-z][a-z0-9+.-]*://.*", re.I | re.S)
_VALUE = re.compile(r"""(["']?[ \t]{0,20}[=:][ \t]{0,20})("[^"$<]{16,500}|'[^'$<]{16,500}|[^\s"'$<]{16,500})""")


_PLAIN = r"([A-Za-z0-9_+/=.~-]{500}|[A-Za-z0-9_+/=.~-]{16,499}(?![A-Za-z0-9_+/=.~(\[{$<%@-]))"
# One plain word after `=`, `:`, the Chinese colon or in the next column of a table, with quotes, stars or backslashes
# around it. Between the two can stand `value`, as in a list of names and values. If it goes on like code, it is none.
_WORD = re.compile(r"""[\\"'`*]{0,8}(?:(?:,\s{0,40}|\s{1,40})[\\"']{0,8}value[\\"']{0,8})?
                       [ \t]{0,20}[=:\uff1a|][ \t]{0,20}[\\"'`*]{0,8}[ \t]{0,20}""" + _PLAIN, re.X)
# Words for password, key, passphrase and token. Between them and the value there can also be the word for "is".
_CHINESE = re.compile(r"""(?:密码|密钥|口令|令牌)[\\"'`*]{0,8}[ \t]{0,20}[=:：是]
                          [ \t]{0,20}[\\"'`*]{0,8}[ \t]{0,20}""" + _PLAIN, re.X)
# After a command option and after `Bearer` a blank is enough.
_NEXT = re.compile(r"""[ \t]{1,20}[\\"'`]{0,8}""" + _PLAIN)


# These keys are usually no secret. In capitals and with `=` they can be one, then the value decides.
_HARMLESS = re.compile("(file|image|cache|sort|primary|partition|idempotency)[_-]?keys?$", re.I)


def _names_a_key(name: str) -> bool:
    """Whether one part of the name ends like a key. A last part such as FILE says that the key is somewhere else."""
    parts = [part.upper() for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]
    return (any(re.search(r"(TOKEN|SECRET|PASSWORD)S?$", part) or part.endswith(("KEY", "KEYS")) and before != "PUBLIC"
                for before, part in zip(["", *parts], parts))
            and parts[-1] not in ("FILE", "PATH", "DIR", "URL", "ENV", "NAME", "ID", "PREFIX", "ALIAS", "HOST", "TYPE",
                                  "STDIN"))


def _mixed(value: str) -> bool:
    """Whether a letter and a digit are in it, as in nearly every key."""
    return bool(re.search("[A-Za-z]", value) and re.search("[0-9]", value))


def _random(value: str) -> bool:
    """Whether it looks drawn by lot: one run of letters and digits, or a long part with both that is not only hex.
    Names of caches, files and services are short words with signs in between."""
    parts = re.split("[^A-Za-z0-9]+", value)
    return len(parts) == 1 or any(len(part) > 13 and _mixed(part) and not re.fullmatch("[0-9A-Fa-f]+", part)
                                  for part in parts)


def _value_after(name: str, text: str, at: int) -> str | None:
    """What stands behind the name of a key, if it looks like a key."""
    # NAME=value counts as it is. Other spellings also occur in code, there a letter and a digit have to be in it.
    harmless, found = _HARMLESS.search(name), _VALUE.match(text, at)
    if found and name.isupper() and found[1] == "=" and (not harmless or _random(found[2])):
        return found[2].strip("\"'")
    if harmless:
        return None
    if found and re.fullmatch(r"""["'](?=\D*\d)\S+""", found[2]):
        return found[2].strip("\"'")
    found = _WORD.match(text, at) or (name.startswith("--") or name.lower() == "bearer") and _NEXT.match(text, at)
    if not found or not _mixed(found[1]):
        return None
    # "key" alone also names caches and rows.
    return found[1] if name.lower() not in ("key", "keys") or _random(found[1]) else None


def _secrets(text: str) -> list[tuple[str, str]]:
    """What looks like a key in this text, as kind and value."""
    found = [(kind, match[0]) for kind, pattern in (_BLOCK, *_TOKENS, _ADDRESS)
             for match in pattern.finditer(text)]
    # A token can also be broken over lines, as wrapped text or as strings that are put together. It can begin where
    # a line begins, whatever the line before it ends with.
    lines = [line.strip(" \t\r\"'`\\+") for line in text.split("\n")]
    joined, whole = "".join(lines), tuple(value for _, value in found)
    heads = (joined[at:at + 4_000] for at in set(accumulate(map(len, lines), initial=0)))
    broken = [(kind, match[0]) for kind, pattern in _TOKENS for match in pattern.finditer(joined)]
    broken += [(kind, match[0]) for head in heads for kind, pattern in _TOKENS if (match := pattern.match(head))]
    found += [(kind, value) for kind, value in broken if not value.startswith(whole)]
    text = re.sub(r"\\\r?\n[ \t]*", "", text)
    found += [("a key or password", match[1]) for match in _CHINESE.finditer(text)
              if _mixed(match[1]) and _random(match[1]) and not _NO_KEY.fullmatch(match[1])]
    for word in re.finditer(r"[\w-]+", text):
        named = _names_a_key(word[0]) or word[0].lower() == "bearer"
        value = named and _value_after(word[0], text, word.end())
        if not value or _NO_KEY.fullmatch(value) or "COMMIT" in word[0].upper() and re.fullmatch("[0-9a-f]{40}", value):
            continue
        found.append(("a key or password", value))
    return found


def secret_like(text: str) -> str | None:
    """What a key in this text looks like, never the key itself.

    Not found: a value with other signs and without quotes, and names such as `pwd` or words in other languages.
    """
    return next((kind for kind, _ in _secrets(text)), None)


# Fillers and blanks that show nothing, although Unicode does not count them as format characters.
_BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\uffa0\U000e0100-\U000e01ef]")


def _hidden(text: str) -> Counter:
    """The characters that nobody can see but that can change what a line seems to say."""
    return Counter(char for char in text if unicodedata.category(char) == "Cf" or _BLANK.match(char))


def changed_files(before: dict[str, bytes], after: dict[str, bytes], editable: Sequence[str]) -> dict[str, str]:
    """The new and the changed files as text. An entry of `editable` is a file or a folder with all below it."""
    for name in sorted(before.keys() - after.keys()):
        raise Rejected(f"{name} was deleted or renamed. Files cannot be deleted from here.")
    changed = {name: content for name, content in sorted(after.items()) if before.get(name) != content}
    for name in changed:
        if not any(name == entry or name.startswith(entry.rstrip("/") + "/") for entry in editable):
            raise Rejected(f"{name} is outside the files that can be changed: {', '.join(editable)}")
    if sum(map(len, changed.values())) > CHANGE_LIMIT:
        raise Rejected("The changed files are larger than 200 KB together.")
    texts = {}
    for name, content in changed.items():
        old = before.get(name, b"").decode(errors="replace")
        try:
            text = texts[name] = content.decode()
        except UnicodeDecodeError:
            raise Rejected(f"{name} is not UTF-8 text.") from None
        if "\0" in text:
            raise Rejected(f"{name} is not UTF-8 text.")
        hidden = _hidden(text) - _hidden(old)
        if hidden:
            there = set(old.split("\n"))   # a new line is named rather than one that was there before
            _, number, char = min((line in there, number, char) for number, line in enumerate(text.split("\n"), 1)
                                  for char in line if char in hidden)
            raise Rejected(f"{name} has a hidden character in line {number}: {unicodedata.name(char, 'unnamed')}. "
                           "Leave it out.")
        known = {value for _, value in _secrets(old)}
        for kind, value in _secrets(text):
            if value not in known:
                raise Rejected(f"{name} contains something new that looks like {kind}. Keys never belong in a file.")
    return texts


# --- the answer -----------------------------------------------------------

def fields(**properties) -> dict:
    """The format of an object. The model's strict mode wants every field, so what is optional can be null."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def many(items: dict) -> dict:
    return {"type": "array", "items": items}


def nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


TEXT, NUMBER = {"type": "string"}, {"type": "integer"}
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "null": type(None)}

# What an answer cannot do without, for each action.
_NEEDS = {"reply": ["text"], "inspect": ["look"], "search_team": ["query"], "propose_plan": ["text", "operations"],
          "wait": ["text", "person"], "finish": ["text"], "switch": ["task"]}
ACTION_SCHEMA = fields(
    action=TEXT | {"enum": list(_NEEDS)},
    text=TEXT,
    look=nullable(fields(name=TEXT, argument=TEXT)),
    query=nullable(TEXT),
    person=nullable(TEXT),
    task=nullable(NUMBER),
    operations=nullable(many(fields(name=TEXT, args=many(fields(name=TEXT, value=TEXT))))),
    updates=many(fields(number=nullable(NUMBER), what=nullable(TEXT), topic=nullable(TEXT), who=nullable(TEXT),
                        state=nullable(TEXT | {"enum": list(STATES)}), next=nullable(TEXT))),
)


def _check(value, schema: dict, name: str = "answer") -> None:
    """Raises Rejected if the value does not fit. It knows only what the formats of this package use."""
    schema = next((part for part in schema.get("anyOf", [schema]) if type(value) is _TYPES[part["type"]]), None)
    if schema is None:
        raise Rejected(f"`{name}` has the wrong type.")
    if value not in schema.get("enum", [value]):
        raise Rejected(f"`{name}` is none of the possible values.")
    if type(value) is str and len(value) > 200_000:        # far more than any post holds
        raise Rejected(f"`{name}` is longer than 200,000 characters.")
    if type(value) is int and not 0 < value < 1_000_000:
        raise Rejected(f"`{name}` is not the number of a task.")
    if type(value) is list:
        for item in value:
            _check(item, schema["items"], name)
    if type(value) is dict:
        if value.keys() != schema["properties"].keys():
            raise Rejected(f"`{name}` has a missing or an unknown field.")
        for key, part in schema["properties"].items():
            _check(value[key], part, key)


def _whole(raw):
    """The same answer without half characters. A text with one can neither be stored nor sent."""
    return json.loads(re.sub(r"[\ud800-\udfff]", "\ufffd", json.dumps(raw, ensure_ascii=False)))


def action_of(raw: dict) -> dict:
    """The answer with only the fields that belong to its action. The pairs in `args` become a dict."""
    if type(raw) is dict:
        raw = dict.fromkeys(ACTION_SCHEMA["properties"]) | {"text": "", "updates": []} | raw
    _check(raw, ACTION_SCHEMA)
    raw = _whole(raw)
    needed = _NEEDS[raw["action"]]
    for name in needed:
        if not raw[name] or not str(raw[name]).strip():
            raise Rejected(f"`{raw['action']}` needs `{name}`.")
    if len(raw["updates"]) > 20:
        raise Rejected("`updates` has too many entries, one answer can change at most 20 entries of the list.")
    if any(update["number"] is None and not (update["what"] or "").strip() for update in raw["updates"]):
        raise Rejected("An entry in `updates` without a number is a new one and needs `what`.")
    action = {name: raw[name] for name in ("action", "text", *needed, "updates")}
    if "operations" in action:
        action["operations"] = []
        for operation in raw["operations"]:
            args = {pair["name"]: pair["value"] for pair in operation["args"]}
            if len(args) < len(operation["args"]):
                raise Rejected("An operation has the same argument twice.")
            action["operations"].append({"name": operation["name"], "args": args})
    return action


# --- one turn -------------------------------------------------------------

class WorkerError(Exception):
    """The worker did not do it. The text can be shown in the chat, it never repeats anything the worker wrote."""


class SessionLost(WorkerError):
    """The model does not know this session any more."""


class NoFolder(WorkerError):
    """The worker has no folder of this number, so nothing in it can get lost."""


_ENDED = {122: "The disk is nearly full, so the work was stopped.",
          123: "The work used too much space on the disk and was stopped.",
          124: "The model took too long and was stopped."}
# Without a word about what to do: whoever says it knows whether it is tried again.
_GONE, _BUSY = "The files for this conversation are gone.", "The worker is busy right now."


class _TooMuch(WorkerError):
    pass


@dataclass(frozen=True)
class Turn:
    action: dict                           # checked: what action_of() returns, or the answer in the format asked for
    session: str
    tokens: int                            # of the whole session so far


def _end(process: subprocess.Popen) -> None:
    """Kills the launcher and all it started. Under sudo it belongs to root and only ends by itself."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.stdout.close()
    process.stderr.close()
    try:
        process.wait(GRACE)
    except subprocess.TimeoutExpired:
        pass


def _reason(event: dict) -> str:
    """What Codex or the launcher says about a failure, as one short line without a path. Nothing if a key is in it."""
    error = event.get("error", event)
    text = error.get("message") if type(error) is dict else None
    if type(text) is not str or secret_like(text := text[:1000]):
        return ""
    # A word with a slash is a path, unless it is an address or something like I/O and 1/5.
    text = re.sub(r"(?<!\S)(?![^\w\s]*https?://|[^\w/\s]*\w{1,6}/\w{1,6}[^\w/\s]*(?!\S))\S*/\S*", "...", text)
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())[:200]


def _read(output: bytes, code: int) -> tuple[object, str, int]:
    """The answer, the session and its tokens from the events of one turn and the exit code."""
    session = text = usage = None
    failed, reason = bool(code), ""
    try:
        for event in map(json.loads, filter(None, output.split(b"\n"))):
            kind = event["type"]
            if kind == "thread.started":
                session = event["thread_id"]
            elif kind == "item.completed" and event["item"]["type"] == "agent_message":
                text = event["item"]["text"]
            elif kind == "turn.completed":
                usage = event["usage"]
            elif kind in ("error", "turn.failed"):         # Codex goes on after an error, for example a lost connection
                failed = failed or kind == "turn.failed"
                reason = _reason(event) or reason
        if usage is not None and not failed:
            raw, tokens = json.loads(text), usage["input_tokens"] + usage["output_tokens"]
            if type(tokens) is not int or not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", session):
                raise ValueError
            return raw, session, tokens
    except (ValueError, KeyError, TypeError, RecursionError):
        if usage is not None and not failed:
            raise WorkerError("The model's answer could not be read.") from None
    raise WorkerError(f"The model did not finish this turn. {reason}".strip())


class Worker:
    """Starts the launcher, the only program that runs as the worker's user."""

    def __init__(self, command: Sequence[str], *, model: str, effort: str = "medium", seconds: float = 960):
        self._command, self._model, self._effort, self._seconds = list(command), model, effort, seconds
        self._stopped = threading.Event()
        self._alone = threading.Lock()     # see _call()

    def _run(self, *argv: str, data: bytes = b"", seconds: float = 120,
             stopped: threading.Event | None = None, limit: int = TALK_LIMIT) -> tuple[int, bytes, bytes]:
        """One call of the launcher: its exit code, its output and what it said on stderr."""
        deadline = time.monotonic() + seconds
        with tempfile.TemporaryFile() as source:
            source.write(data)
            source.seek(0)
            try:
                process = subprocess.Popen([*self._command, *argv], stdin=source, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, start_new_session=True,
                                           env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"})
            except OSError:
                raise WorkerError("The worker cannot be started.") from None
        output, said = bytearray(), bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, output)
                selector.register(process.stderr, selectors.EVENT_READ, said)
                while True:
                    ended = process.poll() is not None     # asked first, so that what it wrote before is still read
                    ready = selector.select(.05)
                    for key, _ in ready:
                        chunk = os.read(key.fd, 65536)
                        key.data.extend(chunk)
                        if not chunk:
                            selector.unregister(key.fileobj)
                    if len(output) > limit or len(said) > limit:
                        raise _TooMuch("The worker wrote too much and was stopped.")
                    if stopped and stopped.is_set():
                        raise WorkerError("The model was stopped.")
                    # Not the end of the output but the end of the launcher counts: a child can keep the pipes open.
                    if ended and not ready:
                        return process.returncode, bytes(output), bytes(said)
                    if time.monotonic() > deadline:
                        raise WorkerError("The worker took too long and was stopped.")
        finally:
            _end(process)

    def _call(self, *argv: str, **options) -> tuple[int, bytes, bytes]:
        """A call that is no turn. One at a time, because a stop can end everything that the worker's user runs."""
        with self._alone:
            code, output, said = self._run(*argv, **options)
        if code == 75:
            raise WorkerError(_BUSY)
        if code == 124:
            raise WorkerError("The worker took too long and was stopped.")
        return code, output, said

    def turn(self, id: int, prompt: str, session: str | None = None, schema: dict = ACTION_SCHEMA) -> Turn:
        """One answer of the model. An answer that does not fit raises Rejected with `session` and `tokens`."""
        request = {"prompt": prompt, "schema": schema, "model": self._model, "effort": self._effort}
        self._stopped.clear()
        with self._alone:                  # a stop that still runs would end this turn as well
            pass
        try:
            code, output, said = self._run("turn", str(id), *([session] if session else []), stopped=self._stopped,
                                           data=json.dumps(request).encode(), seconds=self._seconds)
        except WorkerError:
            self.stop()                    # the launcher may still run, see _end()
            raise
        if code == 75:
            raise WorkerError("The worker is busy with another turn.")
        if code in _ENDED:
            raise WorkerError(_ENDED[code])
        if code == 1 and b"no rollout found" in said:
            raise SessionLost("The model no longer knows this conversation.")
        if code == 2 and b"no such task" in said:
            raise NoFolder(_GONE)
        if code == 2:                      # the launcher refused it before the model started, and says why
            reason = _reason({"message": said.decode(errors="replace")})
            raise WorkerError(f"The worker refused this turn: {reason}" if reason else "The worker refused this turn.")
        raw, session, tokens = _read(output, code)
        try:
            if schema is ACTION_SCHEMA:
                raw = action_of(raw)
            else:
                _check(raw, schema)
                raw = _whole(raw)
        except Rejected as error:
            error.session, error.tokens = session, tokens  # the next turn can tell the model what was wrong
            raise
        return Turn(raw, session, tokens)

    def stop(self) -> None:
        """Ends the running turn, from any thread. That turn then raises WorkerError."""
        self._stopped.set()
        with self._alone:
            for _ in range(5):
                code = self._run("stop", seconds=30)[0]
                if code not in (128 + signal.SIGKILL, -signal.SIGKILL):
                    break                  # otherwise a turn that just ended took this call with it
        if code:
            raise WorkerError("The worker could not be stopped.")

    def put(self, id: int, files: dict[str, bytes]) -> None:
        """Replaces the folder of this number. What the model may change belongs under `repo/`."""
        if self._call("put", str(id), data=pack(files))[0]:
            raise WorkerError("The worker did not take the files.")

    def files(self, id: int) -> dict[str, bytes]:
        """What is under `repo/` now, with the names of the repository. Raises Rejected like unpack()."""
        try:
            code, output, said = self._call("get", str(id), limit=LIMIT)
        except _TooMuch:
            raise Rejected("The files are larger than 50 MB together.") from None
        if code == 2 and b"no such task" in said:
            raise NoFolder(_GONE)
        if code == 1 and b"PermissionError" in said:       # the model can take the right to read from its own files
            raise Rejected("A file or folder under repo/ cannot be read. Make it readable again.")
        if code:
            raise WorkerError("The worker did not return the files.")
        return unpack(output)

    def drop(self, id: int, session: str | None = None) -> None:
        if self._call("drop", str(id), *([session] if session else []))[0]:
            raise WorkerError("The worker did not delete the folder.")

    def prune(self, days: float) -> None:
        """Deletes the folders and sessions that were not used for so long. Work that goes on later gets new ones."""
        if self._call("prune", str(max(1, round(days))), seconds=self._seconds)[0]:
            raise WorkerError("The worker did not delete all that is old.")

    def check(self) -> list[str]:
        """What speaks against working now. Only an empty list means that it is safe."""
        failed = ["The check of the worker failed."]
        try:
            code, output, _ = self._call("check")
            found = json.loads(output)
            login, problems = found["login"], found["problems"]
        except (WorkerError, ValueError, KeyError, TypeError, RecursionError):
            return failed
        if type(login) is not bool or type(problems) is not list:
            return failed
        problems = [str(problem) for problem in problems] + ["The model is not logged in."] * (not login)
        # An update of this package does not replace the program that holds the limits.
        packaged = hashlib.sha256(Path(__file__).with_name("launcher.py").read_bytes()).hexdigest()
        if found.get("launcher") != packaged:
            problems.append("The launcher on this machine is another version than this service, install launcher.py "
                            "again.")
        return problems or (failed if code else [])

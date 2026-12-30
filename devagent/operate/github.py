"""One repository on GitHub: read it, put approved files on a branch, open and merge a pull request.

Every method raises Failed when GitHub refuses, and Waiting when asking again later can help. Both
say only what happened, never the token and nothing from GitHub's answer.
"""

import base64
import json
import os
import re
import stat
import tarfile
from collections.abc import Iterable
from contextlib import contextmanager
from http.client import HTTPException
from typing import NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from devagent.operate.config import REPOSITORY
from devagent.operate.operations import Failed, Waiting, inside

_LARGEST_FILE = 500_000
_FILE_MODES = ("100644", "100755")         # neither a link nor another repository
_WORST_FIRST = ("failed", "skipped", "running", "success")


class Pull(NamedTuple):
    number: int
    commit: str
    state: str                             # open, closed
    merged: bool
    merge_commit: str | None


class _NoRedirect(HTTPRedirectHandler):
    """urllib would send the token along to wherever it is sent."""

    def redirect_request(self, *args):
        return None


urlopen = build_opener(_NoRedirect).open


class GitHub:
    def __init__(self, slug: str, token_file, *, branch: str = "main"):
        if not re.fullmatch(REPOSITORY, slug):
            raise ValueError(f"not a repository name: {slug!r}")
        self.slug, self.branch = slug, _name(branch)
        self._token = _read_token(token_file)

    # reading

    def head(self) -> str:
        """The newest commit of the main branch."""
        commit = self._ref(self.branch)
        if commit is None:
            raise Failed(f"GitHub has no branch {self.branch}")
        return commit

    def taken(self, branch: str) -> bool:
        """Whether there is or was something under this name: a branch or a pull request."""
        return self._ref(branch) is not None or self.find(branch) is not None

    def snapshot(self, commit: str, folders: Iterable[str]) -> dict[str, bytes]:
        """The text files up to 500 KB below these folders."""
        with _answer(self._request("GET", f"tarball/{_sha(commit)}"), 302) as response:
            address = response.headers.get("Location") or ""
        if not address.startswith("https://codeload.github.com/"):
            raise Failed("GitHub did not say where the files are")
        found = {}
        with (_answer(Request(address)) as response,
              tarfile.open(fileobj=response, mode="r|gz") as archive):
            for entry in archive:
                path = entry.name.partition("/")[2]        # everything lies in one folder
                if entry.isfile() and entry.size <= _LARGEST_FILE and inside(path, folders):
                    data = archive.extractfile(entry).read()
                    if _is_text(data):
                        found[path] = data
        return found

    def differs(self, base: str, commit: str, paths: Iterable[str]) -> list[str]:
        """Which of these paths are not the same in both commits."""
        before, after = self._tree(base), self._tree(commit)
        return [path for path in paths if before.get(path) != after.get(path)]

    def changes(self, commit: str) -> list[str]:
        """Every path that merging this commit would change on the main branch. "(mode)" behind one
        means that the file has another mode than `publish` gives it."""
        answer = self._ask("GET", f"compare/{self.branch}...{_sha(commit)}")
        before, after = self._tree(answer["merge_base_commit"]["sha"]), self._tree(commit)
        found = []
        for path in before.keys() | after.keys():
            if before.get(path) != after.get(path):
                odd = path in after and after[path][0] != _mode(before.get(path))
                found.append(f"{path} (mode)" if odd else path)
        return sorted(found)

    def contents(self, commit: str, paths: Iterable[str]) -> dict[str, bytes | None]:
        """The files as they are in this commit, None for a path that is no ordinary file."""
        tree, found = self._tree(commit), {}
        for path in paths:
            mode, blob = tree.get(path, ("", ""))
            found[path] = base64.b64decode(self._ask("GET", f"git/blobs/{_sha(blob)}")["content"]
                                           ) if mode in _FILE_MODES else None
        return found

    def find(self, branch: str) -> Pull | None:
        """The newest pull request from this branch to the main one, also a closed one."""
        query = urlencode({"head": f"{self.slug.partition('/')[0]}:{_name(branch)}",
                           "base": self.branch, "state": "all", "sort": "created",
                           "direction": "desc", "per_page": 100})
        for pull in self._ask("GET", f"pulls?{query}"):
            head, merged = pull["head"], pull["merged_at"] is not None
            source = (head["repo"] or {}).get("id")     # a copy can have a branch of the same name
            if head["ref"] == branch and source == pull["base"]["repo"]["id"]:
                return Pull(pull["number"], head["sha"], pull["state"], merged,
                            pull["merge_commit_sha"] if merged else None)
        return None

    def checks(self, commit: str) -> dict[str, str]:
        """Name -> success, failed, skipped, running. Of several with one name the worst counts."""
        runs = self._ask("GET", f"commits/{_sha(commit)}/check-runs?per_page=100")
        statuses = self._ask("GET", f"commits/{commit}/status?per_page=100")
        if (runs["total_count"] != len(runs["check_runs"])
                or statuses["total_count"] != len(statuses["statuses"])):
            raise Failed("GitHub has too many checks for one commit")
        ends = {"success": "success", "skipped": "skipped", "neutral": "skipped"}
        states = [(run["name"], ends.get(run["conclusion"], "failed")
                   if run["status"] == "completed" else "running")
                  for run in runs["check_runs"] if run["head_sha"] == commit]
        states += [(status["context"], {"success": "success", "pending": "running"}.get(
            status["state"], "failed")) for status in statuses["statuses"]]
        found = {}
        for name, state in states:
            found[name] = min(state, found.get(name, state), key=_WORST_FIRST.index)
        return found

    # writing

    def publish(self, branch: str, files: dict[str, str], message: str) -> str:
        """Puts the files on a new branch, as one commit on the current head, and gives its ID."""
        _name(branch)
        head = self.head()
        tree = self._tree(head)
        entries = [{"path": path, "type": "blob", "content": text, "mode": _mode(tree.get(path))}
                   for path, text in files.items()]
        base = self._ask("GET", f"git/commits/{_sha(head)}")["tree"]["sha"]
        new = self._ask("POST", "git/trees", {"base_tree": base, "tree": entries})["sha"]
        commit = self._ask("POST", "git/commits",
                           {"message": message, "tree": new, "parents": [head]})["sha"]
        self._ask("POST", "git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
        return commit

    def open(self, branch: str, title: str, body: str) -> int:
        """Opens the pull request to the main branch and gives its number."""
        return self._ask("POST", "pulls", {"head": _name(branch), "base": self.branch,
                                           "title": title, "body": body})["number"]

    def merge(self, number: int, commit: str, title: str) -> str:
        """Merges this commit and no other, as one commit, and gives the new one's ID. After Waiting
        it may be merged or not: `find` tells."""
        answer = self._ask("PUT", f"pulls/{int(number)}/merge", {
            "sha": _sha(commit), "merge_method": "squash", "commit_title": title})
        if answer["merged"] is not True:
            raise Failed("GitHub did not merge the pull request")
        return answer["sha"]

    def close(self, branch: str) -> None:
        """Closes the pull request and deletes the branch, whatever of the two is there."""
        pull = self.find(branch)
        if pull and pull.merged:
            raise Failed(f"pull request {pull.number} is merged")
        if pull and pull.state == "open":
            self._ask("PATCH", f"pulls/{int(pull.number)}", {"state": "closed"})
        if self._ref(branch) is not None:
            self._ask("DELETE", f"git/refs/heads/{branch}")

    # asking

    def _ref(self, branch: str) -> str | None:
        answer = self._ask("GET", f"git/ref/heads/{_name(branch)}", missing=True)
        return answer and answer["object"]["sha"]

    def _tree(self, commit: str) -> dict[str, tuple[str, str]]:
        """Path -> its mode and the ID of its content, for everything that is not a folder."""
        answer = self._ask("GET", f"git/trees/{_sha(commit)}?recursive=1")
        if answer["truncated"]:
            raise Failed("GitHub has too many files in this repository to compare them")
        return {entry["path"]: (entry["mode"], entry["sha"]) for entry in answer["tree"]
                if entry["type"] != "tree"}

    def _ask(self, method: str, path: str, data: dict | None = None, *, missing: bool = False):
        """The decoded answer. With `missing`, None for something that is not there."""
        with _answer(self._request(method, path, data), *[404] * missing) as response:
            raw = response.read()
            return None if response.status == 404 or not raw else json.loads(raw)

    def _request(self, method: str, path: str, data: dict | None = None) -> Request:
        """Whatever becomes part of `path` has passed `_name` or `_sha` or is a number."""
        return Request(f"https://api.github.com/repos/{self.slug}/{path}", method=method,
                       data=None if data is None else json.dumps(data).encode(),
                       headers={"Authorization": f"Bearer {self._token}",
                                "Accept": "application/vnd.github+json",
                                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "dev-agent"})


@contextmanager
def _answer(request: Request, *accepted: int):
    try:
        try:
            response = urlopen(request, timeout=30)
        except HTTPError as error:
            if error.code not in accepted:
                raise
            response = error
        with response:
            yield response
    except HTTPError as error:
        later = (error.code >= 500 or error.code == 429 or "Retry-After" in error.headers
                 or error.headers.get("X-RateLimit-Remaining") == "0")
        what = f"{request.get_method()} {urlsplit(request.full_url).path}"
        raise (Waiting if later else Failed)(f"GitHub answered {error.code} to {what}") from None
    except (OSError, HTTPException, tarfile.TarError, ValueError):
        raise Waiting("GitHub cannot be reached at the moment") from None


def _name(branch: str) -> str:
    part = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
    if not re.fullmatch(f"{part}(/{part})*", branch):
        raise ValueError(f"not a branch name: {branch!r}")
    return branch


def _sha(commit: str) -> str:
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError(f"not an ID of GitHub: {commit!r}")
    return commit


def _mode(old: tuple[str, str] | None) -> str:
    """The mode of a file we write: a program stays one, everything else is an ordinary file."""
    return "100755" if old and old[0] == "100755" else "100644"


def _is_text(data: bytes) -> bool:
    try:
        return "\0" not in data.decode()
    except UnicodeDecodeError:
        return False


def _read_token(path) -> str:
    # Opened once and then looked at, so that nobody can exchange the file in between.
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="ascii") as file:
        about = os.fstat(file.fileno())
        if not stat.S_ISREG(about.st_mode) or about.st_uid != os.getuid() or about.st_mode & 0o077:
            raise ValueError(f"{path} must be a file of this user with mode 600")
        token = file.read().strip()
    if not re.fullmatch("[!-~]+", token):
        raise ValueError(f"{path} does not hold a token")
    return token

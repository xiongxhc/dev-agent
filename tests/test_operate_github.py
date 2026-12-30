"""GitHub without a network: every request goes through urllib and ends at a fake answer."""

import base64
import io
import json
import re
import tarfile
import urllib.request
from contextlib import closing
from email.message import Message as Headers
from http.client import IncompleteRead
from urllib.error import URLError
from urllib.parse import parse_qsl, urlsplit
from urllib.response import addinfourl

import pytest

from devagent.operate.config import REPOSITORY
from devagent.operate.github import GitHub, Pull
from devagent.operate.operations import (Failed, MergePullRequest, OpenPullRequest, Waiting, carry_out,
                                         check_plan)
from devagent.operate.store import Store

TOKEN = "ghp_not_a_real_token"
BASE, HEAD, TREE = "b" * 40, "c" * 40, "e" * 40
ROOT = "/repos/example/app/"


class Net:
    """Answers by method and path. A list gives one answer after the other, the last one stays."""

    def __init__(self):
        self.answers, self.calls, self.tokens = {}, [], []

    def on(self, call, *answers):
        self.answers[call] = list(answers)

    def open(self, request):
        url = urlsplit(request.full_url)
        assert url.scheme == "https" and url.netloc in ("api.github.com", "codeload.github.com")
        assert request.timeout
        path = url.path.removeprefix(ROOT)
        self.calls.append((request.get_method(), path, dict(parse_qsl(url.query)),
                           json.loads(request.data) if request.data else None))
        self.tokens.append(request.get_header("Authorization"))
        known = self.answers.get(f"{request.get_method()} {path}", [404])
        answer = known.pop(0) if len(known) > 1 else known[0]
        answer = answer(self.calls[-1][3]) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        status, body, more = answer if isinstance(answer, tuple) else (
            (answer, {"message": f"secret body {TOKEN}"}, {}) if isinstance(answer, int)
            else (200, answer, {}))
        headers = Headers()
        for name, value in more.items():
            headers[name] = value
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        response = addinfourl(io.BytesIO(raw), headers, request.full_url, status)
        response.msg = "text of the answer"
        return response


@pytest.fixture
def net(monkeypatch):
    fake = Net()
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", lambda self, request: fake.open(request))
    return fake


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "github.token"
    path.write_text(TOKEN + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def github(net, token_file):
    return GitHub("example/app", token_file)


def blob(text, mode="100644"):
    """An entry of a tree. The ID only has to be the same for the same text."""
    return {"mode": mode, "type": "blob", "sha": f"{sum(text.encode()):040x}"}


def tree(**files):
    return {"truncated": False, "tree": [{"path": "services", "mode": "040000", "type": "tree",
                                         "sha": "0" * 40}] + [
        {"path": path, **entry} for path, entry in files.items()]}


# the token and what may become part of an address

@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o604])
def test_a_token_file_others_can_read_is_refused(token_file, mode):
    token_file.chmod(mode)
    with pytest.raises(ValueError, match="600") as error:
        GitHub("example/app", token_file)
    assert TOKEN not in str(error.value)


def test_a_link_a_folder_and_an_empty_file_are_no_token_files(token_file, tmp_path):
    link, folder, empty = tmp_path / "link", tmp_path / "folder", tmp_path / "empty"
    link.symlink_to(token_file)
    folder.mkdir(mode=0o700)
    empty.touch(mode=0o600)
    for path in (link, folder, empty, tmp_path / "missing"):
        with pytest.raises((ValueError, OSError)):
            GitHub("example/app", path)


@pytest.mark.parametrize("slug", ["example/.github", "sam_example/web", "Example-1/web.site_2"])
def test_a_repository_name_that_the_settings_take_is_taken_here_too(token_file, slug):
    assert re.fullmatch(REPOSITORY, slug) and GitHub(slug, token_file).slug == slug


@pytest.mark.parametrize("slug", ["app", "example/app/pulls", "example/..", "../app", "example/app?x=1",
                                  "example/app#", "example/a b", "example/app\n", "https://example.com/app"])
def test_an_odd_repository_name_is_refused(token_file, slug):
    assert not re.fullmatch(REPOSITORY, slug)
    with pytest.raises(ValueError):
        GitHub(slug, token_file)


@pytest.mark.parametrize("name", ["", "/", "main/", "/main", "a/../b", "..", "main?x", "main#x", "a b",
                                  "main\n", "a%2fb"])
def test_an_odd_name_or_commit_never_becomes_part_of_an_address(github, net, token_file, name):
    with pytest.raises(ValueError):
        GitHub("example/app", token_file, branch=name)
    for ask in (lambda: github.find(name), lambda: github.close(name), lambda: github.taken(name),
                lambda: github.publish(name, {}, "x"), lambda: github.open(name, "x", "x"),
                lambda: github.checks(name), lambda: github.contents(name, ["a"]),
                lambda: github.snapshot(name, ["a"]), lambda: github.changes(name),
                lambda: github.differs(name, BASE, ["a"]), lambda: github.merge(1, name, "x")):
        with pytest.raises(ValueError):
            ask()
    assert net.calls == []


# reading

def test_head_is_the_newest_commit_of_the_main_branch(github, net, token_file):
    net.on("GET git/ref/heads/main", {"object": {"sha": HEAD}})
    net.on("GET git/ref/heads/release/2", {"object": {"sha": BASE}})
    assert github.head() == HEAD
    assert GitHub("example/app", token_file, branch="release/2").head() == BASE
    assert net.tokens == [f"Bearer {TOKEN}"] * 2
    net.on("GET git/ref/heads/main", 404)
    with pytest.raises(Failed):
        github.head()


def test_differs_names_the_asked_paths_that_are_not_the_same(github, net):
    net.on(f"GET git/trees/{BASE}", tree(**{"a": blob("1"), "b": blob("1"), "c": blob("1"),
                                            "d": blob("1"), "same": blob("1")}))
    net.on(f"GET git/trees/{HEAD}", tree(**{"a": blob("2"), "b": blob("1", "100755"), "d": blob("1"),
                                            "e": blob("1"), "same": blob("1")}))
    asked = ["same", "e", "c", "b", "a", "nowhere"]
    assert github.differs(BASE, HEAD, asked) == ["e", "c", "b", "a"]
    assert net.calls[0] == ("GET", f"git/trees/{BASE}", {"recursive": "1"}, None)


def test_changes_are_all_paths_a_merge_would_change(github, net):
    net.on(f"GET compare/main...{HEAD}", {"merge_base_commit": {"sha": BASE}})
    net.on(f"GET git/trees/{BASE}", tree(old=blob("1"), a=blob("1"), same=blob("1")))
    net.on(f"GET git/trees/{HEAD}", tree(new=blob("1"), a=blob("2"), same=blob("1")))
    assert github.changes(HEAD) == ["a", "new", "old"]


def test_a_mode_that_publish_would_not_give_shows_up_in_the_changes(github, net):
    program = "100755"
    net.on(f"GET compare/main...{HEAD}", {"merge_base_commit": {"sha": BASE}})
    net.on(f"GET git/trees/{BASE}", tree(start=blob("1", program), text=blob("1"), only=blob("1"),
                                         link=blob("1", "120000"), gone=blob("1", program)))
    net.on(f"GET git/trees/{HEAD}", tree(start=blob("2", program), text=blob("2", program),
                                         only=blob("1", program), link=blob("2"), new=blob("1", program)))
    assert github.changes(HEAD) == ["gone", "link", "new (mode)", "only (mode)", "start", "text (mode)"]


def test_a_tree_that_is_cut_short_is_not_compared(github, net):
    net.on(f"GET git/trees/{BASE}", {**tree(a=blob("1")), "truncated": True})
    with pytest.raises(Failed, match="too many files"):
        github.differs(BASE, HEAD, ["a"])


def test_contents_are_the_exact_bytes_and_none_for_what_is_no_file(github, net):
    text = "caf\u00e9\r\nno line end".encode()
    net.on(f"GET git/trees/{HEAD}", tree(**{
        "a": {**blob("1"), "sha": "1" * 40}, "link": blob("1", "120000"),
        "module": {"mode": "160000", "type": "commit", "sha": "2" * 40}}))
    encoded = base64.encodebytes(text).decode()
    net.on(f"GET git/blobs/{'1' * 40}", {"encoding": "base64", "content": encoded})
    assert github.contents(HEAD, ["a", "link", "module", "services", "missing"]) == {
        "a": text, "link": None, "module": None, "services": None, "missing": None}


def run(name, status="completed", conclusion="success", head=HEAD):
    return {"name": name, "status": status, "conclusion": conclusion, "head_sha": head}


def checks(net, *runs, statuses=()):
    net.on(f"GET commits/{HEAD}/check-runs", {"total_count": len(runs), "check_runs": list(runs)})
    net.on(f"GET commits/{HEAD}/status", {"state": "pending", "total_count": len(statuses),
                                          "statuses": [{"context": name, "state": state}
                                                       for name, state in statuses]})


def test_every_state_of_a_check_becomes_one_of_four(github, net):
    ends = {"success": "success", "skipped": "skipped", "neutral": "skipped", "failure": "failed",
            "cancelled": "failed", "timed_out": "failed", "action_required": "failed", "stale": "failed",
            "startup_failure": "failed", "something new": "failed", None: "failed"}
    begins = ("queued", "in_progress", "waiting", "requested", "pending")
    checks(net, *[run(f"end {end}", conclusion=end) for end in ends],
           *[run(f"begin {begin}", begin, None) for begin in begins],
           statuses=[("a", "success"), ("b", "pending"), ("c", "failure"), ("d", "error")])
    assert github.checks(HEAD) == {
        **{f"end {end}": state for end, state in ends.items()},
        **{f"begin {begin}": "running" for begin in begins},
        "a": "success", "b": "running", "c": "failed", "d": "failed"}


@pytest.mark.parametrize("first, second, state", [
    (run("tests"), run("tests", conclusion="failure"), "failed"),
    (run("tests", conclusion="skipped"), run("tests"), "skipped"),
    (run("tests"), run("tests", "in_progress", None), "running"),
    (run("tests", "queued", None), run("tests", conclusion="failure"), "failed"),
    (run("tests"), run("tests"), "success")])
def test_of_two_checks_with_one_name_the_worse_counts(github, net, first, second, state):
    checks(net, first, second)
    assert github.checks(HEAD) == {"tests": state}


def test_a_check_and_a_status_with_one_name_the_worse_counts(github, net):
    checks(net, run("tests"), statuses=[("tests", "failure")])
    assert github.checks(HEAD) == {"tests": "failed"}


def test_a_check_of_another_commit_does_not_count(github, net):
    checks(net, run("tests", head=BASE), run("lint"))
    assert github.checks(HEAD) == {"lint": "success"}


@pytest.mark.parametrize("which", ["check-runs", "status"])
def test_checks_that_do_not_all_fit_are_not_judged(github, net, which):
    checks(net, run("tests"), statuses=[("lint", "success")])
    net.answers[f"GET commits/{HEAD}/{which}"][0]["total_count"] += 1
    with pytest.raises(Failed, match="too many checks"):
        github.checks(HEAD)


def pull(number=12, state="open", merged_at=None, ref="dev-agent/7a", head_repo=1):
    return {"number": number, "state": state, "merged_at": merged_at, "merge_commit_sha": "f" * 40,
            "head": {"sha": HEAD, "ref": ref, "repo": head_repo and {"id": head_repo}},
            "base": {"ref": "main", "repo": {"id": 1}}}


def test_find_gives_the_newest_pull_request_of_the_branch(github, net):
    net.on("GET pulls", [pull(12), pull(3, "closed")])
    assert github.find("dev-agent/7a") == Pull(12, HEAD, "open", False, None)
    assert net.calls == [("GET", "pulls", {"head": "example:dev-agent/7a", "base": "main", "state": "all",
                                           "sort": "created", "direction": "desc", "per_page": "100"}, None)]


def test_only_a_merged_pull_request_has_a_merge_commit(github, net):
    net.on("GET pulls", [pull(state="closed", merged_at="2026-01-02T03:04:05Z")], [pull(state="closed")], [])
    assert github.find("dev-agent/7a") == Pull(12, HEAD, "closed", True, "f" * 40)
    assert github.find("dev-agent/7a") == Pull(12, HEAD, "closed", False, None)
    assert github.find("dev-agent/7a") is None


def test_a_pull_request_of_another_branch_or_a_copy_is_not_ours(github, net):
    net.on("GET pulls", [pull(5, ref="dev-agent/7ab"), pull(6, head_repo=2), pull(7, head_repo=None)])
    assert github.find("dev-agent/7a") is None


@pytest.mark.parametrize("branch, pulls, taken", [
    ({"object": {"sha": HEAD}}, [], True), (404, [pull(state="closed")], True), (404, [], False)])
def test_a_name_is_taken_by_a_branch_or_by_an_old_pull_request(github, net, branch, pulls, taken):
    net.on("GET git/ref/heads/dev-agent/7a", branch)
    net.on("GET pulls", pulls)
    assert github.taken("dev-agent/7a") is taken


def archive(**files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for path, data in files.items():
            entry = tarfile.TarInfo(f"example-app-1234567/{path}")
            if isinstance(data, str):
                entry.type, entry.linkname = tarfile.SYMTYPE, data
                tar.addfile(entry)
            else:
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
    return raw.getvalue()


STORAGE = "/example/app/legacy.tar.gz/" + HEAD


def test_a_snapshot_holds_the_text_files_below_the_folders(github, net):
    net.on(f"GET tarball/{HEAD}", (302, b"", {"Location": f"https://codeload.github.com{STORAGE}?token=t"}))
    net.on(f"GET {STORAGE}", (200, archive(**{
        "services/web/web.service": b"[Unit]\n", "services/web/caf\u00e9.md": "\u00e9".encode(),
        "services/web/empty": b"", "services/web/picture": b"\x89PNG\xff", "services/web/zero": b"a\0b",
        "services/web/big": b"x" * 500_001, "services/web/fits": b"x" * 500_000,
        "services/web/link": "/etc/passwd", "services/web-old/a": b"a", "services/a": b"a",
        "docs/map.md": b"map", "docs/other.md": b"other"}), {}))
    found = github.snapshot(HEAD, ["services/web/", "docs/map.md"])
    assert found == {"services/web/web.service": b"[Unit]\n", "services/web/caf\u00e9.md": "\u00e9".encode(),
                     "services/web/empty": b"", "services/web/fits": b"x" * 500_000, "docs/map.md": b"map"}
    assert set(github.snapshot(HEAD, ["services/web"])) == set(found) - {"docs/map.md"}
    assert net.tokens[:2] == [f"Bearer {TOKEN}", None]      # the token stays with GitHub's API


@pytest.mark.parametrize("answer", [
    (302, b"", {"Location": "https://example.com/x"}), (302, b"", {"Location": "http://codeload.github.com/x"}),
    (302, b"", {"Location": "https://codeload.github.com@example.com/x"}), (302, b"", {}), (200, b"", {})],
    ids=repr)
def test_a_snapshot_comes_only_from_githubs_storage(github, net, answer):
    net.on(f"GET tarball/{HEAD}", answer)
    with pytest.raises(Failed):
        github.snapshot(HEAD, ["a"])
    assert len(net.calls) == 1


def test_a_snapshot_that_breaks_off_can_be_asked_again(github, net):
    net.on(f"GET tarball/{HEAD}", (302, b"", {"Location": f"https://codeload.github.com{STORAGE}"}))
    net.on(f"GET {STORAGE}", (200, archive(a=bytes(range(256)) * 400)[:-200], {}), 503)
    for _ in range(2):
        with pytest.raises(Waiting):
            github.snapshot(HEAD, ["a"])


# what goes wrong

@pytest.mark.parametrize("answer, kind", [
    (400, Failed), (401, Failed), (403, Failed), (404, Failed), (422, Failed),
    ((302, b"", {"Location": "https://api.github.com/repositories/1/git"}), Failed),
    ((301, b"", {"Location": "https://example.com/"}), Failed),
    (429, Waiting), ((403, b"", {"Retry-After": "60"}), Waiting),
    ((403, b"", {"X-RateLimit-Remaining": "0"}), Waiting), (500, Waiting), (502, Waiting), (503, Waiting),
    (URLError(f"no route, {TOKEN}"), Waiting), (TimeoutError(TOKEN), Waiting),
    (ConnectionResetError(TOKEN), Waiting), (IncompleteRead(TOKEN.encode()), Waiting),
    ((200, b"<html>" + TOKEN.encode(), {}), Waiting)], ids=repr)
def test_an_error_says_what_happened_but_never_the_token_or_the_answer(github, net, answer, kind):
    net.on("GET git/ref/heads/main", answer)
    with pytest.raises(kind) as error:
        github.head()
    assert "GitHub" in str(error.value) and str(error.value).isprintable()
    for secret in (TOKEN, "secret body", "text of the answer", "https:", "html"):
        assert secret not in str(error.value)
    assert len(net.calls) == 1


# writing

def test_publish_puts_one_commit_on_the_current_head(github, net):
    net.on("GET git/ref/heads/main", {"object": {"sha": HEAD}})
    net.on(f"GET git/commits/{HEAD}", {"tree": {"sha": TREE}})
    net.on(f"GET git/trees/{HEAD}", tree(**{"bin/start": blob("1", "100755"), "link": blob("1", "120000")}))
    net.on("POST git/trees", {"sha": "1" * 40})
    net.on("POST git/commits", {"sha": "2" * 40})
    net.on("POST git/refs", {"ref": "refs/heads/dev-agent/7a"})
    files = {"services/web/new": "caf\u00e9\n", "bin/start": "#!/bin/sh\n", "link": "text"}
    assert github.publish("dev-agent/7a", files, "Open port 8080") == "2" * 40
    assert [call for call in net.calls if call[0] == "POST"] == [
        ("POST", "git/trees", {}, {"base_tree": TREE, "tree": [
            {"path": "services/web/new", "mode": "100644", "type": "blob", "content": "caf\u00e9\n"},
            {"path": "bin/start", "mode": "100755", "type": "blob", "content": "#!/bin/sh\n"},
            {"path": "link", "mode": "100644", "type": "blob", "content": "text"}]}),
        ("POST", "git/commits", {}, {"message": "Open port 8080", "tree": "1" * 40, "parents": [HEAD]}),
        ("POST", "git/refs", {}, {"ref": "refs/heads/dev-agent/7a", "sha": "2" * 40})]
    assert net.calls[-1][1] == "git/refs"        # the branch appears last, when all of it is there


def test_publish_never_moves_a_branch_that_is_already_there(github, net):
    test_publish_puts_one_commit_on_the_current_head(github, net)
    net.on("POST git/refs", 422)
    net.calls.clear()
    with pytest.raises(Failed):
        github.publish("dev-agent/7a", {"a": "1"}, "x")
    assert {call[0] for call in net.calls} == {"GET", "POST"}


def test_open_asks_for_a_pull_request_into_the_main_branch(github, net):
    net.on("POST pulls", (201, {"number": 12}, {}))
    assert github.open("dev-agent/7a", "Open port 8080", "Made for plan 7a.") == 12
    assert net.calls == [("POST", "pulls", {}, {"head": "dev-agent/7a", "base": "main",
                                                "title": "Open port 8080", "body": "Made for plan 7a."})]


def test_merge_is_pinned_to_the_commit(github, net):
    net.on("PUT pulls/12/merge", {"merged": True, "sha": "f" * 40})
    assert github.merge(12, HEAD, "Open port 8080") == "f" * 40
    assert net.calls == [("PUT", "pulls/12/merge", {}, {"sha": HEAD, "merge_method": "squash",
                                                        "commit_title": "Open port 8080"})]


@pytest.mark.parametrize("answer, kind", [
    ({"merged": False, "message": "no"}, Failed), (405, Failed), (409, Failed), (502, Waiting),
    (TimeoutError(), Waiting)], ids=repr)
def test_a_merge_that_is_refused_differs_from_one_nobody_is_sure_about(github, net, answer, kind):
    net.on("PUT pulls/12/merge", answer)
    with pytest.raises(kind):
        github.merge(12, HEAD, "x")
    assert len(net.calls) == 1


def test_close_closes_the_pull_request_and_deletes_the_branch(github, net):
    net.on("GET pulls", [pull()])
    net.on("PATCH pulls/12", pull(state="closed"))
    net.on("GET git/ref/heads/dev-agent/7a", {"object": {"sha": HEAD}})
    net.on("DELETE git/refs/heads/dev-agent/7a", (204, b"", {}))
    github.close("dev-agent/7a")
    assert [call[:2] + call[3:] for call in net.calls if call[0] != "GET"] == [
        ("PATCH", "pulls/12", {"state": "closed"}), ("DELETE", "git/refs/heads/dev-agent/7a", None)]


@pytest.mark.parametrize("pulls", [[], [pull(state="closed")]], ids=["never opened", "closed by hand"])
def test_close_does_only_what_is_left_to_do(github, net, pulls):
    net.on("GET pulls", pulls)
    github.close("dev-agent/7a")
    assert {call[0] for call in net.calls} == {"GET"}
    net.on("GET git/ref/heads/dev-agent/7a", {"object": {"sha": HEAD}})
    net.on("DELETE git/refs/heads/dev-agent/7a", (204, b"", {}))
    github.close("dev-agent/7a")
    assert [call[0] for call in net.calls if call[0] != "GET"] == ["DELETE"]


def test_close_touches_nothing_when_the_pull_request_is_merged(github, net):
    net.on("GET pulls", [pull(state="closed", merged_at="2026-01-02T03:04:05Z")])
    with pytest.raises(Failed, match="12 is merged"):
        github.close("dev-agent/7a")
    assert {call[0] for call in net.calls} == {"GET"}


def test_the_token_shows_up_nowhere_else(github):
    assert TOKEN not in repr(github) + str(github)


# a whole plan with the real class and a small repository behind the fake network

class Repository:
    def __init__(self, net):
        self.net, self.blobs, self.pulls, self.count = net, {}, [], 0
        self.commit(BASE, {"services/web/web.service": "old", "docs/map.md": "map"})
        self.move("main", BASE)
        net.on("GET pulls", lambda _: list(reversed(self.pulls)))
        net.on("POST git/trees", self.new_tree)
        net.on("POST git/commits", self.new_commit)
        net.on("POST git/refs", lambda new: self.move(new["ref"].removeprefix("refs/heads/"), new["sha"]))
        net.on("POST pulls", self.new_pull)

    def commit(self, sha, files, base=BASE):
        entries = {path: blob(text) for path, text in files.items()}
        for path, entry in entries.items():
            encoded = base64.b64encode(files[path].encode()).decode()
            self.net.on(f"GET git/blobs/{entry['sha']}", {"encoding": "base64", "content": encoded})
        self.net.on(f"GET git/trees/{sha}", tree(**entries))
        self.net.on(f"GET git/commits/{sha}", {"tree": {"sha": sha}})
        self.net.on(f"GET compare/main...{sha}", {"merge_base_commit": {"sha": base}})
        self.blobs[sha] = files
        self.check(sha)
        return {"sha": sha}

    def check(self, sha, *runs):
        self.net.on(f"GET commits/{sha}/check-runs", {"total_count": len(runs), "check_runs": list(runs)})
        self.net.on(f"GET commits/{sha}/status", {"total_count": 0, "statuses": []})

    def move(self, branch, sha):
        self.net.on(f"GET git/ref/heads/{branch}", {"object": {"sha": sha}})
        self.net.on(f"DELETE git/refs/heads/{branch}", lambda _: self.delete(branch))
        return {}

    def delete(self, branch):
        self.net.on(f"GET git/ref/heads/{branch}", 404)
        return 204, b"", {}

    def new_tree(self, new):
        self.next = {**self.blobs[new["base_tree"]], **{e["path"]: e["content"] for e in new["tree"]}}
        return {"sha": TREE}

    def new_commit(self, new):
        assert new["parents"] == [BASE] and new["tree"] == TREE
        return self.commit(HEAD, self.next)

    def new_pull(self, new):
        self.pulls.append(pull(ref=new["head"]))
        self.net.on("PUT pulls/12/merge", self.merge)
        self.net.on("PATCH pulls/12", lambda change: self.pulls[0].update(change) or {})
        return {"number": 12}

    def merge(self, asked):
        assert asked["sha"] == HEAD
        self.commit("f" * 40, self.next)
        self.move("main", "f" * 40)
        self.pulls[0].update(state="closed", merged_at="2026-01-02T03:04:05Z")
        return {"merged": True, "sha": "f" * 40}


@pytest.mark.parametrize("conclusion, state, writes", [
    ("success", "done", ["PUT pulls/12/merge"]),
    ("failure", "undone", ["PATCH pulls/12", "DELETE git/refs/heads/dev-agent/1a"])])
def test_a_plan_from_the_files_to_the_merge(github, net, tmp_path, conclusion, state, writes):
    repository, checks = Repository(net), {"services/": ["tests"]}
    registry = {operation.name: operation for operation in (
        OpenPullRequest(github, ["services/"], checks), MergePullRequest(github, checks))}
    with closing(Store(tmp_path / "operate.db")) as store:
        task = store.add_task("Open port 8080", who="Helper", asked_by="ou_alex", chat_id="oc_group",
                              message_id="om_1", by="ou_alex")
        plan = store.add_plan(task.number, asked_by="ou_alex", files={"services/web/web.service": "new"},
                              base=BASE, operations=[
                                  {"name": "open_pull_request", "args": {"title": "Open port 8080"}},
                                  {"name": "merge_pull_request", "args": {}}])
        check_plan(plan, registry)
        assert carry_out(plan, registry, store).state == "waiting"
        repository.check(HEAD, run("tests", conclusion=conclusion))
        assert carry_out(plan, registry, store).state == state
    assert [f"{call[0]} {call[1]}" for call in net.calls if call[0] != "GET"] == [
        "POST git/trees", "POST git/commits", "POST git/refs", "POST pulls", *writes]
    assert repository.blobs[github.head()]["services/web/web.service"] == {"done": "new"}.get(state, "old")

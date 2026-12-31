"""Carrying out a plan: small fake operations, the real store in a file."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from inspect import signature
from threading import Event

import pytest

from devagent.operate import operations as module
from devagent.operate.github import GitHub, Pull
from devagent.operate.operations import (Failed, MergePullRequest, MessageGroup, OpenPullRequest,
                                         Outcome, WaitForAnswer, Waiting, carry_out, check_plan,
                                         needs_approval)
from devagent.operate.records import Rejected, Wait
from devagent.operate.store import Store


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Fake:
    """An operation that writes down what is asked of it. `fails` maps a method to what it raises."""

    def __init__(self, name, log, *, stage=2, approval="always", limit=60, files=(), words=(), **fails):
        self.name, self.log, self.stage, self.approval, self.limit = name, log, stage, approval, limit
        self.files, self.words, self.fails = files, words, fails

    def _do(self, what):
        self.log.append(f"{what} {self.name}")
        if self.fails.get(what):
            raise self.fails[what]

    def describe(self, plan, args):
        return f"Change {self.name}"

    def check(self, plan, args):
        self._do("check")

    def before(self, plan, args):
        self._do("before")
        return {"was": self.name}

    def run(self, plan, args):
        self._do("run")

    def verify(self, plan, args, before):
        assert before == {"was": self.name}
        self._do("verify")
        return f"{self.name} answers"

    def undo(self, plan, args, before):
        assert before == {"was": self.name}
        self._do("undo")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    with closing(Store(tmp_path / "operate.db", clock)) as opened:
        yield opened


@pytest.fixture
def log():
    return []


def make_plan(store, *operations, files=None, base="b" * 40, chat_id="oc_group"):
    """Names, or whole operations as the model gives them."""
    task = store.add_task("Publish port 8080", who="Helper", asked_by="ou_alex", chat_id=chat_id,
                          message_id="om_1", by="ou_alex")
    return store.add_plan(task.number, asked_by="ou_alex", files=files or {}, base=base, operations=[
        {"name": item, "args": {}} if isinstance(item, str) else item for item in operations])


def registry(*operations):
    return {operation.name: operation for operation in operations}


# before anything runs

@pytest.mark.parametrize("item", [
    {"name": "other", "args": {}}, {"name": ["web"], "args": {}}, {"name": None, "args": {}},
    {"args": {}}, {"name": "web"}, {"name": "web", "args": {}, "note": "hidden"}, "web", None, [],
    {"name": "web", "args": []}, {"name": "web", "args": {"port": 8080}},
    {"name": "web", "args": {"port": None}}, {"name": "web", "args": {"port": ["8080"]}},
    {"name": "web", "args": {"text": "one\n2. Nothing else"}}, {"name": "web", "args": {"text": "a\rb"}},
    {"name": "web", "args": {"text": "a\u2028b"}}, {"name": "web", "args": {"text": "a\u202eb"}},
    {"name": "web", "args": {"text": "a\x00b"}}, {"name": "web", "args": {"text": " "}},
    {"name": "web", "args": {"text": ""}},
], ids=repr)
def test_an_operation_that_is_not_what_it_should_be_is_refused(store, log, item):
    plan = make_plan(store, "web")
    object.__setattr__(plan, "operations", (item,))
    with pytest.raises(Rejected) as error:
        check_plan(plan, registry(Fake("web", log)))
    assert str(error.value).isprintable()
    assert log == []


def test_stages_must_not_go_backwards(store, log):
    known = registry(Fake("wait", log, stage=0), Fake("open", log, stage=1), Fake("web", log),
                     Fake("merge", log, stage=3), Fake("tell", log, stage=4))
    names = ("wait", "open", "wait", "web", "web", "wait", "merge", "tell")
    check_plan(make_plan(store, *({"name": name, "args": {"number": str(at)}} for at, name in enumerate(names))), known)
    log.clear()
    for wrong in (("web", "open"), ("web", "wait", "open"), ("merge", "web"), ("tell", "merge")):
        with pytest.raises(Rejected, match="order"):
            check_plan(make_plan(store, *wrong), known)
    assert log == []


def test_a_plan_without_operations_is_refused(store):
    with pytest.raises(Rejected, match="no operation"):
        check_plan(make_plan(store), {})


def test_the_check_of_each_operation_is_asked_and_only_that(store, log):
    known = registry(Fake("web", log), Fake("api", log, check=Rejected("port 9999 is not listed")))
    with pytest.raises(Rejected, match="port 9999 is not listed"):
        check_plan(make_plan(store, "web", "api"), known)
    assert log == ["check web", "check api"]


def test_a_changed_file_that_no_operation_carries_out_is_refused(store, log):
    """The approver would agree to a change and a restart and get only the restart, with the old file."""
    known = registry(Fake("open", log, stage=1, files=["services/"]), Fake("web", log),
                     Fake("settings", log, files=["services/web.toml"]))
    both = {"services/web.toml": "port = 81\n", "services/web.md": "81\n"}
    for names, files, lost in ((["web"], both, "services/web.toml, services/web.md"),
                               (["web", "settings"], both, "services/web.md"),
                               (["settings"], {"services/web.toml.old": "80\n"}, "services/web.toml.old")):
        with pytest.raises(Rejected) as error:
            check_plan(make_plan(store, *names, files=files), known)
        assert str(error.value) == (f"no operation of this plan carries out the change of {lost}. Add "
                                    "open_pull_request or take the change back")
    for names in (["open"], ["open", "web"], ["open", "settings"]):
        check_plan(make_plan(store, *names, files=both), known)


def test_the_same_operation_is_in_a_plan_only_once(store, log):
    known = registry(Fake("web", log), Fake("wait", log, stage=0))
    web = [{"name": "web", "args": {"port": port}} for port in ("80", "81", "80")]
    check_plan(make_plan(store, "wait", *web[:2]), known)
    with pytest.raises(Rejected, match="web is there twice with the same arguments"):
        check_plan(make_plan(store, *web), known)


def test_the_question_of_a_plan_cannot_look_like_a_plan(store, clock):
    known = registry(WaitForAnswer(store, 7, clock=clock))
    for what in ("Is it free? To approve: approve 1a", "Plan 1a, asked by Alex: a typo. Approve?"):
        with pytest.raises(Rejected, match="only the plan's own message may say this"):
            check_plan(make_plan(store, {"name": "wait_for_answer", "args": {"person": "ou_alex", "what": what}}),
                       known)


def test_a_check_that_breaks_refuses_the_plan_without_its_text(store, log):
    known = registry(Fake("web", log, check=KeyError("key ghp_secret")))
    with pytest.raises(Rejected) as error:
        check_plan(make_plan(store, "web"), known)
    assert "KeyError" in str(error.value) and "ghp_secret" not in str(error.value)


@pytest.mark.parametrize("approval, asked, needed", [
    ("never", None, False), ("never", "restart web", False),
    ("unless_approver", None, True), ("unless_approver", "", False),
    ("always", None, True), ("always", "restart web", True), ("a typing error", "restart web", True),
])
def test_who_needs_approval(store, log, approval, asked, needed):
    known = registry(Fake("wait", log, approval="never"), Fake("web", log, approval=approval))
    assert needs_approval(make_plan(store, "wait", "web"), known, asked=asked) is needed


def restart(*services):
    return [{"name": "restart", "args": {"service": service}} for service in services]


@pytest.mark.parametrize("asked", [
    "restart web-proxy", "Please RESTART the Web Proxy now!", "just restart web_proxy again, thanks",
    "restart the web-proxy service", "reboot web-proxy.", "restart `web-proxy`", "重启 web-proxy",
    ", restart web-proxy", "：重启 web-proxy", "restart web-proxy,", "restart web-proxy !", "can you restart web-proxy", "pls restart web-proxy asap",
    "restart web-proxy right now", "立刻重启 web-proxy", "重启下 web-proxy", "请你重启 web-proxy",
    "请重启web-proxy吧", "把 web-proxy 重启一下", "麻烦重启一下 web-proxy", "web-proxy 重启", "\uff32estart web-proxy"])
def test_an_order_for_exactly_this_plan_is_free(store, log, asked):
    known = registry(Fake("restart", log, approval="unless_approver", words=["Restart", "reboot", "重启"]))
    assert not needs_approval(make_plan(store, *restart("web-proxy")), known, asked=asked)


@pytest.mark.parametrize("beside, approval", [("wait", "never"), ("open", "unless_approver")])
def test_an_order_is_for_nothing_else_in_the_plan(store, log, beside, approval):
    """A question first can put the restart off for days, until people are in a call."""
    known = registry(Fake("restart", log, approval="unless_approver", words=["restart"]), Fake(beside, log, approval=approval))
    assert needs_approval(make_plan(store, beside, *restart("web")), known, asked="restart web")
    assert not needs_approval(make_plan(store, beside), known, asked="restart web")


def test_an_order_says_what_belongs_to_what(store, log):
    known = registry(Fake("restart", log, approval="unless_approver", words=["restart"]),
                     Fake("stop", log, approval="unless_approver", words=["stop"]),
                     Fake("move", log, approval="unless_approver", words=["move"]))
    swapped = make_plan(store, {"name": "restart", "args": {"service": "mail"}}, {"name": "stop", "args": {"service": "web"}})
    assert needs_approval(swapped, known, asked="restart web and stop mail")
    moved = make_plan(store, {"name": "move", "args": {"service": "mail", "to": "web"}})
    assert all(needs_approval(moved, known, asked=asked) for asked in ("move web to mail", "move mail web", "move web and mail"))
    assert needs_approval(swapped, known, asked="restart web and mail")


@pytest.mark.parametrize("asked", [
    "Do not restart web-proxy", "never restart web-proxy", "不要重启 web-proxy", "先别 重启 web-proxy",       # no
    "restart mail only", "restart it", "restart", "web-proxy", "restart all", "restart web-proxy-2",     # what
    "restart web-proxy and mail", "restart web-proxy, not mail",
    "restart web-proxy tonight", "restart web-proxy at 5", "晚上重启 web-proxy", "restart web-proxy later",     # when
    "if it hangs, restart web-proxy", "how is web-proxy after the restart", "web-proxy restarts",         # talk
    "restart web-proxy?", "I restarted web-proxy", "it hangs, restart web-proxy", "the web-proxy restart",
    "restart web-proxy `tomorrow at 8`", "`don't` restart web-proxy", "~~do not~~ restart web-proxy",     # hidden
    "restart web-proxy\n> not before 6 pm", "`restart web-proxy`", "> restart web-proxy", "restart\u200b web-proxy",
    "then restart web-proxy", "and restart web-proxy", "再重启 web-proxy", "", None])                         # goes on
def test_every_other_text_about_it_needs_approval(store, log, asked):
    """A model reads them, and nothing but these words shows that it was wrong."""
    known = registry(Fake("restart", log, approval="unless_approver", words=["restart", "重启"]))
    assert needs_approval(make_plan(store, *restart("web-proxy")), known, asked=asked)


@pytest.mark.parametrize("ordered, planned, needed", [
    (["web", "mail"], ["mail", "web"], False), (["web", "mail"], ["web"], True), (["web"], ["web", "mail"], True),
    (["web-mail"], ["web", "mail"], True)])
def test_an_order_and_its_plan_name_the_same_things(store, log, ordered, planned, needed):
    known = registry(Fake("restart", log, approval="unless_approver", words=["restart"]))
    assert needs_approval(make_plan(store, *restart(*planned)), known, asked=f"restart {' and '.join(ordered)}") is needed


# carrying out

def test_each_step_runs_once_in_order_and_gives_its_result(store, log):
    plan = make_plan(store, "wait", "web", "tell")
    known = registry(Fake("wait", log, stage=0), Fake("web", log), Fake("tell", log, stage=4))
    outcome = carry_out(plan, known, store)
    assert outcome == Outcome("done", "Change wait: wait answers\nChange web: web answers\n"
                                      "Change tell: tell answers")
    assert log == [f"{what} {name}" for name in ("wait", "web", "tell")
                   for what in ("check", "before", "run", "verify")]
    assert [(step.state, step.before) for step in store.steps(plan.name).values()] == [
        ("done", {"was": "wait"}), ("done", {"was": "web"}), ("done", {"was": "tell"})]
    log.clear()
    assert carry_out(plan, known, store) == outcome and log == []


def test_a_plan_that_is_held_ends_its_step_and_starts_no_other(store, log):
    plan, why = make_plan(store, "open", "web"), []
    known = registry(Fake("open", log, stage=1), Fake("web", log))
    run = known["open"].run
    known["open"].run = lambda *args: (run(*args), why.append("plan 1b waits for approval"))
    for _ in range(2):
        assert carry_out(plan, known, store, held=lambda: "".join(why)) == Outcome(
            "waiting", "plan 1b waits for approval")
    assert log == ["check open", "before open", "run open", "verify open"]
    assert [step.state for step in store.steps(plan.name).values()] == ["done"]
    why.clear()
    assert carry_out(plan, known, store, held=lambda: "").state == "done" and "run web" in log


def test_a_stop_takes_back_a_plan_that_is_held(store, log):
    plan, known = make_plan(store, "open", "web"), registry(Fake("open", log, stage=1), Fake("web", log))
    carry_out(plan, known, store, held=lambda: "plan 1b waits for approval" if "run open" in log else "")
    assert carry_out(plan, known, store, held=lambda: "still", stopped=lambda: True).state == "undone"
    assert log[-1] == "undo open"


def test_a_step_that_fails_while_its_plan_is_held_is_taken_back(store, log):
    plan, known = make_plan(store, "open", "web"), registry(
        Fake("open", log, stage=1, verify=Failed("the tests failed")), Fake("web", log))
    held = lambda: "plan 1b waits for approval" if "run open" in log else ""
    assert carry_out(plan, known, store, held=held).state == "undone"


@pytest.mark.parametrize("operations", [["web", "other"], ["web", "open"], ["web", {"name": "web"}]],
                         ids=["unknown", "order", "arguments"])
def test_a_plan_that_was_never_checked_starts_nothing(store, log, operations):
    known = registry(Fake("web", log), Fake("open", log, stage=1))
    plan = make_plan(store, *operations)
    assert carry_out(plan, known, store).state == "undone"
    assert log == [] and store.steps(plan.name) == {}


@pytest.mark.parametrize("where", ["run", "verify"])
@pytest.mark.parametrize("error", [Failed("port 8080 does not answer"),
                                   RuntimeError("token ghp_secret")], ids=["failed", "unexpected"])
def test_a_failure_at_the_third_step_undoes_all_three_last_one_first(store, log, where, error):
    plan = make_plan(store, "open", "web", "api")
    known = registry(Fake("open", log, stage=1), Fake("web", log), Fake("api", log, **{where: error}))
    state, text = carry_out(plan, known, store)
    assert state == "undone"
    assert [line for line in log if line.startswith("undo")] == ["undo api", "undo web", "undo open"]
    why = "port 8080 does not answer" if isinstance(error, Failed) else "unexpected RuntimeError"
    assert text.startswith(f"Change api: {why}") and "ghp_secret" not in text
    assert text.endswith("Undone: Change api; Change web; Change open")
    assert {step.state for step in store.steps(plan.name).values()} == {"undone"}


@pytest.mark.parametrize("where", ["check", "before"])
def test_a_step_that_never_started_is_not_undone(store, log, where):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, **{where: Rejected("the file has changed")}))
    assert carry_out(plan, known, store) == Outcome(
        "undone", "Change api: the file has changed\nUndone: Change web")
    assert "run api" not in log and "undo api" not in log and log[-1] == "undo web"


def test_a_failure_before_anything_started_says_so(store, log):
    known = registry(Fake("web", log, check=Rejected("the file has changed")))
    assert carry_out(make_plan(store, "web"), known, store) == Outcome(
        "undone", "Change web: the file has changed\nNothing had changed yet")


def test_a_failed_undo_is_named_and_the_others_are_still_undone(store, log):
    plan = make_plan(store, "open", "web", "api")
    known = registry(Fake("open", log, stage=1), Fake("web", log, undo=Failed("the port is still open")),
                     Fake("api", log, run=Failed("no space left")))
    assert carry_out(plan, known, store) == Outcome(
        "stuck", "Change api: no space left\nUndone: Change api; Change open\n"
                 "Still open: Change web (the port is still open)")
    assert {index: step.state for index, step in store.steps(plan.name).items()} == {
        0: "undone", 1: "done", 2: "undone"}


def test_a_failure_after_a_merge_undoes_nothing(store, log):
    plan = make_plan(store, "web", "merge", "tell", "wait")
    known = registry(Fake("web", log), Fake("merge", log, stage=3),
                     Fake("tell", log, stage=4, run=Failed("the group is gone")), Fake("wait", log, stage=0))
    assert carry_out(plan, known, store) == Outcome(
        "stuck", "Change tell: the group is gone\nNothing was undone, because the merge is done")
    assert not [line for line in log if line.startswith("undo") or line.endswith("wait")]


# waiting

def test_a_step_that_waits_says_so_at_once_and_nothing_runs_twice(store, log, clock):
    plan = make_plan(store, "open", "web")
    known = registry(Fake("open", log, stage=1, verify=Waiting("the check tests is running")),
                     Fake("web", log))
    waiting = Outcome("waiting", "the check tests is running")
    assert carry_out(plan, known, store, clock=clock) == waiting
    assert log == ["check open", "before open", "run open", "verify open"]
    clock.now += 59
    assert carry_out(plan, known, store, clock=clock) == waiting
    known["open"].fails.clear()
    clock.now += 100
    assert carry_out(plan, known, store, clock=clock).state == "done"
    assert log.count("run open") == log.count("run web") == 1


@pytest.mark.parametrize("limit, later", [(60, 60), (0, 0)], ids=["a minute", "never waits"])
def test_a_step_that_waits_too_long_has_failed(store, log, clock, limit, later):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log),
                     Fake("api", log, limit=limit, verify=Waiting("the check tests is running")))
    if later:
        assert carry_out(plan, known, store, clock=clock).state == "waiting"
        clock.now += later
    assert carry_out(plan, known, store, clock=clock) == Outcome(
        "undone", "Change api: waited too long, the check tests is running\n"
                  "Undone: Change api; Change web")


@pytest.mark.parametrize("where", ["check", "before"])
def test_a_step_that_cannot_be_checked_right_now_waits_and_nothing_is_undone(store, log, clock, where):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, **{where: Waiting("GitHub cannot be reached")}))
    for _ in range(2):
        assert carry_out(plan, known, store, clock=clock) == Outcome("waiting", "GitHub cannot be reached")
        clock.now += 86400                                   # nothing has started, so nothing is late
    assert list(store.steps(plan.name)) == [0] and "run api" not in log and "undo web" not in log
    known["api"].fails.clear()
    assert carry_out(plan, known, store, clock=clock).state == "done" and log.count("run web") == 1


# stop

def test_stop_works_while_a_step_cannot_be_checked(store, log, clock):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, check=Waiting("GitHub cannot be reached")))
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    log.clear()
    assert carry_out(plan, known, store, clock=clock, stopped=lambda: True) == Outcome(
        "undone", "Change api: stopped\nUndone: Change web")
    assert log == ["undo web"]


def test_stop_before_the_first_step_starts_nothing(store, log):
    plan = make_plan(store, "web")
    assert carry_out(plan, registry(Fake("web", log)), store, stopped=lambda: True) == Outcome(
        "undone", "Change web: stopped\nNothing had changed yet")
    assert store.steps(plan.name) == {} and "run web" not in log


def test_stop_during_a_waiting_step_undoes_everything(store, log, clock):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, verify=Waiting("not up yet")))
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    log.clear()
    assert carry_out(plan, known, store, stopped=lambda: True) == Outcome(
        "undone", "Change api: stopped\nUndone: Change api; Change web")
    assert log == ["undo api", "undo web"]


@pytest.mark.parametrize("while_", ["check web", "run web", "run api"])
def test_stop_counts_from_the_moment_it_is_said(store, log, while_):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log))
    outcome = carry_out(plan, known, store, stopped=lambda: while_ in log)
    assert outcome.state == "undone"
    assert [line for line in log if line.startswith(("run", "undo"))] == {
        "check web": [], "run web": ["run web", "undo web"],
        "run api": ["run web", "run api", "undo api", "undo web"]}[while_]


def test_stop_after_a_merge_starts_nothing_more_and_undoes_nothing(store, log):
    plan = make_plan(store, "web", "merge", "tell")
    known = registry(Fake("web", log), Fake("merge", log, stage=3), Fake("tell", log, stage=4))
    assert carry_out(plan, known, store, stopped=lambda: "verify merge" in log) == Outcome(
        "stuck", "Change tell: stopped\nNothing was undone, because the merge is done")
    assert "run tell" not in log and not [line for line in log if line.startswith("undo")]


def test_stop_does_not_touch_a_plan_that_is_done(store, log):
    plan = make_plan(store, "web")
    known = registry(Fake("web", log))
    outcome = carry_out(plan, known, store)
    assert carry_out(plan, known, store, stopped=lambda: True) == outcome and "undo web" not in log


# the service is cut off in the middle

class Died(BaseException):
    """The process ends here. Nothing after this line runs."""


@pytest.mark.parametrize("where", ["run", "verify"])
def test_a_step_that_was_started_before_a_restart_is_only_verified(store, log, where):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, **{where: Died()}))
    with pytest.raises(Died):
        carry_out(plan, known, store)
    log.clear()
    known["api"].fails.clear()
    assert carry_out(plan, known, store).state == "done"
    assert log == ["verify api"]


def test_a_step_that_was_cut_off_and_is_not_there_is_undone(store, log):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, run=Died(), verify=Failed("nothing answers")))
    with pytest.raises(Died):
        carry_out(plan, known, store)
    log.clear()
    assert carry_out(plan, known, store).state == "undone"
    assert log == ["verify api", "undo api", "undo web"]


@pytest.mark.parametrize("cut_off", [False, True], ids=["at once", "after a restart"])
def test_verify_gets_what_was_stored_before_the_step_ran(store, cut_off):
    """A restart has to compare: the same number as before means that nothing was restarted."""
    class Restart(Fake):
        number = 7

        def before(self, plan, args):
            return {"number": self.number, "pair": (1, 2)}

        def run(self, plan, args):
            if cut_off:
                raise Died

        def verify(self, plan, args, before):
            seen.append(before)
            if self.number == before["number"]:
                raise Failed("it was not restarted")

        def undo(self, plan, args, before):
            seen.append(before)

    seen, plan = [], make_plan(store, "web")
    if cut_off:
        with pytest.raises(Died):
            carry_out(plan, registry(Restart("web", [])), store)
    outcome = carry_out(plan, registry(Restart("web", [])), store)
    assert outcome == Outcome("undone", "Change web: it was not restarted\nUndone: Change web")
    assert seen == [{"number": 7, "pair": [1, 2]}] * 2       # as it comes out of the store


@pytest.mark.parametrize("cut_off", ["undo api", "undo web"])
def test_undoing_goes_on_after_a_restart_even_if_the_step_would_pass_now(store, log, cut_off):
    plan = make_plan(store, "web", "api", "tell")
    known = registry(Fake("web", log), Fake("api", log, verify=Failed("nothing answers")),
                     Fake("tell", log, stage=4))
    known[cut_off[5:]].fails["undo"] = Died()
    with pytest.raises(Died):
        carry_out(plan, known, store)
    for operation in known.values():
        operation.fails.clear()
    log.clear()
    outcome = Outcome("undone", "Change api: nothing answers\nUndone: Change api; Change web")
    assert carry_out(plan, known, store) == outcome
    assert log == {"undo api": ["undo api", "undo web"], "undo web": ["undo web"]}[cut_off]
    log.clear()
    assert carry_out(plan, known, store) == outcome and log == []


@pytest.mark.parametrize("kept", [True, False], ids=["reason kept", "reason lost"])
def test_a_plan_with_an_undone_step_is_only_taken_back(store, log, monkeypatch, kept):
    plan = make_plan(store, "web", "api", "mail", "tell")
    known = registry(Fake("web", log), Fake("api", log, undo=Died()), Fake("mail", log),
                     Fake("tell", log, stage=4))
    if not kept:
        monkeypatch.setattr(store, "set", lambda name, value: None)
    with pytest.raises(Died):
        carry_out(plan, known, store, stopped=lambda: "verify mail" in log)
    assert [step.state for step in store.steps(plan.name).values()] == ["done", "done", "undone"]
    known["api"].fails.clear()
    log.clear()
    assert carry_out(plan, known, store) == Outcome(
        "undone", "Change tell: stopped\nUndone: Change mail; Change api; Change web")
    assert log == ["undo api", "undo web"]
    assert {step.state for step in store.steps(plan.name).values()} == {"undone"}


def test_an_undo_that_failed_is_tried_again_when_asked_again(store, log):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log, undo=Failed("no connection")), Fake("api", log, run=Failed("full")))
    assert carry_out(plan, known, store).state == "stuck"
    known["web"].fails.clear()
    log.clear()
    assert carry_out(plan, known, store).state == "undone" and log == ["undo web"]


# a merge nobody is sure about

def test_nothing_before_a_merge_is_undone_when_the_merge_cannot_be(store, log):
    plan = make_plan(store, "open", "web", "merge")
    known = registry(Fake("open", log, stage=1), Fake("web", log), Fake(
        "merge", log, stage=3, verify=Failed("the merged files differ"), undo=Failed("it is merged")))
    assert carry_out(plan, known, store) == Outcome(
        "stuck", "Change merge: the merged files differ\nStill open: Change merge (it is merged); "
                 "Change web (left as it is because of the merge); "
                 "Change open (see the merge)")
    assert [line for line in log if line.startswith("undo")] == ["undo merge"]


def test_a_merge_that_did_not_happen_does_not_keep_the_rest(store, log):
    plan = make_plan(store, "web", "merge")
    known = registry(Fake("web", log), Fake("merge", log, stage=3, run=Failed("not allowed")))
    assert carry_out(plan, known, store) == Outcome(
        "undone", "Change merge: not allowed\nNothing was merged\nUndone: Change web")


# odd operations and callers

def test_an_operation_that_is_gone_after_an_update_leaves_the_plan_stuck(store, log, clock):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, verify=Waiting("not up yet")))
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    del known["api"]
    state, text = carry_out(plan, known, store)
    assert state == "stuck" and "Undone: Change web" in text
    assert "Still open: api (there is no operation 'api')" in text


def test_a_text_that_cannot_be_made_does_not_stop_the_undo(store, log):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, run=Failed("full")))
    known["web"].describe = lambda plan, args: args["port"]
    assert carry_out(plan, known, store) == Outcome(
        "undone", "Change api: full\nUndone: Change api; web")


def fill_the_disk(store, monkeypatch):
    def full(*args):
        raise sqlite3.OperationalError("database or disk is full")

    for name in ("set", "start_step", "finish_step", "undo_step"):
        monkeypatch.setattr(store, name, full)


def test_an_undo_that_cannot_be_noted_does_not_start(store, log, monkeypatch):
    """The next call would find a step that is called done and was taken back, and go on from it."""
    plan = make_plan(store, "web", "tell")
    known = registry(Fake("web", log), Fake("tell", log, stage=4))
    known["tell"].check = lambda plan, args: fill_the_disk(store, monkeypatch)
    state, text = carry_out(plan, known, store)
    assert state == "stuck" and "unexpected OperationalError" in text
    assert text.endswith("Nothing was undone, because it cannot be noted\nStill in place: Change web")
    assert log[-1] == "before tell"
    monkeypatch.undo()                                       # there is room again
    del known["tell"].check
    assert carry_out(plan, known, store).state == "done"
    assert "undo web" not in log and log.count("run web") == log.count("run tell") == 1


def test_a_failure_that_cannot_be_noted_before_anything_started(store, log, monkeypatch):
    known = registry(Fake("web", log, check=Rejected("the file has changed")))
    fill_the_disk(store, monkeypatch)
    assert carry_out(make_plan(store, "web"), known, store) == Outcome(
        "stuck", "Change web: the file has changed\nNothing was undone, because it cannot be noted\n"
                 "Nothing had changed yet")


def test_an_undo_that_could_not_be_noted_happens_when_there_is_room_again(store, log, monkeypatch):
    plan = make_plan(store, "web", "api")
    known = registry(Fake("web", log), Fake("api", log, verify=Failed("nothing answers")))
    known["api"].run = lambda plan, args: fill_the_disk(store, monkeypatch)
    state, text = carry_out(plan, known, store)
    assert state == "stuck" and text.endswith("\nStill in place: Change api; Change web")
    assert "undo api" not in log
    monkeypatch.undo()
    assert carry_out(plan, known, store) == Outcome(
        "undone", "Change api: nothing answers\nUndone: Change api; Change web")


def test_two_calls_at_the_same_time_run_nothing_twice(store, log):
    plan = make_plan(store, "web")
    slow, started = Fake("web", log), Event()

    def run(plan, args):
        log.append("run web")
        started.set()
        time.sleep(0.1)
        slow.fails.clear()

    slow.run, slow.fails["verify"] = run, Failed("it is not up yet")
    with ThreadPoolExecutor() as threads:
        first = threads.submit(carry_out, plan, registry(slow), store)
        assert started.wait(5)
        second = threads.submit(carry_out, plan, registry(slow), store)
        assert first.result().state == second.result().state == "done"
    assert log.count("run web") == 1 and "undo web" not in log


# waiting for a person

ASK = {"name": "wait_for_answer", "args": {"person": "ou_sam", "what": "Which port is free?"}}


def test_a_plan_waits_for_the_named_person_and_goes_on_with_the_answer(store, log, clock):
    plan = make_plan(store, ASK, "web")
    known = registry(WaitForAnswer(store, 7, clock=clock), Fake("web", log))
    check_plan(plan, known)
    assert not needs_approval(plan, registry(known["wait_for_answer"], Fake("web", log, approval="never")),
                              asked=None)
    waiting = Outcome("waiting", "waiting for ou_sam: Which port is free?")
    assert carry_out(plan, known, store, clock=clock) == waiting
    assert store.wait(plan.task, "ou_sam") == Wait(plan.task, "ou_sam", "oc_group", "Which port is free?",
                                                   1000.0 + 7 * 86400, 1000.0)
    assert store.waits("oc_group") == {"ou_sam": (plan.task,)}
    clock.now += 6 * 86400
    assert carry_out(plan, known, store, clock=clock) == waiting and "run web" not in log
    store.answer_wait(plan.task, "ou_sam", "om_2")
    assert carry_out(plan, known, store, clock=clock) == Outcome(
        "done", "Wait for ou_sam: Which port is free?: answered\nChange web: web answers")


def test_a_task_without_a_chat_waits_in_the_chat_of_its_session(store, clock):
    plan = make_plan(store, ASK, chat_id="")                 # added on the command line
    known = registry(WaitForAnswer(store, 7, clock=clock))
    store.add_session("oc_other")                            # one that works on something else
    with pytest.raises(Rejected, match="no chat"):
        check_plan(plan, known)
    assert carry_out(plan, known, store, clock=clock).state == "undone" and store.wait(plan.task, "ou_sam") is None
    plan = store.add_plan(plan.task, asked_by="ou_alex", files={}, base="b" * 40, operations=[ASK])
    store.add_session("oc_web", plan.task)
    check_plan(plan, known)
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    assert store.waits("oc_web") == {"ou_sam": (plan.task,)}
    store.answer_wait(plan.task, "ou_sam", "om_2")
    assert carry_out(plan, known, store, clock=clock).state == "done"


def test_an_answer_that_never_comes_ends_the_plan_and_the_wait(store, log, clock):
    plan = make_plan(store, "web", ASK)
    known = registry(WaitForAnswer(store, 7, clock=clock), Fake("web", log))
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    clock.now += 7 * 86400
    assert carry_out(plan, known, store, clock=clock).state == "undone" and log[-1] == "undo web"


def test_stop_also_ends_the_wait(store, clock):
    plan = make_plan(store, ASK)
    known = registry(WaitForAnswer(store, 7, clock=clock))
    carry_out(plan, known, store, clock=clock)
    assert carry_out(plan, known, store, clock=clock, stopped=lambda: True).state == "undone"
    assert store.waits("oc_group") == {}


@pytest.mark.parametrize("person, what, state", [
    ("ou_alex", ASK["args"]["what"], "waiting"), ("ou_sam", "Something else?", "undone")],
    ids=["another person", "another question"])
def test_the_answer_to_another_question_does_not_count(store, clock, person, what, state):
    plan = make_plan(store, ASK)
    known = registry(WaitForAnswer(store, 7, clock=clock))
    carry_out(plan, known, store, clock=clock)
    store.add_wait(plan.task, person, "oc_group", what, 9999.0)
    store.answer_wait(plan.task, person, "om_2")
    found, text = carry_out(plan, known, store, clock=clock)
    assert found == state and ("another question" in text) == (state == "undone")
    assert store.wait(plan.task, person) == Wait(plan.task, person, "oc_group", what, 9999.0, 1000.0, "om_2")


def test_an_old_answer_does_not_count_for_the_same_question_asked_again(store, log, clock):
    task = make_plan(store, ASK).task
    waits = WaitForAnswer(store, 7, clock=clock)
    carry_out(store.newest_plan(task), registry(waits), store, clock=clock)
    store.answer_wait(task, "ou_sam", "om_2")
    again = store.add_plan(task, asked_by="ou_alex", files={}, base="b" * 40,
                           operations=[ASK, {"name": "web", "args": {}}])
    known, run, clock.now = registry(waits, Fake("web", log)), waits.run, 2000.0
    waits.run = lambda plan, args: (_ for _ in ()).throw(Died())
    with pytest.raises(Died):
        carry_out(again, known, store, clock=clock)
    waits.run = run
    state, text = carry_out(again, known, store, clock=clock)
    assert state == "undone" and "the question is gone" in text and "run web" not in log
    assert store.wait(task, "ou_sam").answered_by == "om_2"            # the old one stays as it was


@pytest.mark.parametrize("args", [
    {}, {"person": "ou_sam"}, {"what": "Which?"}, {"person": "ou_sam", "what": "Which?", "days": "9"},
    {"person": "Sam", "what": "Which?"}, {"person": "ou_sam ou_alex", "what": "Which?"},
    {"person": "all", "what": "Which?"}, {"person": "ou_sam", "what": "x" * 501}], ids=str)
def test_a_wait_needs_an_account_and_a_question(store, args):
    with pytest.raises(Rejected):
        check_plan(make_plan(store, {"name": "wait_for_answer", "args": args}),
                   registry(WaitForAnswer(store, 7)))


# messages to other groups

TELL = {"name": "message_group", "args": {"group": "Web", "text": "Port 8080 is open"}}


@pytest.fixture
def sent():
    return []


def message_group(sent, error=None):
    def send(chat_id, text, *, key):
        if error:
            raise error
        sent.append((chat_id, text, key))
        return "om_9"
    return MessageGroup(send, {"Web": "oc_web"})


def test_a_message_goes_once_to_the_named_group_and_the_plan_shows_it(store, sent):
    plan, known = make_plan(store, TELL), registry(message_group(sent))
    check_plan(plan, known)
    assert needs_approval(plan, known, asked="")
    assert known["message_group"].describe(plan, TELL["args"]) == "Tell the group Web: Port 8080 is open"
    for _ in range(2):
        assert carry_out(plan, known, store) == Outcome("done", "Tell the group Web: Port 8080 is open: sent")
    assert [entry[:2] for entry in sent] == [("oc_web", "Port 8080 is open")]


@pytest.mark.parametrize("text, account", [
    ("Please ask ou_alex before you restart", "ou_alex"), ("\u95eeou_alex\u786e\u8ba4", "ou_alex"),
    ("Please ask Alex, thank you_all", None)])
def test_a_message_names_people_and_no_accounts(store, text, account):
    """An ID becomes a name only for the members of a chat. That group would read "someone"."""
    plan = make_plan(store, {"name": "message_group", "args": {"group": "Web", "text": text}})
    if account is None:
        return check_plan(plan, registry(message_group([])))
    with pytest.raises(Rejected, match=f"name instead of {account}$"):
        check_plan(plan, registry(message_group([])))


def test_two_messages_of_one_plan_have_different_keys(store, sent):
    other = {"name": "message_group", "args": {"group": "Web", "text": "Port 8081 is open"}}
    plan = make_plan(store, TELL, other)
    assert carry_out(plan, registry(message_group(sent)), store).state == "done"
    assert len({key for _, _, key in sent}) == 2 and all(plan.name in key for _, _, key in sent)


def test_a_message_that_was_cut_off_is_reported_and_not_sent_again(store, sent):
    plan = make_plan(store, TELL)
    with pytest.raises(Died):
        carry_out(plan, registry(message_group(sent, Died())), store)
    state, text = carry_out(plan, registry(message_group(sent)), store)
    assert state == "stuck" and "look in the group" in text and sent == []


@pytest.mark.parametrize("answer, why", [
    (None, "the message was not sent"), ("", "the message was not sent"),
    (Failed("the group is gone"), "the group is gone"), (RuntimeError("ghp_secret"), "unexpected RuntimeError")],
    ids=repr)
def test_a_message_that_did_not_go_out_is_never_called_sent(store, log, answer, why):
    def send(chat_id, text, *, key):
        if isinstance(answer, Exception):
            raise answer
        return answer

    plan = make_plan(store, "web", TELL)
    known = registry(Fake("web", log), MessageGroup(send, {"Web": "oc_web"}))
    for _ in range(2):
        state, text = carry_out(plan, known, store)
        assert state == "stuck" and text.startswith(f"Tell the group Web: Port 8080 is open: {why}")
        assert ": sent" not in text and "ghp_secret" not in text and "Undone: Change web" in text


@pytest.mark.parametrize("error", [Failed("the group is gone"), RuntimeError("ghp_secret")], ids=str)
def test_after_a_sent_message_the_rest_is_undone_and_the_message_is_named(store, log, sent, error):
    plan = make_plan(store, "web", TELL, "tell")
    known = registry(Fake("web", log), message_group(sent), Fake("tell", log, stage=4, run=error))
    state, text = carry_out(plan, known, store)
    assert state == "stuck" and log[-2:] == ["undo tell", "undo web"] and "ghp_secret" not in text
    assert "Undone: Change tell; Change web\nStill open: Tell the group Web: Port 8080 is open (" in text


@pytest.mark.parametrize("args", [
    {}, {"group": "Web"}, {"group": "Web", "text": "x", "to": "y"}, {"group": "oc_web", "text": "x"},
    {"group": "Other", "text": "x"}, {"group": "Web", "text": "x" * 2001}], ids=lambda args: str(args)[:60])
def test_a_message_needs_a_known_group_and_a_text(store, sent, args):
    with pytest.raises(Rejected):
        check_plan(make_plan(store, {"name": "message_group", "args": args}), registry(message_group(sent)))


# pull requests

WEB, OTHER = "services/web/web.service", "docs/map.md"
OPEN = {"name": "open_pull_request", "args": {"title": "Open port 8080"}}
MERGE = {"name": "merge_pull_request", "args": {}}


class FakeGitHub:
    """One repository: every commit as its complete files, the newest one of main, one pull request."""

    def __init__(self):
        self.commits, self.main, self.pull, self.branch = {"b" * 40: {WEB: "old", OTHER: "map"}}, "b" * 40, None, None
        self.states, self.log, self.fails, self.halfway = {}, [], {}, False

    def commit(self, base, **files):
        """A new commit. None takes a file away."""
        name = f"{len(self.commits):040x}"
        self.commits[name] = {path: text for path, text in {**self.commits[base], **files}.items()
                              if text is not None}
        return name

    def _do(self, what):
        self.log.append(what)
        if what in self.fails:
            raise self.fails.pop(what)

    def head(self):
        return self.main

    def taken(self, branch):
        return self.branch is not None or self.pull is not None

    def differs(self, base, commit, paths):
        return [path for path in paths if self.commits[base].get(path) != self.commits[commit].get(path)]

    def changes(self, commit):
        return sorted(self.differs(self.started_from, commit,
                                   self.commits[self.started_from].keys() | self.commits[commit].keys()))

    def contents(self, commit, paths):
        return {path: text and text.encode() for path in paths
                for text in [self.commits[commit].get(path)]}

    def publish(self, branch, files, message):
        self._do("publish")
        self.started_from, self.branch = self.main, branch
        self.published = self.commit(self.main, **files)
        self.titles = [message]
        self._do("published")
        return self.published

    def open(self, branch, title, body):
        assert branch == self.branch
        self.pull = Pull(12, self.published, "open", False, None)
        self.titles.append(title)
        self._do("opened")
        return 12

    def find(self, branch):
        assert branch in (self.branch, "dev-agent/1a")
        self._do("find")
        return self.pull

    def checks(self, commit):
        return self.states.get(commit, {})

    def merge(self, number, commit, title):
        assert (number, self.pull.state) == (12, "open")
        self.asked = commit
        self._do("merge")
        if commit != self.pull.commit:
            raise Failed("GitHub answered 409")
        self.titles.append(title)
        (self.landed if self.halfway else self.merged)()
        self._do("merged")
        return self.main

    def merged(self):
        changed = {path: self.commits[self.pull.commit].get(path) for path in self.changes(self.pull.commit)}
        self.main = self.commit(self.main, **changed)
        self.pull = self.pull._replace(state="closed", merged=True, merge_commit=self.main)

    def landed(self):
        """GitHub is stopped in the middle: the change is on main, the pull request stays open."""
        pull = self.pull
        self.merged()
        self.pull = pull

    def close(self, branch):
        self._do("close")
        if self.pull and self.pull.merged:
            raise Failed("pull request 12 is merged")
        self.pull, self.branch = self.pull and self.pull._replace(state="closed"), None


def test_the_fake_is_asked_like_the_real_one():
    for name in ("head", "taken", "differs", "changes", "contents", "publish", "open", "find", "checks",
                 "merge", "close"):
        assert list(signature(getattr(FakeGitHub, name)).parameters) == list(
            signature(getattr(GitHub, name)).parameters), name


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def known(github, log):
    checks = {"services/": ["tests"], "docs/": []}
    return registry(OpenPullRequest(github, ["services/web/", "docs/"], checks), Fake("web", log),
                    MergePullRequest(github, checks), Fake("tell", log, stage=4))


def pull_plan(store, *operations, files=None):
    return make_plan(store, *operations or (OPEN,), files={WEB: "new"} if files is None else files)


def passed(github, commit=None, **states):
    github.states[commit or github.published] = states or {"tests": "success"}


@pytest.mark.parametrize("files, why", [
    ({}, "no files"), ({"services/api/a": "x"}, "services/api/a"), ({WEB: "x", "README.md": "x"}, "README.md"),
    ({"services/web-old/a": "x"}, "services/web-old/a"), ({OTHER: "x"}, "no check"),
    ({"services/web/../../.github/a": "x"}, "path"), ({"services/web//a": "x"}, "path"),
    ({"services/web/": "x"}, "path"), ({"services/web/a\nb": "x"}, "path"), ({"/services/web/a": "x"}, "path"),
    ({"services/web/a\\b": "x"}, "path"), ({"services/web/./a": "x"}, "path")], ids=repr)
def test_opening_is_refused_for_these_files(store, github, known, files, why):
    plan = pull_plan(store, files=files)
    with pytest.raises(Rejected, match=why) as error:
        check_plan(plan, known)
    assert str(error.value).isprintable()
    assert carry_out(plan, known, store).state == "undone" and github.log == []


@pytest.mark.parametrize("args", [{}, {"title": "x" * 201}, {"title": "a\nb"}, {"title": "x", "branch": "main"},
                                  {"title": ["x"]}], ids=lambda args: str(args)[:40])
def test_opening_needs_a_title_in_one_line(store, known, args):
    with pytest.raises(Rejected):
        check_plan(pull_plan(store, {"name": "open_pull_request", "args": args}), known)


def test_opening_is_refused_when_one_of_the_files_changed_on_main(store, github, known):
    github.main = github.commit(github.main, **{OTHER: "another map"})
    check_plan(pull_plan(store), known)                      # another file does not matter
    github.main = github.commit(github.main, **{WEB: "newer"})
    with pytest.raises(Rejected, match=WEB):
        check_plan(pull_plan(store), known)


def test_opening_never_touches_a_branch_that_is_already_there(store, github, known):
    github.branch = "dev-agent/1a"
    plan = pull_plan(store)
    with pytest.raises(Rejected, match="dev-agent/1a"):
        check_plan(plan, known)
    assert carry_out(plan, known, store).state == "undone"
    assert github.branch == "dev-agent/1a" and github.log == []


def test_a_pull_request_waits_for_its_named_check(store, github, known, clock):
    plan = pull_plan(store, OPEN, "web")
    assert not needs_approval(pull_plan(store), known, asked="")
    assert needs_approval(pull_plan(store), known, asked=None)
    assert "Open port 8080" in known["open_pull_request"].describe(plan, OPEN["args"])
    for states in ({}, {"other": "success"}, {"tests": "running"}, {"other": "failed", "tests": "running"}):
        if states:
            passed(github, **states)
        assert carry_out(plan, known, store, clock=clock) == Outcome(
            "waiting", "pull request 12 waits for: tests")
    passed(github, commit="b" * 40)                          # the right check on another commit
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    passed(github)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "done" and "pull request 12, passed: tests" in text
    assert github.log.count("publish") == 1 and github.titles == ["Open port 8080"] * 2
    assert github.commits[github.published] == {WEB: "new", OTHER: "map"}


@pytest.mark.parametrize("states, why", [
    ({"tests": "failed"}, "tests failed"), ({"tests": "skipped"}, "tests skipped")])
def test_a_check_that_failed_or_was_skipped_closes_the_pull_request(store, github, known, log, clock,
                                                                    states, why):
    plan = pull_plan(store, OPEN, "web")
    carry_out(plan, known, store, clock=clock)
    passed(github, **states)
    outcome, text = carry_out(plan, known, store, clock=clock)
    assert outcome == "undone" and why in text and log == []        # nothing live was touched
    assert github.pull.state == "closed" and github.branch is None


def test_a_check_that_never_reports_has_failed_after_half_an_hour(store, github, known, clock):
    plan = pull_plan(store)
    carry_out(plan, known, store, clock=clock)
    clock.now += 30 * 60 - 1
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    clock.now += 1
    assert carry_out(plan, known, store, clock=clock).state == "undone" and github.pull.state == "closed"


def test_every_folder_that_holds_a_file_names_checks(store, github, clock):
    operation = OpenPullRequest(github, ["services/"], {"services/": ["tests"], "services/web": ["web", "tests"],
                                                        "services/we": ["wrong"]})
    plan = pull_plan(store)
    carry_out(plan, registry(operation), store, clock=clock)
    passed(github)
    assert carry_out(plan, registry(operation), store, clock=clock).text == "pull request 12 waits for: web"


@pytest.mark.parametrize("change", [{WEB: "changed by hand"}, {OTHER: "another map"}, {OTHER: None},
                                    {"services/web/more": "x"}, {WEB: None}], ids=repr)
def test_a_commit_that_is_not_the_approved_one_is_not_accepted(store, github, known, log, clock, change):
    plan = pull_plan(store, OPEN, "web")
    carry_out(plan, known, store, clock=clock)
    by_hand = github.commit(github.published, **change)
    github.pull = github.pull._replace(commit=by_hand)
    passed(github, commit=by_hand)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "not exactly the approved files" in text and log == []


def test_a_newer_text_on_main_is_not_covered_by_the_pull_request(store, github, known, log, clock):
    plan, publish = pull_plan(store, OPEN, "web"), github.publish

    def main_moves_first(*asked):
        github.main = github.commit(github.main, **{WEB: "newer"})
        return publish(*asked)

    github.publish = main_moves_first
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    passed(github)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and f"changed on the main branch since: {WEB}" in text and log == []


def test_a_pull_request_closed_by_hand_ends_the_plan(store, github, known, clock):
    plan = pull_plan(store)
    carry_out(plan, known, store, clock=clock)
    github.pull = github.pull._replace(state="closed")
    passed(github)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "closed" in text and github.branch is None


@pytest.mark.parametrize("where, published, opened", [
    ("publish", False, False), ("published", True, False), ("opened", True, True)])
def test_a_service_cut_off_while_opening_leaves_nothing_behind(store, github, known, clock, where,
                                                               published, opened):
    plan = pull_plan(store)
    github.fails[where] = Died()
    with pytest.raises(Died):
        carry_out(plan, known, store, clock=clock)
    assert (github.branch is not None, github.pull is not None) == (published, opened)
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    clock.now += 30 * 60
    assert carry_out(plan, known, store, clock=clock).state == "undone"
    assert github.branch is None and not (github.pull and github.pull.state == "open")
    assert github.log.count("publish") == 1


def test_github_out_of_reach_while_waiting_is_no_failure(store, github, known, clock):
    plan = pull_plan(store)
    carry_out(plan, known, store, clock=clock)
    passed(github)
    github.fails["find"] = Waiting("GitHub cannot be reached at the moment")
    assert carry_out(plan, known, store, clock=clock) == Outcome(
        "waiting", "GitHub cannot be reached at the moment")
    assert carry_out(plan, known, store, clock=clock).state == "done"


# merging

def opened(store, github, known, clock, *operations):
    """A plan whose pull request is open and whose check runs."""
    plan = pull_plan(store, OPEN, *operations or (MERGE,))
    check_plan(plan, known)
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    return plan


def test_a_merge_takes_the_checked_commit_and_compares_what_came_out(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE, "tell")
    assert needs_approval(plan, known, asked="")
    passed(github)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "done" and f"pull request 12 is merged as {github.main[:12]}" in text
    assert github.commits[github.main] == {WEB: "new", OTHER: "map"}
    assert github.titles[-1] == "Open port 8080" and log[-1] == "verify tell"


@pytest.mark.parametrize("operations", [(MERGE,), ("web", MERGE)], ids=["alone", "after another"])
def test_a_merge_without_its_pull_request_in_the_plan_is_refused(store, known, operations):
    with pytest.raises(Rejected, match="open_pull_request"):
        check_plan(pull_plan(store, *operations), known)


def test_a_merge_takes_no_arguments(store, known):
    with pytest.raises(Rejected, match="none"):
        check_plan(pull_plan(store, OPEN, {**MERGE, "args": {"number": "11"}}), known)


def at_the_merge(github, known, change):
    """Does something after the pull request is accepted and before the merge is checked."""
    before = known["web"].run
    known["web"].run = lambda plan, args: (before(plan, args), change())


@pytest.mark.parametrize("states", [{}, {"other": "success"}, {"tests": "running"}, {"tests": "failed"},
                                    {"tests": "skipped"}], ids=str)
def test_a_merge_needs_the_named_check_at_that_moment(store, github, known, log, clock, states):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    at_the_merge(github, known, lambda: github.states.update({github.published: states}))
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "not passed: tests" in text
    assert "merge" not in github.log and log[-1] == "undo web" and github.pull.state == "closed"


@pytest.mark.parametrize("change", [{WEB: "changed by hand"}, {"services/web/more": "x"}], ids=repr)
def test_a_merge_needs_exactly_the_approved_files(store, github, known, log, clock, change):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)

    def push():
        by_hand = github.commit(github.published, **change)
        github.pull = github.pull._replace(commit=by_hand)
        passed(github, commit=by_hand)

    at_the_merge(github, known, push)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "not exactly the approved files" in text and "merge" not in github.log
    assert list(store.steps(plan.name)) == [0, 1]            # refused before it was started


def test_a_merge_is_checked_once_more_when_it_runs(store, github, known, clock):
    plan = opened(store, github, known, clock)
    passed(github)
    merge = known["merge_pull_request"]
    merge.check(plan, {})
    github.pull = github.pull._replace(commit=github.commit(github.published, **{WEB: "changed by hand"}))
    passed(github, commit=github.pull.commit)
    for ask in (merge.check, merge.run):
        with pytest.raises(Rejected, match="not exactly the approved files"):
            ask(plan, {})
    assert "merge" not in github.log


def test_a_push_after_the_last_check_does_not_get_into_the_merge(store, github, known, clock):
    plan = opened(store, github, known, clock)
    passed(github)
    approved, differs, merge = github.pull.commit, github.differs, known["merge_pull_request"]

    def push_after(*asked):                                  # the last thing the merge asks for
        answer = differs(*asked)
        github.pull = github.pull._replace(commit=github.commit(approved, **{"services/web/more": "x"}))
        return answer

    run = merge.run
    merge.run = lambda plan, args: (setattr(github, "differs", push_after), run(plan, args))
    state, text = carry_out(plan, known, store, clock=clock)
    assert github.asked == approved and github.pull.commit != approved
    assert state == "undone" and "409" in text and "services/web/more" not in github.commits[github.main]


def test_a_merge_is_refused_when_main_changed_one_of_the_files(store, github, known, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    at_the_merge(github, known, lambda: setattr(github, "main", github.commit(github.main, **{WEB: "newer"})))
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and WEB in text and "merge" not in github.log


def test_a_merge_does_not_mind_other_changes_on_main(store, github, known, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    at_the_merge(github, known, lambda: setattr(github, "main", github.commit(github.main, **{OTHER: "2"})))
    assert carry_out(plan, known, store, clock=clock).state == "done"
    assert github.commits[github.main] == {WEB: "new", OTHER: "2"}


LOST = Waiting("GitHub cannot be reached at the moment")


def test_a_merge_whose_answer_was_lost_is_found(store, github, known, clock):
    plan = opened(store, github, known, clock)
    passed(github)
    github.fails["merged"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "done" and github.log.count("merge") == 1


def test_a_merge_that_never_arrived_is_not_sent_again(store, github, known, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock) == Outcome(
        "waiting", "waiting for GitHub to merge the pull request")
    clock.now += 600
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and github.log.count("merge") == 1
    assert github.pull.state == "closed" and not github.pull.merged


def test_a_merge_that_arrived_late_still_counts(store, github, known, clock):
    plan = opened(store, github, known, clock)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    github.merged()
    assert carry_out(plan, known, store, clock=clock).state == "done"


def test_a_pull_request_closed_by_hand_while_the_merge_waits(store, github, known, clock):
    plan = opened(store, github, known, clock)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    github.pull = github.pull._replace(state="closed")
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "pull request 12 was closed by hand" in text


def test_a_merge_that_landed_while_github_said_error_is_done(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE, "tell")
    passed(github)
    github.halfway = True
    github.fails["merged"] = LOST
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "done" and github.pull.state == "open" and log[-1] == "verify tell"
    assert "the approved files are on the main branch" in text and github.log.count("merge") == 1


@pytest.mark.parametrize("missing", [True, False], ids=["not shown", "still open"])
def test_a_merge_the_list_of_pull_requests_does_not_show_yet(store, github, known, clock, missing):
    plan = opened(store, github, known, clock)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    github.landed()
    if missing:
        github.pull = None
    assert carry_out(plan, known, store, clock=clock).state == "done"


def test_stop_after_the_merge_undoes_nothing_even_if_the_list_is_old(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.halfway = True
    state, text = carry_out(plan, known, store, clock=clock, stopped=lambda: "merged" in github.log)
    assert state == "stuck" and "undo web" not in log and github.pull.state == "closed"
    assert text.endswith(
        "Still open: Merge the pull request (has to pass: tests) (the approved files are on the main branch, "
        "the pull request is closed now); Change web (left as it is because of the merge); "
        'Open the pull request "Open port 8080" (has to pass: tests) (see the merge)')


@pytest.mark.parametrize("landed, path, state", [(True, WEB, "stuck"), (False, WEB, "stuck"),
                                                 (False, OTHER, "undone")])
def test_a_file_that_changed_on_main_may_hide_a_merge(store, github, known, log, clock, landed, path, state):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    if landed:
        github.landed()
    github.main = github.commit(github.main, **{path: "newer"})
    clock.now += 600
    outcome, text = carry_out(plan, known, store, clock=clock)
    assert outcome == state and ("undo web" in log) == (state == "undone")
    assert ("the main branch has changed, look whether it was merged" in text) == (state == "stuck")
    assert ("Nothing was merged" in text) == (state == "undone")


def test_no_merge_can_follow_once_the_undo_has_looked(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    states = []
    github.head = lambda: (states.append(github.pull.state), github.main)[1]
    assert carry_out(plan, known, store, clock=clock, stopped=lambda: True).state == "undone"
    assert set(states) == {"closed"}                         # closed first, looked at main after that


def test_a_merge_github_refuses_undoes_the_plan(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = Failed("GitHub answered 405")
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "undone" and "405" in text and log[-1] == "undo web"
    assert github.pull.state == "closed" and github.branch is None


@pytest.mark.parametrize("where", ["merge", "merged"])
def test_a_service_cut_off_while_merging_does_not_merge_again(store, github, known, log, clock, where):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails[where] = Died()
    with pytest.raises(Died):
        carry_out(plan, known, store, clock=clock)
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == {"merge": "waiting", "merged": "done"}[where] and github.log.count("merge") == 1
    clock.now += 600
    assert carry_out(plan, known, store, clock=clock).state == {"merge": "undone", "merged": "done"}[where]


def test_merged_files_that_differ_leave_the_plan_stuck_and_everything_in_place(store, github, known, log,
                                                                               clock):
    plan = opened(store, github, known, clock, "web", MERGE, "tell")
    passed(github)
    merged = github.merged
    github.merged = lambda: (merged(), github.commits[github.main].update({WEB: "mixed"}))
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "stuck" and "merged files are not the approved ones" in text
    assert "pull request 12 is merged" in text and "Change web" in text
    assert "undo web" not in log and "run tell" not in log and github.pull.merged


def test_nobody_knows_whether_it_is_merged_so_nothing_is_undone(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = LOST
    carry_out(plan, known, store, clock=clock)
    clock.now += 600
    find = github.find
    github.find, github.fails["close"] = lambda branch: (_ for _ in ()).throw(LOST), LOST
    assert carry_out(plan, known, store, clock=clock).state == "stuck" and "undo web" not in log
    github.find = find                                       # asked again later, it is clear
    assert carry_out(plan, known, store, clock=clock).state == "undone" and log[-1] == "undo web"


def test_a_finished_merge_counts_even_when_its_operation_is_gone(store, github, known, log, clock):
    known["wait_for_answer"] = WaitForAnswer(store, 7, clock=clock)
    plan = opened(store, github, known, clock, "web", MERGE, ASK)
    passed(github)
    assert carry_out(plan, known, store, clock=clock).text.startswith("waiting for ou_sam")
    merge = known.pop("merge_pull_request")
    for _ in range(2):
        state, text = carry_out(plan, known, store, clock=clock)
        assert state == "stuck" and text.endswith("Nothing was undone, because the merge is done")
        assert "undo web" not in log
        known["merge_pull_request"] = merge


def test_a_started_merge_keeps_the_rest_even_when_its_operation_is_gone(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    github.fails["merge"] = LOST
    assert carry_out(plan, known, store, clock=clock).state == "waiting"
    del known["merge_pull_request"]
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "stuck" and "undo web" not in log and github.pull.state == "open"
    assert "Still open: merge_pull_request (there is no operation 'merge_pull_request'); Change web (left" in text


def test_github_out_of_reach_right_before_the_merge_takes_nothing_back(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    at_the_merge(github, known, lambda: github.fails.update(find=LOST))
    assert carry_out(plan, known, store, clock=clock).state == "waiting" and "undo web" not in log
    assert carry_out(plan, known, store, clock=clock).state == "done" and log.count("run web") == 1


def test_someone_else_merged_the_same_commit_before_the_plan_did(store, github, known, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    at_the_merge(github, known, github.merged)
    assert carry_out(plan, known, store, clock=clock).state == "done" and "merge" not in github.log


def test_someone_merged_while_the_check_was_still_running(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    github.merged()
    state, text = carry_out(plan, known, store, clock=clock)
    assert state == "stuck" and "pull request 12 is merged" in text and "run web" not in log


def test_stop_between_the_checks_of_a_merge_and_the_merge(store, github, known, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    asked = []
    known["merge_pull_request"].check = lambda plan, args: asked.append(1)
    outcome = carry_out(plan, known, store, clock=clock, stopped=lambda: bool(asked))
    assert outcome.state == "undone" and "merge" not in github.log


def test_stop_while_the_merge_is_on_its_way_undoes_nothing(store, github, known, log, clock):
    plan = opened(store, github, known, clock, "web", MERGE)
    passed(github)
    state, text = carry_out(plan, known, store, clock=clock, stopped=lambda: "merge" in github.log)
    assert state == "stuck" and "stopped" in text and "pull request 12 is merged" in text
    assert "undo web" not in log and github.pull.merged


def test_a_waiting_plan_asks_github_for_little(store, github, known, clock, monkeypatch):
    plan = opened(store, github, known, clock)
    monkeypatch.setattr(github, "contents", None)
    monkeypatch.setattr(github, "changes", None)
    assert carry_out(plan, known, store, clock=clock).state == "waiting"


# what the model is told

def test_every_operation_tells_the_model_about_each_of_its_arguments(store, github):
    checks = {"services/": ["tests"]}
    ours = [WaitForAnswer(store, 7), OpenPullRequest(github, ["services/"], checks),
            MergePullRequest(github, checks), MessageGroup(print, {"Web": "oc_1", "Docs": "oc_2"})]
    assert {type(operation) for operation in ours} == {
        kind for kind in vars(module).values() if isinstance(kind, type) and hasattr(kind, "approval")}
    for operation in ours:
        with pytest.raises(Rejected) as error:
            operation.check(pull_plan(store), {"odd": "x"})
        names = str(error.value).removeprefix("the arguments must be: ").split(", ")
        expected = ["no arguments"] if names == ["none"] else [f"{name}: " for name in names]
        assert all(text in operation.about for text in expected), operation.name
        assert operation.about.isprintable()
    assert "group: one of Web, Docs" in ours[-1].about

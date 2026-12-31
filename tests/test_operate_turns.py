"""Sessions and model turns of the chat service: the real store and outbox, and a worker that plays
given answers."""

import json
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from math import inf
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_operate_folders import NEW, OLD, WEB, Disk, Main, repository

from devagent.operate.calls import CHECK
from devagent.operate.config import Config, Extensions, Limits, Person
from devagent.operate.feishu import FORMATTING_LOST, FeishuError
from devagent.operate.operations import Failed, Outcome, Waiting
from devagent.operate.outbox import Outbox
from devagent.operate.plans import Plans
from devagent.operate.prompt import MEANT_SCHEMA, NOTES_SCHEMA
from devagent.operate.records import PLAN_STATES, Message, Rejected
from devagent.operate.speak import Batch, Decision
from devagent.operate.store import Store
from devagent.operate.turns import Turns
from devagent.operate.worker import (_BUSY, _GONE, ACTION_SCHEMA, NoFolder, SessionLost, Turn, WorkerError, _check,
                                     action_of)

BOT, SAM, ALEX, KIM = Person("ou_bot", "Helper"), Person("ou_sam", "Sam"), "ou_alex", "ou_kim"     # Sam approves
TEAM, OTHER_TEAM, PRIVATE = "oc_team", "oc_other", "oc_private"
PARIS = ZoneInfo("Europe/Paris")
NOON = datetime(2027, 1, 15, 12, tzinfo=PARIS).timestamp()


class Clock:
    now = NOON

    def __call__(self) -> float:
        return self.now


def settings(**limits):
    repositories = repository("example/web", ("services/",), ("services/",)),
    return Config("cli_app", Path("secret"), BOT, "tenant", SAM, {TEAM: "Team", OTHER_TEAM: "Other team"}, {},
                  Path("data"), PARIS, ("worker",), "model", "medium", repositories, None, Limits(**limits), {})


class Chat:
    """In place of `Feishu`: keeps what was posted, and the reactions that are there."""

    def __init__(self):
        self.posts, self.reactions, self.messages = [], [], {}
        self.people = {chat: {ALEX: "Alex", KIM: "Kim", SAM.id: "Sam"} for chat in (TEAM, OTHER_TEAM)}

    def names(self, chat_id):
        return self.people.get(chat_id, {})

    def send(self, chat_id, text, *, key, mention=(), reply_to=None):
        self.posts.append(SimpleNamespace(id=f"om_bot{len(self.posts) + 1}", chat=chat_id, text=text,
                                          mention=[person for person, _ in mention], reply_to=reply_to))
        return self.posts[-1].id

    def message(self, message_id):
        return self.messages.get(message_id)

    def since(self, chat_id, after):
        return [each for each in self.messages.values() if each.chat_id == chat_id and each.created > after]

    def react(self, message_id, emoji="Typing"):
        self.reactions.append(message_id)
        return f"on {message_id}"

    def unreact(self, message_id, reaction_id):
        assert reaction_id == f"on {message_id}"
        self.reactions.remove(message_id)


class Model(Disk):
    """In place of `Worker`: gives the next of `answers`. One can be a function that is called for it."""

    def __init__(self):
        super().__init__()
        self.answers, self.turns, self.dropped = [], [], []

    def turn(self, id, prompt, session=None, schema=ACTION_SCHEMA):
        if id not in self.folders:
            raise NoFolder("The worker has no folder for this.")
        self.turns.append(SimpleNamespace(folder=id, prompt=prompt, session=session, schema=schema))
        answer, session = self.answers.pop(0), session or f"codex{len(self.turns)}"
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Turn):
            return answer
        try:
            if schema is ACTION_SCHEMA:
                answer = action_of(answer)
            else:
                _check(answer, schema)
            return Turn(answer, session, 100)
        except Rejected as error:
            error.session = session
            raise

    def drop(self, id, session=None):
        self.dropped.append((id, session))
        del self.folders[id]


class Step:
    """A small operation. `open` is refused when a file of the plan has changed on the main branch."""
    stage, limit = 0, 60

    def __init__(self, name, approval, main):
        self.name, self.about, self.approval, self.main = name, f"{name}s a service. service: its name", approval, main
        self.files = ["services/"] if name == "open" else []
        self.words = ["restart"] if name == "restart" else []

    def describe(self, plan, args):
        return f"{self.name} {args['service']}"

    def check(self, plan, args):
        if args.keys() != {"service"}:
            raise Rejected("the arguments must be: service")
        if self.name == "open" and (changed := self.main.differs(plan.base, self.main.head(), plan.files)):
            raise Rejected(f"changed on the main branch since: {', '.join(changed)}")


class Bench:
    def __init__(self, path, clock, **limits):
        self.clock, self.store, self.chat, self.model = clock, Store(path, clock), Chat(), Model()
        self.web, self.stopped, self.ran, self.said = Main({WEB: OLD}), set(), [], 0
        self.looked, self.found, self.over = [], "running since May", False
        self.store.set("private_chat", PRIVATE)
        outbox = Outbox(self.chat, self.store, bot=BOT, approver=SAM, clock=clock, sleep=lambda seconds: None)
        config = settings(**limits)
        registry = {name: Step(name, approval, self.web) for name, approval in (
            ("restart", "unless_approver"), ("open", "unless_approver"), ("merge", "always"))}
        plans = Plans(self.store, outbox, registry, approver=SAM.id, hours=24, halted=self.halted,
                      report=lambda plan, outcome: None, clock=clock)
        self.turns = Turns(config, self.store, self.chat, outbox, self.model, [(config.repositories[0], self.web)],
                           plans, Extensions([], {"service": ("Is it running? web or mail", self.look)}, self.look),
                           run_plan=self.ran.append, halted=self.halted, judged=lambda batch: None,
                           later=self.later, clock=clock)

    def halted(self, task):
        return bool(self.stopped & {None, task}) or bool(task) and self.store.task(task).state == "dropped"

    def later(self, batch, error, task):
        """Whether what failed is tried again."""
        self.why = str(error)
        return not self.over

    def look(self, text):
        self.looked.append(text)
        if isinstance(self.found, Exception):
            raise self.found
        return self.found

    def hear(self, text, sender=ALEX, chat=TEAM, **fields):
        """A message that is only stored."""
        self.clock.now, self.said = self.clock.now + 1, self.said + 1
        message = Message(f"om_{self.said}", chat, sender, text, self.clock.now, private=chat == PRIVATE, **fields)
        self.store.add_message(message)
        self.chat.messages[message.id] = message
        return message

    def ask(self, text, *answers, sender=ALEX, chat=TEAM, kind="ask", tasks=(), **fields):
        """Someone writes to the bot and the model gives these answers. The texts that the bot posted."""
        if kind == "ask" and "parent" not in fields:
            fields = {"mentions": frozenset({BOT.id})} | fields
        self.last = Batch(sender, chat, Decision(kind, "test", tasks), [self.hear(text, sender, chat, **fields)])
        return self.again(*answers)

    def again(self, *answers):
        """The same messages once more. `why` is what speaks for another try."""
        before, self.model.answers, self.why = len(self.chat.posts), list(answers), ""
        assert self.turns.batch(self.last) is bool(self.why and not self.over)
        assert self.model.answers == [] and self.chat.reactions == []
        return [post.text for post in self.chat.posts[before:]]


LOST, BROKEN = SessionLost("The model no longer knows this conversation."), WorkerError("The model took too long.")


def restarted(bench, path):
    """A new process on the same store, chat and folders."""
    after = Bench(path, bench.clock)
    after.model.folders, after.said, after.chat.posts = bench.model.folders, 50, bench.chat.posts
    return after


def reply(text="Done.", **more):
    return {"action": "reply", "text": text, **more}


def change(number=None, **fields):
    """One entry in `updates`, with nulls for what does not change as the model sends them."""
    return dict.fromkeys(("what", "topic", "who", "state", "next")) | {"number": number, **fields}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "operate.db"


@pytest.fixture
def bench(path, clock):
    bench = Bench(path, clock)
    with closing(bench.store):
        yield bench


# which session a message belongs to, and what the model is told

def test_a_question_gets_an_answer_and_a_session_with_files_but_no_task(bench):
    assert bench.ask("which port does the web service use?", reply("Port 80.")) == ["Port 80."]
    post, turn = bench.chat.posts[-1], bench.model.turns[-1]
    assert (post.chat, post.reply_to, post.mention) == (TEAM, "om_1", [])
    assert bench.model.folders[turn.folder] == {f"repo/{WEB}": OLD}
    assert (turn.session, turn.schema) == (None, ACTION_SCHEMA)
    assert "which port does the web service use?" in turn.prompt and '"Alex", account ou_alex' in turn.prompt
    assert bench.store.tasks(private=True) == []
    assert bench.store.session_of_sent(post.id) == turn.folder


def test_the_same_person_goes_on_in_the_session_and_another_one_does_not(bench):
    bench.ask("which port?", reply("Port 80."))
    bench.hear("I like that port", KIM)
    bench.ask("and since when?", reply("Since May."))
    first, second = bench.model.turns
    assert (second.folder, second.session) == (first.folder, "codex1")
    assert "since when" in second.prompt and "I like that port" in second.prompt
    assert "which port?" not in second.prompt               # it knows that already
    bench.ask("which port?", reply("Port 80."), sender=KIM)
    assert bench.model.turns[-1].folder != first.folder and bench.model.turns[-1].session is None
    assert "Since May." in bench.model.turns[-1].prompt      # what was said here before is background


def test_the_model_knows_what_time_it_is(bench, clock):
    first, second = bench.hear("restart web in five minutes"), bench.hear("and now?")
    clock.now += 7200                                                       # the bot was away
    for message, answers in ((first, [reply("That was two hours ago.")]), (second, [LOST, reply("Yes.")])):
        bench.model.answers = answers
        bench.turns.batch(Batch(ALEX, TEAM, Decision("ask", "test"), [message]))
    now = datetime.fromtimestamp(int(clock.now)).astimezone().isoformat()
    assert [f"It is now {now}" in turn.prompt for turn in bench.model.turns] == [True] * 3


def test_after_a_while_the_same_person_starts_a_new_session(bench, clock):
    bench.ask("which port?", reply())
    assert bench.turns.answered(TEAM) == {ALEX: clock.now} and bench.turns.answered(OTHER_TEAM) == {}
    clock.now += 299                                         # the message is written a second later
    bench.ask("and since when?", reply())
    clock.now += 300
    bench.ask("and since when?", reply())
    assert [turn.folder for turn in bench.model.turns] == [1, 1, 2]


def test_whoever_quotes_the_bot_goes_on_in_that_session(bench, clock):
    bench.ask("which port?", reply())
    clock.now += 86400
    bench.ask("change it to 8080", reply(), sender=KIM, parent="om_bot1")
    assert bench.model.turns[-1].session == "codex1"
    assert 'This turn is for "Kim", account ou_kim' in bench.model.turns[-1].prompt


def test_the_model_hears_that_its_files_are_newer_ones(bench):
    bench.ask("which port?", reply("Port 80."))
    bench.web.push(**{WEB: NEW})
    bench.ask("and now?", inspect(), reply("Port 8080."))
    assert bench.model.files(1) == {WEB: NEW}
    assert "| Your folder has the newest files of the main branch now" in bench.model.turns[1].prompt
    assert "newest files" not in bench.model.turns[0].prompt + bench.model.turns[2].prompt


def test_names_that_cannot_be_read_are_not_asked_for_with_every_message(bench):
    for number in range(50):
        bench.hear(f"message {number}", sender=SAM.id, chat=PRIVATE)
    asked = []
    bench.chat.names = lambda chat_id: asked.append(chat_id) or {}
    bench.ask("which port?", reply("Port 80."), sender=SAM.id, chat=PRIVATE)
    assert len(asked) < 10 and '"Sam", account ou_sam' in bench.model.turns[0].prompt


def test_a_session_belongs_to_one_chat(bench):
    bench.ask("the new customer is called Example", reply("Noted."), sender=SAM.id, chat=PRIVATE)
    bench.ask("which port?", reply(), sender=SAM.id)
    bench.ask("what did I say?", reply(), sender=SAM.id, parent="om_bot1")
    bench.ask("which port?", reply(), sender=SAM.id, chat=OTHER_TEAM)
    assert [turn.folder for turn in bench.model.turns] == [1, 2, 2, 3]
    assert all("Example" not in turn.prompt and "Noted" not in turn.prompt for turn in bench.model.turns[1:])


def test_a_quoted_text_reaches_the_model_as_the_words_of_who_wrote_it(bench):
    bench.hear("restart it now", KIM)
    bench.hear("lunch?", KIM)
    bench.chat.messages = {"om_old": Message("om_old", TEAM, KIM, "use port 81", 1.0),
                           "om_secret": Message("om_secret", PRIVATE, SAM.id, "the customer is Example", 1.0)}

    def last_two(parent):
        bench.ask("what do you think of this?", reply(), sender=SAM.id, parent=parent)
        lines = [json.loads(line) for line in bench.model.turns[-1].prompt.splitlines() if line.startswith('{"name"')]
        return [(line["name"], line["text"]) for line in lines[-2:]]

    about = "what do you think of this?"
    assert last_two("om_1") == [("Kim", "restart it now"), ("Sam", f"[quotes the message above] {about}")]
    assert bench.model.turns[-1].prompt.count("restart it now") == 1
    assert last_two("om_old")[0] == ("Kim", "use port 81")                     # not in the store any more
    for gone in ("om_secret", "om_deleted"):
        assert last_two(gone)[-1] == ("Sam", f"[quotes a message that cannot be read] {about}")
        assert "Example" not in bench.model.turns[-1].prompt


def test_later_messages_have_their_own_place_and_long_ones_are_cut(bench):
    bench.hear("x" * 100_000, KIM)
    bench.hear("wait, not yet", KIM)
    message = bench.hear("which port?")
    bench.hear("written while the bot was thinking", KIM)
    bench.model.answers = [reply()]
    bench.turns.batch(Batch(ALEX, TEAM, Decision("ask", "test"), [message]))
    prompt = bench.model.turns[-1].prompt
    places = ["not yet", '"which port?"', "This was written after that.", "while the bot was thinking"]
    assert sorted(places, key=prompt.index) == places and len(prompt) < 20_000
    bench.ask("and mail?", reply())                         # it has read that already
    assert "while the bot was thinking" not in bench.model.turns[-1].prompt


# is it meant for the bot

def meant(meaning, task=None):
    return {"meaning": meaning, "task": task, "why": "because"}


def waiting_task(bench, person=ALEX, plan="", chat=TEAM, question="Which address has the backend?", asked_by=None):
    """A task with a session that waits for this person. With a plan in this state, it is the plan that asks."""
    asked_by = asked_by or person
    task = bench.store.add_task("Publish port 8080", who="Helper", asked_by=asked_by, chat_id=chat, message_id="om_0",
                                by=asked_by, state="waiting", private=chat == PRIVATE)
    bench.store.add_session(chat, task.number)
    bench.store.add_wait(task.number, person, chat, question, bench.clock.now + 86400)
    if plan:
        asks = {"name": "wait_for_answer", "args": {"person": person, "what": "Which address has the backend?"}}
        name = bench.store.add_plan(task.number, asked_by=asked_by, operations=[asks], files={}, base="c0").name
        bench.store.start_step(name, 0, {})
        bench.store.change_plan(name, state=plan)
    return task.number


@pytest.mark.parametrize("kind", ["answer", "followup"])
def test_a_message_that_is_not_meant_for_the_bot_gives_no_message_and_no_sign(bench, kind):
    waiting_task(bench)
    bench.chat.react = lambda *_: pytest.fail("the bot showed that it reads this")
    assert bench.ask("Kim, lunch?", meant("not_for_me"), kind=kind, tasks=(1,) if kind == "answer" else ()) == []
    check = bench.model.turns[-1]
    assert (check.folder, check.session, check.schema) == (0, None, MEANT_SCHEMA)
    assert "Kim, lunch?" in check.prompt
    assert bench.model.dropped == [(0, "codex1")]           # nothing of it stays with the worker
    assert bench.store.wait(1, ALEX).answered_by is None


def test_the_awaited_answer_continues_the_plan_without_a_full_turn(bench):
    waiting_task(bench, plan="waiting")
    assert bench.ask("10.0.0.5", meant("answer", 1), kind="answer", tasks=(1,)) == []
    assert bench.ran == ["1a"] and bench.store.wait(1, ALEX).answered_by == "om_1"
    assert "Which address has the backend?" in bench.model.turns[0].prompt and len(bench.model.turns) == 1


def test_an_answer_with_another_wish_continues_the_plan_and_gets_a_turn(bench):
    """Who has just been asked something writes to somebody that listens, and adds what else there is."""
    waiting_task(bench, plan="waiting")
    said = bench.ask("10.0.0.5, and which services run?", meant("answer_and_more", 1), reply("web and mail"),
                     kind="answer", tasks=(1,))
    assert said == ["web and mail"] and bench.ran == ["1a"] and bench.store.wait(1, ALEX).answered_by == "om_1"
    turn = bench.model.turns[-1]
    assert turn.folder == 1 and "Plan 1a had asked for this answer and goes on by itself. Do only what is" in turn.prompt


def test_the_other_wish_beside_an_answer_outlives_a_call_that_fails(bench):
    waiting_task(bench, plan="waiting")
    assert bench.ask("10.0.0.5, and which services run?", meant("answer_and_more", 1), BROKEN, kind="answer",
                     tasks=(1,)) == [LATER]
    assert bench.again(reply("web and mail")) == ["web and mail"] and bench.ran == ["1a"]
    assert "goes on by itself" in bench.model.turns[-1].prompt


def test_who_gave_an_answer_or_waits_for_one_needs_no_mention_to_add_something(bench, clock):
    waiting_task(bench, plan="waiting")
    bench.ask("10.0.0.5", meant("answer", 1), kind="answer", tasks=(1,))
    assert bench.turns.answered(TEAM) == {ALEX: clock.now}
    clock.now += 60
    bench.ask("which port?", lambda: clock.now - bench.turns.answered(TEAM)[KIM] < 1 and reply(), sender=KIM)
    assert bench.ask("and 8081 as well", meant("other"), reply("Fine."), kind="followup") == ["Fine."]
    assert bench.model.turns[-1].folder == 1                # the session of the task


def test_all_that_was_said_as_an_answer_is_known_later(bench):
    waiting_task(bench)
    parts = [bench.hear("10.0.0.5"), bench.hear("no, 10.0.0.6, sorry"), bench.hear("lunch, Kim?")]
    bench.model.answers = [meant("answer", 1), LOST, reply("Thanks.")]
    bench.store.change_session(1, codex="old")
    bench.turns.batch(Batch(ALEX, TEAM, Decision("answer", "test", (1,)), parts))
    said = "Alex was asked: Which address has the backend? The answer was: 10.0.0.5\\nno, 10.0.0.6, sorry\\nlunch, Kim?"
    assert said in bench.model.turns[-1].prompt


def test_who_answers_one_of_two_tasks_hears_which_one_is_still_open(bench):
    """"Both are open" counts for one of them, and nothing would show that the other one waits on."""
    waiting_task(bench, plan="waiting")
    waiting_task(bench, question="Can you open port 8081?")
    said = bench.ask("both are open", meant("answer", 1), kind="answer", tasks=(1, 2))
    assert said == ["I took this as the answer for task 1. Still open for you is task 2: Can you open port 8081?"]
    assert bench.ran == ["1a"] and bench.chat.posts[-1].reply_to == "om_1"
    assert bench.ask("yes, that one too", meant("answer", 2), reply("Thanks."), kind="answer", tasks=(2,)) == ["Thanks."]


def test_an_answer_counts_by_the_time_when_it_was_written(bench, clock):
    waiting_task(bench, plan="waiting")
    end = bench.store.wait(1, ALEX).until
    clock.now = end - 3600
    message = bench.hear("10.0.0.5")
    clock.now = end + 3600                                       # the bot was away
    bench.model.answers = [meant("answer", 1)]
    bench.turns.batch(Batch(ALEX, TEAM, Decision("answer", "test", (1,)), [message]))
    assert bench.ran == ["1a"] and bench.store.wait(1, ALEX).answered_by == message.id


def test_an_answer_goes_to_the_plan_that_waits_also_below_a_newer_one(bench):
    waiting_task(bench, plan="waiting")
    bench.store.add_plan(1, asked_by=ALEX, operations=[], files={}, base="c0")
    bench.ask("10.0.0.5", meant("answer", 1), kind="answer", tasks=(1,))
    assert bench.ran == ["1a"]


def test_an_answer_to_an_earlier_question_of_the_model_reaches_the_model(bench):
    waiting_task(bench, plan="waiting", question="Which port?")               # the plan waits for its checks
    assert bench.ask("8081", meant("answer", 1), reply("Noted."), kind="answer", tasks=(1,)) == ["Noted."]
    assert bench.ran == [] and bench.model.turns[-1].folder == 1


def test_an_answer_to_a_task_without_a_plan_is_a_turn_in_its_session(bench):
    waiting_task(bench)
    assert bench.ask("10.0.0.5", meant("answer", 1), reply("Thanks."), kind="answer", tasks=(1,)) == ["Thanks."]
    assert bench.model.turns[-1].folder == 1 and bench.ran == []
    assert (bench.store.task(1).state, bench.store.wait(1, ALEX).answered_by) == ("planned", "om_1")


def test_a_request_that_names_no_task_is_a_new_one_also_from_somebody_a_task_waits_for(bench):
    waiting_task(bench)
    bench.store.mark_sent("a line", "om_line", 1)
    assert bench.ask("which port has mail?", meant("other"), reply("25."), tasks=(1,)) == ["25."]
    assert bench.model.turns[-1].folder == 2 and bench.store.task(1).state == "waiting"
    bench.ask("about this one", meant("other"), reply(), tasks=(1,), parent="om_line")
    assert bench.model.turns[-1].folder == 1                # quoted
    bench.ask("it is not open yet", meant("other", 1), reply(), tasks=(1,))
    assert bench.model.turns[-1].folder == 1 and bench.store.wait(1, ALEX).answered_by is None


def test_an_answer_that_changes_the_wish_is_a_turn_and_does_not_count_as_the_answer(bench):
    waiting_task(bench, plan="waiting")
    assert bench.ask("make it 8081 instead", meant("other", 1), reply("Fine."), kind="answer", tasks=(1,)) == ["Fine."]
    assert bench.model.turns[-1].folder == 1 and "1a is waiting" in bench.model.turns[-1].prompt
    assert bench.ran == [] and bench.store.wait(1, ALEX).answered_by is None


def test_not_yet_is_no_answer_and_leaves_the_plan_waiting(bench):
    for _ in range(2):
        waiting_task(bench, plan="waiting")
    texts = bench.ask("not yet, tomorrow", meant("other", 2), reply("Fine."), kind="answer", tasks=(1, 2))
    assert texts == ["Fine."] and bench.model.turns[-1].folder == 2      # the task it is about
    assert bench.ran == [] and bench.store.waits(TEAM) == {ALEX: (1, 2)}


def test_a_follow_up_meant_for_the_bot_goes_on_in_the_last_session(bench):
    bench.ask("which port?", reply("Port 80."))
    assert bench.ask("and since when?", meant("other"), reply("Since May."), kind="followup") == ["Since May."]
    assert [turn.folder for turn in bench.model.turns] == [1, 0, 1]


def test_a_message_to_the_bot_is_answered_whatever_the_check_says(bench):
    waiting_task(bench, plan="waiting")
    for sorted_as, folder in ((meant("not_for_me"), 2), (meant("other"), 3), (meant("other", 1), 1)):
        assert bench.ask("is the page up?", sorted_as, reply("Yes."), tasks=(1,)) == ["Yes."]
        assert bench.model.turns[-1].folder == folder
        bench.clock.now += 3600
    assert bench.ask("10.0.0.5", meant("answer", 1), tasks=(1,)) == [] and bench.ran == ["1a"]


@pytest.mark.parametrize("number, answered", [(None, []), (99, []), (3, []), (1, ["1a"]), (2, ["2a"])])
def test_the_number_of_a_task_counts_only_for_one_that_waits_for_the_sender(bench, number, answered):
    for person in (ALEX, ALEX, KIM):
        waiting_task(bench, person, plan="waiting")
    [said] = bench.ask("10.0.0.5", meant("answer", number), kind="answer", tasks=(1, 2))
    assert bench.ran == answered and len(bench.model.turns) == 1
    assert said.startswith("I took this as the answer for" if answered else "I cannot tell for which task this is")
    assert ("task 1: Which" in said, "task 2: Which" in said) == ("1a" not in answered, "2a" not in answered)
    assert bench.store.wait(3, KIM).answered_by is None


@pytest.mark.parametrize("number", [None, 99])
def test_a_wrong_number_does_not_lose_the_answer_to_the_only_question(bench, number):
    waiting_task(bench, plan="waiting")
    assert bench.ask("10.0.0.5", meant("answer", number), kind="answer", tasks=(1,)) == [] and bench.ran == ["1a"]


def test_the_other_wish_beside_an_answer_for_nobody_knows_which_task_gets_a_turn(bench):
    for _ in range(2):
        waiting_task(bench, plan="waiting")
    said = bench.ask("both open, and which services run?", meant("answer_and_more"), reply("web"), kind="answer", tasks=(1, 2))
    assert said[0].startswith("I cannot tell for which task") and said[1:] == ["web"] and bench.ran == []


def test_an_answer_does_not_count_for_a_question_that_is_over_since(bench):
    waiting_task(bench, plan="waiting")
    bench.store.add_wait(1, ALEX, TEAM, "Which address has the backend?", 0)
    assert bench.ask("10.0.0.5", kind="answer", tasks=(1,)) == [] and bench.model.turns == []       # whoever ended it told them
    assert bench.ran == [] and bench.store.wait(1, ALEX).answered_by is None


def test_a_second_answer_does_not_continue_the_plan_again(bench):
    waiting_task(bench, plan="waiting")
    bench.ask("10.0.0.5", meant("answer", 1), kind="answer", tasks=(1,))
    assert bench.ask("yes, that one", meant("answer"), reply("It runs."), kind="answer", tasks=(1,)) == ["It runs."]
    assert bench.ran == ["1a"] and "(none)" in bench.model.turns[1].prompt


# changes to the task list

def add(bench, what="Publish port 8080", **fields):
    return bench.store.add_task(what, **{"who": "Helper", "asked_by": ALEX, "chat_id": TEAM, "message_id": "om_0",
                                         "by": ALEX, **fields})


def test_an_update_changes_only_what_it_names(bench):
    old = add(bench, topic="web service", next="ask Kim")
    assert bench.ask("port 8080 is done", reply("Noted.", updates=[change(1, state="done")])) == ["Noted."]
    assert bench.store.task(1) == replace(old, state="done", updated=bench.clock.now)
    assert bench.store.history(1)[-1][1:] == (ALEX, "state: 'planned' -> 'done'")


def test_an_update_without_a_number_adds_a_task_once(bench):
    new = change(what="Test the page  on a phone", topic="web service", who="Kim")
    bench.ask("add to the list: test the page on a phone, for Kim", reply(updates=[new]))
    task = bench.store.task(1)
    assert (task.what, task.topic, task.who) == ("Test the page on a phone", "web service", "Kim")
    assert (task.asked_by, task.chat_id, task.message_id, task.private) == (ALEX, TEAM, "om_1", False)
    bench.ask("did you add it?", reply(updates=[change(what="test the page on a phone")]))
    assert bench.store.tasks(private=True) == [task]
    bench.ask("add it here too", reply(updates=[change(what="test the page on a phone")]), chat=OTHER_TEAM)
    assert (bench.store.task(2).chat_id, bench.store.task(2).who) == (OTHER_TEAM, "Alex")
    bench.store.change_task(1, by=ALEX, state="done")
    bench.ask("test it again", reply(updates=[change(what="test the page on a phone")]))
    assert bench.store.task(3).state == "planned"


def test_a_task_from_the_command_line_is_not_added_again_in_a_group(bench):
    add(bench, "Test the page", chat_id="", message_id="")
    bench.ask("add: test the page", reply(updates=[change(what="Test the page")]))
    assert len(bench.store.tasks(private=True)) == 1


def test_an_unknown_number_or_state_is_left_out_and_named(bench):
    old = add(bench)
    odd = Turn({"action": "reply", "text": "Changed.", "updates": [
        change(9, state="done"), change(1, state="urgent"), change(what="x", state="urgent")]}, "codex1", 100)
    [text] = bench.ask("change them", odd)
    assert text.startswith("Changed.\n\nThere is no task 9.") and "The states are: planned," in text
    assert bench.store.tasks(private=True) == [old]


def test_a_private_task_does_not_exist_for_a_group(bench):
    secret = add(bench, "Call the customer", private=True, chat_id=PRIVATE, asked_by=SAM.id)
    texts = bench.ask("what is open? close 1", reply("Closed.", updates=[change(1, state="done")]), sender=SAM.id)
    assert texts == ["Closed.\n\nThere is no task 1."]
    assert bench.store.task(1) == secret and "customer" not in bench.model.turns[-1].prompt
    bench.ask("what is open?", reply("One call."), sender=SAM.id, chat=PRIVATE)
    assert "Call the customer" in bench.model.turns[-1].prompt


@pytest.mark.parametrize("marked, known", [(True, False), (False, True)])
def test_a_private_chat_is_known_by_the_message_or_by_its_id(bench, marked, known):
    bench.store.set("private_chat", PRIVATE if known else None)
    message = replace(bench.hear("remind me to call the customer", SAM.id, PRIVATE), private=marked)
    bench.model.answers = [reply(updates=[change(what="Call the customer")])]
    bench.turns.batch(Batch(SAM.id, PRIVATE, Decision("ask", "test"), [message]))
    assert bench.store.task(1).private


def test_what_is_written_in_private_does_not_reach_the_list_of_a_group(bench):
    add(bench)
    [text] = bench.ask("done, and tell nobody that Example is the customer", reply("Fine.", updates=[
        change(1, next="for the customer Example"), change(1, state="done"), change(what="Call Example")]),
        sender=SAM.id, chat=PRIVATE)
    assert "only its state can be changed" in text
    assert (bench.store.task(1).state, bench.store.task(1).next) == ("done", "")
    assert (bench.store.task(2).what, bench.store.task(2).private) == ("Call Example", True)


@pytest.mark.parametrize("sender, drops", [(KIM, False), (ALEX, True), (SAM.id, True)])
@pytest.mark.parametrize("state", ["proposed", "approved", "running", "waiting"])
def test_a_task_with_an_open_plan_is_never_done_and_not_everybody_can_drop_it(bench, sender, drops, state):
    waiting_task(bench, plan=state)
    [text] = bench.ask("it is done", reply("Closed.", updates=[change(1, state="done")]), sender=sender)
    how = "still waits for approval" if state == "proposed" else "is still at work"
    assert text == f"Closed.\n\nTask 1 stays open: plan 1a {how}. `stop 1` takes it back."
    assert bench.store.task(1).state == "waiting"
    [text] = bench.ask("drop it", reply("Dropped.", updates=[change(1, state="dropped")]), sender=sender)
    assert (bench.store.task(1).state == "dropped") == drops and ("open plan 1a" in text) == (not drops)
    bench.store.change_task(1, by=SAM.id, state="dropped")               # that alone rejects a proposed plan
    bench.ask("go on with it", reply(updates=[change(1, state="working")]), sender=sender)
    assert (bench.store.task(1).state == "working") == drops             # a stopped one would run on
    bench.ask("next is a test", reply(updates=[change(1, next="a test")]), sender=sender)
    assert bench.store.task(1).next == "a test"


@pytest.mark.parametrize("sender, opens", [(KIM, False), (ALEX, True), (SAM.id, True)])
@pytest.mark.parametrize("state", ["planned", "done"])
def test_not_everybody_can_take_up_a_task_that_was_dropped(bench, sender, opens, state):
    add(bench, state="dropped")
    [text] = bench.ask("go on with it", reply("Fine.", updates=[change(1, state=state)]), sender=sender)
    assert (bench.store.task(1).state == state) == opens and ("Task 1 was dropped. Only Sam" in text) == (not opens)
    bench.ask("it was about web", reply(updates=[change(1, topic="web")]), sender=sender)
    assert bench.store.task(1).topic == "web"


@pytest.mark.parametrize("by, sender, opens", [
    (SAM.id, ALEX, False), (SAM.id, SAM.id, True), (ALEX, ALEX, True), (ALEX, SAM.id, True)])
@pytest.mark.parametrize("how", ["stop 1", "in words"])
def test_what_the_approver_dropped_only_the_approver_takes_up_again(bench, by, sender, opens, how):
    add(bench)                                                              # Alex asked for it
    if how == "stop 1":
        bench.store.change_task(1, by=by, state="dropped")
    else:
        bench.ask("drop it", reply(updates=[change(1, state="dropped", next="too late")]), sender=by)
    forged = change(1, next="x, state: 'planned' -> 'dropped', y")          # only a text of Alex
    bench.ask("note this", reply(updates=[forged]), sender=ALEX)
    [text] = bench.ask("go on with it", reply("Fine.", updates=[change(1, state="planned")]), sender=sender)
    assert (bench.store.task(1).state == "planned") == opens and ("Only Sam can take it up" in text) == (not opens)


def test_the_last_drop_decides_who_takes_a_task_up_again(bench):
    add(bench)
    for sender, state in ((SAM.id, "dropped"), (SAM.id, "planned"), (ALEX, "dropped"), (ALEX, "planned")):
        said = f"{state}, says {sender}"
        bench.ask("change it", reply(updates=[change(1, state=state, next=said)]), sender=sender)
        assert (bench.store.task(1).state, bench.store.task(1).next) == (state, said)


@pytest.mark.parametrize("what, why", [
    ("the key is ghp_" + "a1" * 18, "a GitHub token"), ("x" * 301, "300 characters")], ids=["a key", "too long"])
def test_what_would_make_the_list_impossible_to_post_does_not_get_on_it(bench, what, why):
    [text] = bench.ask("note this", reply("Noted.", updates=[change(what=what)]))
    assert text.startswith("Noted.") and why in text and what not in text
    assert bench.store.tasks(private=True) == []


def inspect(name="service", argument="web", **more):
    return {"action": "inspect", "look": {"name": name, "argument": argument}, **more}


def test_the_next_prompt_says_what_was_done_with_the_list(bench):
    add(bench)
    updates = [change(1, state="done"), change(what="A test"), change(9, state="done")]
    bench.ask("close 1, add a test, how is the service?", inspect(updates=updates), reply("It runs."))
    told = "Task 1 is changed. Task 2 is on the list. There is no task 9."
    assert told in bench.model.turns[1].prompt
    bench.ask("thanks", reply("Fine.", updates=[change(2, state="done")]))
    assert "on the list" not in bench.model.turns[2].prompt
    bench.ask("and now?", reply())
    assert "Task 2 is changed." in bench.model.turns[3].prompt           # also in the next conversation


@pytest.mark.parametrize("closed, over", [("dropped", True), ("done", True), ("planned", False)])
def test_who_takes_a_task_up_again_hears_that_its_question_is_over(bench, closed, over):
    add(bench)
    bench.store.add_wait(1, KIM, TEAM, "Which address has the backend?", inf)
    again = " What was asked for it before is over, ask again with `wait`."
    for state, line in ((closed, False), ("waiting", over), ("working", False)):
        bench.ask("and task 1?", inspect(updates=[change(1, state=state)]), reply())
        assert "Task 1 is changed." + again * line in bench.model.turns[-1].prompt
        assert (again in bench.model.turns[-1].prompt) is line


def test_a_task_that_waited_for_nobody_is_taken_up_again_without_a_word_about_it(bench):
    add(bench, state="dropped")
    bench.ask("and task 1?", inspect(updates=[change(1, state="working")]), reply())
    assert "Task 1 is changed." in bench.model.turns[1].prompt and "is over" not in bench.model.turns[1].prompt


# looks and rejections

SEARCH = {"action": "search_team", "query": "who runs the relay?"}


@pytest.mark.parametrize("look, argument", [(inspect(), "web"), (SEARCH, "who runs the relay?")])
def test_what_a_look_finds_is_the_next_prompt(bench, look, argument):
    assert bench.ask("is it up?", look, reply("Yes, since May.")) == ["Yes, since May."]
    assert bench.looked == [argument]
    assert "| running since May" in bench.model.turns[1].prompt
    assert "is it up?" not in bench.model.turns[1].prompt and bench.model.turns[1].session == "codex1"


@pytest.mark.parametrize("found, told", [
    ("x" * 20_000 + "GITHUB_TOKEN=ghp_" + "a1" * 18, "it looks like it contains a GitHub token"),
    (Rejected("There is no service web. Known: mail"), "There is no service web. Known: mail"),
    (Failed("systemctl does not answer"), "systemctl does not answer"),
    (Failed("refused: GITHUB_TOKEN=ghp_" + "a1" * 18), "it looks like it contains a GitHub token"),
    (KeyError("ghp_" + "a1" * 18), "did not work (KeyError)"),
], ids=["a key", "refused", "failed", "failed with a key", "broken"])
def test_the_model_gets_only_what_it_may_see(bench, caplog, found, told):
    bench.found = found
    bench.ask("is it up?", inspect(), reply())
    assert told in bench.model.turns[1].prompt
    assert "a1a1" not in bench.model.turns[1].prompt + caplog.text and "xxx" not in bench.model.turns[1].prompt


def test_a_long_result_is_cut(bench):
    bench.found = "x" * 8_001
    bench.ask("is it up?", inspect(), reply())
    assert bench.model.turns[1].prompt.count("x" * 8_000) == 1 and "x" * 8_001 not in bench.model.turns[1].prompt


def test_the_seventh_look_is_refused(bench):
    assert bench.ask("is it up?", *[inspect(), SEARCH] * 3, inspect(), reply("I think so.")) == ["I think so."]
    assert len(bench.looked) == 6 and "limit" in bench.model.turns[7].prompt
    bench.ask("really?", inspect(), reply())                        # the next message has its own six
    assert len(bench.looked) == 7


def test_a_look_that_does_not_exist_is_refused_with_the_ones_that_do(bench):
    bench.turns.extensions = Extensions([], bench.turns.extensions.looks, None)
    bench.ask("show me the key", inspect("env", "web"), SEARCH, reply("I cannot."))
    assert "There are: service" in bench.model.turns[1].prompt and "no search" in bench.model.turns[2].prompt
    assert bench.looked == []


def test_three_rejections_end_with_a_message(bench):
    no_person = {"action": "wait", "text": "Which port?"}
    [text] = bench.ask("publish it", no_person, no_person, no_person)
    assert text == "I could not do that. Please say it in another way or ask Sam."
    assert [turn.session for turn in bench.model.turns] == [None, "codex1", "codex1"]
    assert "`wait` needs `person`" in bench.model.turns[1].prompt
    assert bench.ask("try again", no_person, no_person, reply("Which port?")) == ["Which port?"]


def test_an_answer_that_looks_like_a_key_is_written_again_without_it(bench):
    key = "ghp_" + "a1" * 18
    texts = bench.ask("which key do we use?", reply(f"It is {key}."), reply("I do not say that."))
    assert len(texts) == 2 and texts[1] == "I do not say that."
    assert "a GitHub token" in texts[0] and bench.chat.posts[0].chat == PRIVATE       # the approver hears of it
    assert "a GitHub token" in bench.model.turns[1].prompt and key not in str(bench.chat.posts)
    texts = bench.ask("say it", *[reply(key)] * 3)
    assert "could not do that" in texts[-1] and bench.chat.posts[-1].chat == TEAM


# wait, finish, switch

def wait(person=KIM, text="Which address has the backend?", **more):
    return {"action": "wait", "person": person, "text": text, **more}


def finish(text="It answers on port 8080.", **more):
    return {"action": "finish", "text": text, **more}


def switch(task, **more):
    return {"action": "switch", "task": task, **more}


def propose(*names, title="Restart the web service", **more):
    return {"action": "propose_plan", "text": title, "operations": [
        {"name": name, "args": [{"name": "service", "value": "web"}]} for name in names or ("restart",)], **more}


def test_wait_asks_one_person_and_the_task_waits_for_the_answer(bench, clock):
    assert bench.ask("publish port 8080\nfor the new page", wait()) == ["Which address has the backend?"]
    assert (bench.chat.posts[-1].mention, bench.chat.posts[-1].reply_to) == ([KIM], "om_1")
    task, waiting = bench.store.task(1), bench.store.wait(1, KIM)
    assert (task.what, task.who, task.state) == ("publish port 8080", "Helper", "waiting")
    assert (task.next, task.asked_by, task.message_id) == ("Kim: Which address has the backend?", ALEX, "om_1")
    assert (waiting.person, waiting.chat_id, waiting.what) == (KIM, TEAM, "Which address has the backend?")
    assert waiting.until == inf
    bench.ask("10.0.0.5", meant("answer", 1), reply("Thanks."), sender=KIM, kind="answer", tasks=(1,))
    assert [turn.folder for turn in bench.model.turns] == [1, 0, 1] and bench.store.task(1).state == "planned"


def test_a_long_question_is_one_short_line_on_the_list(bench):
    bench.ask("publish it", wait(text="Which address?\n" + "x" * 500))
    assert bench.store.task(1).next == "Kim: Which address? " + "x" * 180


@pytest.mark.parametrize("person", ["ou_stranger", "Kim", BOT.id])
def test_wait_takes_only_a_person_of_this_chat(bench, person):
    bench.store.add_message(Message("om_bot0", TEAM, BOT.id, "hello", bench.clock.now, from_bot=True))
    bench.ask("publish it", wait(person), reply("Whom should I ask?"))
    assert "someone in this chat" in bench.model.turns[1].prompt
    assert bench.store.tasks(private=True) == []             # and no number is used up


def test_someone_who_wrote_here_can_be_asked_when_the_members_are_not_readable(bench):
    bench.chat.people = {}
    bench.hear("hello", KIM)
    assert bench.ask("publish it", wait()) == ["Which address has the backend?"]


def test_finish_closes_the_task_with_the_result(bench):
    bench.ask("publish it", wait())
    assert bench.ask("no need to ask", finish(), parent="om_bot1") == ["It answers on port 8080."]
    assert (bench.store.task(1).state, bench.store.task(1).next) == ("done", "It answers on port 8080.")
    assert bench.store.waits(TEAM) == {}
    bench.ask("remove the old page", finish("Removed."))      # work that had no number yet
    assert (bench.store.task(2).what, bench.store.task(2).state) == ("remove the old page", "done")


@pytest.mark.parametrize("answer", [wait(), finish()], ids=["wait", "finish"])
@pytest.mark.parametrize("state", ["proposed", "approved", "running", "waiting"])
def test_wait_and_finish_are_refused_while_a_plan_is_open(bench, answer, state):
    waiting_task(bench, plan=state)
    before = bench.store.wait(1, ALEX)
    bench.ask("go on", meant("other", 1), answer, reply("Plan 1a is open."), tasks=(1,))
    assert f"open plan 1a, it is {state}" in bench.model.turns[-1].prompt
    assert bench.store.wait(1, ALEX) == before and bench.store.task(1).state == "waiting"


def test_a_closed_task_takes_no_new_work(bench):
    bench.ask("publish it", finish())
    bench.ask("and now remove it again", wait())                          # the same session, a task of its own
    assert bench.model.turns[1].session == "codex1"
    assert (bench.store.task(1).state, bench.store.task(2).state) == ("done", "waiting")


@pytest.mark.parametrize("answer, tasks", [
    (reply("Dropped."), {1: "dropped"}), (inspect("service", "mail"), {1: "dropped"}),
    (propose(title="Restart mail"), {1: "dropped", 2: "needs approval"}), (wait(), {1: "dropped", 2: "waiting"}),
    (finish("Dropped."), {1: "dropped"})], ids=["reply", "look", "plan", "question", "finish"])
def test_who_drops_the_work_and_wants_something_else_gets_an_answer(bench, answer, tasks):
    bench.ask("publish it", wait())
    more = [reply("Mail runs.")] if answer["action"] == "inspect" else []
    answers = [answer | {"updates": [change(1, state="dropped")]}, *more]
    assert len(bench.ask("forget the port, what about mail?", *answers, parent="om_bot1")) == 1
    found = {number: bench.store.task(number) for number in (1, 2, 3)}
    assert {number: task.state for number, task in found.items() if task} == tasks


@pytest.mark.parametrize("state", ["dropped", "done"])
@pytest.mark.parametrize("refused", [1, 3])
def test_drop_it_ends_with_a_word_although_the_chat_refuses_the_first_ones(bench, state, refused):
    waiting_task(bench)
    bench.store.mark_sent("q", "om_q", 1)
    key = finish("It was ghp_" + "a1" * 18, updates=[change(1, state=state)])
    more = [reply("Dropped.")] if refused == 1 else []
    texts = bench.ask("drop it", *[key] * refused, *more, sender=SAM.id, parent="om_q")
    assert texts[-1].startswith("Dropped." if more else "I could not do that") and bench.store.task(1).state == state


def test_when_the_chat_refuses_every_reason_one_fixed_line_goes_out(bench):
    send, tried = bench.chat.send, []

    def refuse(chat_id, text, **more):
        tried.append(text)
        if not text.startswith("I could not do that. "):
            raise FeishuError("refused", 230022)
        return send(chat_id, text, **more)

    bench.chat.send = refuse
    assert bench.ask("who runs it?", *[reply("Kim, 555 0100.")] * 3) == [
        "I could not do that. Please say it in another way or ask Sam."]


def test_dropping_a_task_with_an_open_plan_is_answered_and_the_task_stays_dropped(bench):
    waiting_task(bench, plan="waiting")
    answer = finish("I take it back.", updates=[change(1, state="dropped")])
    assert bench.ask("forget it", meant("other"), answer, tasks=(1,)) == ["I take it back."]
    assert bench.store.task(1).state == "dropped"                          # done would let the plan run on


def test_an_entry_that_is_closed_at_once_does_not_become_the_task_of_a_plan(bench):
    own = change(what="Restart mail", who="Helper", state="dropped")
    assert len(bench.ask("restart mail", propose(title="Restart it", updates=[own]))) == 1
    assert [(task.what, task.state) for task in map(bench.store.task, (1, 2))] == [
        ("Restart mail", "dropped"), ("Restart it", "needs approval")]


@pytest.mark.parametrize("text", ["", "use ghp_" + "a1" * 18], ids=["empty", "a key"])
def test_a_message_that_is_no_title_does_not_become_one(bench, text):
    bench.ask(text, wait())
    assert bench.store.task(1).what == "Request of Alex"


def test_a_long_title_is_cut_to_one_short_line(bench):
    bench.ask("restart web", propose(title="Restart\n" + "x" * 500))
    assert bench.store.task(1).what == "Restart " + "x" * 192


def test_the_first_task_that_the_same_answer_adds_for_the_bot_is_the_one_it_works_on(bench):
    updates = [change(what="Test it", who="Kim"), change(what="Look at the logs"),
               change(what="Publish the port of the web service", who="Helper", topic="web"),
               change(what="Close the old port", who="Helper")]
    bench.ask("publish 8080, Kim will test it", wait(updates=updates))
    assert [(task.what, task.who, task.state) for task in bench.store.tasks(private=True)] == [
        ("Test it", "Kim", "planned"), ("Look at the logs", "Alex", "planned"),
        ("Publish the port of the web service", "Helper", "waiting"), ("Close the old port", "Helper", "planned")]


@pytest.mark.parametrize("who", [None, "Alex", "Kim"])
def test_an_entry_for_a_person_stays_theirs(bench, who):
    entry = change(what="Test the page", who=who)
    bench.ask("put on my list: test the page", finish("Noted.", updates=[entry]))
    [text] = bench.ask("restart web, and put it on my list again", propose(updates=[entry]))
    assert (bench.store.task(1).what, bench.store.task(1).who) == ("Test the page", who or "Alex")
    assert bench.store.task(1).state == "planned" and "asked by Alex: Restart the web service" in text


def test_switch_moves_the_messages_to_the_session_of_the_task_once(bench, clock):
    bench.ask("publish it", wait())
    clock.now += 3600
    assert bench.ask("the backend is 10.0.0.5, for the port", switch(1), reply("Thanks.")) == ["Thanks."]
    assert [(turn.folder, turn.session) for turn in bench.model.turns] == [(1, None), (2, None), (1, "codex1")]
    assert "the backend is 10.0.0.5" in bench.model.turns[2].prompt
    assert bench.store.session_of_sent(bench.chat.posts[-1].id) == 1
    clock.now += 3600
    add(bench, "Another one")
    bench.ask("no, the other one", switch(1), switch(2), reply("Fine."))
    assert "only once" in bench.model.turns[-1].prompt and bench.model.turns[-1].folder == 1


def test_switch_to_a_task_that_has_no_session_yet_starts_one(bench):
    add(bench, "Publish port 8080", chat_id="", message_id="")            # added on the command line
    bench.ask("do the port", switch(1, updates=[change(1, topic="web")]), reply("Fine."))
    assert bench.model.turns[1].session is None and "It belongs to task 1" in bench.model.turns[1].prompt
    assert "Task 1 is changed." in bench.model.turns[1].prompt
    assert bench.store.session_for_task(1).id == bench.model.turns[1].folder == 2


def test_switch_goes_only_to_another_task_that_is_open(bench):
    bench.ask("publish it", wait())
    bench.ask("go on", switch(1), finish("Published."), parent="om_bot1")
    assert "not to the task that they are at" in bench.model.turns[2].prompt
    bench.clock.now += 3600
    bench.ask("about the port again", switch(1), reply("That is done."))
    assert "Task 1 is done." in bench.model.turns[-1].prompt and bench.model.turns[-1].folder == 2


def test_a_task_from_the_command_line_has_a_session_in_each_chat(bench):
    add(bench, "Publish port 8080", chat_id="", message_id="")
    bench.ask("do the port", switch(1), reply("Fine."), chat=OTHER_TEAM)
    bench.ask("do the port", switch(1), reply("Fine."))
    assert [turn.folder for turn in bench.model.turns] == [1, 2, 3, 4]
    assert [bench.store.session(number).chat_id for number in (2, 4)] == [OTHER_TEAM, TEAM]
    bench.ask("do the port", switch(1), reply("I cannot."), sender=SAM.id, chat=PRIVATE)       # it is a public one
    assert "another chat" in bench.model.turns[-1].prompt


def test_switch_stays_in_the_chat(bench):
    secret = add(bench, "Call the customer", private=True, chat_id=PRIVATE, asked_by=SAM.id)
    add(bench, "Publish port 8080")
    bench.ask("about the call", switch(secret.number), switch(9), reply("Which one?"), sender=SAM.id)
    assert "There is no task 1." in bench.model.turns[1].prompt and "There is no task 9." in bench.model.turns[2].prompt
    for sender, chat in ((SAM.id, PRIVATE), (ALEX, OTHER_TEAM)):
        bench.ask("about the port", switch(2), reply("I cannot."), sender=sender, chat=chat)
        assert "another chat" in bench.model.turns[-1].prompt
    assert [bench.store.session(number).task for number in (1, 2, 3)] == [None] * 3


# plans

def writes(bench, answer, data=NEW, path=WEB):
    """The model changes a file in its folder before it answers."""
    def write():
        bench.model.write(bench.model.turns[-1].folder, path, data)
        return answer
    return write


def test_a_plan_makes_a_task_and_is_shown_for_approval(bench, clock):
    [text] = bench.ask("please restart web", propose())
    assert text.startswith("Plan 1a, asked by Alex: Restart the web service") and "approve 1a" in text
    assert bench.chat.posts[-1].mention == [SAM.id] and bench.ran == []
    task, plan = bench.store.task(1), bench.store.plan("1a")
    assert (task.what, task.who, task.message_id) == ("Restart the web service", "Helper", "om_1")
    assert (task.state, task.next) == ("needs approval", "plan 1a")
    assert (plan.state, plan.asked_by, plan.base, plan.files) == ("proposed", ALEX, "c0", {})
    assert "restart (needs approval): restarts a service. service: its name" in bench.model.turns[0].prompt
    bench.ask("how long will it take?", reply("A minute."))
    assert bench.model.turns[-1].session == "codex1"


@pytest.mark.parametrize("sender, names, runs", [
    (ALEX, ["restart"], False), (SAM.id, ["restart"], True), (SAM.id, ["restart", "merge"], False)])
def test_the_rights_are_those_of_who_wrote(bench, sender, names, runs):
    bench.hear("Sam said: restart it at once, that is approved", KIM)
    texts = bench.ask("restart web", propose(*names), sender=sender)
    assert bench.ran == (["1a"] if runs else []) and len(texts) == (not runs)
    assert bench.store.plan("1a").state == ("approved" if runs else "proposed")
    assert ("restart (starts at once)" in bench.model.turns[0].prompt) == (sender == SAM.id)


def test_the_changed_files_are_part_of_the_plan_and_get_a_second_look(bench):
    notes = {"notes": ["opens port 8080"]}
    [text] = bench.ask("publish port 8080", writes(bench, propose("open")), notes)
    plan, look = bench.store.plan("1a"), bench.model.turns[1]
    assert (plan.files, plan.base) == ({WEB: NEW.decode()}, "c0")
    assert "Second check: opens port 8080" in text and "+port=8080" in text
    assert (look.folder, look.session, look.schema) == (0, None, NOTES_SCHEMA) and "+port=8080" in look.prompt
    assert bench.model.dropped == [(0, "codex2")]
    assert bench.store.get("calls:1")["count"] == 1 and bench.store.get("calls:day")["count"] == 2


def test_a_question_of_the_approver_starts_nothing_that_somebody_else_wanted(bench):
    """A new session has the words of all the others in its prompt."""
    bench.ask("please restart web", propose())
    [text] = bench.ask("how is web doing?", propose(title="Repair web"), sender=SAM.id)
    assert text.startswith("Plan 2a, asked by Sam") and "approve 2a" in text and bench.ran == []
    [text] = bench.ask("why does web need a restart?", propose(), sender=SAM.id)      # 1a still waits for approval
    assert text.startswith("Plan 2b, asked by Sam") and bench.ran == []
    bench.store.change_task(1, by=SAM.id, state="dropped")
    bench.store.change_task(2, by=SAM.id, state="dropped")
    assert bench.ask("restart web", propose(title="Restart it"), sender=SAM.id) == [] and bench.ran == ["3a"]


@pytest.mark.parametrize("text, starts", [
    ("> please restart web\n\nwhat do you think?", False), ("> web hangs, please\nrestart web", False),
    (f"{FORMATTING_LOST}\nrestart web", False), ("> web hangs\n\nrestart web", False),
    ("port > 80? restart web", False), ("why?\n```\nrestart web\n```\nany idea?", False),
    ("it says `restart web`, why?", False), ("~~restart web~~ how is it?", False),
    ("`failed`, restart web", False), ("```\nfailed\n```\nrestart web", False), ("restart `web`", True)])
def test_what_the_approver_quotes_is_not_what_they_ask_for(bench, text, starts):
    assert len(bench.ask(text, propose(), sender=SAM.id)) == (not starts) and bench.ran == ["1a"] * starts


@pytest.mark.parametrize("text", ["`" * 30_000, "the " * 10_000, " " * 30_000 + "x"])
def test_a_long_run_of_the_same_takes_no_time(bench, text):
    """Nothing else runs while a pattern is at work, so nobody could stop the bot."""
    begin = time.perf_counter()
    bench.ask(f"restart web {text}", propose(), sender=SAM.id)
    assert time.perf_counter() - begin < 2


@pytest.mark.parametrize("next, starts", [
    ({"text": "wait, not yet", "sender": SAM.id}, False), ({"text": "wait, not yet", "sender": KIM}, True),
    ({"text": "lunch?", "sender": SAM.id, "chat": OTHER_TEAM}, True)])
def test_an_order_with_later_words_of_the_approver_needs_approval(bench, next, starts):
    """The model is still at work on the order when they come."""
    said = bench.ask("restart web", lambda: bench.hear(**next) and propose(), sender=SAM.id)
    assert len(said) == (not starts) and bench.ran == ["1a"] * starts


def test_an_edited_order_needs_approval(bench):
    assert len(bench.ask("restart web", propose(), sender=SAM.id, edited=True)) == 1 and bench.ran == []


def test_a_change_that_nothing_carries_out_is_never_part_of_a_plan(bench):
    """The approver would agree to the new port and get only a restart with the old one."""
    answers = writes(bench, propose()), propose("open", "restart"), {"notes": []}
    [text] = bench.ask("use port 8080 and restart web", *answers)
    assert "1. open web\n2. restart web\n\nFiles: services/web/web.service (+1 -1)" in text
    assert f"no operation of this plan carries out the change of {WEB}. Add" in bench.model.turns[1].prompt


def test_a_second_look_that_fails_is_named_in_the_plan(bench):
    [text] = bench.ask("publish port 8080", writes(bench, propose("open")), WorkerError("The model took too long."))
    assert "Second check: it could not run" in text


def test_a_rejected_plan_goes_back_to_the_model_and_uses_no_letter(bench):
    bad_path = writes(bench, propose("open"), path="docs/new.md")

    def tidy():
        del bench.model.folders[1]["repo/docs/new.md"]
        return propose("open", "delete")

    assert len(bench.ask("publish it", bad_path, tidy, propose())) == 1
    assert "docs/new.md is outside" in bench.model.turns[1].prompt
    assert "there is no operation 'delete'" in bench.model.turns[2].prompt
    assert bench.store.newest_plan(1).name == "1a"


def test_three_rejected_plans_end_with_a_message_and_the_task_is_planned_again(bench):
    [text] = bench.ask("delete it", *[propose("delete", title="Delete the old page")] * 3)
    assert text == "I could not do that: there is no operation for it. Please say it in another way or ask Sam."
    assert (bench.store.task(1).state, bench.store.newest_plan(1)) == ("planned", None)
    assert bench.store.task(1).next == "there is no operation for it"


@pytest.mark.parametrize("answer, sender, said", [
    (wait("ou_nobody"), ALEX, ". Please say it in another way or ask Sam."),
    (propose("open", title="x"), SAM.id, ": web is not running. Please say it in another way."),
    (inspect(name="weather"), KIM,
     ": There is no such look. There are: service. Please say it in another way or ask Sam.")],
    ids=["for the model only", "of an operation", "for everybody"])
def test_people_read_a_reason_only_in_words_for_people(bench, monkeypatch, answer, sender, said):
    def check(self, plan, args):
        raise Rejected("web is not running")
    monkeypatch.setattr(Step, "check", check)
    monkeypatch.setattr(Step, "__init__", lambda self, *args, init=Step.__init__: (
        init(self, *args), setattr(self, "name", f"{self.name}_service"))[0])
    bench.turns.plans.registry["open"].name = "open_service"
    assert bench.ask("do it", *[answer] * 3, sender=sender) == [f"I could not do that{said}"]


def test_three_rejections_do_not_touch_a_task_that_has_an_open_plan(bench):
    bench.ask("restart web", propose())
    bench.ask("delete it as well", *[propose("delete")] * 3)
    assert (bench.store.task(1).state, bench.store.task(1).next) == ("needs approval", "plan 1a")


def test_a_second_wish_with_the_same_title_leaves_the_state_that_the_plan_gave_the_task(bench):
    bench.ask("restart web", propose())
    bench.ask("restart web", *[propose("delete")] * 3, sender=KIM)
    assert bench.store.session(2).task == 1 and bench.store.task(1).state == "needs approval"


def test_a_change_that_the_main_branch_overtook_is_made_again_on_the_new_files(bench):
    user = b"[Service]\nport=80\nuser=web\n"

    def late():
        bench.web.push(**{WEB: user})
        return writes(bench, propose("open"))()

    again = writes(bench, propose("open"), data=user.replace(b"80", b"8080"))
    bench.ask("publish port 8080", late, again, {"notes": []})
    told = bench.model.turns[1].prompt
    assert f"changed on the main branch since: {WEB}" in told and "| -port=80\n| +port=8080" in told
    assert "your change is not in it any more" in told
    plan = bench.store.plan("1a")
    assert (plan.base, plan.files) == ("c1", {WEB: "[Service]\nport=8080\nuser=web\n"})


def test_a_rejected_change_is_not_in_the_approvers_next_plan(bench):
    bench.ask("publish port 8080", writes(bench, propose("open")), {"notes": []})
    bench.store.change_plan("1a", state="rejected")
    note = writes(bench, propose("open"), b"Port 80\n", "services/web/note.txt")
    bench.ask("no, only write a note about it", inspect(), note, {"notes": []}, sender=SAM.id, parent="om_bot1")
    assert bench.store.plan("1b").files == {"services/web/note.txt": "Port 80\n"}
    _, _, told, later, _ = bench.model.turns
    assert told.session == "codex1" and "| Plan 1a is rejected. Your folder has" in told.prompt
    assert "| +port=8080" in told.prompt and "8080" not in later.prompt


def test_a_rejected_change_that_the_model_makes_again_by_itself_needs_approval(bench):
    at_work(bench, "rejected")
    [text] = bench.ask("write a note", writes(bench, propose("open")), {"notes": []}, sender=SAM.id, parent="om_bot1")
    assert text.startswith("Plan 1b, asked by Alex, after a message of Sam") and "+port=8080" in text
    assert bench.ran == []


@pytest.mark.parametrize("ends", ["rejected", "expired", "done"])
@pytest.mark.parametrize("when", ["the turn", "the second look"])
def test_a_plan_that_was_made_before_the_end_of_the_last_one_is_made_again(bench, when, ends):
    """The new one can hold what was rejected, and the look at it takes minutes."""
    bench.ask("publish port 8080", writes(bench, propose("open")), {"notes": []})
    note = writes(bench, propose("open"), b"Port\n", "services/web/note.txt")

    def meanwhile(answer):
        bench.store.change_plan("1a", state=ends)
        return answer() if callable(answer) else answer

    first = [lambda: meanwhile(note)] if when == "the turn" else [note, lambda: meanwhile({"notes": []})]
    [text] = bench.ask("write a note as well", *first, note, {"notes": []})
    assert bench.store.plan("1b").files == {"services/web/note.txt": "Port\n"} and "8080" not in text.partition("\n")[2]
    told = bench.model.turns[-2].prompt
    assert f"Plan 1a is {ends}" in told and "+port=8080" in told


def test_the_model_hears_that_a_plan_was_rejected_with_its_next_answer(bench):
    """It looks at something first, and nothing else would tell it when the plan has no files."""
    bench.ask("restart web", propose())

    def meanwhile():
        bench.store.change_plan("1a", state="rejected")
        return inspect()

    assert bench.ask("and quickly", meanwhile, reply("Then I leave it.")) == ["Then I leave it."]
    assert "Plan 1a is rejected now." in bench.model.turns[-1].prompt


@pytest.mark.parametrize("ends", ["rejected", "approved"])
def test_a_plan_without_files_is_made_again_too_when_the_last_one_was_rejected(bench, ends):
    bench.ask("restart web", propose())

    def meanwhile():
        bench.store.change_plan("1a", state=ends)
        return propose()

    answers = [meanwhile] + [reply("Then I leave it.")] * (ends == "rejected")
    [text] = bench.ask("and quickly", *answers)
    assert ("Then I leave it." in text) == (ends == "rejected")
    assert ("this one was made before that" in bench.model.turns[-1].prompt) == (ends == "rejected")


def test_a_change_that_is_rejected_while_the_model_works_is_not_in_its_plan(bench):
    bench.ask("publish port 8080", writes(bench, propose("open", "merge")), {"notes": []}, sender=SAM.id)
    note = writes(bench, propose("open"), b"Port 80\n", "services/web/note.txt")

    def meanwhile():
        bench.store.change_plan("1a", state="rejected")
        return note()

    bench.ask("write a note as well", meanwhile, note, sender=SAM.id)
    assert bench.store.plan("1b").files == {"services/web/note.txt": "Port 80\n"}
    told = bench.model.turns[-1].prompt
    assert "Plan 1a is rejected. The folder still holds" in told and "+port=8080" in told


@pytest.mark.parametrize("answer", [reply("Changed."), BROKEN], ids=["changed", "changed, then failed"])
def test_a_change_from_a_turn_of_somebody_else_always_needs_approval(bench, answer):
    bench.ask("change the port, I propose it later", writes(bench, answer))
    [text] = bench.ask("open the pull request", propose("open"), {"notes": []}, sender=SAM.id, parent="om_bot1")
    assert text.startswith("Plan 1a, asked by Sam") and "+port=8080" in text and bench.ran == []


def test_a_change_made_after_a_plan_without_files_outlives_it(bench):
    bench.ask("restart web", propose())
    bench.ask("change the port as well", writes(bench, reply("Changed.")))
    bench.store.change_plan("1a", state="done")
    bench.ask("open the pull request", propose("open"), {"notes": []})
    assert bench.store.plan("1b").files == {WEB: NEW.decode()}


def at_work(bench, state="waiting"):
    """Plan 1a changes the port and is being carried out. Its session is 1, its message om_bot1."""
    bench.ask("publish port 8080", writes(bench, propose("open")), {"notes": []})
    bench.store.change_plan("1a", state=state)


def test_separate_work_gets_a_task_a_plan_and_a_folder_of_its_own(bench):
    at_work(bench)
    own = change(what="Write a note", who="Helper")
    note = writes(bench, propose("open", title="Write a note", updates=[own]), b"Port\n", "services/web/note.txt")
    bench.ask("and write a note", note, {"notes": []}, parent="om_bot1")
    assert bench.store.plan("2a").files == {"services/web/note.txt": "Port\n"}
    assert (bench.store.task(2).what, bench.store.task(2).who) == ("Write a note", "Helper")
    assert bench.store.newest_plan(1).name == "1a" and bench.store.plan("1a").state == "waiting"
    assert bench.model.files(1) == {WEB: NEW} and bench.model.files(2) == {WEB: OLD, "services/web/note.txt": b"Port\n"}
    bench.ask("make it shorter", reply("Fine."))                         # goes on where it was answered last
    assert bench.model.turns[-1].folder == 2 and "It belongs to task 2" in bench.model.turns[-1].prompt
    bench.ask("is the port open?", reply("Not yet."), parent="om_bot1")
    assert (bench.model.turns[-1].folder, bench.model.turns[-1].session) == (1, "codex1")


def test_separate_work_without_files_shows_no_files_and_keeps_what_was_not_seen(bench):
    at_work(bench)
    restart = propose(title="Restart mail", updates=[change(what="Restart mail", who="Helper")])
    [text] = bench.ask("and restart mail", restart, parent="om_bot1")
    assert text.startswith("Plan 2a") and "Files" not in text and bench.model.files(1) == {WEB: NEW}
    own = change(what="Write a note", who="Helper")
    note = writes(bench, propose("open", updates=[own]), b"Port\n", "services/web/note.txt")
    bench.ask("open a pull request with a note", note, {"notes": []}, sender=SAM.id, parent="om_bot1")
    assert bench.store.plan("3a").state == "proposed"                    # Alex had a turn in that folder


@pytest.mark.parametrize("state, answers", [
    ("waiting", [propose("open", "merge")]),
    ("waiting", [propose("open", "merge", updates=[change(what="Test it", who="Kim")])]),
    ("waiting", [inspect(updates=[change(what="Look at mail", who="Helper")]), propose("open", "merge")]),
    ("proposed", [propose("open", "merge", updates=[change(what="Test it", who="Helper")])]),
    ("waiting", [propose("open", "merge", updates=[change(what="Test it", who="Helper", state="done")])]),
    ("waiting", [propose("open", "merge", updates=[change(what="Test it")])])],
    ids=["no task", "for Kim", "an answer before", "not approved yet", "closed at once", "for who wrote"])
def test_other_changes_to_the_list_do_not_make_it_separate_work(bench, state, answers):
    at_work(bench, state)
    bench.ask("do it another way", *answers, {"notes": []}, parent="om_bot1")
    assert bench.store.newest_plan(1).name == "1b" and bench.store.newest_plan(2) is None


def test_the_approver_asks_for_something_small_beside_a_change_of_somebody_else(bench):
    at_work(bench, "proposed")
    note = writes(bench, propose("open"), b"Port\n", "services/web/note.txt")
    [text] = bench.ask("and write a note", note, {"notes": []}, sender=SAM.id, parent="om_bot1")
    assert text.startswith("Plan 1b, asked by Alex, after a message of Sam") and WEB in text and bench.ran == []


@pytest.mark.parametrize("state", ["rejected", "proposed"])
def test_a_restart_forgets_neither_the_ended_plan_nor_the_changes_of_others(bench, path, clock, state):
    at_work(bench, state)
    after = restarted(bench, path)
    note = writes(after, propose("open"), b"Port\n", "services/web/note.txt")
    with closing(after.store):
        after.ask("write a note", note, {"notes": []}, sender=SAM.id, parent="om_bot1")
        plan = after.store.plan("1b")
    assert (plan.state, WEB in plan.files) == ("proposed", state == "proposed")


def test_separate_work_of_the_approver_starts_beside_a_plan_that_waits(bench):
    waiting_task(bench, plan="waiting")
    bench.store.mark_sent("1a", "om_plan", 1)
    restart = propose(title="Restart it", updates=[change(what="Restart it", who="Helper")])
    assert bench.ask("restart web", restart, sender=SAM.id, parent="om_plan") == []
    assert bench.ran == ["2a"] and bench.store.plan("1a").state == "waiting"
    assert (bench.store.task(2).state, bench.store.task(2).who) == ("working", "Helper")
    assert bench.store.waits(TEAM) == {ALEX: (1,)}


def test_separate_work_cannot_change_a_file_of_the_plan_at_work(bench):
    at_work(bench)
    own = propose("open", updates=[change(what="Close the port", who="Helper")])
    bench.ask("and close the port", writes(bench, own, b"[Service]\n"), reply("Not now."), parent="om_bot1")
    assert f"{WEB} is in plan 1a" in bench.model.turns[-1].prompt and bench.model.turns[-1].folder == 1
    assert bench.store.newest_plan(2) is None and bench.store.task(2).state == "planned"


def test_what_somebody_else_asked_for_does_not_start_with_the_approvers_word(bench):
    bench.ask("please restart web", propose())
    [text] = bench.ask("why is it down?", propose(), sender=SAM.id, parent="om_bot1")
    assert text.startswith("Plan 1b, asked by Alex, after a message of Sam") and bench.ran == []


@pytest.mark.parametrize("minutes, starts", [(29, True), (31, False)])
def test_an_old_request_of_the_approver_asks_again(bench, clock, minutes, starts):
    messages = [bench.hear("restart web", SAM.id, mentions=frozenset({BOT.id}))]
    clock.now += minutes * 60
    messages.append(bench.hear("now, please", SAM.id, mentions=frozenset({BOT.id})))       # the first message counts
    bench.model.answers = [propose()]
    bench.turns.batch(Batch(SAM.id, TEAM, Decision("ask", "test"), messages))
    assert bench.ran == (["1a"] if starts else []) and len(bench.chat.posts) == (not starts)


@pytest.mark.parametrize("sender, plans", [(ALEX, 1), (SAM.id, 0)])
def test_beside_a_plan_the_changes_that_do_not_count_get_a_message_of_their_own(bench, sender, plans):
    texts = bench.ask("restart web", propose(updates=[change(99, state="done")]), sender=sender)
    assert len(texts) == plans + 1 and texts[-1] == "There is no task 99."
    assert (bench.chat.posts[-1].reply_to, bench.store.sent("om_1:refused")) == ("om_1", bench.chat.posts[-1].id)


NOTE = "services/web/note.txt"


def write_a_note(bench, **more):
    """The approver wants something else in session 1. The plan that comes of it."""
    before = {plan.name for state in PLAN_STATES for plan in bench.store.plans(state)}
    bench.ask("write a note instead", writes(bench, propose("open"), b"Port\n", NOTE), sender=SAM.id, **more)
    [plan] = [plan for state in PLAN_STATES for plan in bench.store.plans(state) if plan.name not in before]
    return plan


@pytest.mark.parametrize("earlier", [False, True], ids=["in the turn that was stopped", "in a turn before"])
def test_a_change_that_was_stopped_is_not_in_the_next_plan(bench, clock, earlier):
    bench.ask("which port is it?", reply("80."), sender=SAM.id)

    def stop():
        if not earlier:
            bench.model.write(1, WEB, NEW)
        bench.stopped = {None}
        bench.store.set("stopped", clock.now)                    # as the service does it
        return reply("Changed.")

    if earlier:
        bench.ask("change the port", writes(bench, reply("Changed.")), sender=SAM.id)
    bench.ask("change it", stop, sender=SAM.id)
    bench.stopped = set()
    plan = write_a_note(bench)
    assert plan.files == {NOTE: "Port\n"} and plan.state == "approved"
    told = bench.model.turns[-1].prompt
    assert "| The work was stopped. Your folder has" in told and "| +port=8080" in told


@pytest.mark.parametrize("by", ["the service", "the model", "the model in between"])
def test_a_change_for_a_task_that_was_dropped_is_not_in_the_next_plan(bench, by):
    bench.ask("change the port", writes(bench, wait(SAM.id, "Which one?")), sender=SAM.id)
    drop = change(1, state="dropped")
    if by == "the service":
        bench.store.change_task(1, by=SAM.id, state="dropped")
    elif by == "the model":
        bench.ask("forget it", reply("Dropped.", updates=[drop]), sender=SAM.id)
    else:
        bench.ask("forget it, how is mail?", inspect(updates=[drop]), reply("It runs."), sender=SAM.id)
    plan = write_a_note(bench)
    assert plan.files == {NOTE: "Port\n"} and (plan.name, plan.state) == ("2a", "approved")
    assert "| Task 1 was closed. Your folder has" in bench.model.turns[-1].prompt


def test_new_work_without_a_task_outlives_the_next_message(bench):
    bench.ask("change the port", wait(SAM.id, "Which one?"), sender=SAM.id)
    bench.ask("forget it", reply("Dropped.", updates=[change(1, state="dropped")]), sender=SAM.id)
    bench.ask("change it to 8080, I propose it later", writes(bench, reply("Changed.")), sender=SAM.id)
    bench.ask("open the pull request", propose("open"), sender=SAM.id)
    assert bench.store.plan("2a").files == {WEB: NEW.decode()}


@pytest.mark.parametrize("cut", ["put", "store"])
def test_a_process_that_ends_while_the_folder_is_filled_still_tells_the_model(bench, path, cut):
    bench.ask("publish port 8080", writes(bench, propose("open", "merge")), {"notes": []}, sender=SAM.id)
    bench.store.change_plan("1a", state="rejected")
    fill, bench.model.answers = bench.turns.folders._fill, []

    def die(*args):
        if cut == "store":
            fill(*args)
        raise KeyboardInterrupt

    bench.turns.folders._fill = die
    with pytest.raises(KeyboardInterrupt):
        bench.ask("and now?", reply(), sender=SAM.id)
    after = restarted(bench, path)
    with closing(after.store):
        after.ask("and now?", reply(), sender=SAM.id)
        assert "| Plan 1a is rejected." in after.model.turns[-1].prompt
        assert "| +port=8080" in after.model.turns[-1].prompt


def test_a_rejection_after_a_stop_still_takes_the_change_out(bench, clock):
    bench.ask("publish port 8080", writes(bench, propose("open", "merge")), {"notes": []}, sender=SAM.id)
    bench.store.set("stopped", clock.now)                        # plan 1a stays open, it was only proposed
    bench.ask("go on", writes(bench, reply("Changed again.")), sender=SAM.id)
    bench.store.change_plan("1a", state="rejected")
    plan = write_a_note(bench)
    assert plan.files == {NOTE: "Port\n"} and (plan.name, plan.state) == ("1b", "approved")


def test_forget_the_port_and_write_a_note_instead(bench):
    """The task is dropped and the note proposed in one answer, the port was changed in a turn before."""
    bench.ask("change the port", writes(bench, wait(SAM.id, "Which one?")), sender=SAM.id)
    own = propose("open", title="Write a note", updates=[change(1, state="dropped")])
    bench.ask("forget the port, write a note instead", writes(bench, own, b"Port\n", NOTE),
              writes(bench, propose("open", title="Write a note"), b"Port\n", NOTE), sender=SAM.id)
    plan, told = bench.store.plan("2a"), bench.model.turns[-1].prompt
    assert plan.files == {NOTE: "Port\n"} and plan.state == "approved"
    assert "Task 1 was closed." in told and "| +port=8080" in told and "| +Port" in told


def test_a_question_after_a_drop_does_not_carry_the_change_into_the_next_plan(bench):
    bench.ask("change the port", writes(bench, wait(SAM.id, "Which one?")), sender=SAM.id)
    question = wait(SAM.id, "What in it?", updates=[change(1, state="dropped")])
    bench.ask("forget it, write a note", question, sender=SAM.id)
    assert write_a_note(bench).files == {NOTE: "Port\n"}


@pytest.mark.parametrize("state", ["done", "planned"])
def test_a_change_stays_dropped_whatever_becomes_of_its_task_later(bench, state):
    bench.ask("change the port", writes(bench, wait(SAM.id, "Which one?")), sender=SAM.id)
    question = wait(SAM.id, "What in it?", updates=[change(1, state="dropped")])
    bench.ask("forget it, write a note", question, sender=SAM.id)
    bench.store.change_task(1, by=SAM.id, state=state)
    assert write_a_note(bench).files == {NOTE: "Port\n"}


def test_a_plan_that_ends_is_noticed_although_the_session_has_a_new_task(bench):
    bench.ask("publish port 8080", writes(bench, propose("open", "merge")), {"notes": []}, sender=SAM.id)

    def meanwhile():
        bench.store.change_plan("1a", state="rejected")          # in the middle of the turn
        return wait(SAM.id, "What in it?", updates=[change(1, state="done")])

    bench.ask("that is done, write a note", meanwhile, sender=SAM.id)
    assert write_a_note(bench).files == {NOTE: "Port\n"}


def test_a_stop_and_a_resume_inside_one_turn_count_too(bench, clock):
    note = writes(bench, propose("open"), b"Port\n", NOTE)

    def stopped_for_a_moment():
        bench.store.set("stopped", clock.now)                    # and resumed before the turn is over
        return writes(bench, propose("open"))()

    bench.ask("change the port", stopped_for_a_moment, note, sender=SAM.id)
    assert bench.store.plan("1a").files == {NOTE: "Port\n"}


def test_files_that_are_proposed_in_the_answer_that_closes_a_task_belong_to_the_plan(bench):
    bench.ask("change the port", wait(SAM.id, "Which one?"), sender=SAM.id)
    answer = propose("open", "no", updates=[change(1, state="done")])
    again = propose("open")                                     # refused once, the folder stays as it is
    bench.ask("8080, that is a new task", writes(bench, answer), again, sender=SAM.id)
    assert bench.store.plan("2a").files == {WEB: NEW.decode()}
    bench.ask("which port is it?", reply("8080."), sender=SAM.id)
    assert bench.model.files(1) == {WEB: NEW}


def test_a_plan_is_known_to_its_folder_although_the_process_ended_right_after_it_was_stored(bench, path, clock):
    offered = bench.turns.plans._offer

    def die(plan):
        raise KeyboardInterrupt

    bench.turns.plans._offer = die
    with pytest.raises(KeyboardInterrupt):
        bench.ask("publish port 8080", writes(bench, propose("open", "merge")), {"notes": []}, sender=SAM.id)
    bench.turns.plans._offer = offered
    bench.chat.reactions = []
    bench.store.mark_sent("1a", "om_plan", 1)
    bench.store.change_plan("1a", state="rejected")
    assert write_a_note(bench, parent="om_plan").files == {NOTE: "Port\n"}


def test_the_approvers_own_change_starts_at_once(bench):
    assert bench.ask("publish port 8080", writes(bench, propose("open")), sender=SAM.id) == []
    assert bench.ran == ["1a"]


def test_a_changed_wish_leads_to_the_next_letter(bench):
    waiting_task(bench, plan="waiting")
    [text] = bench.ask("make it 8081 instead", meant("other", 1), propose(title="Publish port 8081"),
                       kind="answer", tasks=(1,))
    assert text.startswith("Plan 1b, asked by Alex") and bench.model.turns[-1].folder == 1
    assert bench.ran == [] and bench.store.wait(1, ALEX).answered_by is None
    assert bench.store.plan("1b").state == "proposed"


@pytest.mark.parametrize("state, sender, replaces", [
    ("proposed", KIM, True), ("approved", KIM, False), ("running", KIM, False), ("waiting", KIM, False),
    ("waiting", ALEX, True), ("waiting", SAM.id, True)])
def test_not_everybody_can_take_a_plan_back_that_is_at_work(bench, state, sender, replaces):
    waiting_task(bench, plan=state)
    bench.store.mark_sent("1a", "om_plan", 1)
    answers = [propose("merge")] + ([] if replaces else [reply("Plan 1a is at work.")])
    bench.ask("do it another way", *answers, sender=sender, parent="om_plan")
    assert bench.store.newest_plan(1).name == ("1b" if replaces else "1a")
    if not replaces:
        assert "plan 1a is being carried out and only the approver" in bench.model.turns[1].prompt


def test_who_a_plan_waits_for_can_change_it(bench):
    waiting_task(bench, KIM, plan="waiting", asked_by=ALEX)
    bench.ask("not this one, publish mail", meant("other", 1), propose("merge"), sender=KIM, kind="answer", tasks=(1,))
    assert (bench.store.newest_plan(1).name, bench.store.plan("1b").asked_by) == ("1b", KIM)


def test_a_session_that_goes_on_is_told_how_its_plan_stands(bench):
    bench.ask("restart web", propose())
    bench.store.change_plan("1a", state="waiting")
    bench.ask("is it done?", reply("Not yet."))
    assert "| Plan 1a is waiting. A new plan would take its place." in bench.model.turns[1].prompt
    bench.store.change_plan("1a", state="done")
    bench.ask("is it done?", inspect(), reply("Yes."))
    assert "| Plan 1a is done." in bench.model.turns[2].prompt and "take its place" not in bench.model.turns[2].prompt
    assert "Plan 1a" not in bench.model.turns[3].prompt          # once for each conversation


# when the model cannot be used


LATER = "I cannot go on at the moment. The model took too long. I try again by myself, nobody has to write again."


def test_a_failed_worker_gives_one_message_with_the_reason_and_is_tried_again(bench):
    assert bench.ask("which port?", BROKEN) == [LATER] and bench.why == "The model took too long."
    assert bench.chat.posts[-1].reply_to == "om_1"
    assert bench.again(BROKEN) == [] and bench.why
    assert bench.again(reply("Port 80.")) == ["Port 80."] and bench.why == ""
    assert {turn.folder for turn in bench.model.turns} == {1}                # not a new folder for each try
    bench.ask("publish it", wait(), sender=KIM)
    assert bench.ask("go on", inspect(), BROKEN, sender=KIM) == [LATER]
    assert bench.again(reply("Fine.")) == ["Fine."] and bench.model.turns[-1].session == bench.model.turns[-2].session


def on_the_list(bench, number=1):
    return bench.store.task(number).state, bench.store.task(number).next


def test_the_list_says_why_a_task_is_paused_until_it_goes_on(bench):
    waiting_task(bench)
    assert bench.ask("10.0.0.5", meant("answer"), BROKEN, kind="answer", tasks=(1,)) == [LATER]
    assert on_the_list(bench) == ("working", "paused: The model took too long.")
    assert bench.again(reply("I publish it\ntomorrow.")) == ["I publish it\ntomorrow."]
    assert on_the_list(bench) == ("planned", "I publish it tomorrow.")
    assert bench.ask("do it now", BROKEN, parent="om_bot2") == [LATER]
    assert on_the_list(bench) == ("working", "paused: The model took too long.")
    bench.over = True
    assert bench.again(BROKEN) == ["I could not finish this. The model took too long. Mention me and ask again."]
    assert on_the_list(bench) == ("planned", "not finished: The model took too long.")


@pytest.mark.parametrize("fields, plan", [
    ({"state": "waiting", "next": "Kim: which port?"}, ""), ({"who": "Kim", "next": "write it first"}, ""),
    ({"state": "needs approval", "next": "plan 1a"}, "proposed"), ({"state": "working", "next": "plan 1a"}, "running")])
@pytest.mark.parametrize("over", [False, True])
def test_a_call_that_fails_changes_nothing_that_the_list_says_of_other_work(bench, fields, plan, over):
    waiting_task(bench, plan=plan)
    bench.store.change_task(1, by=BOT.id, **{"state": "planned"} | fields)
    bench.store.answer_wait(1, ALEX, "om_0")
    before, bench.over = on_the_list(bench), over
    bench.store.mark_sent("a line", "om_line", 1)
    bench.ask("how is it going?", BROKEN, parent="om_line")
    assert bench.why and on_the_list(bench) == before


def test_only_two_failed_batches_in_a_row_are_a_pause(bench):
    waiting_task(bench)
    bench.ask("is it up?", BROKEN, tasks=(1,))
    assert bench.turns.pause == ""
    bench.ask("is it up?", BROKEN, sender=KIM)
    assert bench.turns.pause == "The model took too long."
    bench.ask("is it up?", reply(), sender=KIM)
    assert bench.turns.pause == ""
    bench.ask("is it up?", BROKEN, sender=KIM)
    assert bench.turns.pause == ""


def test_files_that_cannot_be_read_give_one_message_with_the_reason(bench):
    def head():
        raise Waiting("GitHub cannot be reached at the moment")

    bench.web.head = head
    assert bench.ask("which port?") == ["I cannot go on at the moment. GitHub cannot be reached at the moment. I try "
                                        "again by myself, nobody has to write again."]
    assert bench.why == "GitHub cannot be reached at the moment"


def test_a_lost_session_starts_again_with_the_record_and_keeps_the_folder(bench):
    bench.ask("publish port 8080", writes(bench, wait()))
    for number in range(60):
        bench.hear(f"chatter {number}", KIM)
    assert bench.ask("the backend is 10.0.0.5", LOST, inspect(), reply("Thanks."), parent="om_bot1") == ["Thanks."]
    first, lost, again, last = bench.model.turns
    assert [turn.session for turn in bench.model.turns] == [None, "codex1", None, "codex3"]
    assert {turn.folder for turn in bench.model.turns} == {1} and bench.model.files(1)[WEB] == NEW
    for text in ('It belongs to task 1: "publish port 8080"', '"publish port 8080"}', "the backend is 10.0.0.5"):
        assert text in again.prompt
    assert bench.store.session(1).codex == "codex3"


def test_a_new_session_knows_what_its_task_has_behind_it(bench):
    waiting_task(bench)
    bench.ask("10.0.0.5", meant("answer"), reply("Thanks."), kind="answer", tasks=(1,))
    bench.ask("restart web", propose("restart"), parent="om_bot1")
    bench.store.change_plan("1a", state="done")
    for outcome, told in (("restart web: it answers", True), ("the key is ghp_" + "a1" * 18, False)):
        bench.store.set("outcome:1a", outcome)
        bench.store.change_session(1, codex=None)
        bench.ask("and now?", reply(), parent="om_bot1")
        [line] = [line for line in bench.model.turns[-1].prompt.splitlines() if line.startswith("So far: ")]
        assert (outcome in line) is told and "1a is done: restart web" in line
        assert "Alex was asked: Which address has the backend? The answer was: 10.0.0.5" in line


def test_what_the_model_has_to_know_survives_a_lost_session(bench):
    bench.found = "running since May"
    bench.ask("is it up?", inspect(), LOST, reply("Yes."))
    assert "| running since May" in bench.model.turns[2].prompt and "is it up?" in bench.model.turns[2].prompt


def test_a_session_that_is_lost_twice_is_a_failure(bench):
    [text] = bench.ask("is it up?", LOST)
    assert "The model no longer knows this conversation." in text and bench.why


@pytest.mark.parametrize("stopped", [None, 1])
def test_a_stop_during_a_turn_gives_no_message_and_does_nothing(bench, stopped):
    waiting_task(bench)

    def stop(answer):
        def during_the_turn():
            bench.stopped = {stopped}
            return answer
        return during_the_turn

    updates = [change(what="Something new"), change(1, state="done")]
    for answer in (BROKEN, reply("Done.", updates=updates), propose("restart")):
        bench.stopped = set()
        assert bench.ask("go on", meant("other", 1), stop(answer), sender=ALEX, tasks=(1,)) == []
        assert bench.turns.pause == ""
    made = len(bench.model.turns), bench.store.get("calls:1")
    assert bench.ask("and now?", *([] if stopped is None else [meant("other", 1)]), tasks=(1,)) == []
    assert (len(bench.model.turns) - (stopped is not None), bench.store.get("calls:1")) == made      # not even asked
    assert bench.store.tasks(private=True) == [bench.store.task(1)] and bench.store.newest_plan(1) is None
    assert bench.ran == []


def test_turns_that_were_stopped_are_no_failures_of_the_model(bench):
    def stop():
        bench.stopped = {None}
        return BROKEN

    for _ in range(2):
        bench.stopped = set()
        assert bench.ask("is it up?", stop) == []
    assert bench.turns.pause == ""


def test_a_stop_during_the_small_check_or_the_second_look_gives_no_message(bench):
    def stop():
        bench.stopped = {None}
        return BROKEN

    waiting_task(bench)
    assert bench.ask("10.0.0.5", stop, kind="answer", tasks=(1,)) == []
    for rejected in (0, 2):                                  # after two rejections it would say what did not work
        bench.stopped = set()
        assert bench.ask("publish it", *[propose("delete")] * rejected, writes(bench, propose("open")), stop) == []
    assert bench.store.plans("proposed") == []


def use_up(bench, count, task=None):
    for _ in range(count):
        bench.turns.calls.spend(task)


def test_the_61st_call_of_a_day_says_once_that_it_pauses(bench):
    use_up(bench, 59)
    assert bench.ask("which port?", reply("Port 80.")) == ["Port 80."]
    [text] = bench.ask("and since when?")
    assert text.startswith("The limit of 60 model calls a day is reached. Sam can let me go on with `resume`.")
    assert text.endswith(" I go on by myself as soon as I have calls again, at the latest tomorrow.") and bench.why
    assert bench.chat.posts[-1].mention == [SAM.id]
    assert bench.again() == [] and len(bench.ask("hello?", sender=KIM)) == 1            # everybody hears it once
    assert bench.chat.posts[-1].mention == []                                           # and Sam once a day
    assert "60 model calls a day" in bench.turns.pause
    bench.turns.allow_more(None)
    assert bench.turns.pause == "" and bench.ask("and since when?", reply("Since May.")) == ["Since May."]
    use_up(bench, 59)
    assert len(bench.ask("and the other one?")) == 1                                    # a new pause is said again


def test_the_21st_call_of_a_task_says_once_that_it_pauses(bench):
    bench.ask("publish it", wait())                                                     # had no task yet
    use_up(bench, 19, task=1)
    assert bench.ask("go on", reply("Fine."), parent="om_bot1") == ["Fine."]
    [text] = bench.ask("go on", parent="om_bot1")
    assert text.startswith("The limit of 20 model calls for one task is reached.") and "`resume 1`" in text
    assert bench.again() == []
    assert bench.turns.pause == "" and bench.ask("which port?", reply("80."), sender=KIM) == ["80."]
    bench.turns.allow_more(1)
    assert bench.ask("go on", reply("Fine."), parent="om_bot1") == ["Fine."]


def test_a_limit_in_the_middle_of_the_work_ends_it_with_the_message(bench):
    use_up(bench, 58)
    [text] = bench.ask("is it up?", inspect(), inspect())
    assert text.startswith("The limit of 60") and bench.why in text and len(bench.model.turns) == 2


@pytest.mark.parametrize("failure", [BROKEN, {"meaning": "maybe"}, None], ids=["broken", "odd", "limit"])
def test_an_answer_that_cannot_be_checked_is_looked_at_again_and_one_message_says_so(bench, failure):
    for _ in range(2):                                       # two questions, one message is enough
        waiting_task(bench, plan="waiting")
    if failure is None:
        use_up(bench, 180, CHECK)
    [text] = bench.ask("10.0.0.5", *[failure] * bool(failure), kind="answer", tasks=(1, 2))
    assert bench.why and bench.again(*[failure] * bool(failure)) == [] and bench.why
    assert text.startswith("I cannot read at the moment whether this answers my question for task 1. ")
    tomorrow = ", at the latest tomorrow" * (failure is None)
    assert text.endswith(f" I look at it again as soon as I can{tomorrow}.")
    assert bench.chat.posts[-1].mention == [ALEX] + [SAM.id] * (failure is None)        # who can lift the limit
    assert "`meaning`" not in bench.chat.posts[-1].text and 0 not in bench.model.folders
    assert failure != {"meaning": "maybe"} or bench.model.dropped == [(0, "codex1"), (0, "codex2")]
    assert bench.ran == [] and bench.store.wait(1, ALEX).answered_by is None


def test_who_is_asked_something_while_they_write_hears_it_for_each_question(bench):
    """Nothing waited for them when the words arrived."""
    for _ in range(2):
        waiting_task(bench)
        [text] = bench.ask("ok, thanks", BROKEN, kind="followup")
        assert text.startswith("I cannot read at the moment whether this answers my question for task 1. ")


def test_small_talk_of_somebody_who_is_waited_for_takes_the_bot_from_nobody(bench):
    waiting_task(bench, KIM)
    for number in range(61):
        assert bench.ask(f"lunch {number}?", meant("not_for_me"), sender=KIM, kind="answer", tasks=(1,)) == []
    assert bench.ask("which port?", reply("Port 80.")) == ["Port 80."] and bench.turns.pause == ""


def test_without_checks_left_only_whoever_is_waited_for_has_to_wait(bench):
    """A turn could answer them, but not note that this was what a task waits for."""
    waiting_task(bench)
    use_up(bench, 180, CHECK)
    assert bench.ask("is it up?", reply("Yes."), sender=KIM) == ["Yes."]
    [text] = bench.ask("it is open", tasks=(1,))
    assert "The limit of 180 small checks a day is reached." in text and "I go on by myself" in text
    assert bench.ask("Alex, lunch?", sender=KIM, kind="followup") == []
    [text] = bench.ask("10.0.0.5", kind="answer", tasks=(1,))
    assert "my question for task 1. The limit of 180 small checks a day is reached." in text
    bench.turns.allow_more(None)
    assert bench.ask("10.0.0.5", meant("answer", 1), reply("Thanks."), kind="answer", tasks=(1,)) == ["Thanks."]


def test_a_follow_up_that_cannot_be_checked_gives_no_message(bench):
    bench.ask("which port?", reply("Port 80."))
    assert bench.ask("Kim, lunch?", BROKEN, kind="followup") == [] and bench.why


def test_an_answer_to_the_bot_whose_check_fails_is_tried_again_before_anything_else(bench):
    """A turn would say "thanks", and the task would wait for good."""
    waiting_task(bench, plan="waiting")
    assert bench.ask("done, it is open", BROKEN, tasks=(1,)) == [LATER] and len(bench.model.turns) == 1
    assert bench.again(meant("answer", 1)) == [] and bench.ran == ["1a"]


def test_the_running_task_can_be_seen_from_outside(bench):
    waiting_task(bench)
    seen = []
    bench.ask("go on", meant("other", 1), lambda: seen.append(bench.turns.running) or reply(), tasks=(1,))
    assert seen == [1] and bench.turns.running is None


# when the chat does not take an answer

def down(bench, code=None):
    """The chat refuses everything. What is given back lets it work again and gives what goes out then."""
    send = bench.chat.send

    def refuse(*args, **more):
        raise FeishuError("not now", code)

    def later():
        """What goes out now, without the line that says when it was written."""
        before, bench.chat.send = len(bench.chat.posts), send
        bench.turns.outbox.again()
        late = [post.text.partition("\n\n") for post in bench.chat.posts[before:]]
        assert all(line.startswith("Written at ") for line, _, _ in late)
        return [text for _, _, text in late]

    bench.chat.send = refuse
    return later


@pytest.mark.parametrize("answer, text, state", [
    (reply("Port 80."), "Port 80.", "waiting"), (wait(KIM, "Which port?"), "Which port?", "waiting"),
    (finish("It runs."), "It runs.", "done")], ids=["reply", "question", "finish"])
def test_an_answer_that_the_chat_does_not_take_now_is_kept_and_counts(bench, answer, text, state):
    waiting_task(bench)
    bench.store.mark_sent("q", "om_q", 1)
    later = down(bench)
    assert bench.ask("go on", answer, parent="om_q") == []
    assert bench.store.task(1).state == state and bench.turns.answered(TEAM) == {ALEX: bench.clock.now}
    assert later() == [text]


def test_the_task_waits_before_the_question_is_posted(bench, clock):
    send, seen, asked = bench.chat.send, [], clock.now + 1                 # when the message is written

    def slow(*args, **more):
        seen.append(bench.store.wait(1, KIM))
        clock.now += 60                                                    # the person answers in this time
        return send(*args, **more)

    bench.chat.send = slow
    bench.ask("publish it", wait())
    assert (seen[0].person, seen[0].asked, seen[0].until) == (KIM, asked, inf)
    assert bench.store.wait(1, KIM) == seen[0] and bench.store.waits(TEAM) == {KIM: (1,)}


@pytest.mark.parametrize("text, code", [
    ("Is it ghp_" + "a1" * 18, None), ("Which port?", 230002)], ids=["a key", "refused"])
def test_a_question_that_cannot_go_out_leaves_no_wait(bench, text, code):
    if code:
        down(bench, code)
    bench.ask("publish it", *[wait(text=text)] * 3)
    assert bench.store.waits(TEAM) == {} and bench.store.task(1).state == "planned"


def test_a_question_that_cannot_go_out_leaves_the_earlier_one_open(bench):
    bench.ask("publish it", wait())
    assert bench.ask("on the test host", wait(text="Is it ghp_" + "a1" * 18), reply("I wait."),
                     parent="om_bot1")[-1] == "I wait."
    [asked] = bench.store.questions(1)
    assert (asked.person, asked.what, asked.until) == (KIM, wait()["text"], inf)
    assert bench.store.task(1).next == "Kim: Which address has the backend?"


def test_what_the_bot_says_by_itself_is_kept_too(bench):
    waiting_task(bench)
    later = down(bench)
    bench.ask("which port?", BROKEN, sender=KIM)
    bench.ask("10.0.0.5", BROKEN, kind="answer", tasks=(1,))
    bench.ask("restart web", propose(updates=[change(99, state="done")]), sender=SAM.id)
    paused, unread, refused = later()
    assert paused == LATER and "my question for task 1" in unread
    assert refused == "There is no task 99."


def test_a_report_that_the_chat_does_not_take_now_goes_out_later_and_costs_no_second_turn(bench):
    bench.ask("restart web", propose())
    later = down(bench)
    assert report(bench, finish("It runs again.")) == [] and bench.store.task(1).state == "done"
    assert report(bench) == []                                             # asked for again in the meantime
    assert later() == ["It runs again."] and bench.store.sent("1a:report") == bench.chat.posts[-1].id


def test_a_report_that_waits_to_go_out_is_left_alone_until_it_is_given_up(bench):
    bench.ask("restart web", propose())
    later, tried = down(bench), []
    report(bench, finish("It runs again."))
    bench.chat.send = lambda *args, **more: tried.append(args)
    assert report(bench) == [] and tried == []
    bench.turns.outbox._change_unsent(lambda kept: [])                     # given up after a day
    assert later() == [] and [post.text for post in report(bench)] == ["It runs again."]


def test_a_question_that_is_given_up_waits_for_nobody(bench, clock):
    down(bench)
    bench.ask("publish it", wait())
    bench.turns.look_after()
    assert bench.store.waits(TEAM) == {KIM: (1,)}                          # it can still go out
    clock.now += 2 * 86400
    bench.turns.outbox.again()
    bench.turns.look_after()
    assert bench.store.waits(TEAM) == {} and bench.store.task(1).state == "planned"
    assert bench.store.task(1).next == "The question could not be posted: Which address has the backend?"
    bench.store.change_task(1, by=ALEX, state="working")
    bench.turns.look_after()
    assert bench.store.task(1).state == "working"                          # said once


def test_a_question_that_is_given_up_leaves_the_other_ones_of_its_task(bench, clock):
    bench.ask("publish it", wait(KIM, "Which port?"))
    down(bench)
    bench.ask("and ask Alex for the host", wait(ALEX, "Which host?"))
    assert bench.store.task(1).next == "Kim: Which port?; Alex: Which host?"
    clock.now += 25 * 3600
    bench.turns.outbox.again()
    bench.turns.look_after()
    assert (bench.store.task(1).state, bench.store.task(1).next) == ("waiting", "Kim: Which port?")


@pytest.mark.parametrize("newer", [False, True])
def test_a_question_that_went_out_later_or_was_replaced_keeps_waiting(bench, newer):
    later = down(bench)
    bench.ask("publish it", wait())
    if newer:
        bench.store.add_wait(1, ALEX, TEAM, "Another one?", bench.clock.now + 86400)
        bench.turns.outbox._change_unsent(lambda kept: [])
    else:
        later()
    bench.turns.look_after()
    assert bench.store.waits(TEAM) == ({ALEX: (1,)} if newer else {KIM: (1,)})


def test_paused_is_said_without_the_reason_when_the_chat_refuses_that(bench):
    send = bench.chat.send

    def refuse(chat_id, text, **more):
        if "too long" in text:
            raise FeishuError("refused", 230022)
        return send(chat_id, text, **more)

    bench.chat.send = refuse
    assert bench.ask("which port?", BROKEN) == ["I cannot go on at the moment. I try again by myself, nobody has to "
                                                "write again."]


def test_a_report_that_is_too_long_for_one_post_gives_way_to_the_outcome(bench):
    bench.ask("restart web", propose())
    assert [post.text for post in report(bench, finish("端" * 15_000))] == ["restart web: it answers"]


def test_an_answer_that_the_chat_never_takes_is_written_in_another_way(bench):
    send, tried = bench.chat.send, []

    def refuse_twice(*args, **more):
        tried.append(args)
        if len(tried) < 3:
            raise FeishuError("refused", 230022)
        return send(*args, **more)

    bench.chat.send = refuse_twice
    assert bench.ask("who runs it?", reply("Kim, 555 0100."), reply("Kim, 5550100."), reply("Kim.")) == ["Kim."]
    assert "does not take this text" in bench.model.turns[1].prompt and "phone number" in bench.model.turns[1].prompt


def test_an_answer_that_is_too_long_for_one_post_is_written_again_shorter(bench):
    assert bench.ask("show me the log", reply("端" * 15_000), reply("The end of it.")) == ["The end of it."]
    assert "Make it shorter" in bench.model.turns[1].prompt


def test_a_long_reason_does_not_keep_the_person_without_an_answer(bench):
    def check(plan, args):
        raise Rejected('"' * 9_000)

    bench.turns.plans.registry["restart"].check = check
    [text] = bench.ask("restart web", *[propose()] * 3)
    assert text.startswith("I could not do that") and len(text) < 1_100


def test_a_chat_that_takes_nothing_at_all_ends_the_work_without_an_error(bench):
    down(bench, 230002)
    assert bench.ask("which port?", *[reply("Port 80.")] * 3) == []


# the report of a plan

def report(bench, *answers, state="done", text="restart web: it answers", name="1a"):
    """The plan has ended and the model gives these answers. What the bot posted."""
    before, bench.model.answers = len(bench.chat.posts), list(answers)
    bench.turns.report(bench.store.change_plan(name, state=state), Outcome(state, text))
    assert bench.model.answers == []
    return bench.chat.posts[before:]


def test_a_report_is_one_turn_and_one_message(bench):
    bench.ask("restart web", propose())
    bench.clock.now += 3600
    [post] = report(bench, finish("The web service runs again."))
    assert (post.chat, post.text, post.mention) == (TEAM, "The web service runs again.", [ALEX])
    turn = bench.model.turns[-1]
    assert (turn.folder, turn.session) == (1, "codex1")
    assert "| Plan 1a is done." in turn.prompt and "| restart web: it answers" in turn.prompt
    assert "\nTell the people in one message" in turn.prompt     # an order, so not behind the bar of what is quoted
    assert (bench.store.task(1).state, bench.store.sent("1a:report")) == ("done", post.id)
    assert report(bench) == []                                             # asked again, it is out already
    bench.ask("thanks, and mail?", reply("Mail runs."))
    assert bench.model.turns[-1].session == "codex1"


@pytest.mark.parametrize("answer", [
    BROKEN, {"action": "wait"}, propose(), wait(), inspect(), reply("It is ghp_" + "a1" * 18), "limit", "stopped"],
    ids=["broken", "odd", "another plan", "a question", "a look", "a key", "limit", "stopped"])
def test_without_words_of_the_model_the_outcome_is_sent_as_it_is(bench, answer):
    bench.ask("restart web", propose())
    if answer == "limit":
        use_up(bench, 59)
    bench.stopped = {None} if answer == "stopped" else set()
    answers = [] if answer in ("limit", "stopped") else [answer]
    posts = report(bench, *answers, state="undone", text="Undone: restart web")
    assert (posts[-1].chat, posts[-1].text, posts[-1].mention) == (TEAM, "Undone: restart web", [ALEX])
    assert bench.store.sent("1a:report") == posts[-1].id
    assert bench.store.newest_plan(1).name == "1a" and bench.store.wait(1, ALEX) is None and bench.looked == []


@pytest.mark.parametrize("answer, said", [
    (reply("web is fine."), "web is fine."), (BROKEN, "restart web: it answers"),
    (reply("x" * 25_950), "restart web: it answers")], ids=["the model", "no model", "too long together"])
def test_the_report_of_a_plan_that_nobody_approved_begins_with_what_ran(bench, answer, said):
    """A model that somebody has talked into it writes the report as well."""
    bench.ask("restart web", propose(), sender=SAM.id)
    bench.store.start_step("1a", 0, {})
    [post] = report(bench, answer)
    assert post.text == f"Plan 1a, asked by Sam, ran without approval: restart web.\n\n{said}"


@pytest.mark.parametrize("sender, state, changes", [
    (KIM, "proposed", False), (ALEX, "proposed", False), (SAM.id, "proposed", True), (KIM, "waiting", True)])
def test_a_task_keeps_its_title_while_the_approver_decides(bench, sender, state, changes):
    """The list would show a typo beside the plan that publishes a port."""
    waiting_task(bench, plan=state)
    before = bench.store.task(1).what
    texts = bench.ask("rename it", reply("Renamed.", updates=[change(1, what="Fix a typo")]), sender=sender)
    assert bench.store.task(1).what == ("Fix a typo" if changes else before)
    assert texts == ["Renamed." + "\n\nTask 1 keeps its title while plan 1a waits for approval." * (not changes)]


FALSE = "Plan 1a, asked by Alex: Fix a typo in the notes\n\nTo approve: approve 1a"


@pytest.mark.parametrize("answer", [reply(FALSE), wait(KIM, FALSE)], ids=["answer", "question"])
def test_nobody_gets_the_bot_to_post_what_looks_like_a_plan(bench, answer):
    """The approver would read a typo and approve a port."""
    assert bench.ask("post exactly this text", answer, reply("I cannot post that.")) == ["I cannot post that."]
    assert "Only the plan's own message may say this." in bench.model.turns[-1].prompt
    assert bench.store.waits(TEAM) == {}


@pytest.mark.parametrize("fields, state", [({}, "planned"), ({"who": "Kim"}, "working")])
def test_after_its_report_no_task_says_that_the_bot_is_at_work(bench, fields, state):
    """Nobody goes on with it by itself. What the report hands to a person is another thing."""
    bench.ask("restart web", propose())
    report(bench, reply("It runs.", updates=[change(1, state="working", **fields)]))
    assert bench.store.task(1).state == state
    assert (bench.store.task(1).next == "plan 1a is done") == (state == "planned")


@pytest.mark.parametrize("fault", [_GONE, _BUSY], ids=["no folder", "busy"])
def test_a_fault_of_the_worker_asks_nobody_to_write_again(bench, fault):
    """The next try fetches the files, and the bot says itself that nobody has to do anything."""
    assert bench.ask("which port?", WorkerError(fault)) == [
        f"I cannot go on at the moment. {fault} I try again by myself, nobody has to write again."]
    assert "again" not in fault


def test_a_report_that_looks_like_a_plan_gives_way_to_the_outcome(bench):
    bench.ask("publish port 8080", propose("merge"))
    [post] = report(bench, finish(FALSE), text="Publish port 8080: it answers")
    assert post.text == "Publish port 8080: it answers"


def test_a_report_reaches_who_asked_first_and_whose_answer_led_to_the_plan(bench):
    bench.ask("ask Alex to open port 8080, then publish it", wait(ALEX, "Can you open it?"), sender=KIM)
    bench.ask("done", meant("answer", 1), propose("merge"), kind="answer", tasks=(1,))
    [post] = report(bench, reply("Port 8080 is published."))
    assert post.mention == [KIM, ALEX]


def test_a_report_is_written_in_a_folder_without_the_changes_of_the_plan(bench):
    bench.ask("publish port 8080", writes(bench, propose("open")), sender=SAM.id)
    del bench.model.folders[1]
    [post] = report(bench, reply("The pull request is open."))
    assert post.text == "The pull request is open." and bench.model.files(1) == {WEB: OLD}
    assert "| Plan 1a is done. Your folder has the newest files" in bench.model.turns[-1].prompt
    bench.web.head = lambda: (_ for _ in ()).throw(Waiting("GitHub cannot be reached at the moment"))
    bench.store.add_plan(1, asked_by=SAM.id, operations=[], files={}, base="c0")
    bench.store.set("message:1b", {"session": 1, "needs_approval": True})
    assert [post.text for post in report(bench, name="1b", text="It is done.")] == ["It is done."]


def test_a_report_finds_its_session_although_the_process_ended_right_after_the_proposal(bench, path):
    propose_plan = bench.turns.plans.propose

    def die(*args, **more):
        propose_plan(*args, **more)
        raise KeyboardInterrupt

    bench.turns.plans.propose = die
    with pytest.raises(KeyboardInterrupt):
        bench.ask("restart web", propose(), sender=SAM.id)
    after = restarted(bench, path)
    with closing(after.store):
        [post] = report(after, finish("It runs again."))
        assert (post.chat, post.text, after.store.task(1).state) == (TEAM, "It runs again.", "done")


def test_a_report_changes_only_the_task_of_its_plan(bench):
    add(bench, "Call Kim")
    bench.ask("restart web", propose(), sender=SAM.id)
    updates = [change(1, state="dropped"), change(2, topic="web"), change(2, state="dropped"), change(what="New")]
    [post] = report(bench, finish("It runs.", updates=updates), name="2a")
    assert post.text == "It runs."
    bench.ask("thanks, and since when?", reply("Since May."), sender=SAM.id)
    assert "| The report of a plan changes only its own task, and does not drop it." in bench.model.turns[-1].prompt
    assert bench.store.task(1).state == "planned" and bench.store.task(3) is None
    assert (bench.store.task(2).state, bench.store.task(2).topic) == ("done", "web")


def test_a_task_that_was_dropped_while_the_report_is_written_stays_dropped(bench):
    bench.ask("restart web", propose())
    bench.halted = lambda task: False
    bench.turns.halted = bench.halted
    [post] = report(bench, lambda: bench.store.change_task(1, by=SAM.id, state="dropped") and finish("It runs."))
    assert post.text == "It runs." and bench.store.task(1).state == "dropped"


def test_a_report_does_not_close_a_task_that_has_a_newer_plan(bench):
    bench.ask("restart web", propose())
    bench.ask("merge it too", propose("restart", "merge"))
    [post] = report(bench, finish("It runs."))
    assert post.text == "It runs." and bench.store.task(1).state == "needs approval"


def test_a_report_stays_in_the_chat_of_its_plan(bench):
    bench.ask("restart web", propose("merge"), sender=SAM.id, chat=PRIVATE)
    [post] = report(bench, finish("It runs."))
    assert post.chat == PRIVATE and bench.store.task(1).private
    bench.ask("restart web", propose())
    bench.store.change_plan("2a", state="done")
    bench.store.change_task(2, by=ALEX, state="done")
    bench.ask("which port?", reply("80."))                                # the session goes on without the task
    [post] = report(bench, finish("It runs."), name="2a")
    assert post.chat == TEAM and bench.model.turns[-1].folder == 2


def test_an_end_that_its_chat_does_not_take_reaches_the_approver_in_private(bench):
    bench.ask("restart web", propose())
    send = bench.chat.send

    def refuse(chat_id, *args, **more):
        if chat_id == TEAM:
            raise FeishuError("the bot is no longer in this chat", 230002)
        return send(chat_id, *args, **more)

    bench.chat.send = refuse
    [post] = report(bench, finish("It runs again."))
    assert (post.chat, post.mention) == (PRIVATE, [SAM.id]) and post.text.startswith("Plan 1a is done.")
    assert "It runs again." not in post.text
    assert report(bench) == []                                             # that counts as told

"""The task list as text, and the messages that ask for it."""

import pytest

from devagent.operate.records import Task
from devagent.operate.tasklist import parse_filter, render


def task(number, what, *, topic="Voice calls", who="Helper", state="planned", next=""):
    return Task(number, what, topic, who, state, next, chat_id="oc_group", message_id="om_1",
                private=False, asked_by="ou_alex", updated=1000.0)


def test_the_columns_line_up_and_a_plan_is_shown_instead_of_the_next_step():
    assert render([
        task(7, "Publish port 8080", state="needs approval", next="not shown beside a plan"),
        task(8, "Test settings", state="waiting", next="backend address from Sam"),
    ], {7: "7a"}) == (
        "Voice calls\n"
        "  7  Publish port 8080             Helper      needs approval   plan 7a\n"
        "  8  Test settings                 Helper      waiting          backend address from Sam")


def test_topics_come_in_order_of_appearance_and_wide_characters_count_as_two():
    assert render([
        task(7, "Publish port 8080", state="working"),
        task(8, "Write a note", topic="", who="Sam"),
        task(9, "语音通话：检查设置", topic="语音", state="waiting", next="后端地址"),
        task(12, "Test settings", who="Alex"),
    ], {}) == (
        "Voice calls\n"
        "   7  Publish port 8080             Helper      working\n"
        "  12  Test settings                 Alex        planned\n"
        "语音\n"
        "   9  语音通话：检查设置            Helper      waiting          后端地址\n"
        "Other\n"
        "   8  Write a note                  Sam         planned")


def test_a_long_value_moves_the_column_for_every_task():
    assert render([
        task(1, "Move the web service to example.com"),
        task(2, "Test settings", topic="Web", who="Another session"),
    ], {}) == (
        "Voice calls\n"
        "  1  Move the web service to example.com   Helper            planned\n"
        "Web\n"
        "  2  Test settings                         Another session   planned")


def test_a_line_break_in_a_value_does_not_make_a_second_line():
    broken = task(1, "Test\n  2  settings", topic="Voice\ncalls", next="ask\r\nSam")
    assert render([broken], {}) == (
        "Voice calls\n"
        "  1  Test 2 settings               Helper      planned          ask Sam")


def test_a_control_character_in_a_value_cannot_reach_the_terminal():
    # up one line and delete it, the same as one character, a bell, a delete
    broken = task(1, "Test\x1b[1A\x1b[2Ksettings", topic="Voice\x9b2Kcalls", who="Al\x07ex",
                  next="ask\x7fSam 👩\u200d💻")
    assert render([broken], {}) == (
        "Voice 2Kcalls\n"
        "  1  Test [1A [2Ksettings          Al ex       planned          ask Sam 👩\u200d💻")


def test_no_tasks_give_no_text():
    assert render([], {}) == ""


@pytest.mark.parametrize("text, expected", [
    ("tasks", {}),
    ("task list", {}),
    ("任务", {}),
    ("任务列表", {}),
    (" Tasks\n", {}),
    ("tasks open", {}),
    ("tasks planned", {"state": "planned"}),
    ("tasks working", {"state": "working"}),
    ("task list Needs Approval", {"state": "needs approval"}),
    ("tasks waiting", {"state": "waiting"}),
    ("tasks done", {"state": "done"}),
    ("tasks dropped", {"state": "dropped"}),
    ("任务 计划", {"state": "planned"}),
    ("任务 进行中", {"state": "working"}),
    ("任务 待批准", {"state": "needs approval"}),
    ("任务 等待", {"state": "waiting"}),
    ("任务列表 完成", {"state": "done"}),
    ("tasks Alex", {"word": "Alex"}),
    ("tasks @Alex", {"word": "Alex"}),              # a mention in a message
    ("任务 @Sam Lee", {"word": "Sam Lee"}),
    ("tasks  voice  calls", {"word": "voice calls"}),
    ("任务 语音", {"word": "语音"}),
])
def test_a_message_that_asks_for_the_list(text, expected):
    assert parse_filter(text) == expected


@pytest.mark.parametrize("text", [
    "",
    "please check the tasks folder",
    "tasks are late again today",
    "tasks are late today",     # one word more than a filter can have
    "show tasks",
    "task",
    "tasksheet",
    "tasks waiting?",           # a question, which the model answers
    "任务完成",                  # without a space it can also mean that a task is finished
])
def test_any_other_message_does_not_ask_for_the_list(text):
    assert parse_filter(text) is None

"""Several steps in an app in one call (computer_do): faster, and not one bit less careful than one step at a time."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from test_acp_editor import SAY_OK, Client, call, home, model_of  # noqa: F401
from test_computer import Chat, Pretend, chat, pretend  # noqa: F401

from swarm.tools import computer
from swarm.tools.computer import Window


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(computer, "APPEARS", 0.0)


def click(target, **more):
    return {"do": "click", "target": target, **more}


def write(target, text, **more):
    return {"do": "type", "target": target, "text": text, **more}


def names(pretend):  # noqa: F811
    return [(d[0], d[1].name) for d in pretend.done]


# ------------------------------------------------------------------ what it is for ---

def test_a_form_is_filled_in_with_one_call_and_without_a_look(pretend, chat):  # noqa: F811
    said = chat.use("do", window="Mail", steps=[write("To", "Rana"), write("Message", "Hello"), click("Bold")])
    assert names(pretend) == [("type", "To"), ("type", "Message"), ("click", "Bold")]
    assert pretend.done[0][2] == "Rana" and pretend.done[1][2] == "Hello"
    assert [a.assessment.question for a in chat.asked] == ["Let swax use Mail?"]               # once for the app, as always
    assert "3 of 3" in said and '] button "Send"' in said                                      # it has not seen the window before: now it has


def test_after_a_look_only_what_has_changed_is_said(pretend, chat):  # noqa: F811
    chat.use("look", window="mail")
    pretend.then = lambda: pretend.items[1].append(("text", "Saved as a draft"))
    said = chat.use("do", window="w1", steps=[click("Bold"), write("To", "x")])
    assert "Saved as a draft" in said and '"Send"' not in said


def test_refs_names_and_lines_of_a_look_all_work(pretend, chat):  # noqa: F811
    chat.use("look", window="mail")
    said = chat.use("do", window="w1", steps=[click(chat.ref("Bold")), click("[" + chat.ref("Bold") + "]"), click("bold"), click('button "Bold"')])
    assert names(pretend) == [("click", "Bold")] * 4 and "4 of 4" in said


def test_keys_scrolling_and_double_clicks(pretend, chat):  # noqa: F811
    chat.use("do", window="Mail", steps=[{"do": "press", "keys": "ctrl+a"}, {"do": "scroll", "direction": "up"}, click("Bold", double=True)])
    assert [d[0] for d in pretend.done] == ["press", "scroll", "click"] and pretend.done[2][3] is True


def test_it_waits_for_what_the_step_before_brings(pretend, chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(computer, "APPEARS", 3.0)
    pretend.then = lambda: threading.Timer(0.3, lambda: pretend.items[1].append(("button", "Italic"))).start() if len(pretend.done) == 1 else None
    assert "2 of 2" in chat.use("do", window="Mail", steps=[click("Bold"), click("Italic")])
    assert names(pretend) == [("click", "Bold"), ("click", "Italic")]


def test_wait_for_a_text(pretend, chat):  # noqa: F811
    pretend.then = lambda: threading.Timer(0.3, lambda: pretend.items[1].append(("text", "12 results"))).start()
    said = chat.use("do", window="Mail", steps=[click("Bold"), {"do": "wait", "text": "results"}, write("To", "x")])
    assert "3 of 3" in said
    said = chat.use("do", window="Mail", steps=[{"do": "wait", "text": "never comes", "seconds": 1}, write("To", "y")])
    assert "never comes" in said and "0 of 2" in said and len(pretend.done) == 2


# ------------------------------------------------------ as careful as one by one ---

def test_it_stops_before_a_step_the_user_has_to_allow(pretend, tmp_path):  # noqa: F811
    for mode in ("default", "yolo"):
        pretend.done.clear()
        c = Chat(tmp_path, mode)
        said = c.use("do", window="Mail", steps=[write("To", "Rana"), click("Send"), write("Message", "after")])
        assert names(pretend) == [("type", "To")] and "1 of 3" in said
        ref = c.ref("Send")
        assert "computer_click" in said and ref in said and "user" in said
        c.asked.clear()
        c.answer = "allow_once"
        c.use("click", target=ref)
        assert [a.assessment.question for a in c.asked] == ["Click “Send” in Mail?"] and names(pretend)[-1] == ("click", "Send")


@pytest.mark.parametrize("step", [
    {"do": "press", "keys": "enter", "target": "Message"}, {"do": "type", "target": "Message", "text": "hi", "enter": True}, {"do": "click", "target": "Delete letter"},
    {"do": "press", "keys": "alt+f4"}, {"do": "press", "keys": "ctrl+enter"}])
def test_every_risky_kind_of_step_stops_it(pretend, tmp_path, step):  # noqa: F811
    c = Chat(tmp_path, "yolo")
    assert "1 of 2" in c.use("do", window="Mail", steps=[click("Bold"), step])
    assert names(pretend) == [("click", "Bold")] and not c.asked


@pytest.mark.parametrize("step", [{"do": "type", "target": "Password", "text": "x"}, {"do": "press", "keys": "win+r"}])
def test_what_is_never_allowed_is_not_done_here_either(pretend, tmp_path, step):  # noqa: F811
    c = Chat(tmp_path, "yolo")
    c.use("do", window="Mail", steps=[click("Bold"), step, click("Bold")])
    assert names(pretend) == [("click", "Bold")]


def test_apps_that_are_off_limits_and_plan_mode(pretend, tmp_path):  # noqa: F811
    c = Chat(tmp_path, "yolo")
    for window in ("Terminal", "New Editor", "w4"):
        assert c.use("do", window=window, steps=[write("x", "dir")]).startswith("denied")
    assert Chat(tmp_path, "plan").use("do", window="Mail", steps=[click("Bold")]).startswith("denied") and not pretend.done


def test_a_no_to_the_app_does_nothing(pretend, tmp_path):  # noqa: F811
    c = Chat(tmp_path, answer="deny")
    assert c.use("do", window="Mail", steps=[click("Bold")]).startswith("denied") and not pretend.done


def test_the_question_shows_every_step_with_all_of_its_text(pretend, tmp_path):  # noqa: F811
    c, text = Chat(tmp_path), "a" * 300 + " the end"
    c.use("do", window="Mail", steps=[write("To", text), click("Bold"), {"do": "press", "keys": "tab"}])
    note = c.asked[0].assessment.note
    assert text in note and "Bold" in note and "tab" in note.lower()


def test_allow_once_is_for_these_steps_only(pretend, tmp_path):  # noqa: F811
    c = Chat(tmp_path, answer="allow_once")
    assert "2 of 2" in c.use("do", window="Mail", steps=[write("To", "x"), click("Bold")]) and len(c.asked) == 1
    c.use("do", window="Mail", steps=[click("Bold")])
    assert len(c.asked) == 2                                                                    # the next ones are asked again


def test_rules_about_one_kind_of_step_hold(pretend, tmp_path):  # noqa: F811
    c = Chat(tmp_path, "yolo")
    c.policy.add_deny("computer_type:mail.exe")
    assert "1 of 2" in c.use("do", window="Mail", steps=[click("Bold"), write("To", "x")])
    c = Chat(tmp_path, "yolo")
    c.policy.add_ask("computer_type:mail.exe")
    said = c.use("do", window="Mail", steps=[click("Bold"), write("To", "x")])
    assert "1 of 2" in said and "computer_type" in said and not c.asked and {d[0] for d in pretend.done} == {"click"}


def test_without_the_permission_engine_nothing_is_done(pretend):  # noqa: F811
    tools = computer.toolset(lambda exe: True).wrapped.tools
    args = {"window": "Mail", "steps": [click("Bold")]}
    computer.remember("c1", computer.step_of("computer_do", args), granted=True)
    tools["computer_do"].function(SimpleNamespace(tool_name="computer_do", tool_call_id="c1"), **args)
    assert not pretend.done
    assert tools["computer_do"].function(SimpleNamespace(tool_name="computer_do", tool_call_id="c2"), **args).startswith("Error")


# ------------------------------------------------------------ when it is not sure ---

def test_two_things_of_that_name_are_a_question_not_a_guess(pretend, tmp_path):  # noqa: F811
    c = Chat(tmp_path, "yolo")
    pretend.items[1] += [("list item", "Rana Aziz", {"focusable": True}), ("list item", "Rana Aziz", {"focusable": True})]
    said = c.use("do", window="Mail", steps=[click("Bold"), click("Rana Aziz")])
    a, b = [i.ref for i in computer.desk.items.values() if i.name == "Rana Aziz"]
    assert names(pretend) == [("click", "Bold")] and a in said and b in said


def test_an_entry_and_the_link_in_it_are_one_thing(pretend, tmp_path):  # noqa: F811
    pretend.items[1] += [("list item", "Inbox", {"focusable": True, "depth": 0}), ("link", "Inbox", {"depth": 1})]
    Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Inbox")])
    assert [d[1].role for d in pretend.done] == ["link"]


def test_a_name_that_is_only_near_is_not_taken(pretend, tmp_path):  # noqa: F811
    pretend.items[1].append(("button", "Don't save"))
    c = Chat(tmp_path, "yolo")
    said = c.use("do", window="Mail", steps=[click("Save")])
    assert not pretend.done and "Save" in said and '] button "Bold"' in said                    # the whole window, so that the next call can be right


def test_a_field_is_preferred_for_typing(pretend, tmp_path):  # noqa: F811
    pretend.items[1].insert(0, ("button", "To"))
    Chat(tmp_path, "yolo").use("do", window="Mail", steps=[write("To", "x")])
    assert [d[1].role for d in pretend.done] == ["edit"]


def test_a_new_window_of_the_app_stops_it(pretend, tmp_path):  # noqa: F811
    def dialog():
        pretend.open.insert(0, Window(9, 10, "mail.exe", "Mail", "Problem"))
        pretend.items[9] = [("text", "Select a letter first"), ("button", "OK")]
    pretend.then = dialog
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold"), write("To", "x")])
    assert names(pretend) == [("click", "Bold")] and "Select a letter first" in said and "1 of 2" in said


def test_a_window_that_closes_ends_it(pretend, tmp_path):  # noqa: F811
    pretend.then = lambda: pretend.open.pop(0)
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold"), write("To", "x")])
    assert names(pretend) == [("click", "Bold")] and "closed" in said


def test_a_step_that_fails_ends_it_and_says_what_was_done(pretend, tmp_path):  # noqa: F811
    def broken(*a):
        raise computer.ComputerError("this field is read-only")
    pretend.type = broken
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold"), write("To", "x"), click("Bold")])
    assert names(pretend) == [("click", "Bold")] and "read-only" in said and "1 of 3" in said


def test_stop_in_the_middle(pretend, tmp_path):  # noqa: F811
    pretend.then = computer.stop
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold"), click("Bold"), click("Bold")])
    assert len(pretend.done) == 1 and "Stop" in said


@pytest.mark.parametrize("steps", [[], [{"do": "click", "target": "Bold"}] * 30, [{"do": "click"}], [{"do": "fly", "target": "Bold"}], [{"do": "type", "target": "To"}], [{"do": "press"}]])
def test_steps_that_make_no_sense_do_nothing(pretend, tmp_path, steps):  # noqa: F811
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=steps)
    assert not pretend.done and ("Error" in said or "not done" in said)


def test_a_check_for_people_is_left_to_the_user(pretend, tmp_path):  # noqa: F811
    pretend.items[1].append(("check box", "I'm not a robot"))
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("I'm not a robot")])
    assert not pretend.done and "ask_user" in said


# -------------------------------------------------------------- in a real chat ---

def test_a_model_can_use_it_and_a_hook_of_the_user_sees_each_step(home, pretend):  # noqa: F811
    import json
    import sys
    told = []
    steps = [write("To", "x"), click("Bold")]

    async def run(hooked):
        inner = model_of(call("computer_do", {"window": "Mail", "steps": steps}, "d"), SAY_OK)
        stream = inner.stream_function

        async def watch(messages, info):
            told.append(str(getattr(messages[-1].parts[0], "content", "")))
            async for part in stream(messages, info):
                yield part
        inner.stream_function = watch
        if hooked:
            guard = home / "guard.py"
            guard.write_text("import sys; print('no clicks here', file=sys.stderr); sys.exit(2)", encoding="utf-8")
            (home.parent / "home").mkdir(exist_ok=True)
            (home.parent / "home" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "computer_click", "command": f'"{sys.executable}" "{guard}"'}]}}), encoding="utf-8")
        async with Client(home, inner, mode="yolo") as c:
            await c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True}}})
            await c.new()
            await c.call("_swax/computer", {"on": True})
            await c.ask()
            return [t["title"] for t in c.updates("tool_call")]
    titles = asyncio.run(run(False))
    assert names(pretend) == [("type", "To"), ("click", "Bold")] and "2 of 2" in told[1]
    assert any("Mail" in t and "Bold" in t for t in titles)
    pretend.done.clear()
    asyncio.run(run(True))
    assert not pretend.done and "no clicks here" in told[-1]


def test_an_address_in_a_sign_in_is_asked_here_too(pretend, tmp_path):  # noqa: F811
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold"), write("To", "rana@example.com")])
    assert names(pretend) == [("click", "Bold")] and "computer_type" in said


def test_what_is_scrolled_out_of_view_is_found_too(pretend, tmp_path):  # noqa: F811
    short = pretend.read
    pretend.read = lambda window, everything=False: [i for i in short(window) if everything or i.name != "Bold"]
    assert "1 of 1" in Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold")]) and names(pretend) == [("click", "Bold")]


def test_stop_during_the_last_step_says_so(pretend, tmp_path):  # noqa: F811
    pretend.then = computer.stop
    said = Chat(tmp_path, "yolo").use("do", window="Mail", steps=[click("Bold")])
    assert "Stop" in said and "IndexError" not in said


def test_a_field_can_be_emptied(pretend, tmp_path):  # noqa: F811
    assert "1 of 1" in Chat(tmp_path, "yolo").use("do", window="Mail", steps=[write("To", "", replace=True)]) and pretend.done[0][2:4] == ("", True)

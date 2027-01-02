"""The Computer button is off and the user wants something in their own browser or apps.

A real chat: "look into my Outlook for the newest mail". The computer_* tools were gone, nobody said so, and the model tried
to open http://127.0.0.1:9222/json/list ten times, with a question to the user each time.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_acp_editor import SAY_OK, Client, call, home, model_of  # noqa: F401
from test_computer import pretend  # noqa: F401

from swarm.security.permissions import PermissionDecision, PermissionPolicy
from swarm.tools import browser, computer


class Person(Client):
    """The extension, with a person who answers its question cards and permission cards."""

    says, caps = "", {"swax": True, "swaxAsk": True, "swaxComputer": True}

    async def __aenter__(self):
        await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": self.caps}})
        return self

    async def call(self, method, params=None):
        self.n += 1
        mine = self.n
        await self.srv.handle_message({"id": mine, "method": method, "params": params or {}})
        while True:
            m = await self.wire.recv_until(lambda m: m.get("id") == mine or m.get("method") in ("_swax/ask", "session/request_permission"), 30)
            if m.get("method") == "_swax/ask":
                await self.srv.handle_message({"id": m["id"], "result": {"answer": self.says}})
            elif m.get("method"):
                await self.srv.handle_message({"id": m["id"], "result": {"outcome": {"outcome": "selected", "optionId": self.choice}}})
            else:
                return m

    def sent(self, method):
        return [m["params"] for m in self.wire.messages if m.get("method") == method]


def talk(home, says, *steps, caps=None, choice="allow_once", mode="default"):  # noqa: F811
    """One turn. What was offered to the model at each step, what it was told, and the chat."""
    offered, told = [], []
    inner = model_of(*steps, SAY_OK, SAY_OK)
    stream = inner.stream_function

    async def watch(messages, info):
        offered.append({t.name for t in info.function_tools if t.name.startswith("computer_")})
        told.append(str(info.instructions) + "".join(str(p.content) for m in messages for p in m.parts if p.part_kind == "tool-return"))
        async for part in stream(messages, info):
            yield part
    inner.stream_function = watch

    async def run():
        chat = Person(home, inner, mode=mode, choice=choice)
        chat.says, chat.caps = says, caps or chat.caps
        async with chat as c:
            await c.new()
            await c.ask("look into my Outlook for the newest mail")
            return c
    return offered, told, asyncio.run(run())


ON = call("computer_turn_on", {"why": "read the newest mail in your Outlook"}, "on")


def test_swax_asks_to_turn_computer_on_and_goes_on_with_it(home, pretend):  # noqa: F811
    computer.configure(False)
    offered, told, c = talk(home, "Turn it on", ON, call("computer_look", {}, "look"))
    assert offered[0] == {computer.TURN_ON} and offered[1] == set(computer.TOOLS)      # in the same turn
    assert "Never answer that you have no access" in told[0] and "Computer button on" in told[1]
    [q] = c.sent("_swax/ask")
    assert "Computer" in q["question"] and q["options"] == ["Turn it on", "Not now"]
    assert "read the newest mail in your Outlook" in q["note"] and "sends, deletes or pays" in q["note"]
    assert c.sent("_swax/computer") == [{"on": True, "sessionId": c.sid}]               # the button in the panel follows
    assert "Open windows" in told[2] and not c.sent("session/request_permission")


@pytest.mark.parametrize("answer", ["Not now", "", "yes but only look", "turn it on later"])
def test_only_the_button_turns_it_on_and_it_is_asked_once_a_turn(home, pretend, answer):  # noqa: F811
    computer.configure(False)
    offered, told, c = talk(home, answer, ON, call("computer_turn_on", {"why": "please"}, "again"))
    assert not computer.on() and offered == [{computer.TURN_ON}] * 3
    assert len(c.sent("_swax/ask")) == 1 and not c.sent("_swax/computer")
    assert "stays off" in told[1] and "already" in told[2]


def test_an_older_extension_and_other_editors_are_not_asked(home, pretend):  # noqa: F811
    computer.configure(False)
    for caps in ({"swax": True, "swaxAsk": True}, {"other": True}):
        assert talk(home, "Turn it on", SAY_OK, caps=caps)[0][0] == set()


def test_it_can_be_asked_in_plan_mode(home, pretend):  # noqa: F811
    computer.configure(False)
    assert talk(home, "Turn it on", ON, mode="plan")[0][1] == set(computer.TOOLS)


# ---------------------------------------------------------------- addresses that make no sense

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def chrome():
    """Something that answers like the remote control of a browser."""
    class Devtools(BaseHTTPRequestHandler):
        asked = []

        def do_GET(self):
            self.asked.append(self.path)
            body = json.dumps({"Browser": "Chrome/1", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/1"}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Devtools)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(port=server.server_address[1], asked=Devtools.asked)
    server.shutdown()
    server.server_close()


def test_the_user_is_not_asked_about_an_address_where_nothing_answers(home, pretend, monkeypatch):  # noqa: F811
    monkeypatch.setattr(browser, "STARTING", 0.3)
    urls = [f"http://127.0.0.1:{free_port()}/json/list", "https://outlook.example.com/mail", "file:///dev/null"]
    _, told, c = talk(home, "", *(call("open_page", {"url": u}, f"p{n}") for n, u in enumerate(urls)))
    assert not c.sent("session/request_permission")
    assert "nothing answers" in told[1] and "web_search" in told[1]


@pytest.mark.parametrize("tool, more", [("open_page", {}), ("http_request", {"method": "GET"})])
def test_the_remote_control_of_a_browser_is_never_used(home, pretend, chrome, tool, more):  # noqa: F811
    """It would be a way around the Computer button: all tabs, also those where the user is signed in."""
    _, told, c = talk(home, "", call(tool, {"url": f"http://127.0.0.1:{chrome.port}/json/list", **more}, "p"), mode="yolo")
    assert "remote control" in told[1] and "/json/list" not in chrome.asked
    assert not c.sent("session/request_permission")


def test_a_server_that_is_just_starting_is_waited_for(monkeypatch):
    port, servers = free_port(), []

    class Page(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

    def start():
        servers.append(ThreadingHTTPServer(("127.0.0.1", port), Page))
        servers[0].serve_forever()
    timer = threading.Timer(0.5, start)
    timer.start()
    try:
        assert browser.no_use(f"http://localhost:{port}/") == ""
    finally:
        timer.join(0.1)
        servers[0].shutdown()
        servers[0].server_close()


# ---------------------------------------------------------------- a no is a no

def test_the_same_step_is_not_asked_again_after_a_no(tmp_path):
    asked, answer = [], ["deny"]

    class User:
        async def ask_permission(self, req):
            asked.append(req.args)
            return PermissionDecision(action=answer[0])
    p = PermissionPolicy(mode="default", root=tmp_path)
    p.prompter = User()

    def may(command):
        if no := p.said_no("bash", {"command": command}, tmp_path):
            return False, no
        return asyncio.run(p.authorize("bash", {"command": command}, tmp_path))[:2]
    assert not may("npm install")[0] and len(asked) == 1
    ok, why = may("npm install")
    assert not ok and "already said no" in why and len(asked) == 1
    may("npm test")
    assert len(asked) == 2                               # another step is another question
    p.mode = "yolo"
    assert may("npm install")[0]                         # full access since then
    p.mode = "default"
    assert not may("npm install")[0] and len(asked) == 2
    p.forget_refusals()                                  # the user has written something
    answer[0] = "allow_once"
    assert may("npm install")[0] and may("npm install")[0] and len(asked) == 4


def test_a_new_message_of_the_user_opens_the_question_again(home):  # noqa: F811
    step = [call("bash", {"command": "npm install"}, f"b{n}") for n in range(3)]
    inner = model_of(step[0], step[1], SAY_OK, step[2], SAY_OK, SAY_OK)

    async def run():
        chat = Person(home, inner, mode="default", choice="reject_once")
        async with chat as c:
            await c.new()
            await c.ask("install it")
            first = len(c.sent("session/request_permission"))
            await c.ask("try again")
            return first, len(c.sent("session/request_permission"))
    assert asyncio.run(run()) == (1, 2)


# ---------------------------------------------------------------- the search engine wants a person

URL = "https://duckduckgo.com/?q=best+pizza+%22Beirut%22+%26+more"


def look_up(n):
    return call("web_search", {"query": 'best pizza "Beirut" & more'}, f"s{n}")


@pytest.fixture
def refused(monkeypatch):
    """DuckDuckGo shows programs a puzzle."""
    from swarm.tools import web_tools

    def puzzle(query, limit):
        raise web_tools.SearchRefused
    for key in ("TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(web_tools, "_search_ddg", puzzle)


def test_a_refused_search_can_go_on_in_the_users_browser(home, pretend, refused):  # noqa: F811
    computer.configure(False)
    offered, told, c = talk(home, "Search in my browser", look_up(1), call("computer_open", {"name": URL}, "o"), look_up(2))
    [q] = c.sent("_swax/ask")
    assert "DuckDuckGo" in q["question"] and q["options"] == ["Search in my browser", "Not now"]
    assert 'best pizza "Beirut" & more' in q["note"] and "Computer" in q["note"] and "puzzle" in q["note"]
    assert computer.on() and c.sent("_swax/computer") == [{"on": True, "sessionId": c.sid}]
    assert URL in told[1] and "ask_user" in told[1] and "Error" not in told[1].split("DuckDuckGo refused")[1][:200]
    assert offered[1] == set(computer.TOOLS)
    assert ("open_link", URL) in pretend.done and not c.sent("session/request_permission")     # the click was the yes to opening it
    cards = [u for u in c.updates("tool_call_update") if u["toolCallId"] in ("s1", "s2") and u.get("status")]
    assert [u["status"] for u in cards] == ["completed"] * 2 and "in their browser" in str(cards[0]["content"])      # it was "failed", and then went on


@pytest.mark.parametrize("answer", ["Not now", "", "maybe later"])
def test_a_no_to_the_browser_is_kept_for_the_turn(home, pretend, refused, answer):  # noqa: F811
    computer.configure(False)
    _, told, c = talk(home, answer, look_up(1), look_up(2))
    assert len(c.sent("_swax/ask")) == 1 and not computer.on() and not c.sent("_swax/computer")
    assert "did not search" in told[1] and "TAVILY_API_KEY" in told[1] and "not in their browser" in told[1]


def test_the_yes_is_for_the_search_page_only(home, pretend, refused):  # noqa: F811
    computer.configure(False)
    others = ["https://duckduckgo.com.example.com/?q=a", "https://bank.example.com/", "http://duckduckgo.com/?q=a"]
    _, _, c = talk(home, "Search in my browser", look_up(1), *(call("computer_open", {"name": u}, f"o{n}") for n, u in enumerate(others)), choice="reject_once")
    assert len(c.sent("session/request_permission")) == len(others) and not pretend.done


def test_with_computer_on_the_browser_is_asked_for_too(home, pretend, refused):  # noqa: F811
    _, told, c = talk(home, "Search in my browser", look_up(1))
    assert len(c.sent("_swax/ask")) == 1 and URL in told[1] and not c.sent("_swax/computer")


def test_the_browser_is_not_offered_where_it_can_not_be_used(home, pretend, refused):  # noqa: F811
    computer.configure(False)
    for how in ({"mode": "plan"}, {"caps": {"swax": True, "swaxAsk": True}}, {"caps": {"other": True}}):
        _, told, c = talk(home, "Search in my browser", look_up(1), **how)
        assert not c.sent("_swax/ask") and "did not search" in told[1] and not computer.on()


def test_a_search_that_works_asks_nothing(home, pretend, monkeypatch):  # noqa: F811
    from swarm.tools import web_tools
    monkeypatch.setattr(web_tools, "_search_ddg", lambda q, n: [{"title": "Error: DuckDuckGo did not search", "url": "https://example.com", "snippet": ""}])
    for key in ("TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert not talk(home, "Search in my browser", look_up(1))[2].sent("_swax/ask")


@pytest.mark.parametrize("role, name, near", [
    ("check box", "I'm not a robot", ""), ("button", "Verify you are human", ""), ("check box", "Je ne suis pas un robot", ""), ("check box", "أنا لست برنامج روبوت", ""),
    ("button", "", "Select all squares containing a duck"), ("button", "Submit", "Please complete the following challenge: select all squares containing a duck"),
])
def test_the_check_for_people_is_never_answered_by_swax(pretend, tmp_path, role, name, near):  # noqa: F811
    from test_computer import Chat
    pretend.items[3] = [("edit", "Address and search bar"), ("text", near), (role, name)]
    chat = Chat(tmp_path, mode="yolo", answer="allow_once")
    chat.use("look", window="w3")
    ref = [i.ref for i in computer.desk.items.values() if i.role == role and i.name == name][-1]
    said = chat.use("click", target=ref)
    assert said.startswith("denied") and "only the user" in said.lower() and not chat.asked
    assert not [d for d in pretend.done if d[0] == "click"]


def test_a_page_about_robots_can_still_be_used(pretend, tmp_path):  # noqa: F811
    from test_computer import Chat
    pretend.items[3] = [("text", "How a captcha works and why robots fail"), ("link", "Captcha history"), ("button", "Robots"), ("button", "Select all")]
    chat = Chat(tmp_path, mode="yolo")
    chat.use("look", window="w3")
    for name in ("Captcha history", "Robots", "Select all"):
        assert not chat.use("click", target=chat.ref(name)).startswith("denied")

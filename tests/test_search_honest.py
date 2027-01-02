"""Searching the web: for the year that it is, with a message a person can read, and not lost when a helper is refused."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from test_acp_editor import SAY_OK, Client, call, home, model_of  # noqa: F401
from test_subagent import scripted_model

from swarm import paths
from swarm.harness import Harness
from swarm.tools import web_tools
from swarm.context.agents_def import AgentDef
from swarm.tools.subagent import run_subagent
from swarm.workspace import Workspace

YEAR = datetime.now().year


@pytest.fixture
def engine(monkeypatch):
    """DuckDuckGo without the network: what was searched for, and whether it refuses."""
    it = SimpleNamespace(asked=[], refuses=False)

    def search(query, limit):
        it.asked.append(query)
        if it.refuses:
            raise web_tools.SearchRefused
        return [{"title": "A page", "url": "https://example.com", "snippet": "text"}]
    for key in ("TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(web_tools, "_search_ddg", search)
    return it


def look(q, n=1):
    return call("web_search", {"query": q}, f"s{n}")


def told(home, *steps, asks="what are the best phones?"):  # noqa: F811
    async def run():
        async with Client(home, model_of(*steps, SAY_OK), mode="yolo") as c:
            await c.new()
            await c.ask(asks)
            return [u for u in c.updates("tool_call_update") if u.get("content")]
    return [" ".join(x["content"]["text"] for x in u["content"] if x["type"] == "content") for u in asyncio.run(run())]


# ------------------------------------------------------------------------- the year ---

@pytest.mark.parametrize("query, user, old", [
    ("best phones 2024", "best phones?", True),
    ("top AI image generators 2024 2025 Flux", "", True),
    ("latest news electric cars 2024", "", True),
    (f"best phones {YEAR}", "", False),
    (f"best phones {YEAR - 1}", "", False),                     # in January that is what there is
    (f"best phones 2024 {YEAR}", "", False),
    ("best phones", "", False),
    ("State of JS 2024 results", "The newest: State of JS 2024", False),       # a page has named it
    ("أفضل الهواتف 2024", "ما هي أفضل الهواتف؟", True), ("أفضل الهواتف ٢٠٢٤", "", True), ("最好的手机 2024", "", True), ("meilleurs téléphones 2023", "", True),
    ("mejores móviles ٢٠٢٤", "los mejores de 2024", False),
    ("error 1234 port 8080", "", False),
    ("CVE-2024-3094 xz", "", False),
    ("best films 2024", "what were the best films of 2024?", False),
    ("latest driver for model 2019x", "", False),
])
def test_an_old_year_in_a_search_for_what_is_newest(query, user, old):
    assert bool(web_tools.old_year(query, user, 2027 if YEAR < 2027 else YEAR)) is old


@pytest.mark.parametrize("tool, args, words", [
    ("web_search", {"query": "a 2024"}, "a 2024"), ("mcp__tavily__tavily_search", {"query": "a"}, "a"), ("brave_web_search", {"query": "a"}, "a"),
    ("google_search", {"q": "a"}, "a"), ("search_web", {"query": "a"}, "a"), ("exa_web_search_exa", {"query": "a"}, "a"),
    ("computer_open", {"name": "https://duckduckgo.com/?q=best+phones+2024"}, "best phones 2024"),
    ("web_fetch", {"url": "https://hn.algolia.com/api/v1/search?query=phones%202024"}, "phones 2024"),
    ("web_fetch", {"url": "https://www.youtube.com/results?search_query=a"}, "a"),
    ("web_fetch", {"url": "https://example.com/2023/report"}, ""), ("computer_open", {"name": "Outlook"}, ""), ("computer_open", {"name": "http://[bad"}, ""),
    ("grep", {"pattern": "2023"}, ""), ("search_meaning", {"query": "since 2023"}, ""), ("mcp__jira__search_issues", {"query": "2023"}, ""), ("bash", {"command": "x"}, ""),
])
def test_every_way_to_search_the_web_is_seen_and_no_other_search(tool, args, words):
    assert web_tools.searched_for(tool, args) == words


@pytest.mark.parametrize("name", ["anthropic:claude-opus-5-6", "openai:gpt-5.4", "google:gemini-4-neon", "openrouter:z-ai/glm-5.3:free", "ollama:anything"])
def test_it_is_the_same_for_every_model_free_or_paid(tmp_path, engine, name):
    async def run():
        h = Harness(scripted_model([ModelResponse(parts=[ToolCallPart("web_search", {"query": "phones 2023"}, "a")]), ModelResponse(parts=[TextPart("ok")])]),
                    workspace=Workspace(root=tmp_path))
        h.model_spec = h.model_name = name
        async with h:
            await h.turn("phones?")
        return str(h.history)
    assert "Not searched yet" in asyncio.run(run()) and not engine.asked


def test_the_old_year_is_sent_back_once_and_nothing_is_searched(home, engine):  # noqa: F811
    first, second, third = told(home, look("best phones 2023", 1), look(f"best phones {YEAR}", 2), look("latest phones 2023", 3))
    assert str(YEAR) in first and "2023" in first and "Not searched" in first
    assert "A page" in second and "A page" in third              # only once: whoever means it gets it
    assert engine.asked == [f"best phones {YEAR}", "latest phones 2023"]


def test_the_next_message_is_checked_again(tmp_path, engine):
    search, ok = ModelResponse(parts=[ToolCallPart("web_search", {"query": "phones 2023"}, "a")]), ModelResponse(parts=[TextPart("ok")])

    async def run():
        h = Harness(scripted_model([search, ok, search, ok]), workspace=Workspace(root=tmp_path))
        async with h:
            await h.turn("phones?")
            await h.turn("and laptops?")
        return str(h.history).count("Not searched yet")
    assert asyncio.run(run()) == 2 and not engine.asked


def test_what_the_user_asks_for_is_searched_at_once(home, engine):  # noqa: F811
    assert "A page" in told(home, look("best phones 2023"), asks="what were the best phones of 2023?")[0]


def test_the_model_is_told_the_date_in_words(tmp_path):
    h = Harness(model_of(SAY_OK), workspace=Workspace(root=tmp_path))
    line = h.ce.live_block().splitlines()[0]
    assert line.startswith("time: ") and f"{datetime.now():%Y-%m-%d}" in line and "older" in line


# ---------------------------------------------------------------------- the message ---

def test_a_person_gets_a_short_message_and_the_model_all_of_it(home, engine):  # noqa: F811
    engine.refuses = True

    async def run():
        async with Client(home, model_of(look("phones"), SAY_OK), mode="plan") as c:
            await c.new()
            await c.ask("phones?")
            return c.updates("tool_call_update")[-1]
    card = asyncio.run(run())
    assert "api.php" in web_tools.web_search("phones")           # the model is told where it can still look
    text = card["content"][-1]["content"]["text"]
    words = text.replace(str(paths.swax_home() / ".env"), "")    # how long the path is differs on each computer
    assert words != text and len(words) < 260
    assert card["status"] == "failed" and "person" in text and "TAVILY_API_KEY" in text and "api.php" not in text


def test_a_command_that_is_sent_back_ends_its_card(home, monkeypatch):  # noqa: F811
    from swarm import machine

    async def no(*a):
        return "Not run: the sandbox has no such program."
    monkeypatch.setattr(machine, "offer_more", no)
    assert "no such program" in told(home, call("run_tests", {}, "t1"), asks="test it")[0]


# ------------------------------------------------------------------------ the helper ---

@pytest.mark.parametrize("can_ask", [True, False])
def test_a_helper_hands_a_refused_search_back(tmp_path, engine, can_ask):
    engine.refuses = True
    model = scripted_model([ModelResponse(parts=[ToolCallPart("web_search", {"query": "rare\n thing"}, "a")]), ModelResponse(parts=[TextPart("I found nothing.")])])

    async def never(*a):
        raise AssertionError("a helper asks nobody")

    async def run():
        parent = Harness(model, workspace=Workspace(root=tmp_path))
        parent.ce.search_elsewhere = never if can_ask else None
        return await run_subagent(parent, "look for the rare thing", agent_def_override=AgentDef("finder", "finds things", "Find it.", tools=("web_search",), source="project"))
    report = asyncio.run(run()).report
    assert "I found nothing." in report
    assert ("“rare thing”" in report and "web_search" in report and "ask" in report) is can_ask, report

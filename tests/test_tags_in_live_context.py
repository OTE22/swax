"""Text with a tag such as <system> in the plan, the notes or a file must not keep swax from asking the model."""
import pytest
from pydantic_ai._framing import resembles_frame
from test_actions_journal import harness

from swarm.context.engineering import plain_tags
from swarm.context.todos import Todo

pytestmark = pytest.mark.anyio

SPELLINGS = ["<system>", "</system>", "&lt;system&gt;", "< / System >", "＜system＞", "<sys\u200btem>", "<ѕystem>", "&#60;system&#62;", "<system", "<pyai:context>", "<\nsystem\n>", "<system-reminder> <system>"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    (tmp_path / "proj").mkdir()
    return tmp_path / "home"


@pytest.mark.parametrize("tag", SPELLINGS)
async def test_a_tag_in_the_plan_does_not_stop_the_turn(home, tmp_path, tag):
    h, seen, events = harness(tmp_path)
    h.ce.todos.items = [Todo(content=f"Replace the {tag} tag in page.html", status="pending")]
    async with h:
        await h.turn("hello")
    assert len(seen) == 1 and "tag in page.html" in seen[0], [d for k, d in events if k == "error"]


@pytest.mark.parametrize("tag", SPELLINGS)
def test_a_tag_in_a_file_changed_by_someone_else_can_be_sent(tag):
    text = plain_tags(f"page.html changed:\n+<b>hello</b>\n+{tag}\n+if (a < b) c &lt; d")
    assert not resembles_frame(text)
    assert "<b>hello</b>" in text and "if (a < b) c &lt; d" in text or "\n" in tag


def test_other_text_is_left_as_it_is():
    for text in ("a <b> c", "x < y && y > z", "&lt;div&gt;", "List<System.String>", "مرحبا <p>", ""):
        assert plain_tags(text) == text


def test_a_long_text_is_quick():
    import time
    began = time.monotonic()
    assert not resembles_frame(plain_tags("<div> &lt;p " * 100_000 + "<system>"))
    assert not resembles_frame(plain_tags("\n".join("<system> x" for _ in range(20_000))))
    assert time.monotonic() - began < 10

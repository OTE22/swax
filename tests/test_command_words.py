"""Wrong or missing words after a command: nothing starts, nothing is switched the other way, and the answer says what is wrong."""

import pytest
from test_acp_commands import editor, here  # noqa: F401  (here is a fixture)


def said(work, *lines):
    out = []

    async def scenario(c):
        for line in lines:
            out.append((await c.type(line), dict(c.said)))
        out.append(([n for n in c.srv.hub.sessions], {}))
    editor(scenario, work)
    return out


def test_verbose_takes_on_and_off(here):
    texts = [t for t, _ in said(here, "/verbose on", "/verbose on", "/verbose off", "/verbose off", "/verbose", "/verbose maybe", "/verbose")[:-1]]
    assert ["on" if t.rstrip().endswith(": on") else "off" if t.rstrip().endswith(": off") else "?" for t in texts] == ["on", "on", "off", "off", "on", "?", "off"]
    assert "Usage: /verbose" in texts[5]


@pytest.mark.parametrize("line", ["/bg peek", "/bg stop", "/bg peek ", "/bg --nope look around", "/swarm --model", "/swarm --nope a | b", "/swarm --model ultra", "/autopilot --nope",
                                  "/autopilot --nope build it", "/spawn " + "x" * 200, "/pr nosuch", "/export --nope", "/init --nope", "/skills add", "/skills off", "/skills on"])
def test_a_wrong_word_starts_nothing(here, line):
    before = sorted(p.name for p in here.iterdir())
    (text, answer), (sessions, _) = said(here, line)
    assert not answer.get("prompt") and len(sessions) == 1 and sorted(p.name for p in here.iterdir()) == before
    assert text.strip() and len(text) < 700 and ("Usage: " in text or "There is no branch" in text or "too long" in text), text


def test_a_task_may_still_speak_about_these_words(here):
    (_, answer), _ = said(here, "/autopilot add an option --nope to app.py")
    assert "add an option --nope to app.py" in answer["prompt"]
    (_, answer), _ = said(here, "/pr main")
    assert "base: main" in answer["prompt"]


def test_context_size_has_an_end(here):
    texts = [t for t, _ in said(here, "/context 99999999999", "/context 200k")[:-1]]
    assert "now remembers" not in texts[0] and "10,000,000" in texts[0] and "200,000" in texts[1]


def test_the_same_rule_is_saved_once(here):
    texts = [t for t, _ in said(here, "/memory add Always use tabs", "/memory add  always use TABS ", "/memory list")[:-1]]
    assert "already" in texts[1] and texts[2].lower().count("always use tabs") == 1


def test_a_skill_that_is_there_already_says_so(here):
    texts = [t for t, _ in said(here, "/skills new my-skill", "/skills new my-skill")[:-1]]
    assert "Created" in texts[0] and "already" in texts[1]


def test_a_very_long_wrong_model_is_not_repeated_in_full(here):
    assert len(said(here, "/model " + "x" * 5000)[0][0]) < 600


@pytest.mark.parametrize("typed, tag", [("عمل", "عمل"), ("Büro", "büro"), ("#Work", "work"), ("a b/c", "a-b-c"), ("日本", "日本")])
def test_tags_take_the_letters_of_every_language(typed, tag):
    from swarm.sessions import normalize_tag
    assert normalize_tag(typed) == tag


@pytest.mark.parametrize("line", ["/mask", "/mask on", "/computer off", "/history", "/new"])
def test_what_only_the_editor_has_is_said_in_the_terminal(here, line):
    assert "VS Code" in said(here, line)[0][0]

import os
import sys
from pathlib import Path

os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ["SWAX_REVIEW"] = "off"            # tests/test_review.py turns it on: elsewhere the scripted models have no answer for it
os.environ["SWAX_LSP"] = "off"               # tests/test_lsp.py and test_edits.py turn it on: which servers there are differs from computer to computer
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402


class MemoryStore:
    """Stands in for the computer's key store: no test may read or change the real one."""

    def __init__(self):
        self.kept = {}

    def get_password(self, place, name):
        return self.kept.get((place, name))

    def set_password(self, place, name, key):
        self.kept[place, name] = key

    def delete_password(self, place, name):
        del self.kept[place, name]


@pytest.fixture(autouse=True)
def key_store(monkeypatch):
    from swarm import auth, vault
    store = MemoryStore()
    monkeypatch.setattr(vault, "_store", store)
    monkeypatch.setattr(auth, "_read", {})
    monkeypatch.setattr(auth, "_new_here", set())
    monkeypatch.setattr(auth, "_kept", [])          # a note about a damaged file that a test before this one made
    return store


@pytest.fixture(autouse=True)
def no_skills_of_this_person(monkeypatch):
    """The real ~/.swax/skills would be in the prompt of every test. A test with a home folder of its own has its own."""
    from swarm import paths
    real, asked = Path.home() / ".swax" / "skills", paths.own_skills_dir
    monkeypatch.setattr(paths, "own_skills_dir", lambda: real / "not-in-tests" if asked() == real else asked())


@pytest.fixture(autouse=True)
def no_provider_is_asked(monkeypatch):
    """A test that saves an invented key must not send it to the real provider. test_adapters.py has its own server."""
    from swarm import adapters, catalog

    def fetch(*_, **__):
        raise adapters.Refusal(adapters.FAILED, "no network in tests")
    monkeypatch.setattr(adapters, "fetch", fetch)
    monkeypatch.setattr(catalog, "_get_json", fetch)

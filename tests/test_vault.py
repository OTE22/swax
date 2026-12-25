"""Keys live in the computer's key store: never in a file, the environment, a log or an error."""

import json
import os
import subprocess
import sys

import pytest

from swarm import auth, providers, vault
from swarm.cli import models_ui

KEY = "sk-planted-0123456789abcdef"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    monkeypatch.chdir(tmp_path)
    for p in auth.PROVIDERS:
        for v in (p.env_var, *p.alt_env_vars, p.base_url_env):
            if v:
                monkeypatch.delenv(v, raising=False)
    return tmp_path / "h"


def everything_in(home):
    return "".join(f.read_text(encoding="utf-8", errors="replace") for f in home.rglob("*") if f.is_file())


def test_a_saved_key_is_in_the_store_only(home, key_store):
    auth.save_provider_credentials("groq", api_key=f"  {KEY} ")
    assert list(key_store.kept.values()) == [KEY]
    assert KEY not in everything_in(home) and KEY not in "".join(os.environ.values())
    assert auth.load_auth()["groq"]["api_key"] == KEY and auth.key_source("groq") == "saved" and auth.has_credentials_for("groq:x")
    assert auth.key_for("groq", "GROQ_API_KEY") == KEY
    providers.make_model("groq:x")
    assert auth.remove_provider_credentials("groq") and not key_store.kept and auth.key_for("groq", "GROQ_API_KEY") == ""


def test_keys_of_an_older_swax_move_out_of_the_file(home, key_store):
    (home / "auth.json").write_text(json.dumps({"openrouter": {"api_key": KEY}, "google-gla": {"api_key": KEY + "2"},
                                                "ollama": {"base_url": "http://x/v1"}, "odd": 3}), encoding="utf-8")
    first = auth.load_auth()
    assert first["openrouter"]["api_key"] == KEY and first["google"]["api_key"] == KEY + "2" and first["ollama"] == {"base_url": "http://x/v1"}
    assert "planted" not in everything_in(home) and len(key_store.kept) == 2
    auth._read.clear()
    assert auth.load_auth() == first


@pytest.mark.parametrize("how", ["no store", "refuses", "forgets"])
def test_a_key_is_never_lost_while_moving(home, key_store, monkeypatch, how):
    before = json.dumps({"openrouter": {"api_key": KEY}, "groq": {"api_key": KEY + "2"}})
    (home / "auth.json").write_text(before, encoding="utf-8")
    if how == "no store":
        def none():
            raise vault.VaultError("none")
        monkeypatch.setattr(vault, "_open", none)
    elif how == "refuses":
        def refuse(place, name, key):
            if name == "groq":
                raise OSError(key)
            key_store.kept[place, name] = key
        monkeypatch.setattr(key_store, "set_password", refuse)
    else:
        monkeypatch.setattr(key_store, "set_password", lambda *a: None)
    assert auth.load_auth()["groq"]["api_key"] == KEY + "2" and auth.load_auth()["openrouter"]["api_key"] == KEY
    assert (home / "auth.json").read_text(encoding="utf-8") == before


def test_without_a_store_nothing_is_written(home, monkeypatch):
    def none():
        raise vault.VaultError("no safe store")
    monkeypatch.setattr(vault, "_open", none)
    with pytest.raises(vault.VaultError):
        auth.save_provider_credentials("groq", api_key=KEY)
    assert KEY not in everything_in(home)
    said = []
    monkeypatch.setattr(models_ui, "ask_secret", lambda *a, **k: KEY)
    monkeypatch.setattr(models_ui, "ask_text", lambda *a, **k: "http://x")
    from types import SimpleNamespace
    assert models_ui.connect_provider(auth.PROVIDER_BY_ID["groq"], console=SimpleNamespace(print=said.append)) is False
    assert "GROQ_API_KEY" in said[-1] and KEY not in str(said)


def test_an_error_of_the_store_does_not_show_the_key(key_store, monkeypatch):
    def fail(place, name, key):
        raise OSError(f"could not store {key}")
    monkeypatch.setattr(key_store, "set_password", fail)
    with pytest.raises(vault.VaultError) as e:
        vault.put("x", KEY)
    assert KEY not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


def test_the_environment_comes_first_but_not_before_a_new_key(home, monkeypatch):
    auth.save_provider_credentials("groq", api_key="saved")
    monkeypatch.setenv("GROQ_API_KEY", "env")
    assert auth.key_for("groq", "GROQ_API_KEY") == "saved"          # just entered in this window
    auth._new_here.clear()
    assert auth.key_for("groq", "GROQ_API_KEY") == "env"            # after a restart
    monkeypatch.setenv("API_KEY", "other")
    auth.save_provider_credentials("openrouter", api_key="or")
    auth._new_here.clear()
    assert auth.key_for("openrouter", "OPENROUTER_API_KEY", "API_KEY") == "or"


def test_a_key_replaced_in_another_window_is_noticed(home, key_store):
    auth.save_provider_credentials("groq", api_key="one")
    assert auth.load_auth()["groq"]["api_key"] == "one"
    data = json.loads((home / "auth.json").read_text(encoding="utf-8"))
    vault.put("groq", "two")
    data["groq"]["changed"] = "later, and longer"
    (home / "auth.json").write_text(json.dumps(data), encoding="utf-8")
    assert auth.load_auth()["groq"]["api_key"] == "two"


def test_two_swax_folders_have_their_own_keys(home, tmp_path, monkeypatch):
    vault.put("groq", "one")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "other"))
    assert vault.get("groq") == ""


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows store, in a folder of its own")
def test_the_real_windows_store(tmp_path):
    code = ("from swarm import vault; k = 'test-' + 'x' * 200 + ' \u00e4'; vault.put('t', k); ok = vault.get('t') == k; vault.drop('t'); "
            "vault.drop('t'); print(ok, repr(vault.get('t')))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env={**os.environ, "SWAX_HOME": str(tmp_path)})
    assert r.stdout.strip() == "True ''", r.stderr[-500:]

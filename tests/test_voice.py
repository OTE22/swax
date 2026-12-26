"""Speaking instead of typing. No test touches a microphone or the internet: the recorder "hears" a file."""

import asyncio
import io
import json
import os
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from swarm.voice import client, engine, setup

ENGINE = Path(engine.__file__)
FAKES = {
    "sherpa_onnx.py": """
import types
class OfflineRecognizer:
    def __init__(self, language): self.language = language
    @classmethod
    def from_whisper(cls, encoder, decoder, tokens, language, num_threads): print("noise of a library"); return cls(language)
    def create_stream(self): return types.SimpleNamespace(accept_waveform=lambda rate, x: setattr(self, "n", len(x) / rate))
    def decode_stream(self, s): s.result = types.SimpleNamespace(text=f" whisper[{self.language}] {self.n:.0f}s ")
""",
    # says the language it was asked for, then a letter in two bytes, then the end
    "onnxruntime.py": """
import types
import numpy as np
class SessionOptions: pass
class InferenceSession:
    def __init__(self, path, options, providers): self.encoder = "encoder" in path
    def get_inputs(self): return [types.SimpleNamespace(name=n, shape=s) for n, s in (("mel", []), ("k", [4, "B", 4, 64, 2]))]
    def run(self, names, given):
        if self.encoder:
            assert given["mel"].shape[:2] == (1, 128) and given["mel"].dtype == np.float32
            return [np.zeros((4, 1, 1, 8), np.float32)] * 2
        tokens, at = given["tokens"][0].tolist(), int(given["offset"])
        assert at == 0 and tokens[:5] == [10, 7, 4, 5, 11] or at >= 6 and len(tokens) == 1
        if at == 0: InferenceSession.answer = [{12: 20, 13: 21, 14: 22}[tokens[-1]], 23, 24, 3]
        scores = np.zeros((1, len(tokens), 30), np.float32)
        scores[0, -1, self.answer[max(0, at - 5)]] = 1
        return scores, given["in_n_layer_self_k_cache"], given["in_n_layer_self_v_cache"]
""",
    "kaldi_native_fbank.py": """
import numpy as np
class NemoFbankOptions: pass
class OnlineNemoFbank:
    def __init__(self, options): self.bins = options.num_mel_bins
    def accept_waveform(self, rate, x): self.num_frames_ready = len(x) * 100 // rate
    def input_finished(self): pass
    def get_frames(self, start, n, is_final): return np.random.rand(n, self.bins), None
""",
    "miniaudio.py": """
import array, types, wave
SampleFormat = types.SimpleNamespace(SIGNED16=1)
class CaptureDevice:
    def __init__(self, **k): raise RuntimeError("no device")
def decode_file(path, fmt, channels, rate):
    with wave.open(path) as w: return types.SimpleNamespace(samples=array.array("h", w.readframes(w.getnframes())))
""",
}
TOKENS = {"<|startoftranscript|>": 4, "<|pnc|>": 5, "<|startofcontext|>": 7, "\u2581": 10, "<|verbatim|>": 11, "<|ar|>": 12, "<|en|>": 13, "<|unklang|>": 14,
          "\u2581arabic": 20, "\u2581english": 21, "\u2581any": 22, "<0xC3>": 23, "<0xA9>": 24}


def sound(path: Path, seconds: float, loud: int = 8000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(b"".join(int(loud * (1 if (i // 40) % 2 else -1)).to_bytes(2, "little", signed=True) for i in range(int(16000 * seconds))))
    return path


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    for name, text in FAKES.items():
        (fakes / name).write_text(text)
    (tmp_path / "tokens.txt").write_text("".join(f"{token} {number}\n" for token, number in TOKENS.items()), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(fakes), os.environ.get("PYTHONPATH")])))
    made = []

    def make(*args):
        made.append(client.Recorder([sys.executable, str(ENGINE), *map(str, args)]))
        monkeypatch.setattr(client, "program", made[-1])
        return made[-1]
    yield make
    for p in made:
        p.close()


def test_a_recording_becomes_text_and_can_be_thrown_away(recorder, tmp_path):
    recorder("cohere", tmp_path, sound(tmp_path / "a.wav", 2))
    client.cancel()                                     # nothing runs yet: no reason to start it
    assert client.program.process is None
    assert client.record("ar") == {"recording": True}
    assert client.finish("ar") == {"text": "arabic\u00e9", "seconds": 2.0, "heard": True, "full": False}
    client.record()
    client.cancel()
    with pytest.raises(client.VoiceError, match="Nothing is being recorded"):
        client.finish()
    client.record("ar")
    assert client.finish("en")["text"] == "english\u00e9"
    client.record()
    assert client.finish()["text"] == "any\u00e9"            # without a language it finds out by itself
    client.record()
    assert client.finish("tr")["text"] == "any\u00e9"          # and with one it does not know


def test_the_other_model_is_loaded_for_one_language(recorder, tmp_path):
    recorder("whisper", tmp_path, sound(tmp_path / "a.wav", 2))
    for language in ("ar", "en"):
        client.record(language)
        assert client.finish(language)["text"] == f"whisper[{language}] 2s"


def test_silence_is_not_given_to_the_model(recorder, tmp_path):             # models invent words for it
    recorder("whisper", tmp_path, sound(tmp_path / "a.wav", 3, loud=20))
    client.record()
    assert client.finish() == {"text": "", "seconds": 3.0, "heard": False, "full": False}


def test_a_quiet_voice_is_no_silence():
    np = pytest.importorskip("numpy")
    noise = np.random.default_rng(1).normal(0, 1, 10 * 16000).astype(np.float32)
    voice = np.repeat(np.tile([0.0, 0.2, 1.0, 0.4], 10), 4000)
    assert engine.spoken(noise * voice * 0.002, np)             # a real recording of a quiet speaker was like this
    assert engine.spoken(noise * 0.02, np)
    click = noise * 0.0002
    click[50000:50400] = 0.002
    for nobody in (noise * 0.001, noise * voice * 0.0003, click, noise[:100], noise * 0):
        assert not engine.spoken(nobody, np)


def test_no_microphone_is_said_with_what_to_do(recorder, tmp_path):
    recorder("cohere", tmp_path)
    with pytest.raises(client.VoiceError, match="No microphone can be used .*may apps use it"):
        client.record()


def test_the_recorder_ends_with_swax(tmp_path, recorder):
    p = subprocess.Popen([sys.executable, str(ENGINE), "cohere", str(tmp_path), str(sound(tmp_path / "a.wav", 1))], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    p.stdin.write(b'{"id": 1, "do": "record"}\n')
    p.stdin.flush()
    assert json.loads(p.stdout.readline())["recording"]
    p.stdin.close()
    assert p.wait(10) == 0
    p.stdout.close()


def test_long_recordings_are_cut_in_a_pause():
    np = pytest.importorskip("numpy")
    x = np.sin(np.arange(70 * 16000) / 5).astype(np.float32)
    for pause in (22, 45):
        x[pause * 16000:int((pause + 0.6) * 16000)] = 0
    parts = engine.cuts(x, np)
    assert sum(map(len, parts)) == len(x) and all(len(p) <= 28 * 16000 for p in parts)
    assert 22 < len(parts[0]) / 16000 < 22.6 and 45 < (len(parts[0]) + len(parts[1])) / 16000 < 45.6
    assert len(engine.cuts(x[:16000], np)) == 1


# ------------------------------------------------------------------- the download ---

@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_VOICE_HOME", raising=False)
    monkeypatch.delenv("SWAX_SEARCH_HOME", raising=False)
    return tmp_path


def small(monkeypatch):
    import hashlib
    files = {"a.bin": b"one", "b.bin": b"three"}
    model = setup.Speech("tiny", "Tiny", "for tests", "r", "v", {n: (len(c), hashlib.sha256(c).hexdigest()) for n, c in files.items()})
    monkeypatch.setattr(setup, "MODELS", {"tiny": model})

    def env(place, packages, needs):
        setup.base.python(place).parent.mkdir(parents=True)
        setup.base.python(place).touch()
        setup.base._env_mark(place).write_text(json.dumps(packages))
    monkeypatch.setattr(setup.base, "make_env", env)
    return model, files


def test_it_sits_next_to_a_search_on_another_drive(place):
    assert setup.home() == (place / "home" / "voice").resolve()
    setup.remember(search_home=str(place / "other"))
    assert setup.home() == (place / "other" / "voice").resolve()
    setup.remember(voice_home=str(place / "mine"))
    assert setup.home() == (place / "mine").resolve()


def test_the_download_checks_every_file_and_is_used_afterwards(place, monkeypatch):
    model, files = small(monkeypatch)
    asked, news = [], []

    class Reply(io.BytesIO):
        status = 200

    def web(name, start, repo, revision):
        asked.append((name, repo, revision))
        return Reply(files[name])
    monkeypatch.setattr(setup.base, "_open", web)
    assert setup.chosen() == "" and setup.still_needed(model) == 8 + setup.PACKAGES_SIZE
    setup.download.start("tiny", tell=lambda: news.append(setup.download.text))
    setup.download.thread and setup.download.thread.join(20)
    assert not setup.download.problem and news[-1] == "Ready"
    assert asked == [("a.bin", "r", "v"), ("b.bin", "r", "v")] and setup.chosen() == "tiny" and setup.still_needed(model) == 0
    (setup.home() / "tiny" / "a.bin").write_bytes(b"cut o")
    assert setup.chosen() == ""
    files["a.bin"] = b"bad"
    monkeypatch.setattr(setup.base.time, "sleep", lambda s: None)
    with pytest.raises(setup.SetupError, match="checksum"):
        setup.setup("tiny")


def test_a_full_drive_is_said_before_anything_is_fetched(place, monkeypatch):
    small(monkeypatch)
    monkeypatch.setattr(setup, "free", lambda: 10)
    with pytest.raises(setup.SetupError, match="another drive"):
        setup.setup("tiny")
    with pytest.raises(setup.SetupError, match="no speech model"):
        setup.setup("nope")


def test_the_model_files_are_pinned():
    for m in setup.MODELS.values():
        assert len(m.revision) == 40 and all(size > 1000 and len(sha) == 64 for size, sha in m.files.values())


# --------------------------------------------------------------------- the editor ---

def test_the_editor_asks_for_it(place, monkeypatch):
    from swarm.cli.acp import ACPServer, ProtocolError
    server = ACPServer(io.StringIO(), io.StringIO())
    ask = lambda **p: asyncio.run(server.voice(p))
    state = ask(do="state")
    assert state["chosen"] == "" and [m["name"] for m in state["models"]] == list(setup.MODELS) and not state["downloading"]
    monkeypatch.setattr(client, "record", lambda language: {"recording": language})
    monkeypatch.setattr(client, "finish", lambda language: {"text": "hi"})
    assert ask(do="record", language="ar") == {"recording": "ar"} and ask(do="finish") == {"text": "hi"}
    for wrong in ({"do": "dance"}, {"do": "record", "language": "../x"}, {"do": "setup", "model": "nope"}, {"do": "setup", "model": "cohere", "folder": "here"}):
        with pytest.raises(ProtocolError):
            ask(**wrong)
    assert asyncio.run(server.cache({"keep": "1h"})) == {"keep": "1h"} and asyncio.run(server.cache({"keep": ""})) == {"keep": ""}
    with pytest.raises(ProtocolError):
        asyncio.run(server.cache({"keep": "for ever"}))


def test_without_a_model_nothing_is_started(place):
    with pytest.raises(client.VoiceError, match="no speech model"):
        client.Recorder().usual()


@pytest.mark.skipif(not os.environ.get("SWAX_TEST_VOICE"), reason="needs a downloaded speech model: SWAX_TEST_VOICE=<python>|<kind>|<folder>|<sound>|<word in it>")
def test_the_real_model_understands_a_sentence(monkeypatch):
    python, kind, folder, wav, word = os.environ["SWAX_TEST_VOICE"].split("|")
    monkeypatch.setattr(client, "program", client.Recorder([python, "-I", str(ENGINE), kind, folder, wav]))
    client.record()
    said = client.finish()
    client.program.close()
    assert word.lower() in said["text"].lower()

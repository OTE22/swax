"""The engine of the search by meaning. It needs numpy, pillow and av, which swax itself does not have:

    uv run --with numpy --with pillow --with av pytest tests/test_meaning_engine.py

The tests at the end use the real model, if SWAX_TEST_SEARCH names a folder made by `/find setup`.
"""

import json
import math
import os
import time
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

from swarm.meaning import engine as e  # noqa: E402

HOME = os.environ.get("SWAX_TEST_SEARCH", "")
real = pytest.mark.skipif(not HOME, reason="needs the model: SWAX_TEST_SEARCH=<folder>")


def tone(path, seconds=2.0, rate=8000, pitch=440, channels=1):
    t = np.arange(int(seconds * rate)) / rate
    data = (np.sin(2 * np.pi * pitch * t) * 12000).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setparams((channels, 2, rate, 0, "NONE", ""))
        w.writeframes(np.repeat(data, channels).tobytes())
    return path


# -------------------------------------------------------------------- preparing ---

def test_a_text_is_cut_without_losing_a_line():
    text = "\n".join(f"def f{n}():\n    return {n}\n" for n in range(400))
    pieces = e.cut(text)
    lines = text.split("\n")
    seen = [n for a, b, _ in pieces for n in range(a, b + 1)]
    assert len(pieces) > 5 and seen == sorted(set(seen)) and {n for n in range(1, len(lines) + 1) if lines[n - 1].strip()} <= set(seen)
    assert all(len(t) <= e.CHUNK + 1 for _, _, t in pieces) and all(t.startswith(("def", "\n")) for _, _, t in pieces)
    assert e.cut("") == e.cut("\n \n") == [] and len(e.cut("x" * 100_000)) == 1 and len(e.cut("word " * 40 + "\n" + "\n".join(["y" * 1000] * 900))) == e.MAX_PIECES


def test_the_model_reads_what_code_is_about():
    code = "x = 1\n" * 60 + "# opens the line again\ndef dial(self):\n    a = b\n    raise Error('no answer from it')\n" + "y = 2\n" * 60
    got = e.gist(code)
    assert len(got) <= e.GIST + 1 and got.splitlines()[-1] != "y = 2"
    assert all(t in got for t in ("# opens the line again", "def dial(self):", "no answer from it"))
    assert e.gist("{}\n[]") == "{}\n[]" and e.gist("ab\n  cd   ef") == "ab\ncd ef"


def test_texts_of_every_kind_are_read(tmp_path):
    for name, raw, want in (("a", "héé".encode(), "héé"), ("b", "hé".encode("utf-16"), "hé"), ("c", b"\xef\xbb\xbfx", "x"), ("d", b"a\0b", ""), ("f", b"\xff", "\ufffd")):
        (tmp_path / name).write_bytes(raw)
        assert e.read_text(str(tmp_path / name)) == want


def test_a_chat_is_read_turn_by_turn(tmp_path):
    say = lambda kind, text: {"part_kind": kind, "content": text}                       # noqa: E731
    chat = {"messages": [{"parts": [say("system-prompt", "secret rules"), say("user-prompt", '<file uri="c:\\a\\log.txt">\nx\ny\n</file>\n\nFix the login')]}, {"parts": [say("thinking", "hm"), say("text", "Done.")]},
                         {"parts": [say("tool-return", "x" * 50)]}, {"parts": [say("user-prompt", ["and this", {"kind": "image"}])]}]}
    (tmp_path / "c.json").write_text(json.dumps(chat))
    assert e.chat_pieces(str(tmp_path / "c.json")) == [(1, 2, "User: [log.txt]\n\nFix the login\nswax: Done."), (4, 4, "User: and this")]


def test_the_words_of_the_model_in_a_text_are_only_words():
    assert "<|" not in e.plain("<|image|><|audio|>") and "|>" not in e.plain("<|image|>")


@pytest.mark.parametrize("size", [(100, 100), (4000, 3000), (30, 5000), (5000, 30), (1, 1), (48, 48)])
def test_a_picture_of_any_shape_fits(size):
    squares, places = e.patches(Image.new("RGBA", size))
    assert squares.shape[1] == 768 and len(squares) == len(places) and len(squares) % 9 == 0 and 9 <= len(squares) <= e.PICTURE * 9
    assert squares.min() >= 0 and squares.max() <= 1 and places[:, 0].max() + 1 == len({x for x, _ in places.tolist()})


def test_sound_becomes_pitches(tmp_path):
    t = np.arange(16000) / 16000
    mel, mask = e.spectrogram(np.sin(2 * np.pi * 1000 * t).astype(np.float32))
    centres = 700 * (10 ** (np.linspace(0, 2595 * math.log10(1 + 8000 / 700), 130)[1:-1] / 2595) - 1)
    assert mel.shape == (len(mask), 128) and abs(centres[mel[50].argmax()] - 1000) < 60 and mask[:95].all()


def test_recordings_are_heard_at_the_right_speed(tmp_path):
    pytest.importorskip("av")
    for channels, rate in ((1, 8000), (2, 44100)):
        got = e.hear(str(tone(tmp_path / "a.wav", 2, rate, 440, channels)))
        assert abs(len(got) - 32000) < 400 and 0.35 < abs(got[1000:-1000]).max() < 0.38
        assert abs(np.abs(np.fft.rfft(got[:16000])).argmax() - 440) <= 2


# -------------------------------------------------------------------- the index ---

class FakeModel(e.Model):
    """Texts are near when they share letters. Counts what it is asked."""

    def __init__(self):
        super().__init__(Path())
        self.read = []

    def text(self, texts):
        self.read += texts
        out = np.zeros((len(texts), e.DIM), np.float32)
        for n, t in enumerate(texts):
            for c in t.split("text: ")[-1].split("query: ")[-1].lower():
                out[n, ord(c) % e.DIM] += 1
        return e.unit(out)

    def picture(self, image):
        return e.unit(np.ones(e.DIM))


@pytest.fixture
def made(tmp_path):
    engine = e.Engine(tmp_path)
    engine.model = FakeModel()
    yield engine
    for index in engine.indexes.values():
        index.db.close()


def entry(path, kind="code", name=""):
    s = path.stat()
    return [name or path.name, str(path), kind, f"{s.st_mtime_ns}-{s.st_size}"]


def done(engine, db, files):
    engine.sync(db, files)
    until = time.monotonic() + 20
    while engine.state(db)["left"]:
        assert time.monotonic() < until
        time.sleep(0.01)
    return engine.state(db)


def test_only_what_is_new_is_read(made, tmp_path):
    a, b, db = tmp_path / "a.py", tmp_path / "b.py", str(tmp_path / "i.db")
    long = "\n".join(f"def f{n}():\n    return 'zebra {n}'\n" for n in range(200))
    a.write_text(long)
    b.write_text("queue")
    assert done(made, db, [entry(a), entry(b)])["files"] == {"code": 2}
    first = len(made.model.read)
    done(made, db, [entry(a), entry(b)])
    assert len(made.model.read) == first
    a.write_text(long + "\ndef last(): pass\n")
    done(made, db, [entry(a), entry(b)])
    assert 1 <= len(made.model.read) - first <= 2 < first                               # only the end of the file is new
    hit = made.search(db, "queue")["hits"]["code"][0]
    assert (hit["name"], hit["a"], hit["text"]) == ("b.py", 1, "queue")
    assert done(made, db, [entry(a)])["files"] == {"code": 1} and all(h["name"] == "a.py" for h in made.search(db, "queue")["hits"]["code"])


def test_a_broken_file_does_not_stop_the_others(made, tmp_path):
    bad, good, db = tmp_path / "x.png", tmp_path / "g.png", str(tmp_path / "i.db")
    bad.write_bytes(b"no picture")
    Image.new("RGB", (60, 60)).save(good)
    now = done(made, db, [entry(bad, "image"), entry(good, "image")])
    assert now["files"] == {"image": 1} and now["problems"][0][0] == "x.png"
    assert "Unidentified" in made.add(db, entry(bad, "image"))["problem"] and made.add(db, entry(good, "image"))["problem"] == ""


def test_words_and_meaning_are_searched_together(made, tmp_path):
    rows = [("a.py", "code", 1, 2, ""), ("b.py", "code", 1, 2, ""), ("b.py", "code", 3, 4, ""), ("c.py", "code", 1, 2, "")]
    assert e.merged(rows, np.array([.9, .8, .7, .1])) == [0, 1, 3]
    assert e.merged(rows, np.array([.9, .8, .7, .1]), np.array([0, 0, 5., 0]))[:2] == [1, 2]      # b.py is in both, with two places
    assert e.words_of("openURL open_url 2x") == ["open", "url", "open", "url", "2x"]
    db = str(tmp_path / "i.db")
    for n in ("one", "two"):
        (tmp_path / f"{n}.py").write_text(f"def f():\n    return '{n} ReplayGuard'" if n == "two" else "def draugy_alperg(): pass")
    done(made, db, [entry(tmp_path / "one.py"), entry(tmp_path / "two.py")])
    assert made.search(db, "replay guard")["hits"]["code"][0]["name"] == "two.py"
    (tmp_path / "two.py").unlink()
    assert made.search(db, "replay guard")["hits"]["code"]                                      # a file that has just gone is no problem


def test_kinds_and_the_file_itself_can_be_left_out(made, tmp_path):
    db = str(tmp_path / "i.db")
    for n in ("a.py", "b.py", "c.md"):
        (tmp_path / n).write_text("same words")
    done(made, db, [entry(tmp_path / "a.py"), entry(tmp_path / "b.py"), entry(tmp_path / "c.md", "text")])
    assert set(made.search(db, "same", kinds=["text"])["hits"]) == {"text"}
    got = made.search(db, file=str(tmp_path / "a.py"), kind="code", skip="a.py")["hits"]
    assert [h["name"] for h in got["code"]] == ["b.py"]


def test_the_kind_with_the_nearest_piece_comes_first(made, tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("one", encoding="utf-8")
    (tmp_path / "b.md").write_text("two", encoding="utf-8")
    db = str(tmp_path / "i.db")
    done(made, db, [entry(tmp_path / "a.py"), entry(tmp_path / "b.md", "text")])
    rows = made.index(db).load()[1]
    for want in ("code", "text"):
        row = next(n for n, r in enumerate(made.index(db).load()[0]) if r[1] == want)
        monkeypatch.setattr(made, "_question", lambda *_, v=rows[row]: {"": v})
        assert next(iter(made.search(db, file="x", kind="code")["hits"])) == want


def test_two_programs_share_an_index_and_an_older_format_is_made_anew(made, tmp_path):
    a, db = tmp_path / "a.py", str(tmp_path / "i.db")
    a.write_text("queue")
    done(made, db, [entry(a)])
    other = e.Engine(tmp_path)
    other.model = FakeModel()
    assert other.search(db, "queue")["hits"]["code"][0]["name"] == "a.py" and len(other.model.read) == 2
    other.sync(db, [])
    assert made.search(db, "queue")["hits"] == {}
    done(made, db, [entry(a)])
    other.index(db).db.execute("UPDATE about SET value='0'")
    other.index(db).db.close()
    fresh = e.Index(Path(db))
    assert fresh.state()["files"] == {}
    fresh.db.close()


def test_names_are_ranked_and_remembered(made):
    assert np.argmax(made.rank("save", ["Open", "Save", "Zoom"])["scores"]) == 1
    before = len(made.model.read)
    made.rank("open", ["Open", "Save", "Zoom"])
    assert len(made.model.read) == before + 1


# --------------------------------------------------------------- the real model ---

@pytest.fixture(scope="module")
def model():
    return e.Model(Path(HOME) / "embeddinggemma-2")


@real
def test_texts_score_as_google_and_hugging_face_say(model):
    planets = ["Venus is often called Earth's twin because of its similar size and proximity.", "Mars, known for its reddish appearance, is often referred to as the Red Planet.",
               "Jupiter, the largest planet in our solar system, has a prominent red spot.", "Saturn, famous for its rings, is sometimes mistaken for the Red Planet."]
    q, *docs = model.text(["task: search result | query: Which planet is known as the Red Planet?", *(f"title: none | text: {p}" for p in planets)])
    for doc, want in zip(docs, (0.684, 0.854, 0.752, 0.783)):
        assert abs(float(doc @ q) - want) < 0.02


@real
def test_a_text_alone_and_with_others_is_the_same(model):
    texts = ["title: none | text: a", "title: none | text: " + "a much longer text about ships and the sea " * 8]
    assert (model.text(texts) @ model.text(texts[:1])[0])[0] > 0.98


@real
def test_pictures_and_sound_lie_near_their_words(model, tmp_path):
    from PIL import ImageDraw
    red = Image.new("RGB", (400, 300), "white")
    ImageDraw.Draw(red).ellipse((100, 50, 300, 250), fill="red")
    circle, stairs = model.text([f"task: search result | query: {t}" for t in ("a red circle", "a photo of a wooden staircase")])
    v = model.picture(red)
    assert float(v @ circle) > float(v @ stairs) + 0.05
    beep, speech = model.text([f"task: search result | query: {t}" for t in ("a constant electronic beep tone", "a person telling a story")])
    s = model.sound(e.hear(str(tone(tmp_path / "t.wav", 3))))
    assert float(s @ beep) > float(s @ speech)


# ------------------------------------------------------------ a damaged index ---

class Plain:
    """Instead of the model: every piece of text is the same vector."""

    def pieces(self, name, path, kind, wait=lambda: None, known=None):
        yield 1, 1, np.ones(e.DIM, np.float32), ""

    def text(self, texts):
        return np.ones((len(texts), e.DIM), np.float32)


def read(engine, db, files):
    engine.sync(str(db), files)
    for _ in range(200):
        if not engine.state(str(db))["left"]:
            break
        time.sleep(0.02)
    return engine.state(str(db))


@pytest.mark.parametrize("damage", [b"this is no database at all " * 300, b"SQLite format 3\0" + b"\xff" * 5000])
def test_a_damaged_index_is_made_anew(tmp_path, damage):
    db, file = tmp_path / "i" / "p.db", tmp_path / "a.txt"
    db.parent.mkdir()
    db.write_bytes(damage)
    file.write_text("hello")
    engine = e.Engine(tmp_path)
    engine.model = Plain()
    assert read(engine, db, [["a.txt", str(file), "text", "1"]])["files"] == {"text": 1}
    assert engine.search(str(db), "hello")["hits"]["text"][0]["name"] == "a.txt"
    engine.anew(str(db))
    assert engine.state(str(db))["files"] == {} and read(engine, db, [["a.txt", str(file), "text", "1"]])["files"] == {"text": 1}


def test_nobody_waits_for_an_index_that_can_not_be_written(tmp_path, monkeypatch):
    engine = e.Engine(tmp_path)
    engine.model = Plain()
    monkeypatch.setattr(e.Index, "put", lambda *a, **k: (_ for _ in ()).throw(e.sqlite3.OperationalError("database or disk is full")))
    got = read(engine, tmp_path / "p.db", [[f"{n}.txt", "x", "text", "1"] for n in range(5)])
    assert got["left"] == 0 and got["problems"] == [("the index", "database or disk is full")]


def test_long_work_in_the_background_rests_and_short_work_does_not(monkeypatch):
    """Reading a whole project kept half of a laptop busy for half an hour."""
    clock, slept = [100.0], []
    monkeypatch.setattr(e.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(e.time, "sleep", lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    made = e.Engine(Path("nowhere"))
    pause = made.pace()
    for _ in range(5):                          # a few files after an edit: at once
        clock[0] += 3
        pause()
    assert not slept
    for _ in range(20):
        clock[0] += 3
        pause()
    worked, rested = 20 * 3, sum(slept)
    assert 0.7 * worked <= rested <= worked * 1.1
    clock[0] += 500                             # one enormous piece does not stop everything for as long
    slept.clear()
    pause()
    assert 0 < sum(slept) <= e.LONGEST_REST and made.asked >= clock[0] - e.LONGEST_REST       # and it is not taken for idle


@pytest.mark.parametrize("processors, threads", [(None, 1), (2, 1), (4, 1), (8, 2), (16, 4), (64, 4)])
def test_it_takes_a_quarter_of_the_processor_and_does_not_spin(monkeypatch, processors, threads):
    import sys
    from types import SimpleNamespace
    made_with = []

    class Options:
        def add_session_config_entry(self, key, value):
            self.__dict__[key] = value
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(SessionOptions=Options, InferenceSession=lambda path, opts, providers: made_with.append(vars(opts))))
    monkeypatch.setattr(e.os, "cpu_count", lambda: processors)
    e.Model(Path("nowhere"))._part("model")
    assert made_with[0]["intra_op_num_threads"] == threads and made_with[0]["session.intra_op.allow_spinning"] == "0"

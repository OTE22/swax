"""The search engine: EmbeddingGemma 2 on ONNX Runtime, and an index per project. A program of its own.

    <python of the search> engine.py <folder of the model>

It reads one JSON request per line and answers each with one line, so it needs nothing from swax. Text, code, old
chats, pictures, sound and video all become a vector of 768 numbers in the same space; what means the same lies
close together. The index holds the vectors and where they come from (file, lines or seconds), not the content.

How a picture and a sound are prepared follows the reference code of the model (Apache 2.0) in Hugging Face's
transformers: Gemma4ImageProcessor, Gemma4AudioFeatureExtractor and EmbeddingGemma2Processor.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path

import numpy as np

DIM = 768
FORMAT = "2"                        # another way of cutting or preparing: every index is made anew
IDLE = 600.0                        # seconds without a request, then the memory is given back
SPRINT = 20.0                       # seconds of work in the background at full speed: what a few edits need. After that it rests as long as it works
LONGEST_REST = 5.0
CHUNK, CHUNK_LINES = 1500, 60       # characters and lines of one piece of text
GIST = 420                          # characters of a piece of code that the model reads
MAX_PIECES = 200                    # of one file
MAX_TOKENS = 1024
BATCH = 8
RATE = 16_000                       # sound: samples per second
SOUND = 30                          # seconds of sound in one piece
MAX_SOUND = 30 * 60                 # of a long recording, only the first half hour
FRAMES, CLIP = 32, 4                # pictures taken from a video, and how many of them make one piece
PICTURE, FRAME = 140, 70            # detail of a picture and of a video frame. The model takes up to 280, but that is 13 s on a laptop, not 7
MEDIA = {"image", "sound", "video"}


# ------------------------------------------------------------------- preparing ---

def plain(text: str) -> str:
    """Words such as <|image|> have a special meaning for the model. In a text they are only words."""
    return text.replace("<|", "< |").replace("|>", "| >")


def cut(text: str) -> list[tuple[int, int, str]]:
    """(first line, last line, text) of each piece. It ends at an empty line or a new definition where it can."""
    out, lines, start = [], text.split("\n"), 0
    while start < len(lines) and len(out) < MAX_PIECES:
        size, end, good = 0, start, 0
        while end < len(lines) and end - start < CHUNK_LINES and (size + len(lines[end]) <= CHUNK or end == start):
            size += len(lines[end]) + 1
            end += 1
            if size > CHUNK / 3 and end < len(lines) and (not lines[end].strip() or re.match(r"(?:async )?(?:def|class|function|export|func|fn|pub|public|#+) ", lines[end])):
                good = end
        if end < len(lines) and good:
            end = good
        piece = "\n".join(lines[start:end])
        if piece.strip():
            out.append((start + 1, end, piece[:CHUNK * 2]))
        start = end
    return out


TELLS = re.compile(r"^\s*(?:(?:export |default |async |static |public |private |protected |pub |abstract |final )*"
                   r"(?:def|class|function|func|fn|interface|struct|enum|trait|impl|type|module|namespace|sub|CREATE)\b|#|//|/\*|\*|--|<!--|;;)"
                   r"|\"\"\"|'\''|(['\"`])[^'\"`]*[A-Za-z]{2,} [A-Za-z]{2,} [^'\"`]*\1")


def gist(code: str) -> str:
    """The lines that say what a piece of code is about: names, comments and messages first, then the rest as far as it
    fits. A laptop without a graphics card reads about 270 tokens a second, so all of the code would take too long."""
    lines, kept, size = code.split("\n"), set(), 0
    short = [re.sub(r"\s+", " ", line).strip()[:200] for line in lines]
    tells = [bool(TELLS.search(line[:400])) for line in lines]
    for wanted in (True, False):
        for n, line in enumerate(short):
            if tells[n] is wanted and size + len(line) <= GIST and re.search(r"\w\w", line):
                kept.add(n)
                size += len(line) + 1
    return "\n".join(short[n] for n in sorted(kept)) or code[:GIST]


def read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read(2_000_000)
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    return "" if b"\0" in raw[:4096] else raw.decode("utf-8-sig", "replace")


def chat_pieces(path: str) -> list[tuple[int, int, str]]:
    """What the user wrote and what swax answered, turn by turn. Tool calls and their results are left out."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    turns: list[list] = []
    for number, message in enumerate(data.get("messages") or [], 1):
        for part in message.get("parts") or []:
            content = part.get("content")
            if isinstance(content, list):
                content = "\n".join(c for c in content if isinstance(c, str))
            if not isinstance(content, str) or not content.strip():
                continue
            if part.get("part_kind") == "user-prompt" and "<live_context" not in content[:60]:
                content = re.sub(r'<file uri="(?:[^"]*[\\/])?([^"]*)">\n.*?\n</file>', r"[\1]", content, flags=re.S)       # attached: its name is enough
                turns.append([number, number, "User: " + content.strip()[:CHUNK]])
            elif part.get("part_kind") == "text" and turns:
                turns[-1][1] = number
                turns[-1][2] += "\nswax: " + content.strip()
    return [(a, b, text[:CHUNK * 2]) for a, b, text in turns[-MAX_PIECES:]]


def picture_size(height: int, width: int, tokens: int) -> tuple[int, int]:
    """The largest size of the same shape that fits into `tokens` squares of 48 pixels."""
    factor = math.sqrt(tokens * 48 * 48 / (height * width))
    h, w = math.floor(factor * height / 48) * 48, math.floor(factor * width / 48) * 48
    if not h:
        h, w = 48, min(max(1, width // height), tokens) * 48
    elif not w:
        h, w = min(max(1, height // width), tokens) * 48, 48
    return h, w


def patches(image, tokens: int = PICTURE) -> tuple[np.ndarray, np.ndarray]:
    """A PIL picture as squares of 16 pixels with their places."""
    from PIL import Image
    if image.mode in ("RGBA", "LA", "P"):                       # transparent parts are white, as on a page
        image = image.convert("RGBA")
        image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image)
    image = image.convert("RGB")
    h, w = picture_size(image.height, image.width, tokens)
    pixels = np.asarray(image.resize((w, h), Image.Resampling.BICUBIC), dtype=np.float32) / 255
    rows, cols = h // 16, w // 16
    squares = pixels.reshape(rows, 16, cols, 16, 3).transpose(0, 2, 1, 3, 4).reshape(rows * cols, -1)
    x, y = np.meshgrid(np.arange(cols), np.arange(rows))
    return squares, np.stack([x, y], -1).reshape(-1, 2).astype(np.int64)


def _mel_filters() -> np.ndarray:
    def to_mel(hz):
        return 2595.0 * np.log10(1 + np.asarray(hz) / 700)
    edges = 700 * (10 ** (np.linspace(to_mel(0.0), to_mel(RATE / 2), 130) / 2595) - 1)
    bins = np.linspace(0, RATE / 2, 257)
    slopes = edges[None, :] - bins[:, None]
    gaps = np.diff(edges)
    return np.maximum(0, np.minimum(-slopes[:, :-2] / gaps[:-1], slopes[:, 2:] / gaps[1:]))


def spectrogram(sound: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Sound as 128 pitches every 10 ms, and which of these moments are real rather than padding."""
    real = len(sound)
    sound = np.pad(sound, (160, -real % 128))
    count = (len(sound) - 321) // 160 + 1
    frames = np.lib.stride_tricks.sliding_window_view(sound, 320)[::160][:count] * (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(320) / 320)).astype(np.float32)
    mel = np.log(np.abs(np.fft.rfft(frames, n=512)) @ _mel_filters() + 1e-3).astype(np.float32)
    ends = np.arange(count) * 160 + 320
    mask = (ends >= 160) & (ends < 160 + real)
    return mel * mask[:, None], mask


def hear(path: str) -> np.ndarray:
    """The sound of a recording or a video: one channel, 16,000 samples per second, between -1 and 1."""
    import av
    out, have = [], 0
    with av.open(path) as box:
        if not box.streams.audio:
            return np.zeros(0, np.float32)
        change = av.AudioResampler(format="fltp", rate=RATE)
        for frame in box.decode(box.streams.audio[0]):
            for part in change.resample(frame):
                out.append(part.to_ndarray().mean(0))           # the average: ffmpeg's own mix of two channels is louder
                have += len(out[-1])
            if have > MAX_SOUND * RATE:
                break
        else:
            out += [p.to_ndarray().mean(0) for p in change.resample(None)]
    return np.concatenate(out).astype(np.float32)[:MAX_SOUND * RATE] if out else np.zeros(0, np.float32)


def watch(path: str) -> list[tuple[float, object]]:
    """(second, picture) spread evenly over a video: one per second, at most FRAMES."""
    import av
    with av.open(path) as box:
        if not box.streams.video:
            return []
        stream = box.streams.video[0]
        stream.thread_type = "AUTO"
        length = float(box.duration or 0) / 1_000_000
        step, wanted, out = max(1.0, length / FRAMES), 0.0, []
        if length > 180:                                        # jump from picture to picture instead of decoding all of it
            for n in range(FRAMES):
                box.seek(int(n * step * 1_000_000))
                frame = next(box.decode(stream), None)
                if frame is not None:
                    out.append((n * step, frame.to_image()))
            return out
        for frame in box.decode(stream):
            if (at := float(frame.time or 0)) >= wanted:
                out.append((at, frame.to_image()))
                wanted = at + step
                if len(out) >= FRAMES:
                    break
        return out


# ------------------------------------------------------------------- the model ---

class Model:
    def __init__(self, folder: Path):
        self.folder, self.lock, self.parts, self.words = folder, threading.Lock(), {}, None

    def _part(self, name: str):
        if name not in self.parts:                              # each part is loaded when it is needed first
            import onnxruntime as ort
            opts = ort.SessionOptions()
            # measured on a laptop with 8 processors: 2 threads that don't spin while they wait for each other are as fast as 4 that do, for 60 % of the work
            opts.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2) // 4))
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            opts.enable_cpu_mem_arena = False                   # else the memory of the largest picture is kept
            opts.log_severity_level = 3
            self.parts[name] = ort.InferenceSession(str(self.folder / f"onnx/{name}_q4.onnx"), opts, providers=["CPUExecutionProvider"])
        return self.parts[name]

    def _tokens(self, texts: list[str]):
        if self.words is None:
            from tokenizers import Tokenizer
            self.words = Tokenizer.from_file(str(self.folder / "tokenizer.json"))
            self.words.no_truncation()
            self.words.no_padding()
        return self.words.encode_batch(texts)

    def _run(self, texts: list[str], limit: int = MAX_TOKENS, **features) -> np.ndarray:
        ids = [e.ids if len(e.ids) <= limit else [*e.ids[:limit - 1], e.ids[-1]] for e in self._tokens(texts)]
        length = max(map(len, ids))
        out = self._part("model").run(["sentence_embedding"], {
            "input_ids": np.array([i + [0] * (length - len(i)) for i in ids], np.int64),
            "attention_mask": np.array([[1] * len(i) + [0] * (length - len(i)) for i in ids], np.int64),
            **{f"{k}_features": features.get(k, np.zeros((0, 512), np.float32)) for k in ("image", "video", "audio")}})[0]
        return unit(out)

    def text(self, texts: list[str]) -> np.ndarray:
        """Ready texts, with their prefix. Those of about the same length go together."""
        out, order = np.zeros((len(texts), DIM), np.float32), sorted(range(len(texts)), key=lambda n: len(texts[n]))
        for at in range(0, len(order), BATCH):
            some = order[at:at + BATCH]
            with self.lock:
                out[some] = self._run([texts[n] for n in some])
        return out

    def picture(self, image) -> np.ndarray:
        squares, places = patches(image)
        with self.lock:
            seen = self._part("vision_encoder").run(None, {"pixel_values": squares[None], "pixel_position_ids": places[None]})[0]
            return self._run(["<|image>" + "<|image|>" * len(seen) + "<image|>"], 8192, image=seen)[0]

    def clip(self, images: list) -> np.ndarray:
        """A few pictures of a video, one after the other, as one meaning."""
        seen = []
        for image in images:
            squares, places = patches(image, FRAME)
            with self.lock:
                seen.append(self._part("vision_encoder").run(None, {"pixel_values": squares[None], "pixel_position_ids": places[None]})[0])
        with self.lock:
            return self._run(["".join("<|image>" + "<|video|>" * len(s) + "<image|>" for s in seen)], 8192, video=np.concatenate(seen))[0]

    def sound(self, samples: np.ndarray) -> np.ndarray:
        mel, mask = spectrogram(samples)
        with self.lock:
            heard = self._part("audio_encoder").run(None, {"input_features": mel[None], "input_features_mask": mask[None]})[0]
            return self._run(["<|audio>" + "<|audio|>" * len(heard) + "<audio|>"], 8192, audio=heard)[0]

    # -- a whole file --

    def pieces(self, name: str, path: str, kind: str, wait=lambda: None, known: dict | None = None):
        """Yields (first, last, vector, hash) of a file: lines for texts, seconds for sound and video, turns for chats.
        `known`: the vectors of its texts from before, by hash. After an edit only what is new is read again."""
        if kind == "image":
            from PIL import Image, ImageOps
            with Image.open(path) as image:
                image.draft("RGB", (1600, 1600))                # a photo of 50 megapixels need not be read in full
                yield 0, 0, self.picture(ImageOps.exif_transpose(image)), ""
            return
        if kind == "video":
            frames = watch(path)
            for at in range(0, len(frames), CLIP):
                wait()
                some = frames[at:at + CLIP]
                yield int(some[0][0]), int(some[-1][0]), self.clip([image for _, image in some]), ""
        if kind in ("sound", "video"):
            samples = hear(path)
            if len(samples) and float(np.abs(samples).max()) < 1e-3:
                return                                          # silence means nothing
            for at in range(0, len(samples), SOUND * RATE):
                piece = samples[at:at + SOUND * RATE]
                if len(piece) < RATE and at:
                    break
                wait()
                yield at // RATE, (at + len(piece)) // RATE, self.sound(np.pad(piece, (0, max(0, RATE // 2 - len(piece))))), ""
            return
        cuts = chat_pieces(path) if kind == "chat" else cut(read_text(path))
        title, known = plain("chat with swax" if kind == "chat" else name), known or {}
        ready = [(a, b, f"title: {title} | text: {plain(gist(t) if kind == 'code' else t)}") for a, b, t in cuts]
        marks = [hashlib.sha256(t.encode("utf-8", "replace")).hexdigest()[:24] for _, _, t in ready]
        new = [n for n, mark in enumerate(marks) if mark not in known]
        for at in range(0, len(new), BATCH):
            wait()
            some = new[at:at + BATCH]
            known.update(zip((marks[n] for n in some), self.text([ready[n][2] for n in some])))
        for (a, b, _), mark in zip(ready, marks):
            yield a, b, known[mark], mark


def unit(v: np.ndarray) -> np.ndarray:
    return (v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)).astype(np.float32)


# ------------------------------------------------------------------- the words ---

def words_of(text: str) -> list[str]:
    """openURL and open_url are both the words open and url."""
    return [w.lower() for w in re.findall(r"[^\W_]{2,}", re.sub(r"([a-z\d])([A-Z])", r"\1 \2", text))]


class Words:
    """An ordinary word search (BM25) over the same pieces. The words are read from the files when they are first needed
    and stay in memory only."""

    def __init__(self):
        self.files: dict[str, tuple] = {}

    def _pieces(self, name: str, path: str, kind: str, places: set) -> dict:
        try:
            s = os.stat(path)
            mark = (s.st_mtime_ns, s.st_size, frozenset(places))
            if name not in self.files or self.files[name][0] != mark:
                lines = [] if kind == "chat" else read_text(path).split("\n")
                texts = {(a, b): t for a, b, t in chat_pieces(path)} if kind == "chat" else {(a, b): "\n".join(lines[a - 1:b]) for a, b in places}
                self.files[name] = (mark, {at: Counter(words_of(name + " " + t)) for at, t in texts.items()})
            return self.files[name][1]
        except (OSError, ValueError):
            return {}

    def scores(self, question: str, rows: list) -> np.ndarray:
        """One number per row (name, kind, a, b, path); 0 where none of the words is."""
        places: dict[str, tuple] = {}
        for name, kind, a, b, path in rows:
            places.setdefault(name, (path, kind, set()))[2].add((a, b))
        counts = {name: self._pieces(name, path, kind, at) for name, (path, kind, at) in places.items()}
        bags = [counts[r[0]].get((r[2], r[3])) or Counter() for r in rows]
        lengths = np.array([sum(b.values()) for b in bags], np.float32)
        usual, out = float(lengths.mean()) or 1.0, np.zeros(len(rows), np.float32)
        for word in set(words_of(question)):
            often = np.array([b[word] for b in bags], np.float32)
            have = int((often > 0).sum())
            if have:
                out += math.log(1 + (len(rows) - have + 0.5) / (have + 0.5)) * often * 2.2 / (often + 1.2 * (0.25 + 0.75 * lengths / usual))
        return out


def merged(rows: list, *rankings: np.ndarray) -> list[int]:
    """Several rankings as one: a file counts by its place in each of them (reciprocal rank fusion). Of each file, the best
    piece of every ranking, at most two."""
    total: dict[str, float] = {}
    shown: dict[str, list[int]] = {}
    for scores in rankings:
        place = 0
        seen = set()
        for n in np.argsort(-scores, kind="stable"):
            if scores[n] <= 0:
                break
            name = rows[n][0]
            if name in seen:
                continue
            seen.add(name)
            place += 1
            total[name] = total.get(name, 0.0) + 1 / (60 + place)
            if int(n) not in shown.setdefault(name, []) and len(shown[name]) < 2:
                shown[name].append(int(n))
    return [n for name in sorted(total, key=lambda x: -total[x]) for n in shown[name]]


# ------------------------------------------------------------------- the index ---

class Index:
    """The vectors of one project, in one SQLite file. Several swax programs may use it at once."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        try:
            self._tables()
        except BaseException:
            self.db.close()                                     # Windows does not delete a file that is open
            raise
        self.version, self.rows, self.matrix = None, [], np.zeros((0, DIM), np.float32)
        self.wanted: list[list] = []
        self.trouble = ""                                       # why the last reading ended early
        self.left, self.now, self.thread, self.closing = 0, "", None, False

    def _tables(self) -> None:
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS about (key TEXT PRIMARY KEY, value TEXT)")
        if (self.db.execute("SELECT value FROM about WHERE key='format'").fetchone() or [FORMAT])[0] != FORMAT:
            self.db.execute("DROP TABLE IF EXISTS files")
            self.db.execute("DROP TABLE IF EXISTS pieces")
        self.db.execute("INSERT OR REPLACE INTO about VALUES ('format', ?)", (FORMAT,))
        self.db.execute("CREATE TABLE IF NOT EXISTS files (name TEXT PRIMARY KEY, path TEXT, kind TEXT, mark TEXT, problem TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS pieces (name TEXT, kind TEXT, a INTEGER, b INTEGER, vector BLOB, hash TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS by_name ON pieces (name)")

    def marks(self) -> dict[str, str]:
        with self.lock:
            return dict(self.db.execute("SELECT name, mark FROM files"))

    def put(self, name: str, path: str, kind: str, mark: str, pieces: list, problem: str = "") -> None:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM pieces WHERE name=?", (name,))
                self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)", (name, path, kind, mark, problem))
                self.db.executemany("INSERT INTO pieces VALUES (?,?,?,?,?,?)", [(name, kind, a, b, v.astype(np.float16).tobytes(), h) for a, b, v, h in pieces])
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.version = None

    def known(self, name: str) -> dict[str, np.ndarray]:
        with self.lock:
            return {h: np.frombuffer(v, np.float16).astype(np.float32) for h, v in self.db.execute("SELECT hash, vector FROM pieces WHERE name=? AND hash<>''", (name,))}

    def drop(self, names: list[str]) -> None:
        with self.lock:
            for table in ("pieces", "files"):
                self.db.executemany(f"DELETE FROM {table} WHERE name=?", [(n,) for n in names])
            self.version = None

    def load(self) -> tuple[list, np.ndarray]:
        with self.lock:
            version = self.db.execute("PRAGMA data_version").fetchone()[0]          # changes when another program writes
            if version != self.version:
                rows = self.db.execute("SELECT p.name, p.kind, p.a, p.b, f.path, p.vector FROM pieces p JOIN files f ON f.name = p.name").fetchall()
                self.rows = [r[:5] for r in rows]
                self.matrix = np.frombuffer(b"".join(r[5] for r in rows), np.float16).reshape(-1, DIM).astype(np.float32)
                self.version = version
            return self.rows, self.matrix

    def state(self) -> dict:
        with self.lock:
            kinds = dict(self.db.execute("SELECT kind, COUNT(*) FROM files WHERE problem='' GROUP BY kind"))
            bad = self.db.execute("SELECT name, problem FROM files WHERE problem<>'' LIMIT 20").fetchall()
        return {"files": kinds, "left": self.left, "now": self.now, "problems": bad + ([("the index", self.trouble)] if self.trouble else [])}


def damaged(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.DatabaseError) and any(w in str(exc) for w in ("malformed", "not a database", "disk image"))


def remove(path: str) -> None:
    for end in ("", "-wal", "-shm"):
        Path(path + end).unlink(missing_ok=True)


class Engine:
    def __init__(self, folder: Path):
        self.model, self.indexes = Model(folder), {}
        self.words: dict[str, Words] = {}
        self.asked, self.asking = time.monotonic(), 0
        self.kept: OrderedDict[str, np.ndarray] = OrderedDict()                     # names of buttons come again and again
        self.guard = threading.Lock()

    def index(self, path: str) -> Index:
        with self.guard:
            if path not in self.indexes:
                try:
                    self.indexes[path] = Index(Path(path))
                except sqlite3.DatabaseError as exc:
                    if not damaged(exc):
                        raise
                    remove(path)
                    self.indexes[path] = Index(Path(path))
            return self.indexes[path]

    def anew(self, path: str) -> None:
        """The index is damaged, after a crash or a full disk. It holds nothing of its own, so it is made once more."""
        with self.guard:
            if old := self.indexes.pop(path, None):
                with old.lock:
                    old.closing = True
                    old.db.close()
            self.words.pop(path, None)
            remove(path)

    def _wait(self) -> None:
        while self.asking:                                      # a question goes before the work in the background
            time.sleep(0.02)

    def pace(self):
        """For one long work in the background: called before every piece of it."""
        began = last = time.monotonic()

        def pause() -> None:
            nonlocal last
            self._wait()
            now = time.monotonic()
            if now - began > SPRINT and now > last:
                time.sleep(min(now - last, LONGEST_REST))
            self.asked = last = time.monotonic()
        return pause

    # -- requests --

    def sync(self, db: str, files: list, **_) -> dict:
        """`files`: every [name, path, kind, mark] there should be. What is new or changed is read in the background, newest first."""
        index = self.index(db)
        marks = index.marks()
        gone = set(marks) - {f[0] for f in files}
        if gone:
            index.drop(sorted(gone))
        with index.lock:
            index.wanted = [f for f in files if marks.get(f[0]) != f[3]]
            index.left, index.trouble = len(index.wanted), ""
            if index.wanted and (index.thread is None or not index.thread.is_alive()):
                index.thread = threading.Thread(target=self._work, args=(index,), daemon=True)
                index.thread.start()
        return index.state()

    def _work(self, index: Index) -> None:
        pause = self.pace()
        while True:
            with index.lock:
                if not index.wanted or index.closing:
                    index.left, index.now, index.thread = 0, "", None
                    return
                name, path, kind, mark = index.wanted.pop(0)
                index.now, index.left = name, len(index.wanted) + 1
            pause()
            try:
                if index.marks().get(name) != mark:             # another swax may have done it meanwhile
                    self._read(index, name, path, kind, mark, pause)
            except sqlite3.Error as exc:                        # a full disk, a damaged index: nobody may wait for the rest
                with index.lock:
                    index.wanted, index.left, index.now, index.thread, index.trouble = [], 0, "", None, str(exc)
                return

    def _read(self, index: Index, name: str, path: str, kind: str, mark: str, wait=lambda: None) -> None:
        try:
            pieces, problem = list(self.model.pieces(name, path, kind, wait, index.known(name))), ""
        except MemoryError:
            pieces, problem = [], "not enough memory"
        except Exception as exc:                                # one broken file must not stop the others
            pieces, problem = [], f"{type(exc).__name__}: {str(exc)[:160]}"
        index.put(name, path, kind, mark, pieces, problem)

    def add(self, db: str, file: list, **_) -> dict:
        """One file now, for example something the user has just put into the chat."""
        index = self.index(db)
        if index.marks().get(file[0]) != file[3]:
            self._read(index, *file)
        with index.lock:
            problem = index.db.execute("SELECT problem FROM files WHERE name=?", (file[0],)).fetchone()[0]
        return {"problem": problem, **index.state()}

    def state(self, db: str, **_) -> dict:
        return self.index(db).state()

    def _question(self, text: str, file: str, kind: str) -> dict[str, np.ndarray]:
        if file:
            vectors = [p[2] for p in self.model.pieces(os.path.basename(file), file, kind)]
            if not vectors:
                raise ValueError("there is nothing in this file to search with")
            return {"": unit(np.mean(vectors, 0))}
        code, other = self.model.text([f"task: code retrieval | query: {plain(text)}", f"task: search result | query: {plain(text)}"])
        return {"code": code, "": other}

    def search(self, db: str, text: str = "", file: str = "", kind: str = "", kinds: list | None = None, limit: int = 8, skip: str = "", **_) -> dict:
        """The best pieces of each kind, by meaning and by words together. The kind with the nearest piece comes first."""
        index = self.index(db)
        asked = self._question(text, file, kind)
        rows, matrix = index.load()
        hits: dict[str, list] = {}
        if rows:
            scores = {k: matrix @ v for k, v in asked.items()}
            by_kind: dict[str, list[int]] = {}
            for n, row in enumerate(rows):
                if (not kinds or row[1] in kinds) and row[0] != skip:
                    by_kind.setdefault(row[1], []).append(n)
            for k, places in by_kind.items():
                all_scores = scores.get(k, scores[""])[places]
                best: list[dict] = []
                some, rankings = [rows[n] for n in places], [all_scores]
                if text and k not in MEDIA:
                    rankings.append(self.words.setdefault(db, Words()).scores(text, some))
                for n in merged(some, *rankings):
                    name, _, a, b, path = some[n]
                    best.append({"name": name, "path": path, "kind": k, "a": a, "b": b, "score": round(float(all_scores[n]), 4), "text": self._shown(path, k, a, b)})
                    if len(best) >= limit:
                        break
                hits[k] = best
        return {"hits": dict(sorted(hits.items(), key=lambda kind: -max(h["score"] for h in kind[1]))), **index.state()}

    @staticmethod
    def _shown(path: str, kind: str, a: int, b: int) -> str:
        try:
            if kind == "chat":
                return next((t for x, _, t in chat_pieces(path) if x == a), "")[:CHUNK]
            return "" if kind in MEDIA else "\n".join(read_text(path).split("\n")[a - 1:b])[:CHUNK * 2]
        except (OSError, ValueError):
            return ""

    def rank(self, text: str, options: list[str], **_) -> dict:
        """How near each of many short texts, such as the names of buttons, is to a wish."""
        new = [o for o in dict.fromkeys(options) if o not in self.kept]
        for o, v in zip(new, self.model.text([f"title: none | text: {plain(o)}" for o in new]) if new else ()):
            self.kept[o] = v
        wish = self.model.text([f"task: search result | query: {plain(text)}"])[0]
        scores = [round(float(self.kept[o] @ wish), 4) for o in options]
        while len(self.kept) > 5000:
            self.kept.popitem(last=False)
        return {"scores": scores}

    def embed(self, items: list[dict], **_) -> dict:
        """The vectors themselves: [{"text": …}] with its prefix, or [{"file": …, "kind": …}]. Used by the tests."""
        out = []
        for i in items:
            v = self.model.text([i["text"]])[0] if "text" in i else unit(np.mean([p[2] for p in self.model.pieces(i["file"], i["file"], i["kind"])], 0))
            out.append([round(float(x), 6) for x in v])
        return {"vectors": out}


def main(folder: str) -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    say, sys.stdout = sys.stdout, sys.stderr                    # nothing else may write between the answers
    if os.name == "nt":                                         # the user's own programs go first
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)
    else:
        os.nice(5)
    engine, writing = Engine(Path(folder)), threading.Lock()

    def answer(request: dict) -> None:
        try:
            if request["do"] not in ("sync", "add", "state", "search", "rank", "embed"):
                raise ValueError(f"unknown request {request['do']}")
            asked = {k: v for k, v in request.items() if k not in ("id", "do")}
            try:
                result = getattr(engine, request["do"])(**asked)
            except sqlite3.DatabaseError as exc:
                if not damaged(exc):
                    raise
                engine.anew(asked["db"])
                if request["do"] not in ("sync", "add"):        # the new one is still empty: "nothing found" would be wrong
                    raise ValueError("the index was damaged and is made anew. Search again") from None
                result = getattr(engine, request["do"])(**asked)
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        finally:
            with engine.guard:
                engine.asking -= request["do"] in ("search", "rank")
        with writing:
            say.write(json.dumps({"id": request.get("id"), **result}, ensure_ascii=False) + "\n")
            say.flush()

    def rest() -> None:
        while time.monotonic() - engine.asked < IDLE or engine.asking:
            time.sleep(5)
        os._exit(0)
    threading.Thread(target=rest, daemon=True).start()
    for line in sys.stdin:
        if line.strip():
            engine.asked, request = time.monotonic(), json.loads(line)
            with engine.guard:
                engine.asking += request["do"] in ("search", "rank")
            threading.Thread(target=answer, args=(request,), daemon=True).start()
    os._exit(0)                                                 # swax has ended


if __name__ == "__main__":
    main(sys.argv[1])

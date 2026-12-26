"""The recorder and the speech model, as a program of its own: `python engine.py <kind> <model folder> [sound.wav]`.

One JSON request per line in, one answer per line out. What is recorded stays in memory and is dropped once it is text.
The program ends with swax, or by itself when nobody has used it for a while. With a sound file it "records" that
instead of the microphone, which is how the tests run it.
"""

import json
import os
import re
import sys
import threading
import time

RATE = 16000
LONGEST = 600                   # seconds; more is not a message
IDLE = 900                      # then the memory is given back
PIECE = 28                      # seconds the models take well at once
QUIET = 0.003                   # below this it is a quiet voice, or nobody spoke: the wrong microphone, or one that is turned off
SILENT = 0.0005                 # below this it is nobody


class Microphone:
    def __init__(self):
        import miniaudio
        self.sound, self.full, self.failed = bytearray(), False, ""
        self.device = miniaudio.CaptureDevice(input_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=RATE, buffersize_msec=50)
        if self.device.backend.lower() == "null":       # miniaudio falls back to it where there is no sound system
            raise RuntimeError("there is no sound system")
        listen = self._listen()
        next(listen)
        self.device.start(listen)

    def _listen(self):
        while True:
            data = yield
            if len(self.sound) < LONGEST * RATE * 2:
                self.sound += bytes(data)
            else:
                self.full = True

    def stop(self):
        self.device.close()
        return bytes(self.sound)


class SoundFile:
    """Stands in for the microphone in tests."""
    full = False

    def __init__(self, path):
        self.path = path

    def stop(self):
        import miniaudio
        return miniaudio.decode_file(self.path, miniaudio.SampleFormat.SIGNED16, 1, RATE).samples.tobytes()


def spoken(sound, np):
    """Whether there is a voice in it. Models invent words for silence. A quiet voice goes up and down, the noise of a microphone does not."""
    frames = sound[:len(sound) // 800 * 800].reshape(-1, 800)
    if not len(frames):
        return False
    loud = np.sqrt(np.square(frames).mean(axis=1))
    low, high = np.percentile(loud, (10, 90))
    return bool(loud.max() >= QUIET or loud.max() >= SILENT and high > 4 * low)


def cuts(sound, np):
    """Splits a long recording where it is quietest, so that no word is cut in two."""
    out, start = [], 0
    while len(sound) - start > PIECE * RATE:
        frame = RATE // 20
        window = sound[start + (PIECE - 10) * RATE:start + PIECE * RATE]
        loud = np.square(window[:len(window) // frame * frame].reshape(-1, frame)).mean(axis=1)
        smooth = np.convolve(loud, np.ones(5) / 5, "valid")
        at = start + (PIECE - 10) * RATE + (int(smooth.argmin()) + 2) * frame + frame // 2
        out.append(sound[start:at])
        start = at
    return [*out, sound[start:]]


class Cohere:
    """Cohere Transcribe 2.0 Nano. Run here because no released sherpa-onnx (2.0.4 is the newest) can read this version of it.
    Follows the reference of those who converted it: k2-fsa/sherpa-onnx, scripts/cohere_transcribe/v2/test_onnx.py."""
    END = 3                     # <|endoftext|>

    def __init__(self, folder, threads):
        try:
            import onnxruntime as ort
        except ImportError:
            raise RuntimeError("Cohere Transcribe can't run on this computer. Choose Whisper Base instead") from None
        options = ort.SessionOptions()
        options.intra_op_num_threads, options.log_severity_level = threads, 3
        self.encoder, self.decoder = (ort.InferenceSession(os.path.join(folder, f"cohere-{part}.int8.onnx"), options, providers=["CPUExecutionProvider"])
                                      for part in ("encoder", "decoder"))
        with open(os.path.join(folder, "tokens.txt"), encoding="utf-8") as f:
            self.ids = {token: int(number) for token, number in (line.rstrip("\n").rsplit(" ", 1) for line in f)}
        self.tokens = {number: token for token, number in self.ids.items()}

    def features(self, sound):
        import kaldi_native_fbank as knf
        options = knf.NemoFbankOptions()
        options.samp_freq, options.num_mel_bins, options.high_freq = RATE, 128, 8000
        bank = knf.OnlineNemoFbank(options)
        bank.accept_waveform(RATE, sound.tolist())
        bank.input_finished()
        if bank.num_frames_ready < 2:
            return None
        x, _ = bank.get_frames(0, bank.num_frames_ready, is_final=True)
        x = x - x[0]                                    # keeps bands without any sound at exactly zero
        x = x - x.mean(axis=0)
        return (x / (x.std(axis=0, ddof=1) + 1e-5)).T[None].astype("float32")

    def text(self, sound, language=""):
        import numpy as np
        mel = self.features(sound)
        if mel is None:
            return ""
        spoken = self.ids.get(f"<|{language}|>", self.ids["<|unklang|>"])       # without one it finds out by itself
        prompt = [self.ids[t] for t in ("\u2581", "<|startofcontext|>", "<|startoftranscript|>", "<|pnc|>", "<|verbatim|>")] + [spoken]
        cross = dict(zip(("n_layer_cross_k", "n_layer_cross_v"), self.encoder.run(None, {self.encoder.get_inputs()[0].name: mel})))
        shape = [n if isinstance(n, int) else 1 for n in self.decoder.get_inputs()[1].shape]
        keys = values = np.zeros(shape, np.float32)
        said, step, at = [], prompt, 0
        most = min(max(32, mel.shape[2] * 12 // 100), shape[3] - len(prompt))   # nobody says more than 12 tokens a second
        while len(said) < most:
            scores, keys, values = self.decoder.run(None, {"tokens": np.array([step], np.int64), "in_n_layer_self_k_cache": keys,
                                                           "in_n_layer_self_v_cache": values, "offset": np.array(at, np.int64), **cross})
            at += len(step)
            step = [int(scores[0, -1].argmax())]
            if step[0] == self.END:
                break
            said += step
        return self.words(said)

    def words(self, said):
        text = "".join(t for t in (self.tokens.get(i, "") for i in said) if not (t.startswith("<|") and t.endswith("|>")))
        raw = re.sub(rb"<0x([0-9A-Fa-f]{2})>", lambda m: bytes([int(m[1], 16)]), text.encode())      # rare letters come byte by byte
        return raw.decode("utf-8", "replace").replace("\u2581", " ").strip()


class Whisper:
    def __init__(self, folder, threads, language):
        import sherpa_onnx
        at = lambda name: os.path.join(folder, name)
        self.model = sherpa_onnx.OfflineRecognizer.from_whisper(encoder=at("base-encoder.int8.onnx"), decoder=at("base-decoder.int8.onnx"),
                                                                tokens=at("base-tokens.txt"), language=language, num_threads=threads)

    def text(self, sound, language=""):
        stream = self.model.create_stream()
        stream.accept_waveform(RATE, sound)
        self.model.decode_stream(stream)
        return stream.result.text.strip()


class Engine:
    def __init__(self, kind, folder, source=""):
        self.kind, self.folder, self.source = kind, folder, source
        self.recording, self.models, self.lock = None, {}, threading.Lock()

    def model(self, language=""):
        with self.lock:
            key = language if self.kind == "whisper" else ""        # only Whisper is loaded for one language
            if key not in self.models:
                threads = min(4, max(1, (os.cpu_count() or 2) // 2))
                self.models = {key: Whisper(self.folder, threads, language) if self.kind == "whisper" else Cohere(self.folder, threads)}
            return self.models[key]

    def record(self, request):
        if self.recording is not None:
            self.recording.stop()                   # its window was closed or reloaded: start afresh
        try:
            self.recording = SoundFile(self.source) if self.source else Microphone()
        except Exception as exc:
            self.recording = None
            raise RuntimeError(f"No microphone can be used ({exc}). Is one plugged in, and may apps use it? "
                               + ("See Settings > Privacy & security > Microphone" if os.name == "nt" else "See the system's privacy settings")) from None
        threading.Thread(target=self._warm, args=(request.get("language", ""),), daemon=True).start()       # ready by the time the user has finished
        return {"recording": True}

    def _warm(self, language):
        try:
            self.model(language)
        except Exception:
            pass                                    # finish() says it

    def finish(self, request):
        import numpy as np
        if self.recording is None:
            raise RuntimeError("Nothing is being recorded")
        recording, self.recording = self.recording, None
        sound = np.frombuffer(recording.stop(), dtype=np.int16).astype(np.float32) / 32768
        seconds = len(sound) / RATE
        if not spoken(sound, np):
            return {"text": "", "seconds": round(seconds, 1), "heard": False, "full": recording.full}
        language = request.get("language", "")
        model = self.model(language)
        said = [model.text(piece, language) for piece in cuts(sound, np)]
        return {"text": " ".join(filter(None, said)), "seconds": round(seconds, 1), "heard": True, "full": recording.full}

    def cancel(self, request):
        if self.recording is not None:
            self.recording.stop()
            self.recording = None
        return {}


def main():
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)                                   # what the libraries print is no answer
    engine, used = Engine(*sys.argv[1:4]), [time.monotonic()]

    def watch():
        while True:
            time.sleep(20)
            if engine.recording is None and time.monotonic() - used[0] > IDLE:
                os._exit(0)
    threading.Thread(target=watch, daemon=True).start()
    for line in sys.stdin.buffer:
        request = json.loads(line)
        used[0] = time.monotonic() + LONGEST
        try:
            if request["do"] not in ("record", "finish", "cancel"):
                raise ValueError(f"unknown request {request['do']}")
            answer = getattr(engine, request["do"])(request)
        except Exception as exc:
            answer = {"error": str(exc) or type(exc).__name__}
        used[0] = time.monotonic()
        out.write(json.dumps({"id": request["id"], **answer}) + "\n")
        out.flush()
    os._exit(0)                                     # swax is gone: stop listening at once


if __name__ == "__main__":
    main()

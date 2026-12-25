"""The recorder and the speech model, as a program of its own: `python engine.py <kind> <model folder> [sound.wav]`.

One JSON request per line in, one answer per line out. What is recorded stays in memory and is dropped once it is text.
The program ends with swax, or by itself when nobody has used it for a while. With a sound file it "records" that
instead of the microphone, which is how the tests run it.
"""

import json
import os
import sys
import threading
import time

RATE = 16000
LONGEST = 600                   # seconds; more is not a message
IDLE = 900                      # then the memory is given back
PIECE = 28                      # seconds the models take well at once
SILENT = 0.003                  # below this nobody spoke: the wrong microphone, or one that is turned off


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


class Engine:
    def __init__(self, kind, folder, source=""):
        self.kind, self.folder, self.source = kind, folder, source
        self.recording, self.models, self.lock = None, {}, threading.Lock()

    def model(self, language=""):
        import sherpa_onnx
        with self.lock:
            if language not in self.models:
                at, threads = (lambda n: os.path.join(self.folder, n)), min(4, max(1, (os.cpu_count() or 2) // 2))
                make = sherpa_onnx.OfflineRecognizer
                if self.kind == "whisper":
                    self.models = {language: make.from_whisper(encoder=at("base-encoder.int8.onnx"), decoder=at("base-decoder.int8.onnx"), tokens=at("base-tokens.txt"),
                                                               language=language, num_threads=threads)}
                else:
                    self.models = {language: make.from_cohere_transcribe(encoder=at("cohere-encoder.int8.onnx"), decoder=at("cohere-decoder.int8.onnx"),
                                                                         tokens=at("tokens.txt"), language=language, num_threads=threads)}
            return self.models[language]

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
        frames = sound[:len(sound) // 800 * 800].reshape(-1, 800)
        if not len(frames) or float(np.sqrt(np.square(frames).mean(axis=1)).max()) < SILENT:
            return {"text": "", "seconds": round(seconds, 1), "heard": False, "full": recording.full}
        model, said = self.model(request.get("language", "")), []
        for piece in cuts(sound, np):
            stream = model.create_stream()
            stream.accept_waveform(RATE, piece)
            model.decode_stream(stream)
            said.append(stream.result.text.strip())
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

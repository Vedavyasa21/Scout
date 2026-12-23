"""Offline wake phrases with Vosk keyword spotting.

This is the approach most open-source "Jarvis" assistants use: one always-open
microphone stream feeds a small local speech model whose grammar is limited to
the wake phrases plus `[unk]`, so it stays cheap and rarely fires on ordinary
speech. Scout owns the single microphone stream, so there is no device
contention with the recorder or the Windows speech engine.
"""

from __future__ import annotations

import contextlib
import io
import json
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
import wave
import zipfile
from collections.abc import Callable
from pathlib import Path

from platformdirs import user_data_path

from scout.logging import get_logger
from scout.voice import rms

logger = get_logger("voice.vosk_wake")

MODEL_NAME = "vosk-model-small-en-us-0.15"
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
SAMPLERATE = 16000
COOLDOWN_SECONDS = 2.5
BLOCK_FRAMES = 800  # 50 ms
BLOCK_SECONDS = BLOCK_FRAMES / SAMPLERATE
MIN_VOICED_SECONDS = 0.3  # shorter sounds are clicks and coughs
MIN_ANSWER_SECONDS = 0.15  # a spoken "no" lasts about 0.25 s
MAX_UTTERANCE_SECONDS = 25.0
STALL_SECONDS = 4.0  # a live microphone delivers audio constantly, even silence

# What the wake model may hear instead of a wake phrase. With only the wake phrases to
# choose from, it heard "they scouted" as "hey scout" and "hey mom" as "hey mulvey".
_OTHER_PHRASES = (
    "talent scout",
    "boy scout",
    "hey buddy",
    "they scout",
    "hey mom",
    "hey molly",
    "hey cloud",
    "hey clown",
    "hey can",
    "hey could",
    "hey come",
    "hey scotty",
    "hey monday",
    "hey mommy",
    "hey skip",
    "hey cody",
)
_OTHER_WORDS = """
a about after again all and are at away back be been before big but by call came can claimed
close cloud could day did do down each everyone first for from get give go going good great
had has have he hear here hey him his home how i if in into is it just know last let like
listen little long look made make man many may maybe me mom more morning move moved much my
near need new next no not now of off old on one open or other our out over people pick place
play please put right run said same say school score scored scouted scouting see she
should so some stop take talk tell than that the their them then there these they thing
think this three time to today too turn two under up us very wait want was water way we
welcome well went were what when where which who will with work would year yes yesterday you
your
"""


def _refresh_audio_devices() -> None:
    """PortAudio lists devices once; re-read them so a new default mic is found."""
    import sounddevice as sd

    with contextlib.suppress(Exception):
        sd._terminate()
        sd._initialize()


def default_model_dir() -> Path:
    return user_data_path("Scout", appauthor=False) / "models" / MODEL_NAME


def download_model(
    target: Path | None = None, progress: Callable[[int, int], None] | None = None
) -> Path:
    """Download and unpack the ~40 MB English model (one time)."""
    target = target or default_model_dir()
    if (target / "am").is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    archive = target.parent / f"{MODEL_NAME}.zip"
    with urllib.request.urlopen(MODEL_URL, timeout=60) as response, archive.open("wb") as out:  # noqa: S310
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while chunk := response.read(1 << 16):
            out.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target.parent)
    archive.unlink(missing_ok=True)
    return target


def _dictate() -> None:
    """Child process of transcribe_local: WAV on stdin, JSON on stdout."""
    from vosk import KaldiRecognizer, Model, SetLogLevel

    SetLogLevel(-1)
    with wave.open(io.BytesIO(sys.stdin.buffer.read())) as clip:
        recognizer = KaldiRecognizer(Model(str(default_model_dir())), clip.getframerate())
        recognizer.AcceptWaveform(clip.readframes(clip.getnframes()))
    sys.stdout.write(recognizer.FinalResult())


def transcribe_local(wav: bytes) -> str:
    """Speech-to-text on this computer: less accurate than Whisper, but works offline.

    Runs in its own process because Vosk 0.3.45 can crash while recognisers are being
    created, and a native crash here would close Scout.
    """
    if not default_model_dir().is_dir():
        raise RuntimeError("the offline speech model is not installed")
    done = subprocess.run(
        [sys.executable, "-c", "from scout.voice.vosk_wake import _dictate; _dictate()"],
        input=wav,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode:
        raise RuntimeError(f"the offline speech engine stopped (code {done.returncode})")
    text = json.loads(done.stdout)["text"]
    return "" if text in {"the", "huh", "uh", "a"} else text  # what it writes for noise


def normalise(phrase: str) -> str:
    return re.sub(r"[^a-z ]", "", phrase.lower()).strip()


def match_wake(
    words: list[tuple[str, float]], wake_words: set[str], min_confidence: float
) -> tuple[str, int] | None:
    """Find a wake phrase anywhere in an utterance, heard confidently.

    `words` is (word, confidence) in order. Returns the phrase and the index of
    its last word, so the words after it ("hey scout open notepad") can be kept
    as the command.
    """
    tokens = [normalise(w) for w, _ in words]
    for phrase in sorted(wake_words, key=lambda p: -len(p.split())):
        parts = phrase.split()
        for start in range(len(tokens) - len(parts) + 1):
            if tokens[start : start + len(parts)] == parts and all(
                words[start + k][1] >= min_confidence for k in range(len(parts))
            ):
                return phrase, start + len(parts) - 1
    return None


class Segmenter:
    """Cuts a live stream into utterances by loudness against the room noise.

    Vosk's own endpoints are unusable for this: with a wake-phrase grammar they
    split sentences mid-word or arrive seconds late.
    """

    def __init__(self, silence_seconds: float = 0.9) -> None:
        self.silence_blocks = max(1, round(silence_seconds / BLOCK_SECONDS))
        self.floor = 100.0
        self._reset()

    def _reset(self) -> None:
        self.blocks: list[bytes] = []
        self.active = False
        self.loud_run = 0
        self.quiet = 0
        self.voiced = 0.0  # seconds of speech since the start or the last mark()

    def mark(self) -> None:
        """Wake phrase just heard: keep only it and what follows as the request."""
        self.voiced = 0.0
        del self.blocks[: -int(1.5 / BLOCK_SECONDS)]

    def feed(self, block: bytes, level: float) -> tuple[bytes, float] | None:
        """Returns (pcm, voiced seconds) when an utterance has just ended."""
        # The floor drops quickly and rises slowly, so speech barely moves it but a
        # fan that starts mid-conversation is learned within some seconds.
        self.floor += (0.2 if level < self.floor else 0.004) * (level - self.floor)
        start_level = max(160.0, self.floor * 2.5)
        loud = level >= (start_level * 0.7 if self.active else start_level)
        self.blocks.append(block)
        if not self.active:
            del self.blocks[:-10]  # 0.5 s of pre-roll keeps the first consonant
            self.loud_run = self.loud_run + 1 if loud else 0
            if self.loud_run >= 2:
                self.active, self.quiet = True, 0
                self.voiced = self.loud_run * BLOCK_SECONDS
            return None
        self.quiet = 0 if loud else self.quiet + 1
        self.voiced += BLOCK_SECONDS if loud else 0.0
        too_long = len(self.blocks) * BLOCK_SECONDS >= MAX_UTTERANCE_SECONDS
        if self.quiet < self.silence_blocks and not too_long:
            return None
        done = b"".join(self.blocks), self.voiced
        self._reset()
        return done


class VoskWakeDetector:
    """Calls on_wake(phrase) as soon as a wake phrase is heard. The receiver sets
    `conversation`; every request then arrives at on_utterance(pcm), including words
    said in the same breath as the wake phrase."""

    def __init__(
        self,
        on_wake: Callable[[str], None],
        wake_words: tuple[str, ...],
        *,
        model_dir: Path | None = None,
        min_confidence: float = 0.7,
        on_line: Callable[[str], None] | None = None,
        device: int | str | None = None,
        silence_seconds: float = 0.9,
    ) -> None:
        self.device = device
        self.silence_seconds = silence_seconds
        self.error: str | None = None  # why the engine stopped, for status displays
        self.on_wake = on_wake
        self.wake_words = {normalise(w) for w in wake_words if normalise(w)}
        self._long_wake_words = {w for w in self.wake_words if " " in w}
        self.model_dir = model_dir or default_model_dir()
        self.min_confidence = min_confidence
        self.on_line = on_line
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._recognizer = None
        # Conversation mode: every utterance goes to on_utterance(pcm), with no
        # wake phrase needed, and on_level gets the live mic level.
        self.conversation = threading.Event()
        self.min_voiced = MIN_VOICED_SECONDS
        self.on_utterance: Callable[[bytes], None] | None = None
        self.on_level: Callable[[float], None] | None = None

    def available(self) -> bool:
        try:
            import sounddevice  # noqa: F401
            import vosk  # noqa: F401
        except Exception:
            return False
        return (self.model_dir / "am").is_dir()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ScoutVoskWake")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)  # the stream closes when the loop exits

    def _run(self) -> None:
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)
        try:
            # Made once and kept: Vosk 0.3.45 crashes the whole process when recognisers
            # with this many words are recreated.
            if self._recognizer is None:
                others = {*_OTHER_PHRASES, *_OTHER_WORDS.split()} - self.wake_words
                grammar = json.dumps([*sorted(self.wake_words), *sorted(others), "[unk]"])
                model = Model(str(self.model_dir))
                self._recognizer = KaldiRecognizer(model, SAMPLERATE, grammar)
                self._recognizer.SetWords(True)
        except Exception as exc:
            logger.warning("wake model failed to load: %s", exc)
            self.error = f"model failed to load ({exc})"
            return
        # The stream dies on sleep/resume or when a headset is unplugged, so keep
        # reopening it: an always-on assistant must never go deaf silently.
        delay = 1.0
        while not self._stop.is_set():
            opened = time.monotonic()
            try:
                self._listen(self._recognizer)
            except Exception as exc:
                logger.warning("wake microphone stream failed: %s", exc)
                self.error = f"microphone unavailable ({exc})"
                if self.on_line:
                    self.on_line(f"ERR|{exc}")
            if time.monotonic() - opened > 60:
                delay = 1.0
            if self._stop.wait(delay):
                return
            delay = min(delay * 2, 15.0)
            _refresh_audio_devices()

    def _listen(self, recognizer) -> None:  # noqa: ANN001
        """Run one microphone stream until stop() or until it fails (raises)."""
        import sounddevice as sd

        recognizer.Reset()  # it may still hold sound from before the microphone closed
        audio: queue.Queue[bytes] = queue.Queue(maxsize=500)

        def callback(indata, _frames, _time, _status) -> None:  # noqa: ANN001
            with contextlib.suppress(queue.Full):
                audio.put_nowait(bytes(indata))

        with sd.RawInputStream(
            samplerate=SAMPLERATE,
            channels=1,
            dtype="int16",
            blocksize=BLOCK_FRAMES,
            callback=callback,
            device=self.device,
        ):
            logger.info("wake engine listening for: %s", ", ".join(sorted(self.wake_words)))
            if self.on_line:
                self.on_line("READY")
            last_audio = time.monotonic()
            last_fire = float("-inf")
            segmenter = Segmenter(self.silence_seconds)
            partial_hits = 0
            woke = False  # the wake phrase was heard inside the current utterance
            in_conversation = False

            def fire(phrase: str) -> None:
                nonlocal last_fire, woke
                woke = True
                segmenter.mark()
                if time.monotonic() - last_fire <= COOLDOWN_SECONDS:
                    return
                last_fire = time.monotonic()
                logger.info("wake phrase heard: %s", phrase)
                try:
                    self.on_wake(phrase)
                except Exception as exc:
                    logger.warning("wake callback failed: %s", exc)

            while not self._stop.is_set():
                try:
                    data = audio.get(timeout=0.5)
                except queue.Empty:
                    if time.monotonic() - last_audio > STALL_SECONDS:
                        raise OSError("no audio is arriving from the microphone") from None
                    continue
                last_audio = time.monotonic()
                self.error = None
                level = rms(data)
                if self.conversation.is_set() != in_conversation:
                    in_conversation = not in_conversation
                    recognizer.Reset()
                    partial_hits = 0
                if in_conversation and self.on_level is not None:
                    with contextlib.suppress(Exception):
                        self.on_level(level)
                utterance = segmenter.feed(data, level)

                # In a conversation every sentence is a request, so the wake model rests.
                if not in_conversation and not woke:
                    if recognizer.AcceptWaveform(data):
                        result = recognizer.Result()
                    elif utterance is not None:
                        result = recognizer.FinalResult()  # do not wait for Vosk's endpoint
                    else:
                        result = ""
                    if result:
                        partial_hits = 0
                        phrase = self._match_final(json.loads(result))
                    else:
                        # Open the overlay while the user is still talking. Only
                        # multi-word phrases, held for a moment: partials have no
                        # confidence score.
                        partial = json.loads(recognizer.PartialResult()).get("partial", "")
                        hit = match_wake(
                            [(w, 1.0) for w in partial.split()], self._long_wake_words, 0.0
                        )
                        partial_hits = partial_hits + 1 if hit else 0
                        phrase = hit[0] if hit and partial_hits >= 3 else None
                        if phrase and self.on_line:
                            self.on_line(f"HEARD|{phrase}|1.00")
                    if phrase:
                        fire(phrase)

                if utterance is not None:
                    pcm, voiced = utterance
                    if (in_conversation or woke) and voiced >= self.min_voiced:
                        self._deliver(pcm)
                    if woke:
                        recognizer.Reset()
                    woke, partial_hits = False, 0

    def _match_final(self, result: dict) -> str | None:
        words = [(w.get("word", ""), w.get("conf", 0.0)) for w in result.get("result", [])]
        if not words:
            return None
        if self.on_line:
            self.on_line(f"HEARD|{result.get('text', '')}|{min(c for _, c in words):.2f}")
        matched = match_wake(words, self.wake_words, self.min_confidence)
        return matched[0] if matched else None

    def _deliver(self, pcm: bytes) -> None:
        """Hand one request to the overlay. It may still start with the wake phrase."""
        # Just after a wake the overlay needs a moment to switch to conversation mode.
        if not self.conversation.wait(2.0) or self.on_utterance is None:
            return
        pad = bytes(SAMPLERATE // 2)  # Whisper clips words at the very edge of a clip
        try:
            self.on_utterance(pad + pcm + pad)
        except Exception as exc:
            logger.warning("utterance callback failed: %s", exc)

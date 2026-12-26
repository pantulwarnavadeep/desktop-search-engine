# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Voice input: endpointing, tidying, the speech model, and the search box's microphone.

No test opens the real microphone. Speech comes from Windows' own offline voice (System.Speech),
written to a WAV file; those tests are skipped where that or the speech model is missing.
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from deskfind import voice

RATE = voice.RATE


def chunks(seconds: float, level: float, rng=np.random.default_rng(0)):
    """100 ms chunks of noise at a given loudness (RMS)."""
    for _ in range(int(round(seconds * 10))):
        yield (rng.standard_normal(RATE // 10) * level).astype(np.float32)


def feed(ep, *parts):
    """Feed (seconds, level) parts; return the time (s) the endpointer said stop, or None."""
    for seconds, level in parts:
        for chunk in chunks(seconds, level):
            if ep.feed(chunk):
                return ep.chunks / 10
    return None


@pytest.mark.parametrize("heard, query", [
    ("Find the last lab manual I saved in November.", "find the last lab manual I saved in November"),
    ("Show me PDFs about hydrology?", "show me PDFs about hydrology"),
    ("Similar to two.", "similar to 2"),
    ("similar to to", "similar to 2"),
    ("Open the second one.", "open 2"),
    ("Show three in folder.", "show 3 in folder"),
    ("History of 4.", "history of 4"),
    ("Show me my notes", "show me my notes"),                    # "me" is not a number
    ("  Thank you.  ", ""),                                      # what Whisper "hears" in a quiet room
    ("you", ""),
])
def test_spoken_text_becomes_a_query(heard, query):
    assert voice.tidy(heard) == query


def test_recording_stops_after_a_pause():
    ep = voice.Endpointer()
    stopped = feed(ep, (0.5, 0.002), (1.5, 0.08), (3.0, 0.002))
    assert ep.heard_speech and not ep.silent_device
    assert stopped == pytest.approx(0.5 + 1.5 + 0.9, abs=0.15)


def test_a_short_breath_mid_sentence_does_not_end_it():
    ep = voice.Endpointer()
    assert feed(ep, (0.3, 0.002), (1.0, 0.08), (0.5, 0.002), (1.0, 0.08)) is None


def test_nothing_said_stops_after_a_while_and_says_so():
    ep = voice.Endpointer()
    assert feed(ep, (10, 0.003)) == pytest.approx(6.0)
    assert not ep.heard_speech
    assert "Didn't hear anything" in voice.explain(ep, None)


def test_a_muted_or_blocked_microphone_is_recognised():
    ep = voice.Endpointer()
    for _ in range(60):
        ep.feed(np.zeros(RATE // 10, np.float32))
    assert ep.silent_device and "Let desktop apps access your microphone" in voice.explain(ep, None)


def test_a_steady_fan_is_not_speech_but_talking_over_it_is():
    ep = voice.Endpointer()
    assert feed(ep, (2.0, 0.03)) is None and not ep.heard_speech   # loud but steady: learnt as the room
    assert feed(ep, (1.0, 0.2), (2.0, 0.03)) is not None and ep.heard_speech


def test_recording_never_runs_forever():
    ep = voice.Endpointer()
    assert feed(ep, (30, 0.1)) == pytest.approx(15.0)             # talking from the very first moment


def test_speech_from_the_very_first_moment_is_heard():
    ep = voice.Endpointer()
    assert feed(ep, (1.0, 0.1), (2.0, 0.002)) == pytest.approx(1.9, abs=0.15) and ep.heard_speech


def test_other_sample_rates_are_converted():
    one_second = np.zeros(48_000, np.float32)
    assert len(voice._to_16k(one_second, 48_000)) == RATE


def test_microphone_names_are_readable():
    assert voice.device_name({"name": "Microphone Array (Intel\u00c2\u00ae Smart"}) == "Microphone Array (Intel\u00ae Smart"
    assert voice.device_name({"name": "Headset"}) == "Headset"


def test_log_mel_matches_whisper_s_own_features():
    transformers = pytest.importorskip("transformers")
    try:
        fe = transformers.WhisperFeatureExtractor.from_pretrained(voice.VOICE_MODEL, local_files_only=True)
    except Exception:
        pytest.skip("Whisper base is not in the Hugging Face cache")
    rng = np.random.default_rng(1)
    t = np.arange(RATE * 2) / RATE
    audio = (0.3 * np.sin(2 * np.pi * 220 * t) + 0.05 * rng.standard_normal(len(t))).astype(np.float32)
    ours = voice.log_mel(audio, np.asarray(fe.mel_filters, dtype=np.float32))
    theirs = fe(audio, sampling_rate=RATE, return_tensors="np").input_features
    assert ours.shape == theirs.shape == (1, 80, 3000)
    assert np.abs(ours - theirs).max() < 1e-3


# --- the real speech model ---------------------------------------------------------------------
def say(text: str, out: Path) -> Path:
    """Windows' built-in offline voice speaking `text` into a 16 kHz WAV file."""
    if sys.platform != "win32":
        pytest.skip("needs Windows' speech synthesizer")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo 16000, "
        "([System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen), ([System.Speech.AudioFormat.AudioChannel]::Mono); "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.SetOutputToWaveFile('{out}', $f); $s.Speak('{text}'); $s.Dispose()")
    run = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=60)
    if run.returncode or not out.exists():
        pytest.skip("Windows' speech synthesizer is not available")
    return out


@pytest.fixture(scope="module")
def transcriber():
    if not voice.voice_ready():
        pytest.skip("speech model not converted (deskfind voice convert)")
    return voice.Transcriber("en")


def test_speech_becomes_the_words_that_were_said(transcriber, tmp_path):
    heard = transcriber.transcribe(voice.read_wav(say("find the last lab manual I saved in November",
                                                      tmp_path / "q.wav")))
    assert voice.tidy(heard.text).lower() == "find the last lab manual i saved in november"
    assert heard.no_speech < 0.3 and heard.language == "en"


def test_silence_gives_no_words(transcriber):
    heard = transcriber.transcribe(np.zeros(RATE * 2, np.float32))
    assert voice.tidy(heard.text) == "" or heard.no_speech > 0.8


def test_the_model_can_be_released_and_comes_back(transcriber, tmp_path):
    audio = voice.read_wav(say("similar to two", tmp_path / "q.wav"))
    transcriber.transcribe(audio)
    transcriber.release()
    assert not transcriber.loaded
    assert voice.tidy(transcriber.transcribe(audio).text) == "similar to 2"


# --- the search box --------------------------------------------------------------------------------
class FakeMic:
    """Plays back given sound instead of recording; waits for `stop` if asked to."""

    def __init__(self, parts, wait=False):
        self.parts, self.wait = parts, wait

    def record(self, stop, on_level=None, endpointer=None):
        ep = voice.Endpointer()
        audio = []
        for seconds, level in self.parts:
            for chunk in chunks(seconds, level):
                audio.append(chunk)
                ep.feed(chunk)
        if self.wait:
            stop.wait(5)
        return np.concatenate(audio), ep


class FakeTranscriber:
    loaded, last_used = True, 0.0

    def __init__(self, text="Similar to two."):
        self.text = text

    def transcribe(self, audio):
        return voice.Heard(self.text, "en", 0.01, 0.1)


def finish(listener, qt):
    """Wait for the worker thread, then let Qt deliver its (queued) signals."""
    listener._thread.join(10)
    for _ in range(5):
        qt.processEvents()


def run_listener(listener):
    got = []
    listener.state.connect(lambda s: got.append(("state", s)))
    listener.heard.connect(lambda t: got.append(("heard", t)))
    listener.failed.connect(lambda m: got.append(("failed", m)))
    return got


@pytest.fixture(scope="module")
def qt():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    return widgets.QApplication.instance() or widgets.QApplication([])


def test_listener_hears_speech_and_tidies_it(qt):
    from deskfind.tray import Listener

    listener = Listener(microphone_factory=lambda: FakeMic([(0.3, 0.002), (1.0, 0.1), (1.0, 0.002)]),
                        transcriber=FakeTranscriber())
    got = run_listener(listener)
    listener.start()
    finish(listener, qt)
    assert got == [("state", "listening"), ("state", "thinking"), ("heard", "similar to 2"), ("state", "idle")]


def test_listener_explains_when_nothing_was_said(qt):
    from deskfind.tray import Listener

    listener = Listener(microphone_factory=lambda: FakeMic([(6, 0.002)]), transcriber=FakeTranscriber())
    got = run_listener(listener)
    listener.start()
    finish(listener, qt)
    assert [k for k, _ in got] == ["state", "failed", "state"] and "Didn't hear" in got[1][1]


def test_listener_without_a_microphone_says_what_to_do(qt):
    from deskfind.tray import Listener

    def no_mic():
        raise voice.VoiceUnavailable("No microphone found.")

    listener = Listener(microphone_factory=no_mic)
    got = run_listener(listener)
    listener.start()
    finish(listener, qt)
    assert ("failed", "No microphone found.") in got and got[-1] == ("state", "idle")


def test_cancelling_throws_the_recording_away(qt):
    from deskfind.tray import Listener

    listener = Listener(microphone_factory=lambda: FakeMic([(1.0, 0.1)], wait=True), transcriber=FakeTranscriber())
    got = run_listener(listener)
    listener.start()
    threading.Event().wait(0.3)
    listener.cancel()
    finish(listener, qt)
    assert not [k for k, _ in got if k in ("heard", "failed")] and got[-1] == ("state", "idle")


def test_speaking_into_the_search_box_runs_the_search(qt, indexed, tmp_path):
    from datetime import datetime

    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    from deskfind import tray
    from deskfind.search import Searcher
    from deskfind.session import Session

    _, db, _ = indexed
    session = Session(Searcher(db), now=datetime(2026, 12, 26, 15, 0))
    engine = tray.Engine(tmp_path / "index.db", sync=True, session_factory=lambda: session)
    listener = tray.Listener(microphone_factory=lambda: FakeMic([(0.3, 0.002), (1.0, 0.1), (1.0, 0.002)]),
                             transcriber=FakeTranscriber("Find the last lab manual I saved in November."))
    box = tray.SearchWindow(engine, listener=listener)
    engine.start()
    try:
        assert "Ctrl+M speak" in box.footer.text()
        QApplication.sendEvent(box.input, QKeyEvent(QEvent.KeyPress, Qt.Key_M, Qt.ControlModifier))
        listener._thread.join(10)
        for _ in range(5):
            qt.processEvents()
        assert box.input.text() == "find the last lab manual I saved in November"
        names = [Path(box.list.item(i).data(Qt.UserRole + 1)).name for i in range(box.list.count())
                 if box.list.item(i).data(Qt.UserRole)]
        assert names and names[0] == "DBMS_Lab_Manual_Exp6-10.pdf"
        assert box.voice_state == "idle" and "files indexed" in box.footer.text()
    finally:
        box.close()


def test_a_voice_problem_is_shown_in_the_box(qt, tmp_path):
    from deskfind import tray

    engine = tray.Engine(tmp_path / "index.db", sync=True, session_factory=lambda: None)
    listener = tray.Listener(microphone_factory=lambda: FakeMic([(6, 0.002)]))
    box = tray.SearchWindow(engine, listener=listener)
    try:
        box.listen()
        listener._thread.join(10)
        for _ in range(5):
            qt.processEvents()
        assert "Didn't hear" in box.info.text()
    finally:
        box.close()

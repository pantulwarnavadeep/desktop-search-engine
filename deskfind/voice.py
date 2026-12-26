# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Speak instead of typing: microphone -> text, on this PC.

Whisper base (OpenAI, MIT licence) runs on ONNX Runtime, like the search model: nothing is
sent anywhere and there is no PyTorch at run time. Its files (~100 MB, 8-bit weights) are in
config.MODEL_DIR/openai--whisper-base-onnx. `deskfind voice convert` makes them once from the
PyTorch copy in the Hugging Face cache (or downloads that copy first, ~290 MB); the installed
app comes with them.

  Microphone  - records 16 kHz mono and stops by itself a moment after you stop talking
  Transcriber - log-mel spectrogram (numpy) -> encoder -> greedy decoding, ~0.4 s here
  tidy()      - "Similar to two." -> "similar to 2", so spoken follow-ups work
"""
from __future__ import annotations

import gc
import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import config

log = logging.getLogger("deskfind.voice")

VOICE_MODEL = "openai/whisper-base"
RATE = 16_000                                  # Whisper hears 16 kHz mono
WINDOW = 30 * RATE                             # and always looks at a 30 s window
FILES = ("encoder.onnx", "decoder.onnx", "tokenizer.json", "mel_filters.npy", "voice.json")
MAX_TOKENS = 96


class VoiceUnavailable(RuntimeError):
    """Voice cannot work here; the message says what to do."""


# --- the model files -------------------------------------------------------------------------------
def voice_dir() -> Path:
    return config.MODEL_DIR / (VOICE_MODEL.replace("/", "--") + "-onnx")


def voice_ready() -> bool:
    return all((voice_dir() / name).exists() for name in FILES)


def export_from_torch(out: Path | None = None, allow_download: bool = False) -> Path:
    """Convert Whisper base to ONNX with 8-bit weights. Needs torch, transformers, onnx."""
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import WhisperFeatureExtractor, WhisperForConditionalGeneration, WhisperTokenizerFast

    out = Path(out or voice_dir())
    work = out.with_name(out.name + ".part")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    local = not allow_download
    model = WhisperForConditionalGeneration.from_pretrained(VOICE_MODEL, local_files_only=local,
                                                            attn_implementation="eager").eval()
    features = WhisperFeatureExtractor.from_pretrained(VOICE_MODEL, local_files_only=local)
    tokenizer = WhisperTokenizerFast.from_pretrained(VOICE_MODEL, local_files_only=local)

    class Encoder(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = model.model.encoder

        def forward(self, input_features):
            return self.encoder(input_features=input_features).last_hidden_state

    class Decoder(torch.nn.Module):
        """Logits for the next token only. No cache: a spoken query is a few dozen tokens."""

        def __init__(self):
            super().__init__()
            self.decoder, self.head = model.model.decoder, model.proj_out

        def forward(self, ids, hidden):
            n = ids.shape[1]
            causal = torch.triu(torch.full((n, n), -1e9), diagonal=1)[None, None]   # 4-D: used as is
            h = self.decoder(input_ids=ids, attention_mask=causal, encoder_hidden_states=hidden,
                             use_cache=False).last_hidden_state
            return self.head(h[:, -1, :])

    gen = model.generation_config
    special = {name: tokenizer.convert_tokens_to_ids(name) for name in
               ("<|startoftranscript|>", "<|transcribe|>", "<|notimestamps|>", "<|endoftext|>")}
    nospeech = next(t for t in (tokenizer.convert_tokens_to_ids(n) for n in ("<|nospeech|>", "<|nocaptions|>"))
                    if t is not None and t != tokenizer.unk_token_id)
    with torch.no_grad():
        mel = torch.zeros(1, 80, 3000)
        torch.onnx.export(Encoder(), (mel,), str(work / "encoder.fp32.onnx"), input_names=["input_features"],
                          output_names=["hidden"], opset_version=17, dynamo=False)
        prompt = torch.tensor([[special["<|startoftranscript|>"], gen.lang_to_id["<|en|>"],
                                special["<|transcribe|>"], special["<|notimestamps|>"]]])
        torch.onnx.export(Decoder(), (prompt, Encoder()(mel)), str(work / "decoder.fp32.onnx"),
                          input_names=["ids", "hidden"], output_names=["logits"], dynamic_axes={"ids": {1: "n"}},
                          opset_version=17, dynamo=False)
    # 8-bit weights: 380 MB -> 100 MB, same words on our tests. The encoder's two convolutions stay
    # float (ONNX Runtime has no 8-bit Conv on CPU); the decoder's word table is 8-bit too.
    quantize_dynamic(str(work / "encoder.fp32.onnx"), str(work / "encoder.onnx"),
                     weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gemm"])
    quantize_dynamic(str(work / "decoder.fp32.onnx"), str(work / "decoder.onnx"),
                     weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gemm", "Gather"])
    for name in ("encoder.fp32.onnx", "decoder.fp32.onnx"):
        (work / name).unlink()
    np.save(work / "mel_filters.npy", np.asarray(features.mel_filters, dtype=np.float32))
    tokenizer.backend_tokenizer.save(str(work / "tokenizer.json"))
    (work / "voice.json").write_text(json.dumps({
        "model": VOICE_MODEL,
        "sot": special["<|startoftranscript|>"], "transcribe": special["<|transcribe|>"],
        "notimestamps": special["<|notimestamps|>"], "eot": special["<|endoftext|>"], "nospeech": nospeech,
        "languages": {k.strip("<|>"): v for k, v in gen.lang_to_id.items()},
        "suppress": sorted(set(gen.suppress_tokens or [])), "begin_suppress": list(gen.begin_suppress_tokens or []),
    }, indent=1), encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    for name in FILES:                          # file by file: a virus scan may hold one for a moment
        for attempt in range(20):
            try:
                os.replace(work / name, out / name)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.5)
    shutil.rmtree(work, ignore_errors=True)
    return out


# --- sound -> text ---------------------------------------------------------------------------------
def log_mel(audio: np.ndarray, filters: np.ndarray) -> np.ndarray:
    """Whisper's input: 80 log-mel bands x 3000 frames (30 s), as its own feature extractor makes it."""
    audio = np.asarray(audio, dtype=np.float32)[:WINDOW]
    audio = np.pad(audio, (0, WINDOW - len(audio)))
    padded = np.pad(audio, 200, mode="reflect")                     # n_fft // 2 on both sides
    window = np.hanning(401)[:-1].astype(np.float32)               # periodic Hann, 400 samples
    frames = np.lib.stride_tricks.sliding_window_view(padded, 400)[::160]
    power = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2     # (3001, 201)
    mel = power[:-1] @ filters                                     # (3000, 80)
    log_spec = np.log10(np.maximum(mel, 1e-10))
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    return ((log_spec + 4.0) / 4.0).T[None].astype(np.float32)


@dataclass
class Heard:
    text: str
    language: str
    no_speech: float                     # Whisper's own "there was no speech" probability
    seconds: float


class Transcriber:
    """Loads the two ONNX parts on first use; release() frees ~250 MB when idle."""

    def __init__(self, language: str = "en", folder: Path | None = None):
        self.language = language         # a code like "en", "hi", "te", or "auto"
        self.folder = Path(folder) if folder else None
        self._parts = None
        self._lock = threading.Lock()
        self.last_used = 0.0

    def _load(self):
        if self._parts is None:
            folder = self.folder or voice_dir()
            if not all((folder / name).exists() for name in FILES):
                raise VoiceUnavailable("The speech model is not on this PC yet. Run:  deskfind voice convert")
            import onnxruntime as ort
            from tokenizers import Tokenizer

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(4, os.cpu_count() or 1)
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            run = ["CPUExecutionProvider"]
            meta = json.loads((folder / "voice.json").read_text(encoding="utf-8"))
            self._parts = (ort.InferenceSession(str(folder / "encoder.onnx"), opts, providers=run),
                           ort.InferenceSession(str(folder / "decoder.onnx"), opts, providers=run),
                           Tokenizer.from_file(str(folder / "tokenizer.json")),
                           np.load(folder / "mel_filters.npy"), meta)
        return self._parts

    @property
    def loaded(self) -> bool:
        return self._parts is not None

    def release(self) -> None:
        with self._lock:
            self._parts = None
        gc.collect()

    def transcribe(self, audio: np.ndarray) -> Heard:
        started = time.time()
        with self._lock:
            encoder, decoder, tokenizer, filters, meta = self._load()
            self.last_used = time.time()
            hidden = encoder.run(None, {"input_features": log_mel(audio, filters)})[0]

            def next_logits(ids):
                return decoder.run(None, {"ids": np.array([ids], dtype=np.int64), "hidden": hidden})[0][0]

            first = next_logits([meta["sot"]])                     # also predicts the language
            probs = np.exp(first - first.max())
            probs /= probs.sum()
            no_speech = float(probs[meta["nospeech"]])
            languages = meta["languages"]
            language = self.language if self.language in languages else "en"
            if self.language == "auto":
                language = max(languages, key=lambda code: first[languages[code]])
            ids = [meta["sot"], languages[language], meta["transcribe"], meta["notimestamps"]]
            start, eot = len(ids), meta["eot"]
            blocked = np.array(meta["suppress"], dtype=np.int64)
            for step in range(MAX_TOKENS):
                logits = next_logits(ids)
                logits[eot + 1:] = -np.inf                         # no special tokens, no timestamps
                if len(blocked):
                    logits[blocked] = -np.inf
                if step == 0:
                    logits[meta["begin_suppress"]] = -np.inf       # do not start with a blank or end
                token = int(logits.argmax())
                if token == eot:
                    break
                ids.append(token)
            text = tokenizer.decode(ids[start:], skip_special_tokens=True).strip()
        return Heard(text, language, no_speech, time.time() - started)


# --- spoken text -> a query ------------------------------------------------------------------------
_NUMBERS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty".split())}
_NUMBERS.update({w: i for i, w in enumerate(
    "zeroth first second third fourth fifth sixth seventh eighth ninth tenth".split()) if i})
_NUMBERS.update({"to": 2, "too": 2})                            # "similar to two" is often heard "similar to to"
_REFERENCE = re.compile(r"\b(similar to|open|show|history of)\s+(?:the\s+|result\s+|number\s+)?"
                        r"(\w+)(?:\s+(?:one|result))?\b", re.IGNORECASE)
# What Whisper tends to "hear" in a quiet room.
_PHANTOMS = {"", "you", "thank you", "thanks for watching", "thank you for watching", "bye", "okay", "so"}


def tidy(text: str) -> str:
    """Make what was heard read like a typed query."""
    text = " ".join(text.replace("\u2019", "'").split()).strip(" .!?,")
    if text.lower() in _PHANTOMS:
        return ""

    def number(m: re.Match) -> str:
        word = m.group(2).lower()
        n = _NUMBERS.get(word, word if word.isdigit() else None)
        return f"{m.group(1)} {n}" if n is not None else m.group(0)

    text = _REFERENCE.sub(number, text)
    return text[0].lower() + text[1:] if text[:1].isupper() and not text[1:2].isupper() else text


# --- the microphone --------------------------------------------------------------------------------
class Endpointer:
    """Decides when a recording is over, from 100 ms chunks of sound.

    Over when: speech was heard and then ~0.9 s of quiet, or nothing was said for 6 s, or 15 s
    in total. The quiet level is learnt from the first moments, so a noisy fan is not "speech".
    """

    CHUNK = RATE // 10

    def __init__(self, quiet_after: float = 0.9, wait_for_speech: float = 6.0, longest: float = 15.0):
        self.quiet_after, self.wait_for_speech, self.longest = quiet_after, wait_for_speech, longest
        self.floor = None
        self.chunks = 0
        self.speech = 0
        self.quiet_run = 0
        self.peak = 0.0
        self.silent_device = True                 # every sample exactly 0: microphone blocked or muted

    def threshold(self) -> float:
        return max(0.012, (self.floor or 0.0) * 3.0)

    def feed(self, chunk: np.ndarray) -> bool:
        """True when the recording should stop."""
        self.chunks += 1
        rms = float(np.sqrt(np.mean(np.square(chunk, dtype=np.float64)))) if len(chunk) else 0.0
        self.peak = max(self.peak, rms)
        if np.any(chunk):
            self.silent_device = False
        if self.floor is None:
            self.floor = min(rms, 0.02)                        # talking from the first moment is still speech
        elif rms < self.floor:
            self.floor = rms                                   # quieter than thought: believe it at once
        elif rms < self.threshold():
            self.floor = 0.9 * self.floor + 0.1 * rms          # a steady fan: learn it slowly
        if rms >= self.threshold():
            self.speech += 1
            self.quiet_run = 0
        else:
            self.quiet_run += 1
        seconds = self.chunks / 10
        if self.heard_speech and self.quiet_run / 10 >= self.quiet_after:
            return True
        if not self.heard_speech and seconds >= self.wait_for_speech:
            return True
        return seconds >= self.longest

    @property
    def heard_speech(self) -> bool:
        return self.speech >= 3                                # 0.3 s of sound, not a click


def _to_16k(samples: np.ndarray, rate: int) -> np.ndarray:
    if rate == RATE:
        return samples
    n = int(len(samples) * RATE / rate)
    return np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype(np.float32)


def device_name(info: dict) -> str:
    """PortAudio's MME names are UTF-8 read as Latin-1 ("IntelÂ®"): undo that."""
    name = str(info.get("name") or "microphone")
    try:
        return name.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def default_microphone() -> str | None:
    """The default input device's name; None if there is none. Raises VoiceUnavailable without PyAudio."""
    try:
        import pyaudio
    except ImportError as err:
        raise VoiceUnavailable("Voice needs PyAudio:  pip install PyAudio==0.2.14") from err
    pa = pyaudio.PyAudio()
    try:
        return device_name(pa.get_default_input_device_info())
    except (OSError, IOError):
        return None
    finally:
        pa.terminate()


class Microphone:
    """The default input device through PortAudio (PyAudio)."""

    def __init__(self):
        try:
            import pyaudio
        except ImportError as err:
            raise VoiceUnavailable("Voice needs PyAudio:  pip install PyAudio==0.2.14") from err
        self._pa_module = pyaudio

    def record(self, stop: threading.Event, on_level=None, endpointer: Endpointer | None = None) -> tuple[np.ndarray, Endpointer]:
        """Record until the endpointer says so or `stop` is set. Returns 16 kHz float32 audio."""
        pyaudio = self._pa_module
        ep = endpointer or Endpointer()
        pa = pyaudio.PyAudio()
        stream = None
        try:
            try:
                device = pa.get_default_input_device_info()
            except (OSError, IOError) as err:
                raise VoiceUnavailable("No microphone found. Plug one in, or check Settings > System > Sound > Input.") from err
            rate = RATE
            for candidate in (RATE, int(device.get("defaultSampleRate") or 48000)):
                try:
                    stream = pa.open(format=pyaudio.paInt16, channels=1, rate=candidate, input=True,
                                     frames_per_buffer=candidate // 10)
                    rate = candidate
                    break
                except (OSError, IOError, ValueError):
                    continue
            if stream is None:
                raise VoiceUnavailable(f"Could not open the microphone ({device_name(device)}).")
            log.info("listening on %s at %d Hz", device_name(device), rate)
            parts = []
            while not stop.is_set():
                raw = stream.read(rate // 10, exception_on_overflow=False)
                chunk = _to_16k(np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0, rate)
                parts.append(chunk)
                done = ep.feed(chunk)
                if on_level:
                    on_level(min(1.0, float(np.sqrt(np.mean(np.square(chunk)))) * 8))
                if done:
                    break
            return (np.concatenate(parts) if parts else np.zeros(0, np.float32)), ep
        finally:
            if stream is not None:
                stream.stop_stream()
                stream.close()
            pa.terminate()


def read_wav(path: Path) -> np.ndarray:
    """A 16-bit PCM WAV file as 16 kHz mono float32."""
    import wave

    with wave.open(str(path)) as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV files")
        samples = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
        if w.getnchannels() > 1:
            samples = samples.reshape(-1, w.getnchannels()).mean(axis=1)
        return _to_16k(samples, w.getframerate())


def explain(ep: Endpointer, heard: Heard | None) -> str | None:
    """Why nothing usable came out of a recording, in words for the user; None if it went fine."""
    if ep.silent_device:
        return ("The microphone sends only silence. Check that it is not muted, and that Settings > Privacy & "
                "security > Microphone > 'Let desktop apps access your microphone' is on.")
    if not ep.heard_speech:
        return "Didn't hear anything. Click the microphone (or press Ctrl+M) and speak."
    if heard is None or not tidy(heard.text) or heard.no_speech > 0.8:
        return "Couldn't make out any words. Try again, a little closer to the microphone."
    return None

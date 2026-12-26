# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Text -> meaning vectors.

all-MiniLM-L6-v2 runs on ONNX Runtime by default: the same weights and the same vectors as
sentence-transformers, without PyTorch (about 1 GB on disk, ~0.7 GB of RAM once loaded).
It needs two files, model.onnx and tokenizer.json, kept in config.MODEL_DIR. They are made
once: converted from the PyTorch copy if one is already on this machine (no download),
otherwise downloaded from the model's Hugging Face page (~90 MB, like before).

DESKFIND_EMBEDDER=torch uses sentence-transformers instead; =hashing a tiny offline embedder
for tests.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
from pathlib import Path

import numpy as np

from . import config

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
log = logging.getLogger("deskfind.embedder")

DIM = 384
ONNX_INPUTS = ["input_ids", "attention_mask", "token_type_ids"]


# --- the model files -------------------------------------------------------------------------------
def model_dir(model: str = config.EMBED_MODEL) -> Path:
    return config.MODEL_DIR / model.replace("/", "--")


def model_ready(model: str = config.EMBED_MODEL) -> bool:
    d = model_dir(model)
    return (d / "model.onnx").exists() and (d / "tokenizer.json").exists()


def export_from_torch(model: str = config.EMBED_MODEL, out: Path | None = None) -> Path:
    """Convert the PyTorch copy already on this machine to ONNX. Needs torch + transformers."""
    import torch
    from transformers import AutoModel, AutoTokenizer

    out = Path(out or model_dir(model))
    out.mkdir(parents=True, exist_ok=True)
    tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
    net = AutoModel.from_pretrained(model, local_files_only=True, attn_implementation="eager").eval()
    sample = tok(["a short sample", "and a slightly longer second sample"], padding=True, return_tensors="pt")
    tmp = out / "model.onnx.part"
    axes = {"batch": 0, "tokens": 1}
    dynamic = {name: {i: n for n, i in axes.items()} for name in ONNX_INPUTS + ["last_hidden_state"]}
    with torch.no_grad():
        torch.onnx.export(net, tuple(sample[n] for n in ONNX_INPUTS), str(tmp), input_names=ONNX_INPUTS,
                          output_names=["last_hidden_state"], dynamic_axes=dynamic, opset_version=17,
                          dynamo=False)
    tok.backend_tokenizer.save(str(out / "tokenizer.json"))
    _finish(tmp, out)
    return out


def _finish(raw: Path, out: Path) -> None:
    """Fuse attention / LayerNorm / GELU into single ops (~25% faster here, identical vectors)."""
    try:
        from onnxruntime.transformers import optimizer

        fused = optimizer.optimize_model(str(raw), model_type="bert", num_heads=12, hidden_size=DIM,
                                         opt_level=1)
        fused.save_model_to_file(str(out / "model.onnx.fused"))
        os.replace(out / "model.onnx.fused", out / "model.onnx")
        raw.unlink(missing_ok=True)
    except Exception as err:                       # needs the `onnx` package; plain model still works
        log.info("kept the unfused ONNX model (%s)", err)
        os.replace(raw, out / "model.onnx")


def download(model: str = config.EMBED_MODEL, out: Path | None = None) -> Path:
    """Fetch the ONNX export the model's authors publish next to the PyTorch weights."""
    from huggingface_hub import hf_hub_download

    out = Path(out or model_dir(model))
    out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hf_hub_download(model, "tokenizer.json"), out / "tokenizer.json")
    shutil.copyfile(hf_hub_download(model, "onnx/model.onnx"), out / "model.onnx.part")
    _finish(out / "model.onnx.part", out)
    return out


class ModelMissing(RuntimeError):
    pass


def ensure_model(model: str = config.EMBED_MODEL, allow_download: bool | None = None) -> Path:
    """The ONNX model folder: already there, converted from a local PyTorch copy, or downloaded.

    Downloading happens only when allowed: `allow_download`, else DESKFIND_DOWNLOAD=1
    (the first `deskfind index` on a new PC sets it, as sentence-transformers used to
    download on first use).
    """
    if model_ready(model):
        return model_dir(model)
    try:
        log.info("converting %s to ONNX (one time, no download)", model)
        return export_from_torch(model)
    except Exception as err:                       # no torch / onnx, or no local copy
        reason = f"{type(err).__name__}: {err}"
    if allow_download is None:
        allow_download = os.environ.get("DESKFIND_DOWNLOAD") == "1"
    if not allow_download:
        raise ModelMissing(f"the ONNX model is not in {model_dir(model)} and could not be converted "
                           f"locally ({reason}). Download it with: deskfind model download")
    log.info("could not convert locally (%s); downloading the ONNX model (~90 MB)", reason)
    return download(model)


# --- embedders -------------------------------------------------------------------------------------
class OnnxEmbedder:
    """all-MiniLM-L6-v2 with mean pooling and L2 normalisation, as sentence-transformers does it."""

    dim = DIM

    def __init__(self, model_name: str = config.EMBED_MODEL, batch_size: int = 8):   # 8 was fastest here
        self.name = model_name                     # same weights, same vectors: no re-index needed
        self.batch_size = batch_size
        self._session = None
        self._tokenizer = None
        self._lock = threading.Lock()              # chat and the live watcher may share one model

    def _load(self):
        if self._session is None:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            folder = ensure_model(self.name)
            tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
            tok.enable_truncation(max_length=config.EMBED_MAX_TOKENS)
            tok.enable_padding(pad_id=0, pad_token="[PAD]")
            opts = ort.SessionOptions()
            threads = os.environ.get("DESKFIND_THREADS") or os.environ.get("OMP_NUM_THREADS")
            if threads:                            # the background watcher asks for fewer threads
                opts.intra_op_num_threads = int(threads)
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(str(folder / "model.onnx"), opts, providers=["CPUExecutionProvider"])
            self._inputs = [i.name for i in session.get_inputs()]
            self._tokenizer, self._session = tok, session
        return self._session

    def encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, DIM), dtype=np.float32)
        out = []
        with self._lock:
            session = self._load()
            # Similar lengths together: less padding, same results.
            order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
            for start in range(0, len(order), self.batch_size):
                batch = [texts[i] for i in order[start:start + self.batch_size]]
                enc = self._tokenizer.encode_batch(batch)
                feed = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                        "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
                        "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64)}
                hidden = session.run(None, {k: v for k, v in feed.items() if k in self._inputs})[0]
                mask = feed["attention_mask"][:, :, None].astype(np.float32)
                pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1e-9)
                out.append(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12))
        vecs = np.concatenate(out).astype(np.float32)
        result = np.empty_like(vecs)
        result[order] = vecs                       # back to the caller's order
        return result

    @property
    def loaded(self) -> bool:
        return self._session is not None

    def release(self) -> None:
        import gc

        with self._lock:
            self._session = self._tokenizer = None
        gc.collect()


class SentenceTransformerEmbedder:
    """The PyTorch route (DESKFIND_EMBEDDER=torch), kept for comparison."""

    dim = DIM

    def __init__(self, model_name: str = config.EMBED_MODEL):
        self.name = model_name
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            import warnings

            warnings.filterwarnings("ignore", category=FutureWarning)
            from sentence_transformers import SentenceTransformer

            try:   # use the cached copy without asking the internet (faster, works offline)
                self._model = SentenceTransformer(self.name, local_files_only=True)
            except Exception:
                self._model = SentenceTransformer(self.name)   # first run: download
        return self._model

    def encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, DIM), dtype=np.float32)
        with self._lock:
            vecs = self._load().encode(
                texts, batch_size=64, normalize_embeddings=True,
                convert_to_numpy=True, show_progress_bar=False,
            )
        return vecs.astype(np.float32)

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def release(self) -> None:
        import gc

        with self._lock:
            self._model = None
        gc.collect()


class HashingEmbedder:
    """Bag-of-words hashed into 384 dims. No download, no GPU; understands words, not meaning."""

    name = "hashing-384"
    dim = DIM

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            for w in re.findall(r"\w+", text.lower()):
                h = int.from_bytes(hashlib.md5(w.encode()).digest()[:4], "little")
                out[row, h % self.dim] += 1.0 if h & (1 << 31) else -1.0
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        return out / np.maximum(norms, 1e-9)


_current = None


def get_embedder():
    global _current
    if _current is None:
        kind = os.environ.get("DESKFIND_EMBEDDER", "onnx")
        if kind == "hashing":
            _current = HashingEmbedder()
        elif kind == "torch":
            _current = SentenceTransformerEmbedder()
        else:
            try:
                import onnxruntime  # noqa: F401
                import tokenizers  # noqa: F401

                _current = OnnxEmbedder()
            except ImportError:                    # older install: keep working on PyTorch
                _current = SentenceTransformerEmbedder()
    return _current


def set_embedder(embedder) -> None:
    global _current
    _current = embedder

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Text -> meaning vectors. MiniLM by default; a tiny hashing embedder for tests/offline."""
from __future__ import annotations

import hashlib
import os
import re

import numpy as np

from . import config

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str = config.EMBED_MODEL):
        import threading

        self.name = model_name
        self._model = None
        self._lock = threading.Lock()      # chat and the live watcher may share one model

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
            return np.zeros((0, 384), dtype=np.float32)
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
        """Free the model (about 0.7 GB); the next encode() loads it again."""
        import gc

        with self._lock:
            self._model = None
        gc.collect()


class HashingEmbedder:
    """Bag-of-words hashed into 384 dims. No download, no GPU; understands words, not meaning."""

    name = "hashing-384"
    dim = 384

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
        if os.environ.get("DESKFIND_EMBEDDER") == "hashing":
            _current = HashingEmbedder()
        else:
            _current = SentenceTransformerEmbedder()
    return _current


def set_embedder(embedder) -> None:
    global _current
    _current = embedder

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""deskfind's own MinHash must give exactly datasketch's signatures: indexes built before still match."""
import random

import numpy as np
import pytest

from deskfind import config
from deskfind.features import minhash_signature

datasketch = pytest.importorskip("datasketch")


def reference(ws):
    k = config.SHINGLE_SIZE
    mh = datasketch.MinHash(num_perm=config.NUM_PERM, seed=1)
    mh.update_batch(list({" ".join(ws[i : i + k]).encode() for i in range(len(ws) - k + 1)}))
    return mh.hashvalues.astype(np.uint64).tobytes()


@pytest.mark.parametrize("n_words", [30, 200, 9000])            # 9000: more than one 4096 slice
def test_same_signature_as_datasketch(n_words):
    rng = random.Random(n_words)
    vocab = ["lab", "manual", "dbms", "experiment", "join", "query", "student", "naïve", "बायेस", "x1", "?"]
    ws = [rng.choice(vocab) + str(rng.randrange(50)) for _ in range(n_words)]
    assert minhash_signature(ws) == reference(ws)


def test_too_short_has_no_signature():
    assert minhash_signature(["a"] * (config.MIN_WORDS_FOR_FINGERPRINT - 1)) is None

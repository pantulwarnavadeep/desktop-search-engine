# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""The ONNX search model: never downloads unless allowed, and encodes like sentence-transformers."""
import numpy as np
import pytest

from deskfind import cli, config, embedder as E


@pytest.fixture
def empty_model_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MODEL_DIR", tmp_path / "models")
    monkeypatch.delenv("DESKFIND_DOWNLOAD", raising=False)
    calls = []

    def no_torch(model=None, out=None):
        raise ImportError("No module named 'torch'")

    def fake_download(model=config.EMBED_MODEL, out=None):
        calls.append(model)
        d = E.model_dir(model)
        d.mkdir(parents=True)
        (d / "model.onnx").write_bytes(b"x")
        (d / "tokenizer.json").write_text("{}")
        return d

    monkeypatch.setattr(E, "export_from_torch", no_torch)
    monkeypatch.setattr(E, "download", fake_download)
    return calls


def test_the_model_is_never_downloaded_unless_allowed(empty_model_dir, monkeypatch):
    with pytest.raises(E.ModelMissing, match="deskfind model download"):
        E.ensure_model()
    assert empty_model_dir == []                                  # nothing fetched
    monkeypatch.setenv("DESKFIND_DOWNLOAD", "1")                  # what `deskfind index` sets
    assert E.ensure_model().name == "sentence-transformers--all-MiniLM-L6-v2"
    assert empty_model_dir == [config.EMBED_MODEL]
    E.ensure_model()                                              # already there: no second fetch
    assert len(empty_model_dir) == 1


def test_a_missing_model_is_explained_not_a_traceback(empty_model_dir, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(E, "_current", E.OnnxEmbedder())
    from deskfind import db as dbm

    db_path = tmp_path / "i.db"
    db = dbm.connect(db_path)
    db.execute("INSERT INTO files (path, root, name, ext, tier, status, size, modified, created, indexed_at) "
               "VALUES ('C:/x/a.txt', 'C:/x', 'a.txt', '.txt', 'content', 'ok', 1, 1, 1, 1)")
    db.commit()
    assert cli.main(["--db", str(db_path), "ask", "lab manual"]) == 1
    assert "deskfind model download" in capsys.readouterr().out


onnx_ready = pytest.mark.skipif(not E.model_ready(), reason="ONNX model not on this machine")


@onnx_ready
def test_onnx_vectors_behave_like_sentence_transformers():
    e = E.OnnxEmbedder()
    texts = ["Dijkstra shortest path lab manual", "naive bayes classifier notes",
             "a much longer chunk of text " * 80, "graph algorithms: shortest paths"]
    together = e.encode(texts)
    one_by_one = np.vstack([e.encode([t]) for t in texts])
    assert together.shape == (4, 384) and np.allclose(np.linalg.norm(together, axis=1), 1, atol=1e-5)
    assert np.allclose(together, one_by_one, atol=1e-5)          # batching/padding/sorting change nothing
    sim = together @ together.T
    assert sim[0, 3] > sim[0, 1]                                  # meaning, not just shared words

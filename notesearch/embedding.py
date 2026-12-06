"""Text embeddings for meaning-based search, shared by the enricher (passages) and the server (queries).

Uses fastembed (ONNX on CPU). The model is downloaded into the image at build time (MODELS_DIR), so containers need
no network at runtime.
"""
import os
import threading

import numpy as np

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
MODELS_DIR = os.environ.get("MODELS_DIR", "/opt/models")
MAX_INPUT_CHARS = 2000  # the model reads about 512 tokens

_models = {}
_lock = threading.Lock()


def _model(name: str):
    with _lock:
        if name not in _models:
            from fastembed import TextEmbedding
            _models[name] = TextEmbedding(name, cache_dir=MODELS_DIR, threads=int(os.environ.get("EMBED_THREADS", "2")),
                                          local_files_only=os.environ.get("EMBED_OFFLINE", "1") == "1")
        return _models[name]


def embed_passages(texts: list[str], model: str = DEFAULT_MODEL) -> np.ndarray:
    vectors = list(_model(model).passage_embed([t[:MAX_INPUT_CHARS] for t in texts]))
    return _normalize(np.asarray(vectors, dtype=np.float32))


def embed_query(text: str, model: str = DEFAULT_MODEL) -> np.ndarray:
    vector = next(iter(_model(model).query_embed([text[:MAX_INPUT_CHARS]])))
    return _normalize(np.asarray([vector], dtype=np.float32))[0]


def _normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


def to_blob(vector: np.ndarray) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)

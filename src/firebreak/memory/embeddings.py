"""Embeddings for episode signatures (M6.3, D-082).

One interface, so retrieval doesn't care which model is behind it. `HashingEmbedder` is a
deterministic bag-of-words hash: it needs no model, so tests use it, and it doubles as the
lexical baseline the learned model has to beat on recall@3.
"""

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from typing import Protocol

type Vector = list[float]

_WORD = re.compile(r"[A-Za-z0-9_.-]+")


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> list[Vector | None]:
        """One unit-length vector per text, or None for a text with nothing to embed."""
        ...


def _normalised(v: Vector) -> Vector | None:
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm else None


class HashingEmbedder:
    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def _bucket(self, word: str) -> tuple[int, float]:
        # blake2b, not hash(): Python salts str hashes per process
        digest = hashlib.blake2b(word.lower().encode(), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        return value % self.dim, 1.0 if value >> 63 else -1.0

    def embed(self, texts: Sequence[str]) -> list[Vector | None]:
        out: list[Vector | None] = []
        for text in texts:
            v = [0.0] * self.dim
            for word in _WORD.findall(text):
                index, sign = self._bucket(word)
                v[index] += sign
            out.append(_normalised(v))
        return out


class SentenceEmbedder:
    """A `sentence-transformers` model, on the GPU when torch can see one (D-082). Needs the
    `embeddings` extra; imported lazily so the default install never loads torch."""

    def __init__(self, model: str, device: str | None = None) -> None:
        import importlib

        torch = importlib.import_module("torch")
        st = importlib.import_module("sentence_transformers")
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self._model = st.SentenceTransformer(model, device=self.device)
        if self.device == "cuda":
            self._model.half()  # fp16 halves the memory on a 6 GB card
        self.name = model

    def embed(self, texts: Sequence[str]) -> list[Vector | None]:
        keep = [i for i, text in enumerate(texts) if text.strip()]
        out: list[Vector | None] = [None] * len(texts)
        if keep:
            vectors = self._model.encode(
                [texts[i] for i in keep], batch_size=32, normalize_embeddings=True
            )
            for i, v in zip(keep, vectors, strict=True):
                out[i] = [float(x) for x in v]
        return out


def cosine(a: Vector, b: Vector) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


MINILM = "sentence-transformers/all-MiniLM-L6-v2"


def from_env(env: Mapping[str, str]) -> Embedder:
    """FIREBREAK_EMBEDDER: `hashing` (the default, no model) or `minilm` (D-084), which needs
    `uv sync --extra embeddings`."""
    name = env.get("FIREBREAK_EMBEDDER", "hashing")
    if name == "hashing":
        return HashingEmbedder()
    if name == "minilm":
        return SentenceEmbedder(MINILM)
    raise ValueError(f"FIREBREAK_EMBEDDER must be hashing or minilm, not {name!r}")

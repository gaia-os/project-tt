"""Adaptive full-text and hybrid lexical/embedding excerpt retrieval for InFact v2."""

from __future__ import annotations

import hashlib
import uuid
import zipfile
from pathlib import Path

import httpx
import numpy as np

from evidence import CHUNK_CHARS, Source, build_excerpt, split_chunks

RETRIEVAL_VERSION = "adaptive-hybrid-v1"
HYBRID_EXCERPT_CHARS = 48_000
CONTEXT_RESERVE_TOKENS = 12_000
CONSERVATIVE_CHARS_PER_TOKEN = 3.0
EMBEDDING_BATCH_SIZE = 16
EMBEDDING_INSTRUCTION = (
    "Given a technology maturity assessment, retrieve passages that state what has been tested, "
    "operated, qualified, deployed, or not yet demonstrated for the technology"
)


def embedding_query(query: str) -> str:
    return f"Instruct: {EMBEDDING_INSTRUCTION}\nQuery:{query}"


def full_text_char_limit(num_ctx: int) -> int:
    """Conservative full-document character budget, reserving context for instructions, notes and output."""
    return max(0, int((num_ctx - CONTEXT_RESERVE_TOKENS) * CONSERVATIVE_CHARS_PER_TOKEN))


def semantic_queries(details: dict, reactor_names: list[str]) -> list[str]:
    label = details["name"]
    aliases = [a for a in (details.get("aliases") or []) if a]
    if aliases:
        label = f"{label} (also called {', '.join(aliases)})"

    scope = ", ".join(reactor_names) or "a nuclear reactor or small modular reactor"
    return [
        f"Evidence that {label} has been tested, validated, demonstrated, qualified, licensed, deployed, operated, or commercialized.",
        f"Evidence that {label} is integrated, tested, qualified, or operated in {scope}.",
        f"Evidence of limitations, unresolved problems, laboratory-scale development only, or capabilities not yet demonstrated for {label}.",
    ]


def row_normalised(vectors: np.ndarray) -> np.ndarray:
    vectors = vectors.astype(np.float32, copy=False)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12)


class EmbeddingRetriever:
    """Ollama embedding client with an on-disk cache for document chunk embeddings."""

    def __init__(self, client: httpx.Client, model: str, cache_dir: Path) -> None:
        self.client = client
        self.model = model
        self.cache_dir = cache_dir
        self.query_cache: dict[tuple[str, ...], np.ndarray] = {}

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)

        batches = []
        for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
            batch = texts[start : start + EMBEDDING_BATCH_SIZE]
            response = self.client.post("/api/embed", json={"model": self.model, "input": batch})
            response.raise_for_status()
            embeddings = response.json().get("embeddings")
            if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                raise RuntimeError(f"Ollama returned {len(embeddings or [])} embeddings for {len(batch)} inputs")
            batches.append(np.asarray(embeddings, dtype=np.float32))
        return np.concatenate(batches, axis=0)

    def document_embeddings(self, text: str, chunks: list[str]) -> np.ndarray:
        text_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        key_material = f"{RETRIEVAL_VERSION}\n{self.model}\n{CHUNK_CHARS}\n{text_digest}"
        key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
        cache_path = self.cache_dir / f"{key}.npz"

        if cache_path.exists():
            try:
                with np.load(cache_path) as cached:
                    embeddings = cached["embeddings"].copy()
                if embeddings.shape[0] == len(chunks):
                    return embeddings.astype(np.float32)
            except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile):
                pass

        embeddings = self.embed_texts(chunks)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_name(f"{cache_path.stem}.{uuid.uuid4().hex}.tmp")
        with tmp_path.open("wb") as f:
            np.savez_compressed(f, embeddings=embeddings.astype(np.float16))
        tmp_path.replace(cache_path)
        return embeddings

    def query_embeddings(self, queries: list[str]) -> np.ndarray:
        key = tuple(queries)
        if key not in self.query_cache:
            self.query_cache[key] = self.embed_texts([embedding_query(q) for q in queries])
        return self.query_cache[key]

    def semantic_scores(self, text: str, chunks: list[str], queries: list[str]) -> list[float]:
        if not chunks:
            return []
        chunk_vectors = row_normalised(self.document_embeddings(text, chunks))
        query_vectors = row_normalised(self.query_embeddings(queries))
        similarities = chunk_vectors @ query_vectors.T
        return similarities.max(axis=1).astype(float).tolist()


def build_adaptive_excerpt(
    text: str,
    source: Source,
    phrases: list[str],
    words: list[str],
    details: dict,
    reactor_names: list[str],
    retriever: EmbeddingRetriever,
    num_ctx: int,
    excerpt_chars: int = HYBRID_EXCERPT_CHARS,
) -> tuple[str, str]:
    """Return (document text for the judge, retrieval method)."""
    if len(text) <= full_text_char_limit(num_ctx):
        return text, "full"

    chunks = split_chunks(text)
    scores = retriever.semantic_scores(text, chunks, semantic_queries(details, reactor_names))
    excerpt = build_excerpt(
        text,
        source,
        phrases,
        words,
        semantic_scores=scores,
        excerpt_chars=excerpt_chars,
    )
    return excerpt, "hybrid"

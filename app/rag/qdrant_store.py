"""Qdrant-backed vector store — the production-shaped sibling of the
in-memory `VectorStore` in `store.py`.

Same contract, deliberately: `ingest(doc_id, title, text) -> int`,
`search(query, k) -> list[ScoredChunk]`, `len(store)`. The RAG service,
the LangChain retriever and the eval harness cannot tell the two apart,
which is the point of having a store interface at all.

Selection is by environment (`build_vector_store` below):

- `QDRANT_URL` set -> Qdrant. Two modes share one code path:
  - local Docker:  `QDRANT_URL=http://localhost:6333` (see docker-compose)
  - Qdrant Cloud:  `QDRANT_URL=https://<cluster>.cloud.qdrant.io:6333`
                   plus `QDRANT_API_KEY`
- unset -> the in-memory store (offline default; tests and CI).

Embeddings are pluggable via the embedder shape from `embeddings.py`
(`.dim` + `.embed(text)`): the hashing embedder offline, Gemini
embeddings when a Gemini key is present.

The qdrant-client import is lazy (inside `__init__`) so the rest of the
platform — and the offline test suite — never pays for the dependency
unless Qdrant is actually selected.
"""
from __future__ import annotations

import os
import uuid

from .embeddings import HashingEmbedder, build_embedder
from .store import Chunk, ScoredChunk, VectorStore, chunk_text

COLLECTION = "agentgate_docs"


class QdrantVectorStore:
    def __init__(self, client=None, collection: str = COLLECTION, embedder=None):
        from qdrant_client import QdrantClient, models

        self._models = models
        self.embedder = embedder or HashingEmbedder()
        if client is not None:
            self.client = client
        else:
            url = os.environ.get("QDRANT_URL", ":memory:")
            if url == ":memory:":
                self.client = QdrantClient(":memory:")
            else:
                self.client = QdrantClient(url=url, api_key=os.environ.get("QDRANT_API_KEY") or None)
        self.collection = collection
        if not self.client.collection_exists(self.collection):
            self.client.create_collection(
                collection_name=self.collection,
                vectors_config=models.VectorParams(size=self.embedder.dim, distance=models.Distance.COSINE),
            )
        self.doc_ids: set[str] = set()

    def ingest(self, doc_id: str, title: str, text: str) -> int:
        pieces = chunk_text(text)
        points = []
        for i, piece in enumerate(pieces):
            chunk_id = f"{doc_id}#{i}"
            points.append(
                self._models.PointStruct(
                    # Qdrant point ids must be ints or UUIDs; uuid5 keeps
                    # them deterministic per chunk (re-ingest = overwrite).
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, chunk_id)),
                    vector=self.embedder.embed(piece),
                    payload={"chunk_id": chunk_id, "doc_id": doc_id, "title": title, "text": piece},
                )
            )
        if points:
            self.client.upsert(collection_name=self.collection, points=points)
        self.doc_ids.add(doc_id)
        return len(pieces)

    def search(self, query: str, k: int = 4) -> list[ScoredChunk]:
        response = self.client.query_points(
            collection_name=self.collection,
            query=self.embedder.embed(query),
            limit=k,
            with_payload=True,
        )
        hits: list[ScoredChunk] = []
        for point in response.points:
            payload = point.payload or {}
            chunk = Chunk(
                chunk_id=payload.get("chunk_id", str(point.id)),
                doc_id=payload.get("doc_id", ""),
                title=payload.get("title", ""),
                text=payload.get("text", ""),
                vector=[],
            )
            hits.append(ScoredChunk(chunk=chunk, score=float(point.score)))
        return hits

    def delete(self, doc_id: str) -> int:
        """Remove every point of a document (payload filter on doc_id)."""
        models = self._models
        before = len(self)
        self.client.delete(
            collection_name=self.collection,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="doc_id", match=models.MatchValue(value=doc_id)
                        )
                    ]
                )
            ),
        )
        self.doc_ids.discard(doc_id)
        return before - len(self)

    def __len__(self) -> int:
        return int(self.client.count(collection_name=self.collection).count)


def build_vector_store():
    """Env-selected store factory used by `app.state`.

    QDRANT_URL set -> Qdrant (with the env-selected embedder); otherwise
    the in-memory store with the hashing embedder, exactly as Phase 1.
    """
    if os.environ.get("QDRANT_URL"):
        return QdrantVectorStore(embedder=build_embedder())
    return VectorStore()

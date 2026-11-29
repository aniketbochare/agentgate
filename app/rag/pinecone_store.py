"""Pinecone-backed vector store — the hosted-cheap sibling of the
in-memory `VectorStore`, `QdrantVectorStore` and `VertexVectorStore`,
behind the same contract (`ingest` / `search` / `delete` / `len`).

Why this store exists: the cost ordering in ADR 0004 (amended
2026-11-29) is cheap-first. Qdrant self-hosted is the $0 default;
Pinecone's *serverless* indexes are the hosted option on the same side
of that line — you pay per request/storage at demo volume (the free
tier covers it), there is no endpoint billing by the hour, and nothing
is provisioned ahead of traffic. Vertex Vector Search stays available
behind the same contract for deployments that want the managed GCP
end-state, but it is a seam, never the default.

Selection is by environment, in `app.state.make_store_factory`:
`VECTOR_STORE=pinecone` (explicit selection always wins). Required env
when selected:

    PINECONE_API_KEY   API key for the Pinecone project
    PINECONE_INDEX     name of an existing serverless index

The index is expected to already exist — created once in the Pinecone
console with dimension = the embedder's dim (256 for the hashing
embedder, 768 for Gemini) and metric = cosine. Creating indexes is a
control-plane, one-time act; doing it from the request path would mean
handing the data path a control-plane key and a provisioning side
effect, so the store deliberately does not do it.

Tenant isolation uses **namespaces**: the tenant id *is* the Pinecone
namespace, so one index serves every tenant and a query physically
cannot reach another tenant's vectors — the same structural isolation
the Qdrant store gets from per-tenant collections.

Unlike Vertex, Pinecone returns metadata with query results, so chunk
text (doc_id / title / text) is stored as vector metadata at ingest
and citations come back from the service itself — no process-local
payload map, and a restart loses nothing. (Metadata is why chunk ids
keep the `{doc_id}#{i}` shape: `delete` finds a document's vectors by
id prefix, so doc ids must not contain `#` — true of every doc id this
platform mints: sample docs and `kb-…` articles.)

`pinecone` is an optional extra (requirements-optional.txt), imported
lazily inside the wrapper client and nowhere else.

Verification status: unit-tested against a fake implementing the
wrapper client's interface. It has NOT been exercised against a live
Pinecone index; the wrapper is kept deliberately thin (five operations,
plain dicts) so the live surface is small.
"""
from __future__ import annotations

import os

from .embeddings import HashingEmbedder
from .store import Chunk, ScoredChunk, chunk_text


class PineconeIndexClient:
    """Thin wrapper over one Pinecone serverless index.

    Exposes exactly the operations the store needs, in plain dicts, so
    the store is testable against a fake:

    - upsert(vectors, namespace): [{id, values, metadata}] -> None
    - query(vector, namespace, k): [{id, score, metadata}] where score
      is cosine similarity (the index's metric), higher = closer
    - delete_ids(ids, namespace) -> None
    - list_ids(prefix, namespace) -> [id, ...]
    - count(namespace) -> int
    """

    def __init__(self, api_key: str, index_name: str):
        from pinecone import Pinecone  # lazy: optional extra

        self._index = Pinecone(api_key=api_key).Index(index_name)

    def upsert(self, vectors: list[dict], namespace: str) -> None:
        if vectors:
            self._index.upsert(vectors=vectors, namespace=namespace)

    def query(self, vector: list[float], namespace: str, k: int) -> list[dict]:
        response = self._index.query(
            vector=vector, top_k=k, namespace=namespace, include_metadata=True
        )
        return [
            {"id": m.id, "score": float(m.score), "metadata": dict(m.metadata or {})}
            for m in response.matches
        ]

    def delete_ids(self, ids: list[str], namespace: str) -> None:
        if ids:
            self._index.delete(ids=ids, namespace=namespace)

    def list_ids(self, prefix: str, namespace: str) -> list[str]:
        ids: list[str] = []
        for page in self._index.list(prefix=prefix, namespace=namespace):
            for vector in page.vectors:
                ids.append(vector.id)
        return ids

    def count(self, namespace: str) -> int:
        stats = self._index.describe_index_stats()
        namespaces = stats.namespaces if hasattr(stats, "namespaces") else stats.get("namespaces", {})
        summary = namespaces.get(namespace)
        if summary is None:
            return 0
        return int(summary.vector_count if hasattr(summary, "vector_count") else summary["vector_count"])


class PineconeVectorStore:
    """Vector-store contract over one Pinecone index, scoped to a
    tenant by namespace (see module docstring)."""

    def __init__(self, client=None, *, tenant: str = "default", embedder=None, env: dict | None = None):
        self.tenant = tenant
        self.embedder = embedder or HashingEmbedder()
        self.doc_ids: set[str] = set()
        if client is not None:
            self.client = client
        else:
            env = env if env is not None else os.environ
            missing = [
                name
                for name in ("PINECONE_API_KEY", "PINECONE_INDEX")
                if not env.get(name)
            ]
            if missing:
                raise RuntimeError(
                    "PineconeVectorStore selected but env is incomplete; missing: " + ", ".join(missing)
                )
            try:
                self.client = PineconeIndexClient(
                    api_key=env["PINECONE_API_KEY"], index_name=env["PINECONE_INDEX"]
                )
            except ImportError as exc:
                raise RuntimeError(
                    "VECTOR_STORE=pinecone but the pinecone package is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or select a different store"
                ) from exc

    @property
    def namespace(self) -> str:
        return self.tenant

    def ingest(self, doc_id: str, title: str, text: str) -> int:
        pieces = chunk_text(text)
        vectors = [
            {
                "id": f"{doc_id}#{i}",
                "values": self.embedder.embed(piece),
                # Metadata is the citation payload: Pinecone returns it
                # with query matches, so sources survive restarts.
                "metadata": {
                    "chunk_id": f"{doc_id}#{i}",
                    "doc_id": doc_id,
                    "title": title,
                    "text": piece,
                },
            }
            for i, piece in enumerate(pieces)
        ]
        if vectors:
            self.client.upsert(vectors, self.namespace)
        self.doc_ids.add(doc_id)
        return len(pieces)

    def search(self, query: str, k: int = 4) -> list[ScoredChunk]:
        matches = self.client.query(self.embedder.embed(query), self.namespace, k)
        hits: list[ScoredChunk] = []
        for m in matches:
            meta = m["metadata"]
            chunk = Chunk(
                chunk_id=meta.get("chunk_id", m["id"]),
                doc_id=meta.get("doc_id", ""),
                title=meta.get("title", ""),
                text=meta.get("text", ""),
                vector=[],
            )
            hits.append(ScoredChunk(chunk=chunk, score=float(m["score"])))
        return hits

    def delete(self, doc_id: str) -> int:
        ids = self.client.list_ids(f"{doc_id}#", self.namespace)
        if ids:
            self.client.delete_ids(ids, self.namespace)
        self.doc_ids.discard(doc_id)
        return len(ids)

    def __len__(self) -> int:
        return self.client.count(self.namespace)

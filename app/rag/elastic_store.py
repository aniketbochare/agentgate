"""Elasticsearch-backed vector store — the self-hosted sibling of the
in-memory `VectorStore`, `QdrantVectorStore`, `PineconeVectorStore` and
`VertexVectorStore`, behind the same contract
(`ingest` / `search` / `delete` / `len`).

Why this store exists: the cost ordering in ADR 0004 (amended
2026-11-29) is cheap-first, and Elasticsearch/OpenSearch is the other
$0 way to run a real vector database — one Docker container, no
account, no per-hour endpoint. It is also the store whose production
behaviour the maintainer knows best (Elasticsearch backed search at
Cerner scale), which matters when a demo has to be debugged live.
Hosted Elastic Cloud exists and works with the same client; nothing
here requires it.

Selection is by environment, in `app.state.make_store_factory`:
`VECTOR_STORE=elastic` (explicit selection always wins). Required env
when selected:

    ELASTIC_URL        e.g. http://localhost:9200 (Docker) or an
                       Elastic Cloud endpoint
    ELASTIC_API_KEY    optional; unset for a local no-auth cluster

**Tenant isolation: an index per tenant** (`agentgate_docs` for the
default tenant, `agentgate_docs_<tenant>` otherwise — the same naming
as the Qdrant collections). The alternative — one shared index with a
`tenant` field filtered on every query — is fewer moving parts at
hundreds of tenants, and it is the design to switch to at that scale;
at this platform's tenant count the per-tenant index wins because
isolation stays *structural*: there is no filter clause on the query
path to forget, exactly the property ADR 0004 chose Qdrant's
per-tenant collections for. A `delete` or a mis-aimed query can only
ever touch the tenant's own index.

The index mapping is created on first use: `vector` is a
`dense_vector` field (dims = the embedder's dim, cosine similarity,
indexed for kNN), the citation payload (`chunk_id`, `doc_id`,
`title`, `text`) is stored alongside it and returned by search, so —
as with Pinecone and unlike Vertex — sources survive restarts with no
process-local state.

Score shape: an Elasticsearch kNN search returns Lucene scores in
[0, 1], i.e. `(1 + cosine) / 2` for the cosine similarity. The store
converts back (`2 * score - 1`) so every store behind the contract
reports the same cosine-similarity score.

`elasticsearch` is an optional extra (requirements-optional.txt),
imported lazily inside the wrapper client and nowhere else. The
wrapper targets the Elasticsearch 8 client API; OpenSearch clusters
accept the same index/mapping shape via the same calls.

Verification status: unit-tested against a fake implementing the
wrapper client's interface (the fake returns raw [0, 1] scores the way
a real cluster does, so the conversion is exercised). It has NOT been
exercised against a live cluster; the wrapper is kept deliberately
thin (five operations, plain dicts) so the live surface is small.
"""
from __future__ import annotations

import os
import re

from .embeddings import HashingEmbedder
from .store import Chunk, ScoredChunk, chunk_text

INDEX_PREFIX = "agentgate_docs"
_INVALID_INDEX_CHARS = re.compile(r"[^a-z0-9._-]+")


def index_for_tenant(tenant: str) -> str:
    """Index names are lowercase and restrictive; tenant ids are slugs
    already, but sanitize rather than trust."""
    if tenant == "default":
        return INDEX_PREFIX
    safe = _INVALID_INDEX_CHARS.sub("-", tenant.lower()).strip("-")
    return f"{INDEX_PREFIX}_{safe}"


class ElasticSearchClient:
    """Thin wrapper over one Elasticsearch cluster.

    Exposes exactly the operations the store needs, in plain dicts, so
    the store is testable against a fake:

    - ensure_index(index, dim) -> None (create with the kNN mapping
      if the index does not exist)
    - upsert(index, docs): [{id, chunk_id, doc_id, title, text,
      vector}] -> None
    - search(index, vector, k): [{id, score, chunk_id, doc_id, title,
      text}] where score is the RAW cluster score in [0, 1]
      ((1 + cosine) / 2) — the store converts
    - delete_doc(index, doc_id) -> int (documents removed)
    - count(index) -> int
    """

    def __init__(self, url: str, api_key: str | None = None):
        from elasticsearch import Elasticsearch  # lazy: optional extra

        self._client = Elasticsearch(url, api_key=api_key) if api_key else Elasticsearch(url)

    def ensure_index(self, index: str, dim: int) -> None:
        if not self._client.indices.exists(index=index):
            self._client.indices.create(
                index=index,
                mappings={
                    "properties": {
                        "chunk_id": {"type": "keyword"},
                        "doc_id": {"type": "keyword"},
                        "title": {"type": "keyword"},
                        "text": {"type": "text"},
                        "vector": {
                            "type": "dense_vector",
                            "dims": dim,
                            "index": True,
                            "similarity": "cosine",
                        },
                    }
                },
            )

    def upsert(self, index: str, docs: list[dict]) -> None:
        for d in docs:
            self._client.index(
                index=index,
                id=d["id"],
                document={
                    "chunk_id": d["chunk_id"],
                    "doc_id": d["doc_id"],
                    "title": d["title"],
                    "text": d["text"],
                    "vector": d["vector"],
                },
            )
        if docs:
            # Demo-scale write volume: pay one refresh per ingest so a
            # just-added article is searchable immediately (the console
            # KB flow depends on it). Bulk pipelines would use
            # refresh="wait_for" or the bulk API instead.
            self._client.indices.refresh(index=index)

    def search(self, index: str, vector: list[float], k: int) -> list[dict]:
        response = self._client.search(
            index=index,
            knn={
                "field": "vector",
                "query_vector": vector,
                "k": k,
                "num_candidates": max(50, k * 10),
            },
            size=k,
            source=["chunk_id", "doc_id", "title", "text"],
        )
        out: list[dict] = []
        for hit in response["hits"]["hits"]:
            source = hit["_source"]
            out.append(
                {
                    "id": hit["_id"],
                    "score": float(hit["_score"]),
                    "chunk_id": source.get("chunk_id", hit["_id"]),
                    "doc_id": source.get("doc_id", ""),
                    "title": source.get("title", ""),
                    "text": source.get("text", ""),
                }
            )
        return out

    def delete_doc(self, index: str, doc_id: str) -> int:
        response = self._client.delete_by_query(
            index=index,
            query={"term": {"doc_id": doc_id}},
            refresh=True,
        )
        return int(response.get("deleted", 0))

    def count(self, index: str) -> int:
        return int(self._client.count(index=index)["count"])


class ElasticVectorStore:
    """Vector-store contract over one tenant index (see module
    docstring for the isolation choice)."""

    def __init__(self, client=None, *, tenant: str = "default", embedder=None, env: dict | None = None):
        self.tenant = tenant
        self.embedder = embedder or HashingEmbedder()
        self.index = index_for_tenant(tenant)
        self.doc_ids: set[str] = set()
        if client is not None:
            self.client = client
        else:
            env = env if env is not None else os.environ
            if not env.get("ELASTIC_URL"):
                raise RuntimeError(
                    "ElasticVectorStore selected but env is incomplete; missing: ELASTIC_URL"
                )
            try:
                self.client = ElasticSearchClient(
                    url=env["ELASTIC_URL"], api_key=env.get("ELASTIC_API_KEY") or None
                )
            except ImportError as exc:
                raise RuntimeError(
                    "VECTOR_STORE=elastic but the elasticsearch package is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or select a different store"
                ) from exc
        self.client.ensure_index(self.index, self.embedder.dim)

    def ingest(self, doc_id: str, title: str, text: str) -> int:
        pieces = chunk_text(text)
        docs = [
            {
                "id": f"{doc_id}#{i}",
                "chunk_id": f"{doc_id}#{i}",
                "doc_id": doc_id,
                "title": title,
                "text": piece,
                "vector": self.embedder.embed(piece),
            }
            for i, piece in enumerate(pieces)
        ]
        if docs:
            self.client.upsert(self.index, docs)
        self.doc_ids.add(doc_id)
        return len(pieces)

    def search(self, query: str, k: int = 4) -> list[ScoredChunk]:
        results = self.client.search(self.index, self.embedder.embed(query), k)
        hits: list[ScoredChunk] = []
        for r in results:
            chunk = Chunk(
                chunk_id=r["chunk_id"],
                doc_id=r["doc_id"],
                title=r["title"],
                text=r["text"],
                vector=[],
            )
            # Raw cluster score is (1 + cosine) / 2; the contract is
            # cosine similarity, as in every other store.
            hits.append(ScoredChunk(chunk=chunk, score=round(2.0 * r["score"] - 1.0, 4)))
        return hits

    def delete(self, doc_id: str) -> int:
        removed = self.client.delete_doc(self.index, doc_id)
        self.doc_ids.discard(doc_id)
        return removed

    def __len__(self) -> int:
        return self.client.count(self.index)

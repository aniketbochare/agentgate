"""Vertex AI Vector Search store — the managed-GCP sibling of the
in-memory `VectorStore` and `QdrantVectorStore`, behind the same
contract (`ingest` / `search` / `delete` / `len`).

Selection is by environment, in `app.state.selected_store_kind`:
ONLY an explicit `VECTOR_STORE=vertex` selects this store. It is
never a default and never inferred from `VERTEX_INDEX_ENDPOINT`
being set — a deployed endpoint bills by the hour, so selecting it
is a deliberate act (ADR 0004, amended 2026-11-29). Required env
when selected:

    GOOGLE_CLOUD_PROJECT (or VERTEX_PROJECT)   project holding the index
    VERTEX_LOCATION          region, default us-central1
    VERTEX_INDEX_ID          index resource id (upserts go to the index)
    VERTEX_INDEX_ENDPOINT    index endpoint resource id (queries)
    VERTEX_DEPLOYED_INDEX_ID deployed index id on that endpoint

`google-cloud-aiplatform` is an optional extra
(requirements-optional.txt), imported lazily inside the wrapper client
and nowhere else.

Two design facts shape this implementation, and both are named rather
than papered over:

1. **Tenant isolation uses datapoint restricts.** Each datapoint is
   upserted with a `tenant` namespace restrict carrying the tenant id;
   queries filter on the same namespace. One deployed index therefore
   serves every tenant, matching the per-tenant-collection semantics of
   the Qdrant store without a collection per tenant.
2. **Vector Search returns ids and distances, not text.** Chunk text
   lives in a process-local payload map keyed by chunk id, exactly so
   `search()` can return `ScoredChunk`s with citable text. Consequence:
   a second process (or a restart) can query vectors it cannot render.
   Production stores chunk text in Firestore or BigQuery keyed by
   datapoint id and joins at query time; the map here is the demo
   simplification, and it is why this store is a seam, not the default.

Verification status: unit-tested against a fake implementing the
wrapper client's interface. It has NOT been exercised against a live
Vertex endpoint — that requires a GCP project with a deployed index
(see docs/deployment.md), and the interface below is kept deliberately
thin (three operations, plain dicts) so the live surface is small.
"""
from __future__ import annotations

import os

from .embeddings import HashingEmbedder
from .store import Chunk, ScoredChunk, chunk_text

TENANT_NAMESPACE = "tenant"


class VertexMatchingEngineClient:
    """Thin wrapper over the aiplatform_v1 Matching Engine services.

    Exposes exactly the three operations the store needs, in plain
    dicts, so the store is testable against a fake:

    - upsert(datapoints): [{id, embedding, tenant}] -> None
    - find_neighbors(embedding, tenant, k): [(datapoint_id, distance)]
      where distance is cosine distance (0 = identical)
    - remove(datapoint_ids): -> None
    """

    def __init__(self, project: str, location: str, index_id: str, index_endpoint: str, deployed_index_id: str):
        from google.cloud import aiplatform_v1  # lazy: optional extra

        self._v1 = aiplatform_v1
        self._index = f"projects/{project}/locations/{location}/indexes/{index_id}"
        self._endpoint = f"projects/{project}/locations/{location}/indexEndpoints/{index_endpoint}"
        self._deployed_index_id = deployed_index_id
        self._index_client = aiplatform_v1.IndexServiceClient(
            client_options={"api_endpoint": f"{location}-aiplatform.googleapis.com"}
        )
        self._match_client = aiplatform_v1.MatchServiceClient(
            client_options={"api_endpoint": f"{location}-aiplatform.googleapis.com"}
        )

    def upsert(self, datapoints: list[dict]) -> None:
        v1 = self._v1
        points = [
            v1.IndexDatapoint(
                datapoint_id=d["id"],
                feature_vector=d["embedding"],
                restricts=[
                    v1.IndexDatapoint.Restriction(namespace=TENANT_NAMESPACE, allow_list=[d["tenant"]])
                ],
            )
            for d in datapoints
        ]
        self._index_client.upsert_datapoints(index=self._index, datapoints=points)

    def find_neighbors(self, embedding: list[float], tenant: str, k: int) -> list[tuple[str, float]]:
        v1 = self._v1
        query = v1.FindNeighborsRequest.Query(
            datapoint=v1.IndexDatapoint(feature_vector=embedding),
            neighbor_count=k,
            restricts=[
                v1.IndexDatapoint.Restriction(namespace=TENANT_NAMESPACE, allow_list=[tenant])
            ],
        )
        response = self._match_client.find_neighbors(
            index_endpoint=self._endpoint,
            deployed_index_id=self._deployed_index_id,
            queries=[query],
            return_full_datapoint=False,
        )
        out: list[tuple[str, float]] = []
        for neighbor_set in response.nearest_neighbors:
            for n in neighbor_set.neighbors:
                out.append((n.datapoint.datapoint_id, float(n.distance)))
        return out

    def remove(self, datapoint_ids: list[str]) -> None:
        if datapoint_ids:
            self._index_client.remove_datapoints(index=self._index, datapoint_ids=datapoint_ids)


class VertexVectorStore:
    """Vector-store contract over one Vertex index, scoped to a tenant
    via restricts (see module docstring)."""

    def __init__(self, client=None, *, tenant: str = "default", embedder=None, env: dict | None = None):
        self.tenant = tenant
        self.embedder = embedder or HashingEmbedder()
        self._payloads: dict[str, Chunk] = {}  # chunk_id -> chunk (text lives here, docstring point 2)
        self.doc_ids: set[str] = set()
        if client is not None:
            self.client = client
        else:
            env = env if env is not None else os.environ
            project = env.get("VERTEX_PROJECT") or env.get("GOOGLE_CLOUD_PROJECT")
            missing = [
                name
                for name, value in (
                    ("GOOGLE_CLOUD_PROJECT", project),
                    ("VERTEX_INDEX_ID", env.get("VERTEX_INDEX_ID")),
                    ("VERTEX_INDEX_ENDPOINT", env.get("VERTEX_INDEX_ENDPOINT")),
                    ("VERTEX_DEPLOYED_INDEX_ID", env.get("VERTEX_DEPLOYED_INDEX_ID")),
                )
                if not value
            ]
            if missing:
                raise RuntimeError(
                    "VertexVectorStore selected but env is incomplete; missing: " + ", ".join(missing)
                )
            try:
                self.client = VertexMatchingEngineClient(
                    project=project,
                    location=env.get("VERTEX_LOCATION", "us-central1"),
                    index_id=env["VERTEX_INDEX_ID"],
                    index_endpoint=env["VERTEX_INDEX_ENDPOINT"],
                    deployed_index_id=env["VERTEX_DEPLOYED_INDEX_ID"],
                )
            except ImportError as exc:
                raise RuntimeError(
                    "VECTOR_STORE=vertex but google-cloud-aiplatform is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or select a different store"
                ) from exc

    def ingest(self, doc_id: str, title: str, text: str) -> int:
        pieces = chunk_text(text)
        datapoints = []
        for i, piece in enumerate(pieces):
            chunk_id = f"{doc_id}#{i}"
            self._payloads[chunk_id] = Chunk(
                chunk_id=chunk_id, doc_id=doc_id, title=title, text=piece, vector=[]
            )
            datapoints.append(
                {"id": chunk_id, "embedding": self.embedder.embed(piece), "tenant": self.tenant}
            )
        if datapoints:
            self.client.upsert(datapoints)
        self.doc_ids.add(doc_id)
        return len(pieces)

    def search(self, query: str, k: int = 4) -> list[ScoredChunk]:
        neighbors = self.client.find_neighbors(self.embedder.embed(query), self.tenant, k)
        hits: list[ScoredChunk] = []
        for datapoint_id, distance in neighbors:
            chunk = self._payloads.get(datapoint_id)
            if chunk is None:
                # A vector this process didn't ingest (docstring point 2):
                # it has no text to cite, so it cannot be a source. Skip.
                continue
            # Vertex reports cosine *distance*; the store contract is a
            # similarity score (higher = closer), as in the other stores.
            hits.append(ScoredChunk(chunk=chunk, score=round(1.0 - distance, 4)))
        return hits

    def delete(self, doc_id: str) -> int:
        ids = [cid for cid, c in self._payloads.items() if c.doc_id == doc_id]
        if ids:
            self.client.remove(ids)
            for cid in ids:
                del self._payloads[cid]
        self.doc_ids.discard(doc_id)
        return len(ids)

    def __len__(self) -> int:
        return len(self._payloads)

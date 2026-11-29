"""Ingestion, chunking, in-memory vector store, and grounded answering."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..gateway import Gateway, Message
from .embeddings import cosine, embed

CHUNK_SIZE = 500
CHUNK_OVERLAP = 100


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into ~`size`-char chunks with `overlap`, preferring sentence
    boundaries so chunks stay readable (and citable)."""
    text = " ".join(text.split())
    if len(text) <= size:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(". ", start, end)
            if boundary > start + size // 2:
                end = boundary + 1
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
        # Start the next chunk on a word boundary, not mid-word.
        space = text.find(" ", start)
        if 0 <= space < end:
            start = space + 1
    return [c for c in chunks if c]


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    title: str
    text: str
    vector: list[float] = field(default_factory=list)


@dataclass
class ScoredChunk:
    chunk: Chunk
    score: float


class VectorStore:
    def __init__(self):
        self.chunks: list[Chunk] = []
        self.doc_ids: set[str] = set()

    def ingest(self, doc_id: str, title: str, text: str) -> int:
        pieces = chunk_text(text)
        for i, piece in enumerate(pieces):
            self.chunks.append(
                Chunk(chunk_id=f"{doc_id}#{i}", doc_id=doc_id, title=title, text=piece, vector=embed(piece))
            )
        self.doc_ids.add(doc_id)
        return len(pieces)

    def search(self, query: str, k: int = 4) -> list[ScoredChunk]:
        qv = embed(query)
        scored = [ScoredChunk(chunk=c, score=cosine(qv, c.vector)) for c in self.chunks]
        scored.sort(key=lambda s: s.score, reverse=True)
        return scored[:k]

    def delete(self, doc_id: str) -> int:
        """Remove every chunk of a document; returns how many were removed."""
        before = len(self.chunks)
        self.chunks = [c for c in self.chunks if c.doc_id != doc_id]
        self.doc_ids.discard(doc_id)
        return before - len(self.chunks)

    def __len__(self) -> int:
        return len(self.chunks)


class RagService:
    """Retrieval + grounded generation through the gateway.

    The retrieved context is wrapped in <<CONTEXT>> markers in the prompt —
    the contract the mock provider uses to stay grounded offline, and a useful
    delimiter pattern with live models too. Citations are appended by the
    service (not left to the model), so they are always present and always
    point at chunks that were actually retrieved.
    """

    def __init__(self, store: VectorStore, gateway: Gateway, store_factory=None):
        self.store = store
        self.gateway = gateway
        # Optional per-tenant store resolution (used by app.state so each
        # tenant's knowledge base is isolated). Without a factory, every
        # tenant shares the one store — the Phase 1 behaviour, which the
        # unit tests and eval harness rely on.
        self.store_factory = store_factory

    def store_for(self, tenant: str):
        return self.store_factory(tenant) if self.store_factory is not None else self.store

    def query(self, tenant: str, question: str, k: int = 4, trace_id: str | None = None) -> dict:
        hits = self.store_for(tenant).search(question, k=k)
        context = "\n\n".join(f"[{h.chunk.doc_id}] {h.chunk.text}" for h in hits)
        messages = [
            Message(
                role="system",
                content="Answer the question using only the retrieved context. If the context is silent, say so.",
            ),
            Message(
                role="user",
                content=f"<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {question}",
            ),
        ]
        completion = self.gateway.chat(tenant, messages, trace_id=trace_id)
        citations = sorted({h.chunk.doc_id for h in hits})
        answer = completion.text
        if citations and not any(f"[{c}]" in answer for c in citations):
            answer = answer + " " + " ".join(f"[{c}]" for c in citations)
        return {
            "question": question,
            "answer": answer,
            "sources": [
                {"doc_id": h.chunk.doc_id, "chunk_id": h.chunk.chunk_id, "score": round(h.score, 4), "text": h.chunk.text}
                for h in hits
            ],
            "provider": completion.provider,
            "model": completion.model,
            "cost_usd": completion.cost_usd,
            "trace_id": trace_id,
        }

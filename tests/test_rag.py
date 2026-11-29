from app.gateway import Gateway, MockProvider
from app.rag import RagService, VectorStore, chunk_text, embed, cosine

DOCS = [
    ("refunds", "Refund Policy", "You can request a refund within 30 days of purchase. Refunds go to the original payment method within 10 business days."),
    ("shipping", "Shipping", "Orders ship within 2 business days. Standard delivery takes 5 to 7 business days and is free over 50 dollars."),
    ("warranty", "Warranty", "Every product includes a 2 year warranty covering manufacturing defects. Accidental damage is not covered."),
]


def make_rag() -> RagService:
    store = VectorStore()
    for doc_id, title, text in DOCS:
        store.ingest(doc_id, title, text)
    return RagService(store, Gateway(providers={"mock": MockProvider()}))


def test_chunking_splits_long_text_with_overlap():
    text = ". ".join(f"Sentence number {i} with some extra words in it" for i in range(40))
    chunks = chunk_text(text, size=200, overlap=40)
    assert len(chunks) > 3
    assert all(len(c) <= 260 for c in chunks)
    # Overlap: the end of one chunk reappears at the start of the next.
    assert chunks[0][-20:] in chunks[1] or chunks[1][:20] in chunks[0]


def test_chunking_short_text_single_chunk():
    assert chunk_text("just a short text") == ["just a short text"]
    assert chunk_text("") == []


def test_ingest_counts_chunks():
    store = VectorStore()
    n = store.ingest("a", "A", "one chunk only")
    assert n == 1
    assert len(store) == 1
    assert "a" in store.doc_ids


def test_embedding_cosine_self_similarity():
    v = embed("refund policy window")
    assert abs(cosine(v, v) - 1.0) < 1e-6


def test_search_ranks_relevant_doc_first():
    rag = make_rag()
    hits = rag.store.search("how do I get a refund for my purchase", k=3)
    assert hits[0].chunk.doc_id == "refunds"
    hits = rag.store.search("how long does delivery take", k=3)
    assert hits[0].chunk.doc_id == "shipping"


def test_query_returns_grounded_answer_with_citations():
    rag = make_rag()
    result = rag.query("default", "How long do I have to request a refund?")
    assert "30" in result["answer"]
    assert "[refunds]" in result["answer"]
    assert result["sources"][0]["doc_id"] == "refunds"
    assert result["provider"] == "mock"

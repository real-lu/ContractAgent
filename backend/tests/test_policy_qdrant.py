"""Qdrant 适配器与混合检索 rerank 的离线测试。"""

from dataclasses import dataclass

from backend.app.policy.rag import IndexDoc, MemoryStore, QdrantStore
from backend.app.policy.rag import HybridRetriever, rrf_fuse


class FakeEmbeddings:
    def embed_query(self, _text):
        return [1.0, 0.0]

    def embed_documents(self, texts):
        return [[1.0, 0.0] for _ in texts]


@dataclass
class Point:
    id: str
    score: float
    payload: dict


@dataclass
class QueryResponse:
    points: list[Point]


class FakeQdrantClient:
    def __init__(self):
        self.points = {}
        self.created = False

    def collection_exists(self, _name):
        return self.created

    def create_collection(self, collection_name, **_kwargs):
        self.created = True

    def count(self, collection_name, **_kwargs):
        return type("CountResult", (), {"count": len(self.points)})()

    def upsert(self, collection_name, points, **_kwargs):
        for point in points:
            self.points[str(point.id)] = point.payload

    def query_points(self, collection_name, **kwargs):
        # 支持检索侧时效过滤（must_not source in 废止集合）的模拟
        excluded = set()
        query_filter = kwargs.get("query_filter")
        if query_filter is not None:
            for condition in query_filter.must_not:
                excluded.update(condition.match.any)
        items = [(pid, p) for pid, p in self.points.items() if p.get("source") not in excluded]
        return QueryResponse(
            [
                Point(point_id, 0.9 - offset * 0.1, payload)
                for offset, (point_id, payload) in enumerate(items[: kwargs["limit"]])
            ]
        )

    def scroll(self, collection_name, **kwargs):
        points = [
            type("ScrolledPoint", (), {"payload": payload})()
            for point_id, payload in self.points.items()
        ]
        return points, None

    def delete(self, collection_name, points_selector):
        values = [condition.match.value for condition in points_selector.filter.must]
        self.points = {
            point_id: payload
            for point_id, payload in self.points.items()
            if payload["unit_id"] not in values
        }


def test_qdrant_store_roundtrip_and_search():
    client = FakeQdrantClient()
    store = QdrantStore(client=client, embedding_model=FakeEmbeddings())
    doc = IndexDoc(text="预付款不得超过 30%", source="P-01.md", policy_ref="P-01")
    assert store.add_docs([doc]) == 1

    rows = store.iter_rows()
    assert rows[0]["policy_ref"] == "P-01"
    hits = store.similarity_search("预付款", k=1)
    assert hits[0].policy_ref == "P-01"

    key = rows[0]["unit_id"]
    assert store.delete_units([key]) == 1
    assert store.doc_count == 0


def test_multi_value_filter_is_or_semantics():
    """多值 payload 过滤必须是 OR（MatchAny）：must 多值会拼成 AND（多值永假），
    按单元批量删除曾因此一直删不掉。"""
    from qdrant_client.models import MatchAny

    f = QdrantStore._payload_filter("unit_id", ["a" * 32, "b" * 32])
    assert isinstance(f.must[0].match, MatchAny)
    assert sorted(f.must[0].match.any) == sorted(["a" * 32, "b" * 32])
    # 单值保持 MatchValue（兼容老调用方的断言形态）
    f1 = QdrantStore._payload_filter("source", ["P-01.md"])
    assert f1.must[0].match.value == "P-01.md"


def test_hybrid_retriever_applies_rerank_after_rrf():
    docs = [
        IndexDoc(text="first", source="a.md", policy_ref="P-01"),
        IndexDoc(text="second", source="b.md", policy_ref="P-02"),
        IndexDoc(text="third", source="c.md", policy_ref="P-03"),
    ]
    store = MemoryStore(embedding_model=FakeEmbeddings())
    store.insert(docs)
    retriever = HybridRetriever(store, docs)
    assert [hit.policy_ref for hit in retriever.search("first", k=3)] == ["P-01", "P-02", "P-03"]

    class ReverseReranker:
        def rank(self, _query, documents, top_n):
            return [(index, float(len(documents) - index)) for index in reversed(range(min(top_n, len(documents))))]

    reranked = HybridRetriever(store, docs, reranker=ReverseReranker())
    assert [hit.policy_ref for hit in reranked.search("first", k=3)] == ["P-03", "P-02", "P-01"]


def test_revoked_policy_filtered_from_retrieval(monkeypatch, tmp_path):
    """时效过滤：文件头标「已废止」的文件不入 BM25 语料，检索召回也被排除。"""
    from backend.app.policy import rag

    # 1) load_policies 跳过废止文件（BM25 语料与自动灌库同一入口）
    (tmp_path / "P-01_a.md").write_text(
        "# A\n\n状态：现行有效\n\n## 第一条 现行条文\n正文 A", encoding="utf-8"
    )
    (tmp_path / "P-02_b.md").write_text(
        "# B\n\n状态：已废止\n\n## 第一条 废止条文\n正文 B", encoding="utf-8"
    )
    monkeypatch.setattr(rag, "POLICY_DIR", tmp_path)
    sources = {doc.source for doc in rag.load_policies()}
    assert sources == {"P-01_a.md"}  # 废止文件不进语料；现行文件=文件头+条文两个单元

    # 2) MemoryStore 检索排除废止 source
    monkeypatch.setattr(rag, "revoked_sources", lambda: {"P-02_b.md"})
    store = rag.MemoryStore(embedding_model=FakeEmbeddings())
    store.insert(
        [
            rag.IndexDoc(text="现行条文", source="P-01_a.md", policy_ref="P-01"),
            rag.IndexDoc(text="废止条文", source="P-02_b.md", policy_ref="P-02"),
        ]
    )
    assert [hit.source for hit in store.similarity_search("条文", k=2)] == ["P-01_a.md"]

    # 3) Qdrant 检索携带 must_not source 过滤，服务端排除废止点
    client = FakeQdrantClient()
    qstore = rag.QdrantStore(client=client, embedding_model=FakeEmbeddings())
    qstore.add_docs([rag.IndexDoc(text="废止条文", source="P-02_b.md", policy_ref="P-02")])
    assert qstore.similarity_search("废止条文", k=1) == []

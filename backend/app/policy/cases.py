"""案例库（平台化第三数据源）：data/cases/*.md → Qdrant `contract_cases`。

与政策库/法规库同一套基础设施：文件头元信息 + 混合检索 + 废止过滤。
案例文件无「第X条」结构，整份文件（标题 + 元信息 + 裁判要旨）作一个检索单元；
引用编号前缀 C-xx，来源为人民法院案例库公开参考案例。
"""

from __future__ import annotations

import re
import sys

from backend.app.config import BASE_DIR, settings
from backend.app.policy.rag import (
    REVOKED_MARK,
    HybridRetriever,
    IndexDoc,
    MemoryStore,
    PolicyHit,
    QdrantStore,
    _split_doc_articles,
    _qdrant_reachable,
)

CASES_DIR = BASE_DIR / "data" / "cases"
CASE_REF_RE = re.compile(r"(C-\d+)")

# 混合检索器进程内缓存（与政策/法规库的缓存分开，语料/集合不同）
_CASE_HYBRID_CACHE: dict[str, HybridRetriever] = {}


def revoked_case_sources() -> set[str]:
    """扫案例目录，文件头标「已废止」的文件不参与检索（口径与政策/法规库一致）。"""
    revoked: set[str] = set()
    if not CASES_DIR.is_dir():
        return revoked
    for path in CASES_DIR.glob("*.md"):
        try:
            if REVOKED_MARK in path.read_text(encoding="utf-8")[:400]:
                revoked.add(path.name)
        except OSError:
            continue
    return revoked


def load_cases() -> list[IndexDoc]:
    """读 data/cases/*.md 为待入库条目；文件名不带 C-编号的跳过。

    案例文件没有条文结构，_split_doc_articles 会整文件单条（文件头 + 裁判要旨
    一起被向量化，检索"预付款纠纷""违约金过高"都能命中对应案例）。
    """
    docs: list[IndexDoc] = []
    revoked = revoked_case_sources()
    for path in sorted(CASES_DIR.glob("*.md")):
        match = CASE_REF_RE.match(path.name)
        # 分支：文件名不带 C-编号 → 与入库口径一致地跳过
        if not match:
            continue
        # 分支：废止文件不入 BM25 语料（向量侧历史点由检索 filter 排除）
        if path.name in revoked:
            continue
        docs.extend(
            _split_doc_articles(
                full_text=path.read_text(encoding="utf-8"),
                source=path.name,
                policy_ref=match.group(1),
            )
        )
    return docs


def get_case_store(backend: str | None = None, embedding_model=None) -> MemoryStore | QdrantStore:
    """案例库 store 工厂：集合名独立，后端选择口径与政策/法规库一致。"""
    target = backend or settings.retrieval_backend
    if target == "memory":
        return MemoryStore(embedding_model=embedding_model)
    # 分支：auto 下 Qdrant/向量模型不可用 → 退回内存（同一探测口径）
    if target == "qdrant" or (
        target == "auto" and settings.embedding_ready and _qdrant_reachable(settings.qdrant_url)
    ):
        return QdrantStore(
            url=settings.qdrant_url,
            collection_name=settings.qdrant_case_collection,
            embedding_model=embedding_model,
        )
    print("⚠️ 案例库退回内存检索：请检查 Qdrant 端口与 EMBEDDING_BASE_URL", file=sys.stderr)
    return MemoryStore(embedding_model=embedding_model)


def _get_case_hybrid(backend: str | None, embedding_model) -> HybridRetriever:
    """按后端取（并缓存）案例混合检索器；检索单元固定为 load_cases() 全量。"""
    key = (
        f"{backend or 'auto'}|{'custom' if embedding_model is not None else 'default'}"
        f"|{settings.rerank_ready}"
    )
    if key not in _CASE_HYBRID_CACHE:
        store = get_case_store(backend=backend, embedding_model=embedding_model)
        docs = load_cases()
        store.insert(docs)  # 集合为空才灌全量（Qdrant insert 幂等跳过）
        _CASE_HYBRID_CACHE[key] = HybridRetriever(
            store,
            docs,
            pool=settings.rerank_top_pool,
            reranker=None,  # 案例库先不接 rerank，与法规库口径一致
        )
    return _CASE_HYBRID_CACHE[key]


def _dedupe_by_case(hits: list[PolicyHit], k: int) -> list[PolicyHit]:
    """同案例多单元命中只保留最优一条（口径与政策/法规库一致）。"""
    seen: set[str] = set()
    out: list[PolicyHit] = []
    for hit in hits:
        if hit.policy_ref in seen:
            continue
        seen.add(hit.policy_ref)
        out.append(hit)
        if len(out) >= k:
            break
    return out


def retrieve_cases(
    query: str,
    k: int = 3,
    backend: str | None = None,
    embedding_model=None,
    mode: str | None = None,
) -> list[PolicyHit]:
    """按问题检索案例（混合：向量 + BM25 经 RRF 融合），同案例去重。"""
    mode = mode or "hybrid"
    pool = k * 3
    hits = _get_case_hybrid(backend, embedding_model).search(query, k=pool)
    # 分支：融合结果按磁盘废止状态兜底（同政策/法规库口径）
    revoked = revoked_case_sources()
    if revoked:
        hits = [hit for hit in hits if hit.source not in revoked]
    return _dedupe_by_case(hits, k)


def retrieve_cases_many(
    queries: list[str],
    k: int = 3,
    backend: str | None = None,
    embedding_model=None,
) -> list[list[PolicyHit]]:
    """一次检索多条 query，返回值与入参同序；单条失败只让那一条返回空列表。"""
    out: list[list[PolicyHit]] = []
    for query in queries:
        try:
            out.append(retrieve_cases(query, k=k, backend=backend, embedding_model=embedding_model))
        except Exception:
            out.append([])
    return out

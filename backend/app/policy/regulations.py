"""法规库（平台化第二数据源）：data/regulations/*.md → Qdrant `contract_regulations`。

与政策库同一套基础设施：文件头元信息 + 「第X条」纵向分条 + 混合检索 + 废止过滤。
区别只在目录、集合名与编号前缀（R-xx vs P-xx）；同步/核对复用 admin 的按单元逻辑。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from backend.app.config import BASE_DIR, settings
from backend.app.policy.rag import (
    REVOKED_MARK,
    not_effective_sources,
    HybridRetriever,
    IndexDoc,
    MemoryStore,
    PolicyHit,
    QdrantStore,
    _split_doc_articles,
    _qdrant_reachable,
)

REGULATIONS_DIR = BASE_DIR / "data" / "regulations"
REG_REF_RE = re.compile(r"(R-\d+)")

# 混合检索器进程内缓存（与政策库的 _HYBRID_CACHE 分开，语料/集合不同）
_REG_HYBRID_CACHE: dict[str, HybridRetriever] = {}


def revoked_regulation_sources() -> set[str]:
    """扫法规目录，文件头标「已废止」的文件不参与检索（口径与政策库一致）。"""
    revoked: set[str] = set()
    if not REGULATIONS_DIR.is_dir():
        return revoked
    for path in REGULATIONS_DIR.glob("*.md"):
        try:
            if REVOKED_MARK in path.read_text(encoding="utf-8")[:400]:
                revoked.add(path.name)
        except OSError:
            continue
    return revoked


def not_effective_regulation_sources() -> set[str]:
    """扫法规目录，未生效（施行日期在未来）或已失效（失效日期在过去）的文件集合。

    与废止过滤同一兜底口径；案例库不适用（裁判日期是历史事实，无时效语义）。
    """
    return not_effective_sources(REGULATIONS_DIR)


def load_regulations() -> list[IndexDoc]:
    """读 data/regulations/*.md 并纵向分条；文件头标废止的文件跳过（BM25 侧）。"""
    docs: list[IndexDoc] = []
    revoked = revoked_regulation_sources()
    for path in sorted(REGULATIONS_DIR.glob("*.md")):
        match = REG_REF_RE.match(path.name)
        # 分支：文件名不带 R-编号 → 与入库口径一致地跳过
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


def get_regulation_store(backend: str | None = None, embedding_model=None) -> MemoryStore | QdrantStore:
    """法规库 store 工厂：集合名独立，后端选择口径与政策库一致。"""
    target = backend or settings.retrieval_backend
    if target == "memory":
        return MemoryStore(embedding_model=embedding_model)
    # 分支：auto 下 Qdrant/向量模型不可用 → 退回内存（与政策库同一探测口径）
    if target == "qdrant" or (
        target == "auto" and settings.embedding_ready and _qdrant_reachable(settings.qdrant_url)
    ):
        return QdrantStore(
            url=settings.qdrant_url,
            collection_name=settings.qdrant_regulation_collection,
            embedding_model=embedding_model,
        )
    print("⚠️ 法规库退回内存检索：请检查 Qdrant 端口与 EMBEDDING_BASE_URL", file=sys.stderr)
    return MemoryStore(embedding_model=embedding_model)


def _get_regulation_hybrid(backend: str | None, embedding_model) -> HybridRetriever:
    """按后端取（并缓存）法规混合检索器；检索单元固定为 load_regulations() 全量条文。"""
    key = (
        f"{backend or 'auto'}|{'custom' if embedding_model is not None else 'default'}"
        f"|{settings.rerank_ready}"
    )
    if key not in _REG_HYBRID_CACHE:
        store = get_regulation_store(backend=backend, embedding_model=embedding_model)
        docs = load_regulations()
        store.insert(docs)  # 集合为空才灌全量（Qdrant insert 幂等跳过）
        _REG_HYBRID_CACHE[key] = HybridRetriever(
            store,
            docs,
            pool=settings.rerank_top_pool,
            reranker=None,  # 法规库先不接 rerank，检索层独立演进后再挂
        )
    return _REG_HYBRID_CACHE[key]


def _dedupe_by_regulation(hits: list[PolicyHit], k: int) -> list[PolicyHit]:
    """同法规多单元命中只保留最优一条（口径与政策库 _dedupe_by_policy 一致）。"""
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


def retrieve_regulations(
    query: str,
    k: int = 3,
    backend: str | None = None,
    embedding_model=None,
    mode: str | None = None,
) -> list[PolicyHit]:
    """按问题检索法规条文（混合：向量 + BM25 经 RRF 融合），同法规去重。"""
    mode = mode or "hybrid"
    pool = k * 3
    hits = _get_regulation_hybrid(backend, embedding_model).search(query, k=pool)
    # 分支：融合结果按磁盘废止/时效状态兜底（BM25 语料是构建时快照，同政策库口径）
    excluded = revoked_regulation_sources() | not_effective_regulation_sources()
    if excluded:
        hits = [hit for hit in hits if hit.source not in excluded]
    return _dedupe_by_regulation(hits, k)


def retrieve_regulations_many(
    queries: list[str],
    k: int = 3,
    backend: str | None = None,
    embedding_model=None,
) -> list[list[PolicyHit]]:
    """一次检索多条 query，返回值与入参同序；单条失败只让那一条返回空列表。"""
    out: list[list[PolicyHit]] = []
    for query in queries:
        try:
            out.append(retrieve_regulations(query, k=k, backend=backend, embedding_model=embedding_model))
        except Exception:
            out.append([])
    return out

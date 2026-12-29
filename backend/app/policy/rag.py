"""政策库检索

两层设计: Qdrant 可达则用，否则用内存存储。
- MemoryStore:进程内余弦相似度。
- QdrantStore:qdrant-client COSINE 检索，用于正式入库检索；

数据:data/policies/*.md(P-01~P-05)。纵向分条后
每个政策文件拆成"文件头(适用范围) + 各 第X条"多个检索单元——检索粒度从
"整份政策"细化到"具体条文"，引用编号仍 policy_ref=P-0X(评测/报告定位词不变)。
"""

from __future__ import annotations

import hashlib
import math
import re
import socket
import sys
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

from backend.app.config import BASE_DIR, settings
from backend.app.llm import get_embedding_model, get_reranker

POLICY_DIR = BASE_DIR / "data" / "policies"

# 文件头状态行（时效过滤）：文件头写「状态：已废止」的整份文件不再参与检索召回。
# 事实源是磁盘文件头，检索时动态排除——不靠同步把历史点刷状态，增量同步只重写
# 变化单元，按点刷状态会漏掉没被重写的历史行（易错点）。
REVOKED_MARK = "状态：已废止"
ACTIVE_MARK = "状态：现行有效"

# 政策文件内条文头：行首"## 第X条 …"（标题行即条文边界，拆条时作单元标题保留）
_ARTICLE_RE = re.compile(r"(?m)^##\s*(第[一二三四五六七八九十百\d]+条.*)$")


@dataclass
class IndexDoc:
    """一条待入库的政策片段：正文 + 来源 + 政策编号。"""

    text: str  # 政策正文（含条文与判定要点）
    source: str  # 来源文件名（如 P-01_预付款比例.md）
    policy_ref: str  # 政策编号（如 P-01），检索结果的引用依据


@dataclass
class PolicyHit:
    """一次检索命中：政策编号 + 正文 + 相似度分。"""

    policy_ref: str
    source: str
    text: str
    score: float  # 余弦相似度（0~1，越高越相关）


def unit_id(source: str, text: str) -> str:
    """检索单元的业务主键：文件名 + 正文的内容哈希（同内容同主键）。

    内容不变主键就不变，写入天然幂等（重复灌同一批只会覆盖同一行）；内容变了主键变，
    旧行由"消失单元清理"删除。比 `P-01#第二条` 这类可读键稳：条号会随条文增删整体漂移。
    """
    joined = f"{source}\x00{text.strip()}".encode("utf-8")
    return hashlib.sha256(joined).hexdigest()[:32]


def _split_doc_articles(
    full_text: str, source: str, policy_ref: str
) -> list[IndexDoc]:
    """把一份政策全文拆成检索单元：文件头一条 + 每个「第X条」一条。

    整文件入库只能命中整份政策，分条后查询能落到具体条文（"预付款上限"命中第二条、
    "无需预付情形"命中第三条）；文件头单列一条，保证适用范围类判定仍可召回。
    正文没有条文结构时整文件一条。
    """
    matches = list(_ARTICLE_RE.finditer(full_text))
    # 这种情况是：无条文结构 → 整文件单条（兼容历史/异常文件）
    if not matches:
        return [IndexDoc(text=full_text.strip(), source=source, policy_ref=policy_ref)]
    docs: list[IndexDoc] = []
    # 第一个条文前的文件头（标题/编号/版本/归口/适用范围）独立成检索单元
    header = full_text[: matches[0].start()].strip()
    if header:
        docs.append(IndexDoc(text=header, source=source, policy_ref=policy_ref))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
        article = full_text[m.start() : end].strip()
        if article:
            docs.append(IndexDoc(text=article, source=source, policy_ref=policy_ref))
    return docs


def load_policies() -> list[IndexDoc]:
    """读 data/policies/*.md 并纵向分条为待入库条目; 编号从文件名前缀解析(P-0X)。

    文件头标「状态：已废止」的文件跳过：BM25 侧与自动灌库都不收废止文件，
    库里已灌过的历史点由 Qdrant/Memory 检索侧的时效过滤兜底排除。
    """
    docs: list[IndexDoc] = []
    revoked = revoked_sources()
    for path in sorted(POLICY_DIR.glob("*.md")):
        match = re.match(r"(P-\d+)", path.name)
        # 分支：文件名不带 P-编号 → 跳过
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


# 整份政策全文缓存：同一文件被多条命中时只读一次盘
_FULL_TEXT_CACHE: dict[str, str] = {}


def load_policy_full(source: str) -> str:
    """按 source 文件名取某政策的整份全文（报告"查看完整条文"展开用）。

    分条后检索命中是"具体条文"（IndexDoc.text），但报告仍应能展开整份政策；
    source 即入库时的文件名（如 P-01_预付款比例.md），文件不存在返回空串。
    """
    if source in _FULL_TEXT_CACHE:
        return _FULL_TEXT_CACHE[source]
    path = POLICY_DIR / Path(source).name
    try:
        text = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except OSError:
        text = ""
    _FULL_TEXT_CACHE[source] = text
    return text


def revoked_sources() -> set[str]:
    """扫政策目录，返回文件头标了「已废止」的文件名集合（检索召回排除用）。"""
    revoked: set[str] = set()
    if not POLICY_DIR.is_dir():
        return revoked
    for path in POLICY_DIR.glob("*.md"):
        try:
            if REVOKED_MARK in path.read_text(encoding="utf-8")[:400]:
                revoked.add(path.name)
        except OSError:
            continue
    return revoked


_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")


def _parse_temporal_date(header: str, key: str) -> date | None:
    """从文件头取一项日期（生效日期/施行日期/失效日期），解析失败返回 None。

    兼容「生效日期」「施行日期」两种写法（法规用施行日期，政策用生效日期），
    格式兼容 2021-01-01 / 2021.1.1。
    """
    from backend.app.policy.corpus import _meta

    value = _meta(header, key)
    m = _DATE_RE.search(value)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def not_effective_sources(directory: Path) -> set[str]:
    """扫语料目录，返回当前不具时效效力的文件名集合（检索召回排除用）。

    判定：文件头「生效日期/施行日期」晚于今天 → 尚未生效；「失效日期」早于今天 →
    已失效。两者都不写 → 视为现行（只靠状态行兜底，与废止过滤同一口径）。
    案例（裁判日期）是历史事实，调用方不应把案例目录传进来。
    """
    today = date.today()
    excluded: set[str] = set()
    if not directory.is_dir():
        return excluded
    for path in sorted(directory.glob("*.md")):
        try:
            header = path.read_text(encoding="utf-8")[:400]
        except OSError:
            continue
        effective = _parse_temporal_date(header, "生效日期")
        if effective is None:
            effective = _parse_temporal_date(header, "施行日期")
        expiry = _parse_temporal_date(header, "失效日期")
        # 分支：生效日期在未来 → 尚未生效，不参与当前检索
        if effective is not None and effective > today:
            excluded.add(path.name)
            continue
        # 分支：失效日期在过去 → 已失效，不参与当前检索
        if expiry is not None and expiry < today:
            excluded.add(path.name)
    return excluded


class MemoryStore:
    """进程内向量检索：文本 → 向量后存内存，查询按余弦相似度取 top-k。"""

    def __init__(self, embedding_model=None):
        # embedding_model 可注入，默认用本地向量模型
        self._embedding = embedding_model or get_embedding_model()
        self._docs: list[IndexDoc] = []  # 正文与元数据（与向量一一对应）
        self._vectors: list[list[float]] = []  # 已归一化向量

    @property
    def docs(self) -> list[IndexDoc]:
        """已入库条目"""
        return list(self._docs)

    @property
    def doc_count(self) -> int:
        """已入库条数。"""
        return len(self._docs)

    def insert(self, docs: list[IndexDoc]) -> None:
        """启动路径的入库：内存库无条件写入（与 add_docs 同义）。"""
        self.add_docs(docs)

    def add_docs(self, docs: list[IndexDoc]) -> int:
        """按业务键写入（同主键覆盖旧行），返回写入条数；文本为空的行跳过。"""
        rows = [d for d in docs if d.text.strip()]
        # 先按 unit_id 去掉旧行：与 Qdrant 的 upsert 同语义，重复写入不会累积
        keys = {unit_id(d.source, d.text) for d in rows}
        if keys:
            kept = [
                (doc, vec)
                for doc, vec in zip(self._docs, self._vectors)
                if unit_id(doc.source, doc.text) not in keys
            ]
            self._docs = [doc for doc, _ in kept]
            self._vectors = [vec for _, vec in kept]
        vectors = self._embedding.embed_documents([d.text for d in rows])
        for doc, vec in zip(rows, vectors):
            self._docs.append(doc)
            #入库时归一化向量   
            self._vectors.append(_normalize(vec))
        return len(rows)

    def delete_units(self, keys: list[str]) -> int:
        """按业务键删除指定单元，返回删除条数（同步"消失的单元"用）。"""
        targets = set(keys)
        kept = [
            (doc, vec)
            for doc, vec in zip(self._docs, self._vectors)
            if unit_id(doc.source, doc.text) not in targets
        ]
        removed = len(self._docs) - len(kept)
        self._docs = [doc for doc, _ in kept]
        self._vectors = [vec for _, vec in kept]
        return removed

    def delete_source(self, source: str) -> int:
        """删除某个来源文件的全部单元，返回删除条数。

        正文与向量按下标一一对应，过滤时必须同步过滤，否则后续检索会串行取错向量。
        """
        kept = [(doc, vec) for doc, vec in zip(self._docs, self._vectors) if doc.source != source]
        removed = len(self._docs) - len(kept)
        self._docs = [doc for doc, _ in kept]
        self._vectors = [vec for _, vec in kept]
        return removed

    def iter_rows(self) -> list[dict]:
        """只读回读全部入库单元，供"文件 ↔ 索引"一致性核对。"""
        return [
            {
                "unit_id": unit_id(doc.source, doc.text),
                "text": doc.text,
                "source": doc.source,
                "policy_ref": doc.policy_ref,
            }
            for doc in self._docs
        ]

    def similarity_search(self, query: str, k: int = 2) -> list[PolicyHit]:
        """把 query 向量化，与库内全部向量算余弦相似度取前 k。"""
        q = _normalize(self._embedding.embed_query(query)) #query 归一化
        revoked = revoked_sources()
        scored = [
            (doc, _cosine(q, vec)) # 计算余弦相似度
            for doc, vec in zip(self._docs, self._vectors)
            if doc.source not in revoked  # 时效过滤：文件头标废止的整份不召回
        ]
        scored.sort(key=lambda item: item[1], reverse=True) # 按相似度降序排序
        # 取top-k
        return [
            PolicyHit(policy_ref=doc.policy_ref, source=doc.source, text=doc.text, score=score)
            for doc, score in scored[:k]
        ]

    def similarity_search_many(self, queries: list[str], k: int = 2) -> list[list[PolicyHit]]:
        """多条 query 批量检索：向量一次批量算好，再各自取 top-k。

        返回值与入参同序。逐条查各自要一次向量化往返，报告里往往有五六条引用，
        合并成一次请求能把这部分从"每条一次"压到"一批一次"。
        """
        if not queries:
            return []
        revoked = revoked_sources()
        vectors = [_normalize(vec) for vec in self._embedding.embed_documents(list(queries))]
        out: list[list[PolicyHit]] = []
        for q in vectors:
            scored = [
                (doc, _cosine(q, vec))
                for doc, vec in zip(self._docs, self._vectors)
                if doc.source not in revoked  # 时效过滤同单条路径
            ]
            scored.sort(key=lambda item: item[1], reverse=True)
            out.append(
                [
                    PolicyHit(policy_ref=doc.policy_ref, source=doc.source, text=doc.text, score=score)
                    for doc, score in scored[:k]
                ]
            )
        return out


class QdrantStore:
    """Qdrant 政策库封装：unit_id 作为业务主键，COSINE 向量检索。"""

    def __init__(
        self,
        url: str = "",
        collection_name: str = "",
        embedding_model=None,
        client=None,
    ):
        from qdrant_client import QdrantClient

        self.url = url or settings.qdrant_url
        self.collection_name = collection_name or settings.qdrant_collection
        self._embedding = embedding_model or get_embedding_model()
        self.client = client or QdrantClient(
            url=self.url,
            api_key=settings.qdrant_api_key or None,
            timeout=10,
        )

    def _probe_dim(self) -> int:
        """用一句话向量化探测维度，避免配置和真实模型维度不一致。"""
        return len(self._embedding.embed_query("测试"))

    def _ensure_collection(self) -> None:
        """集合不存在时创建；已存在时保留原数据，避免误删线上索引。"""
        from qdrant_client.models import Distance, VectorParams

        if self.client.collection_exists(self.collection_name):
            return
        self.client.create_collection(
            collection_name=self.collection_name,
            vectors_config=VectorParams(size=self._probe_dim(), distance=Distance.COSINE),
        )

    @staticmethod
    def _point_id(key: str) -> str:
        """unit_id 是 32 位十六进制，可直接转成 Qdrant 支持的 UUID 字符串。"""
        return str(uuid.UUID(key))

    @staticmethod
    def _payload_filter(field: str, values: list[str]):
        from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

        # 多值是"命中任意一个"的 OR 语义：多个值放 must 会拼成 AND（多值永假，
        # 按单元批量删除曾经因此一直删不掉，索引只增不减）
        match = (
            MatchValue(value=values[0])
            if len(values) == 1
            else MatchAny(any=list(values))
        )
        return Filter(must=[FieldCondition(key=field, match=match)])

    @staticmethod
    def _revoked_filter():
        """时效过滤：排除磁盘上标了「已废止」的整份文件（source 为业务键）。"""
        from qdrant_client.models import FieldCondition, Filter, MatchAny

        revoked = sorted(revoked_sources())
        if not revoked:
            return None
        return Filter(must_not=[FieldCondition(key="source", match=MatchAny(any=revoked))])

    @property
    def doc_count(self) -> int:
        return int(self.client.count(self.collection_name, exact=True).count)

    def insert(self, docs: list[IndexDoc]) -> None:
        """启动路径的入库：upsert 幂等；集合为空才自动灌全量。"""
        self._ensure_collection()
        if self.doc_count > 0:
            print(f"{self.collection_name} 已有 {self.doc_count} 条，跳过导入", file=sys.stderr)
            return
        self.add_docs(docs)

    def add_docs(self, docs: list[IndexDoc]) -> int:
        """按业务键 upsert，返回写入条数；元数据保留供语料核对使用。"""
        from qdrant_client.models import PointStruct

        self._ensure_collection()
        rows = [doc for doc in docs if doc.text.strip()]
        if not rows:
            return 0
        meta = _doc_meta()
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        vectors = self._embedding.embed_documents([doc.text for doc in rows])
        points = []
        for doc, vector in zip(rows, vectors):
            key = unit_id(doc.source, doc.text)
            points.append(
                PointStruct(
                    id=self._point_id(key),
                    vector=vector,
                    payload={
                        "unit_id": key,
                        "text": doc.text,
                        "source": doc.source,
                        "policy_ref": doc.policy_ref,
                        "sha256": _sha256_text(doc.text),
                        "doc_sha256": meta.get(doc.source, {}).get("sha256", ""),
                        "version": meta.get(doc.source, {}).get("version", ""),
                        "effective_date": meta.get(doc.source, {}).get("effective_date", ""),
                        "updated_at": stamp,
                    },
                )
            )
        self.client.upsert(collection_name=self.collection_name, points=points, wait=True)
        return len(points)

    def delete_units(self, keys: list[str]) -> int:
        """按 unit_id 精确删除，返回删除条数。"""
        from qdrant_client.models import FilterSelector

        if not keys:
            return 0
        before = self.client.count(
            collection_name=self.collection_name,
            count_filter=self._payload_filter("unit_id", keys),
            exact=True,
        ).count
        selector = FilterSelector(filter=self._payload_filter("unit_id", keys))
        result = self.client.delete(
            collection_name=self.collection_name,
            points_selector=selector,
        )
        return int(before or 0)

    def delete_source(self, source: str) -> int:
        """按来源文件名删除该文件全部单元，返回删除条数。"""
        from qdrant_client.models import FilterSelector

        selector = FilterSelector(filter=self._payload_filter("source", [source]))
        result = self.client.delete(
            collection_name=self.collection_name,
            points_selector=selector,
        )
        return int(getattr(result, "deleted_count", 0) or 0)

    def iter_rows(self, batch_size: int = 200) -> list[dict]:
        """scroll 回读全部 payload，供文件与索引一致性核对。"""
        # 分支：集合不存在（首次同步）时没有可回读的行，直接当空库处理
        if not self.client.collection_exists(self.collection_name):
            return []
        rows: list[dict] = []
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection_name,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            rows.extend(point.payload for point in points)
            if offset is None:
                break
        return rows

    def similarity_search(self, query: str, k: int = 2) -> list[PolicyHit]:
        """query 向量化后在 Qdrant 检索 top-k。"""
        response = self.client.query_points(
            collection_name=self.collection_name,
            query=self._embedding.embed_query(query),
            limit=k,
            with_payload=True,
            query_filter=self._revoked_filter(),
        )
        return self._hits(response.points)

    def similarity_search_many(self, queries: list[str], k: int = 2) -> list[list[PolicyHit]]:
        """embedding 批量化一次，Qdrant 查询逐条发起，保持入参同序。"""
        vectors = self._embedding.embed_documents(list(queries))
        return [
            self._hits(
                self.client.query_points(
                    collection_name=self.collection_name,
                    query=vector,
                    limit=k,
                    with_payload=True,
                    query_filter=self._revoked_filter(),
                ).points
            )
            for vector in vectors
        ]

    @staticmethod
    def _hits(points) -> list[PolicyHit]:
        return [
            PolicyHit(
                policy_ref=point.payload.get("policy_ref", ""),
                source=point.payload.get("source", ""),
                text=point.payload.get("text", ""),
                score=float(point.score),
            )
            for point in points
        ]


def _tokenize(text: str) -> list[str]:
    """中文分词（jieba）→ BM25 词元：丢弃空白，统一小写。

    jieba 首次导入会构建词典缓存（约 0.6s）且带 SyntaxWarning，故惰性导入并静音。
    易错点：中文单字虚词（的/了/和…）几乎每篇都有，不过滤会让"无关查询"也拿到
    非零 BM25 分并挤进 RRF 候选池，故按停用词表剔除。
    """
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        import jieba

    return [
        tok.strip().lower()
        for tok in jieba.lcut(text or "")
        if tok.strip() and tok.strip() not in _BM25_STOPWORDS
    ]


# BM25 停用词：中文虚词/标点类单字（保留"不得/超过"这类有判定意义的词）
_BM25_STOPWORDS = {
    "的", "了", "和", "与", "或", "等", "是", "在", "为", "及", "以", "对", "就",
    "也", "都", "而", "并", "着", "被", "把", "之", "其", "该", "本", "上", "下",
    "，", "。", "、", "；", "：", "（", "）", "%", "％",
}


class BM25Index:
    """政策条文的 BM25 索引（与向量库共用同一批 IndexDoc，检索单元一致）。"""

    def __init__(self, docs: list[IndexDoc]):
        from rank_bm25 import BM25Okapi  # 惰性导入：只有走混合检索才需要

        self.docs = [d for d in docs if d.text.strip()]
        self._bm25 = BM25Okapi([_tokenize(d.text) for d in self.docs]) if self.docs else None

    def search(self, query: str, k: int = 10) -> list[PolicyHit]:
        """BM25 检索：按词元重叠打分排序，取前 k（无索引时返回空）。"""
        if self._bm25 is None:
            return []
        scores = self._bm25.get_scores(_tokenize(query))
        order = sorted(range(len(self.docs)), key=lambda i: scores[i], reverse=True)
        return [
            PolicyHit(
                policy_ref=self.docs[i].policy_ref,
                source=self.docs[i].source,
                text=self.docs[i].text,
                score=float(scores[i]),
            )
            for i in order[:k]
            # 这种情况是：0 分（无任何词元重叠）→ 不进入候选，避免污染 RRF 融合
            if scores[i] > 0
        ]


def rrf_fuse(hit_lists: list[list[PolicyHit]], k: int = 60, top_k: int = 3) -> list[PolicyHit]:
    """RRF（Reciprocal Rank Fusion）融合多路检索结果。

    公式：score(d) = Σ 1/(k + rank_i(d))；k 默认 60（业界常用，弱化头部单路主导）。
    同一检索单元（source+text）在多路命中只累加分数一次每路；返回 top_k，
    score 写 RRF 分（越大越靠前；与余弦分不同量纲，仅用于排序）。
    """
    fused: dict[tuple[str, str], float] = {}
    meta: dict[tuple[str, str], PolicyHit] = {}
    for hits in hit_lists:
        for rank, hit in enumerate(hits, start=1):
            key = (hit.source, hit.text)
            fused[key] = fused.get(key, 0.0) + 1.0 / (k + rank)
            meta.setdefault(key, hit)
    order = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)
    return [
        PolicyHit(
            policy_ref=meta[key].policy_ref,
            source=meta[key].source,
            text=meta[key].text,
            score=round(score, 6),
        )
        for key, score in order[:top_k]
    ]


class HybridRetriever:
    """混合检索：向量 + BM25 经 RRF，配置本地 rerank 后再精排。"""

    def __init__(
        self,
        store,
        docs: list[IndexDoc],
        pool: int = 10,
        rrf_k: int = 60,
        reranker=None,
    ):
        self.store = store  # MemoryStore / QdrantStore（提供 similarity_search）
        self.bm25 = BM25Index(docs)
        self.pool = pool  # 每路召回条数（融合前候选池）
        self.rrf_k = rrf_k
        self.reranker = reranker

    def search(self, query: str, k: int = 3) -> list[PolicyHit]:
        """两路召回（各 pool 条）→ RRF 融合 → 可选 rerank → 前 k。"""
        vector_hits = self.store.similarity_search(query, k=self.pool)
        bm25_hits = self.bm25.search(query, k=self.pool)
        return self._rerank(
            query,
            self._drop_not_effective(
                self._drop_revoked(rrf_fuse([vector_hits, bm25_hits], k=self.rrf_k, top_k=self.pool))
            ),
            k,
        )

    def search_many(self, queries: list[str], k: int = 3) -> list[list[PolicyHit]]:
        """多条 query 的混合检索：向量一路批量召回，BM25 是本地计算逐条做，再各自 RRF。

        返回值与入参同序。融合口径与单条 search 完全一致，只是省掉重复的向量化往返。
        """
        if not queries:
            return []
        vector_lists = self.store.similarity_search_many(list(queries), k=self.pool)
        return [
            self._rerank(
                query,
                self._drop_revoked(
                    rrf_fuse([vectors, self.bm25.search(query, k=self.pool)], k=self.rrf_k, top_k=self.pool)
                ),
                k,
            )
            for query, vectors in zip(queries, vector_lists)
        ]

    @staticmethod
    def _drop_revoked(hits: list[PolicyHit]) -> list[PolicyHit]:
        """融合结果按磁盘废止状态兜底过滤：BM25 语料是构建时快照，运行期标废止
        的文件仍会留在索引里被召回，必须在融合结果上再按当前磁盘状态排除一次。"""
        revoked = revoked_sources()
        if not revoked:
            return hits
        return [hit for hit in hits if hit.source not in revoked]

    @staticmethod
    def _drop_not_effective(hits: list[PolicyHit]) -> list[PolicyHit]:
        """融合结果按时效兜底过滤：未生效（生效日期在未来）或已失效（失效日期
        在过去）的文件不作为当前审查依据。语料快照问题与废止过滤相同。"""
        excluded = not_effective_sources(POLICY_DIR)
        if not excluded:
            return hits
        return [hit for hit in hits if hit.source not in excluded]

    def _rerank(self, query: str, hits: list[PolicyHit], k: int) -> list[PolicyHit]:
        """rerank 失败时保留 RRF 排序，不让精排抖动阻断检索。"""
        candidates = hits[:k]
        if not self.reranker or len(candidates) <= 1:
            return candidates
        try:
            ranked = self.reranker.rank(query, [hit.text for hit in candidates], top_n=k)
            ordered = [candidates[index] for index, _ in ranked]
            seen = set(range(len(candidates)))
            ordered += [candidates[index] for index in sorted(seen - {index for index, _ in ranked})]
            return ordered[:k]
        except Exception:
            return candidates


# 混合检索器进程内缓存：向量库与 BM25 索引构建成本高，避免每次查询重灌
_HYBRID_CACHE: dict[str, HybridRetriever] = {}


def _get_hybrid(backend: str | None, embedding_model) -> HybridRetriever:
    """按后端取（并缓存）混合检索器；检索单元固定为 load_policies() 的全量条文。"""
    # 缓存键带上"是否注入自定义 embedding"，避免测试假向量与真实向量互相污染
    key = (
        f"{backend or 'auto'}|{'custom' if embedding_model is not None else 'default'}"
        f"|{settings.rerank_ready}"
    )
    if key not in _HYBRID_CACHE:
        store = get_store(backend=backend, embedding_model=embedding_model)
        docs = load_policies()
        if isinstance(store, MemoryStore) and store.doc_count == 0:
            store.insert(docs)
        elif isinstance(store, QdrantStore):
            store.insert(docs)
        _HYBRID_CACHE[key] = HybridRetriever(
            store,
            docs,
            pool=settings.rerank_top_pool,
            reranker=get_reranker(),
        )
    return _HYBRID_CACHE[key]


# ---- 向量工具（纯函数）----


def _sha256_text(text: str) -> str:
    """单元正文哈希（与核对口径一致：去首尾空白后算 utf-8 字节的 sha256）。"""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _doc_meta() -> dict[str, dict]:
    """磁盘语料台账：来源文件名 → {sha256, version, effective_date}。

    延迟导入 policy.corpus（它反过来要 import 本模块，模块级导入会成环）；拿不到就写空值，
    写入本身不受影响——标量字段只是让核对与将来的按日期检索少读正文。
    """
    try:
        from backend.app.policy.corpus import policy_documents

        return {doc["source"]: doc for doc in policy_documents()}
    except Exception:  # noqa: BLE001  台账缺失不该阻断入库
        return {}


def _normalize(vec: list[float]) -> list[float]:
    """向量归一化：让点积=余弦相似度"""
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    """两个已归一化向量的余弦相似度（点积）。"""
    return sum(x * y for x, y in zip(a, b))


def _qdrant_reachable(url: str, timeout: float = 2.0) -> bool:
    """快速探测 Qdrant HTTP 端口可达性(socket 级，不触发客户端长超时)。

    分支依据:uri 形如 http://host:port; 解析失败或连不上都按不可达处理。
    """
    parsed = urlparse(url)
    host, port = parsed.hostname, parsed.port or 6333
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_store(backend: str | None = None, embedding_model=None) -> MemoryStore | QdrantStore:
    """store 工厂: 按配置选实现, Qdrant 不可达自动退回内存。

    backend 取值:memory / qdrant / auto(默认读 .env RETRIEVAL_BACKEND)。
    """
    backend = backend or settings.retrieval_backend
    # 分支：显式 memory → 直接用内存，不探测外部依赖
    if backend == "memory":
        return MemoryStore(embedding_model=embedding_model)
    # 分支：qdrant 或 auto 且端口和向量模型都可用 → 用真库
    if backend == "qdrant" or (
        backend == "auto"
        and settings.embedding_ready
        and _qdrant_reachable(settings.qdrant_url)
    ):
        return QdrantStore(url=settings.qdrant_url, embedding_model=embedding_model)
    # 分支：auto 但 Qdrant 不可达 → 退回内存
    print(
        "⚠️ Qdrant 未启用：请检查 Qdrant 端口、EMBEDDING_BASE_URL 和 EMBEDDING_MODEL，退回内存检索",
        file=sys.stderr,
    )
    return MemoryStore(embedding_model=embedding_model)


def index_policies(store: MemoryStore | QdrantStore | None = None) -> MemoryStore | QdrantStore:
    """把 data/policies 全部入库（幂等：库里已有数据则跳过）。"""
    store = store or get_store()
    store.insert(load_policies())
    return store


def retrieve_policies(
    query: str,
    k: int = 2,
    backend: str | None = None,
    embedding_model=None,
    mode: str | None = None,
) -> list[PolicyHit]:
    """按问题检索政策条目，返回带 policy_ref 的命中（供 rules/LLM 引用）。

    mode：hybrid=向量+BM25 经 RRF 融合（默认，读 settings.retrieval_mode）/
    vector=仅向量（回退与对比用）。
    """
    mode = mode or settings.retrieval_mode
    # 检索池比请求大 3 倍：同份政策多单元命中只留最优一条后仍够 k 条
    pool = k * 3
    # 分支：混合检索 → 复用进程内缓存的检索器（向量库+BM25 索引只建一次）
    if mode == "hybrid":
        return _dedupe_by_policy(_get_hybrid(backend, embedding_model).search(query, k=pool), k)
    # 分支：纯向量（历史行为，保留作对比基线）
    store = get_store(backend=backend, embedding_model=embedding_model)
    # 分支：内存库为空 → 先灌政策再检索；Qdrant 的 insert 自带幂等跳过
    if isinstance(store, MemoryStore) and store.doc_count == 0:
        store.insert(load_policies())
    elif isinstance(store, QdrantStore):
        store.insert(load_policies())
    return _dedupe_by_policy(store.similarity_search(query, k=pool), k)


def _dedupe_by_policy(hits: list[PolicyHit], k: int) -> list[PolicyHit]:
    """同政策多单元命中只保留最优一条：报告引用的是"哪份政策"而非哪个单元，
    同份政策占满 top-k 会把相关政策挤出结果（实测"预付款保函"查 P-08 被
    P-01 三个单元占满 top3）。条文细节由报告"查看完整条文"按 source 展开兜底。"""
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


def retrieve_policies_many(
    queries: list[str],
    k: int = 2,
    backend: str | None = None,
    embedding_model=None,
    mode: str | None = None,
) -> list[list[PolicyHit]]:
    """一次检索多条 query，返回值与入参同序（每条命中的口径与 retrieve_policies 一致）。

    逐条检索时每条都要一次向量化往返；报告里常有五六条引用，合并成一次批量请求
    能把这段从"每条一次"压到"一批一次"。批量整批失败（如接口限流）时退回逐条，
    单条失败只让那一条返回空列表——保持"检索不可用不阻断审查"的语义。
    """
    queries = list(queries)
    if not queries:
        return []
    mode = mode or settings.retrieval_mode
    if mode == "hybrid":
        try:
            return [
                _dedupe_by_policy(hits, k)
                for hits in _get_hybrid(backend, embedding_model).search_many(queries, k=k * 3)
            ]
        except Exception:  # 批量失败不连坐：退回逐条，让能查到的照常返回
            pass
    out: list[list[PolicyHit]] = []
    for query in queries:
        try:
            out.append(retrieve_policies(query, k=k, backend=backend, embedding_model=embedding_model, mode=mode))
        except Exception:
            out.append([])
    return out

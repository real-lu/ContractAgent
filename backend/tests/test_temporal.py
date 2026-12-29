"""时效过滤离线测试：未生效/已失效文件不参与检索，案例不受影响。全离线不调 LLM。"""

from __future__ import annotations

from datetime import date, timedelta

from backend.app.policy import regulations as regs
from backend.app.policy import rag as pr


import pytest


@pytest.fixture(autouse=True)
def _no_local_reranker(monkeypatch):
    """沙箱内加载本地 rerank 模型会触发 torch/Xbyak JIT 崩溃（环境问题，非代码缺陷）。

    时效过滤发生在 rerank 精排之前，隔离 reranker 不影响被测路径。
    """
    monkeypatch.setattr(pr, "get_reranker", lambda: None)


class FakeEmbeddings:
    """确定性假向量：按字符桶累加。"""

    def _vec(self, text: str) -> list[float]:
        vec = [0.0] * 64
        for ch in text:
            vec[ord(ch) % 64] += 1.0
        return vec

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def _write(path, header_status: str, effective: str, expiry: str = "") -> None:
    parts = [f"# 测试\n\n状态：{header_status}"]
    if effective:
        parts.append(f"生效日期：{effective}")
    if expiry:
        parts.append(f"失效日期：{expiry}")
    parts.append("\n## 第一条 预付款\n预付款上限内容")
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")


def test_future_effective_policy_filtered(monkeypatch, tmp_path) -> None:
    """生效日期在未来的政策不参与检索；现行政策保留。"""
    today = date.today().isoformat()
    future = (date.today() + timedelta(days=30)).isoformat()
    _write(tmp_path / "P-01_现行.md", "现行有效", today)
    _write(tmp_path / "P-02_未生效.md", "现行有效", future)
    monkeypatch.setattr(pr, "POLICY_DIR", tmp_path)
    monkeypatch.setattr(pr, "_HYBRID_CACHE", {})
    hits = pr.retrieve_policies("预付款上限", k=3, backend="memory", embedding_model=FakeEmbeddings())
    sources = {h.source for h in hits}
    assert "P-01_现行.md" in sources
    assert "P-02_未生效.md" not in sources


def test_expired_policy_filtered(monkeypatch, tmp_path) -> None:
    """失效日期已过的政策不参与检索。"""
    today = date.today().isoformat()
    past = (date.today() - timedelta(days=1)).isoformat()
    _write(tmp_path / "P-01_失效.md", "现行有效", "2020-01-01", past)
    _write(tmp_path / "P-02_现行.md", "现行有效", today)
    monkeypatch.setattr(pr, "POLICY_DIR", tmp_path)
    monkeypatch.setattr(pr, "_HYBRID_CACHE", {})
    hits = pr.retrieve_policies("预付款上限", k=3, backend="memory", embedding_model=FakeEmbeddings())
    sources = {h.source for h in hits}
    assert "P-01_失效.md" not in sources
    assert "P-02_现行.md" in sources


def test_effective_today_is_active(monkeypatch, tmp_path) -> None:
    """生效日期=今天 → 今天已生效，参与检索（边界：不误杀当日生效文件）。"""
    today = date.today().isoformat()
    _write(tmp_path / "P-01_今日生效.md", "现行有效", today)
    monkeypatch.setattr(pr, "POLICY_DIR", tmp_path)
    monkeypatch.setattr(pr, "_HYBRID_CACHE", {})
    hits = pr.retrieve_policies("预付款上限", k=3, backend="memory", embedding_model=FakeEmbeddings())
    assert {h.source for h in hits} == {"P-01_今日生效.md"}


def test_no_dates_means_active(monkeypatch, tmp_path) -> None:
    """不写日期只写状态 → 视为现行，参与检索（与废止过滤同一兜底口径）。"""
    _write(tmp_path / "P-01_无日期.md", "现行有效", "")
    monkeypatch.setattr(pr, "POLICY_DIR", tmp_path)
    monkeypatch.setattr(pr, "_HYBRID_CACHE", {})
    hits = pr.retrieve_policies("预付款上限", k=3, backend="memory", embedding_model=FakeEmbeddings())
    assert len(hits) == 1


def test_future_regulation_filtered(monkeypatch, tmp_path) -> None:
    """施行日期在未来的法规不参与检索（法规文件头用施行日期字段）。"""
    today = date.today().isoformat()
    future = (date.today() + timedelta(days=30)).isoformat()
    (tmp_path / "R-01_现行法规.md").write_text(
        f"# 法规\n\n法规编号：R-01　　施行日期：{today}　　状态：现行有效\n\n## 第五百八十五条 违约金\n违约金内容",
        encoding="utf-8",
    )
    (tmp_path / "R-02_未生效法规.md").write_text(
        f"# 法规\n\n法规编号：R-02　　施行日期：{future}　　状态：现行有效\n\n## 第一条 未来条文\n未来内容",
        encoding="utf-8",
    )
    monkeypatch.setattr(regs, "REGULATIONS_DIR", tmp_path)
    monkeypatch.setattr(regs, "_REG_HYBRID_CACHE", {})
    hits = regs.retrieve_regulations("违约金", k=3, backend="memory", embedding_model=FakeEmbeddings())
    sources = {h.source for h in hits}
    assert "R-01_现行法规.md" in sources
    assert "R-02_未生效法规.md" not in sources


def test_real_corpus_not_excluded() -> None:
    """真实语料全部现行：政策与法规的时效排除集合都为空（当前不误杀）。"""
    from pathlib import Path

    base = Path("data")
    assert pr.not_effective_sources(base / "policies") == set()
    assert pr.not_effective_sources(base / "regulations") == set()

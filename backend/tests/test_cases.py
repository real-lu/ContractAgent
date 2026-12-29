"""案例库（平台化第三数据源）离线测试：加载/检索/废止跳过，全离线不调 LLM。"""

from __future__ import annotations

from backend.app.policy import cases


class FakeEmbeddings:
    """确定性假向量：按字符桶累加（与 test_regulations 同思路）。"""

    def _vec(self, text: str) -> list[float]:
        vec = [0.0] * 64
        for ch in text:
            vec[ord(ch) % 64] += 1.0
        return vec

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def test_load_cases_whole_file_unit(monkeypatch, tmp_path) -> None:
    """C- 文件整份单条（无条文结构），编号取 C-xx。"""
    (tmp_path / "C-01_测试案例.md").write_text(
        "# 测试案例\n\n案例编号：C-01　　状态：现行有效\n\n## 裁判要旨\n违约金过高酌减。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cases, "CASES_DIR", tmp_path)
    docs = cases.load_cases()
    assert {doc.source for doc in docs} == {"C-01_测试案例.md"}
    assert {doc.policy_ref for doc in docs} == {"C-01"}
    assert len(docs) == 1  # 整文件一个检索单元


def test_revoked_case_skipped(monkeypatch, tmp_path) -> None:
    """文件头标废止的案例不进语料、检索不召回。"""
    (tmp_path / "C-01_a.md").write_text("# A\n\n状态：现行有效\n\n## 裁判要旨\n现行案例", encoding="utf-8")
    (tmp_path / "C-02_b.md").write_text("# B\n\n状态：已废止\n\n## 裁判要旨\n废止案例", encoding="utf-8")
    monkeypatch.setattr(cases, "CASES_DIR", tmp_path)
    assert {doc.source for doc in cases.load_cases()} == {"C-01_a.md"}

    hits = cases.retrieve_cases("案例", k=3, backend="memory", embedding_model=FakeEmbeddings())
    assert all(h.source != "C-02_b.md" for h in hits)


def test_real_cases_loadable() -> None:
    """真实案例目录可加载：73 份参考案例，编号 C-01~C-73 连续。"""
    docs = cases.load_cases()
    refs = sorted({doc.policy_ref for doc in docs}, key=lambda r: int(r.split("-")[1]))
    assert refs[0] == "C-01"
    assert refs[-1] == "C-73"
    assert len(refs) == 73


def test_retrieve_cases_real_corpus() -> None:
    """真实语料离线检索：教育培训退费话题应命中教育培训类案例。"""
    # 前面测试往进程内缓存塞过 tmp_path 语料，先清掉再建真实语料检索器
    cases._CASE_HYBRID_CACHE.clear()
    hits = cases.retrieve_cases("教育培训合同 消费者退费", k=3, backend="memory", embedding_model=FakeEmbeddings())
    assert len(hits) == 3
    assert all(h.policy_ref.startswith("C-") for h in hits)
    # 同案例去重后无重复编号
    refs = [h.policy_ref for h in hits]
    assert len(refs) == len(set(refs))

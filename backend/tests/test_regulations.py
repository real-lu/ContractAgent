"""法规库（平台化第二数据源）离线测试：加载/检索/废止跳过，全离线不调 LLM。"""

from __future__ import annotations

from backend.app.policy import regulations as regs


class FakeEmbeddings:
    """确定性假向量：按字符桶累加（与 test_hybrid_retrieval 同思路）。"""

    def _vec(self, text: str) -> list[float]:
        vec = [0.0] * 64
        for ch in text:
            vec[ord(ch) % 64] += 1.0
        return vec

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def test_load_regulations_splits_articles(monkeypatch, tmp_path) -> None:
    """R- 文件纵向分条：文件头一条 + 每个条文一条，编号取 R-xx。"""
    (tmp_path / "R-01_测试法规.md").write_text(
        "# 测试法规\n\n法规编号：R-01　　状态：现行有效\n\n## 第五百八十五条 违约金\n约定违约金。\n\n## 第五百八十六条 违约金上限\n约定上限。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(regs, "REGULATIONS_DIR", tmp_path)
    docs = regs.load_regulations()
    assert {doc.source for doc in docs} == {"R-01_测试法规.md"}
    assert {doc.policy_ref for doc in docs} == {"R-01"}
    assert len(docs) == 3  # 文件头 + 两个条文


def test_revoked_regulation_skipped(monkeypatch, tmp_path) -> None:
    """文件头标废止的法规不进语料、检索不召回。"""
    (tmp_path / "R-01_a.md").write_text("# A\n\n状态：现行有效\n\n## 第X条 现行条文\n现行内容", encoding="utf-8")
    (tmp_path / "R-02_b.md").write_text("# B\n\n状态：已废止\n\n## 第一条 废止条文\n废止内容", encoding="utf-8")
    monkeypatch.setattr(regs, "REGULATIONS_DIR", tmp_path)
    assert {doc.source for doc in regs.load_regulations()} == {"R-01_a.md"}

    import re as _re

    # 「第X条」不是合法条文头 → 换成可分条的结构再测检索
    (tmp_path / "R-01_a.md").write_text(
        "# A\n\n状态：现行有效\n\n## 第五百八十五条 现行条文\n现行违约金条文", encoding="utf-8"
    )
    monkeypatch.setattr(regs, "REGULATIONS_DIR", tmp_path)
    hits = regs.retrieve_regulations("违约金", k=3, backend="memory", embedding_model=FakeEmbeddings())
    assert all(h.source != "R-02_b.md" for h in hits)


def test_real_regulations_loadable() -> None:
    """真实法规目录可加载：8 份选编，编号 R-01~R-08，均含条文结构。"""
    docs = regs.load_regulations()
    refs = sorted({doc.policy_ref for doc in docs})
    assert refs == [f"R-{i:02d}" for i in range(1, 9)]
    # 每份至少有文件头 + 1 条条文
    per = {}
    for doc in docs:
        per[doc.policy_ref] = per.get(doc.policy_ref, 0) + 1
    assert all(count >= 2 for count in per.values())

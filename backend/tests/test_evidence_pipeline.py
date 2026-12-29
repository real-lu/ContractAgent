"""三库证据链离线测试：法规/案例检索接入审查流程 + 报告三级依据 + 导出扩展。

全离线：检索函数 monkeypatch 成假实现，不调 LLM/向量库/embedding 服务。
"""

from __future__ import annotations

import pytest

from backend.app.review import pipeline as rp
from backend.app.schemas import RiskItem


def _risk(**kw) -> RiskItem:
    base = dict(
        risk_type="预付款",
        severity="high",
        label="预付款比例过高",
        evidence="预付款比例 100%",
        evidence_quote="预付款为合同总额的 100%",
        suggestion="预付款不得超过合同总额的 30%",
        policy_ref="P-01",
    )
    base.update(kw)
    return RiskItem(**base)


def _fake_reg_many(queries, k=3):
    """假法规检索：每条 query 返回一条民法典命中。"""
    class H:
        policy_ref = "R-01"
        source = "R-01_民法典合同编选编.md"
        text = "第五百八十五条 约定的违约金过分高于造成的损失的，人民法院可以适当减少。"
        score = 0.9
    return [[H()] for _ in queries]


def _fake_case_many(queries, k=3):
    """假案例检索：每条 query 返回一条 C-10 教育培训退费案例命中。"""
    class H:
        policy_ref = "C-10"
        source = "C-10_高某诉某信息技术有限公司.md"
        text = "教育培训合同解除后退费与违约金综合确定；一人公司股东承担连带责任。"
        score = 0.8
    return [[H()] for _ in queries]


def test_enrich_regulation_hits_structure(monkeypatch) -> None:
    """法规检索按风险逐条返回：ref/source/snippet 结构齐全。"""
    monkeypatch.setattr(rp, "retrieve_regulations_many", _fake_reg_many)
    out = rp.enrich_regulation_hits([_risk(), _risk()])
    assert len(out) == 2  # 同建议文本不去重（每条风险各自带依据）
    item = out[0]
    assert item["hits"][0]["regulation_ref"] == "R-01"
    assert "违约金" in item["hits"][0]["snippet"]


def test_enrich_case_hits_structure(monkeypatch) -> None:
    """案例检索返回 case_ref/snippet，与法规结构分离。"""
    monkeypatch.setattr(rp, "retrieve_cases_many", _fake_case_many)
    out = rp.enrich_case_hits([_risk()])
    assert out[0]["hits"][0]["case_ref"] == "C-10"
    assert "退费" in out[0]["hits"][0]["snippet"]


def test_enrich_empty_risks() -> None:
    """无风险清单 → 三库检索直接返回空列表，不发起检索。"""
    assert rp.enrich_regulation_hits([]) == []
    assert rp.enrich_case_hits([]) == []


def test_enrich_search_failure_not_blocking(monkeypatch) -> None:
    """检索抛异常 → 返回空列表，不阻断审查（与政策检索同一容错口径）。"""
    def boom(queries, k=3):
        raise RuntimeError("检索服务不可用")
    monkeypatch.setattr(rp, "retrieve_regulations_many", boom)
    monkeypatch.setattr(rp, "retrieve_cases_many", boom)
    assert rp.enrich_regulation_hits([_risk()]) == []
    assert rp.enrich_case_hits([_risk()]) == []


def test_build_report_has_three_evidence_sections() -> None:
    """报告同时带政策/法规/案例三个依据区块。"""
    reg = [{"query": "q", "hits": [{"regulation_ref": "R-01", "source": "s", "snippet": "违约金条款"}]}]
    case = [{"query": "q", "hits": [{"case_ref": "C-10", "source": "s", "snippet": "退费判例"}]}]
    report = rp.build_report(
        "test.md",
        risks=[_risk()],
        policy_hits=[{"policy_ref": "P-01", "score": 1.0, "snippet": "预付款上限", "text": "t", "full_text": "ft"}],
        regulation_hits=reg,
        case_hits=case,
    )
    assert report["policy_hits"] and report["policy_hits"][0]["policy_ref"] == "P-01"
    assert report["regulation_hits"][0]["hits"][0]["regulation_ref"] == "R-01"
    assert report["case_hits"][0]["hits"][0]["case_ref"] == "C-10"


def test_export_docx_contains_evidence_sections(tmp_path) -> None:
    """Word 导出含法规依据与案例参考区块（三级依据在导出件可见）。"""
    report = rp.build_report(
        "test.md",
        risks=[_risk()],
        regulation_hits=[{"query": "q", "hits": [{"regulation_ref": "R-01", "source": "s", "snippet": "违约金条款"}]}],
        case_hits=[{"query": "q", "hits": [{"case_ref": "C-10", "source": "s", "snippet": "退费判例"}]}],
    )
    out = tmp_path / "report.docx"
    from backend.app.review.report_export import export_report_docx
    export_report_docx(report, out)
    assert out.exists()

    from docx import Document
    text = "\n".join(p.text for p in Document(str(out)).paragraphs)
    assert "法规依据（强制法律要求）" in text
    assert "案例参考（非强制风险信号）" in text
    assert "R-01" in text and "C-10" in text


def test_export_pdf_contains_evidence_sections(tmp_path) -> None:
    """PDF 导出含法规依据与案例参考区块。"""
    report = rp.build_report(
        "test.md",
        risks=[_risk()],
        regulation_hits=[{"query": "q", "hits": [{"regulation_ref": "R-01", "source": "s", "snippet": "违约金条款"}]}],
        case_hits=[{"query": "q", "hits": [{"case_ref": "C-10", "source": "s", "snippet": "退费判例"}]}],
    )
    out = tmp_path / "report.pdf"
    from backend.app.review.report_export import export_report_pdf
    export_report_pdf(report, out)
    assert out.exists()
    assert out.stat().st_size > 1000

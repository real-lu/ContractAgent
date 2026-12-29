"""条款四级评定（无风险/低/中/高）确定性测试：全离线，不调 LLM。"""

from __future__ import annotations

from backend.app.review.pipeline import build_clause_assessments
from backend.app.schemas import RiskItem

_TEXT = """# 测试采购合同

甲方（采购方）：甲公司
乙方（供应商）：乙公司

第一条 合同标的
合同总价款为人民币 100 万元。

第二条 付款方式
乙方逾期交付的，每逾期一日按合同总价款的 2% 支付违约金。

第三条 保密条款
保密期限自本合同终止之日起 12 个月。
"""


def _risk(risk_type: str, severity: str, clause_ref: str, quote: str = "") -> RiskItem:
    return RiskItem(
        risk_type=risk_type,
        label=risk_type,
        severity=severity,
        clause_ref=clause_ref,
        evidence_quote=quote,
    )


def test_four_level_assessment() -> None:
    """高风险条款=高、中风险条款=中、无命中条款=无风险。"""
    risks = [
        _risk("penalty_rate_too_high", "high", "第二条 付款方式"),
        _risk("some_medium", "medium", "第三条"),
    ]
    out = build_clause_assessments(_TEXT, risks)
    by_ref = {item["title"]: item for item in out}
    assert by_ref["第一条 合同标的"]["level"] == "无风险"
    assert by_ref["第二条 付款方式"]["level"] == "高"
    assert by_ref["第三条 保密条款"]["level"] == "中"


def test_quote_fallback_locates_clause() -> None:
    """clause_ref 归不上时按证据引文回退定位条款。"""
    risks = [
        _risk(
            "penalty_rate_too_high",
            "high",
            "错误的条款号",
            "每逾期一日按合同总价款的 2% 支付违约金",
        )
    ]
    out = build_clause_assessments(_TEXT, risks)
    by_ref = {item["title"]: item for item in out}
    assert by_ref["第二条 付款方式"]["level"] == "高"


def test_no_structure_returns_empty() -> None:
    """无条款结构的文本返回空列表（调用方按全文处理）。"""
    assert build_clause_assessments("没有条款结构的一段话。", []) == []

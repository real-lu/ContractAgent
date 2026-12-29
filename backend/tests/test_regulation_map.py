"""grounding 扩展测试：风险类型 → 法条映射（确定性引用）。"""

from __future__ import annotations

from backend.app.review.pipeline import _attach_regulation_refs
from backend.app.review.rules.regulation_map import RISK_REGULATION_MAP, regulation_for
from backend.app.schemas import RiskItem


def test_regulation_map_covers_core_risk_types() -> None:
    """映射覆盖核心风险类型（违约金/责任上限/保密/数据合规/分包等）。"""
    core = {
        "penalty_rate_too_high", "penalty_cap_missing", "liability_cap_too_low",
        "confidentiality_missing", "data_processing_terms_missing",
        "subcontract_unrestricted", "unfair_exemption_clause",
    }
    assert core.issubset(RISK_REGULATION_MAP.keys())


def test_regulation_for_known_and_unknown() -> None:
    """已知类型返回 (编号, 条文说明)；未知类型返回 None。"""
    mapped = regulation_for("penalty_rate_too_high")
    assert mapped is not None
    ref, article = mapped
    assert ref.startswith("R-")
    assert "民法典" in article

    assert regulation_for("nonexistent_type") is None


def test_attach_regulation_refs_fills_fields() -> None:
    """有映射的风险填 regulation_ref/regulation_article；无映射保持 None。"""
    risks = [
        RiskItem(risk_type="penalty_rate_too_high", severity="high", suggestion="建议下调"),
        RiskItem(risk_type="unknown_type_xyz", severity="low", suggestion="无映射"),
    ]
    result = _attach_regulation_refs(risks)
    assert result[0].regulation_ref == "R-01"
    assert "第五百八十五条" in result[0].regulation_article
    assert result[1].regulation_ref is None
    assert result[1].regulation_article == ""


def test_attach_regulation_refs_does_not_overwrite() -> None:
    """已有 regulation_ref 的风险不覆盖（保留人工指定的引用）。"""
    risk = RiskItem(
        risk_type="penalty_rate_too_high", severity="high",
        regulation_ref="R-99", regulation_article="自定义",
    )
    result = _attach_regulation_refs([risk])
    assert result[0].regulation_ref == "R-99"
    assert result[0].regulation_article == "自定义"

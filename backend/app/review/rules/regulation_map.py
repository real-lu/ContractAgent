"""风险类型 → 法条映射（grounding 扩展）。

设计原则：映射只登记"这条风险在法律上的依据是什么"，不替代政策库的内部制度依据。
政策 P-xx 回指内部制度（"我们公司规定违约金不超过 1%"），法条 R-xx 回指法律依据
（"民法典第五百八十五条允许法院调整过高违约金"）。两者并存，报告依据层完整。

映射口径：只挂"该风险类型最直接对上的法条"，宁缺勿滥——不确定的留 None，
检索兜底（enrich_regulation_hits 按话题检索）仍然会补一组参考条文。
"""

from __future__ import annotations

# risk_type → (法规编号, 条文说明)；法规编号对应 data/regulations/R-xx 文件
RISK_REGULATION_MAP: dict[str, tuple[str, str]] = {
    # === 合同效力与格式条款 ===
    "blank_template_suspected": ("R-01", "民法典第四百九十六条 格式条款定义与提示义务"),
    "unfair_exemption_clause": ("R-01", "民法典第四百九十七条 格式条款无效情形"),
    "missing_required_field": ("R-01", "民法典第五百零九条 合同全面履行与诚信原则"),
    # === 违约责任 ===
    "penalty_rate_too_high": ("R-01", "民法典第五百八十五条 违约金约定与司法调整"),
    "penalty_cap_missing": ("R-01", "民法典第五百八十五条 违约金约定与司法调整"),
    "penalty_basis_unclear": ("R-01", "民法典第五百八十五条 违约金约定与司法调整"),
    "liability_cap_too_low": ("R-01", "民法典第五百八十四条 损失赔偿范围"),
    "liability_cap_unclear": ("R-01", "民法典第五百八十四条 损失赔偿范围"),
    "amount_inconsistency": ("R-01", "民法典第五百七十七条 违约责任"),
    # === 保密与知识产权 ===
    "confidentiality_missing": ("R-01", "民法典第五百零一条 缔约过程中的保密义务"),
    "confidentiality_too_long": ("R-01", "民法典第五百零一条 缔约过程中的保密义务"),
    "confidentiality_no_exception": ("R-01", "民法典第五百零一条 缔约过程中的保密义务"),
    "ip_ownership_missing": ("R-01", "民法典第八百六十条 合作开发完成的发明创造归属"),
    "ip_ownership_unclear": ("R-01", "民法典第八百六十一条 委托开发技术成果归属"),
    # === 数据合规 ===
    "data_processing_terms_missing": ("R-02", "个人信息保护法第二十一条 委托处理个人信息的协议要件"),
    "personal_info_clause_missing": ("R-02", "个人信息保护法第十七条 处理前的告知义务"),
    "data_cross_border_unclear": ("R-03", "数据安全法第三十二条 数据收集的合法正当要求"),
    "data_deletion_missing": ("R-02", "个人信息保护法第五十一条 安全技术措施义务"),
    # === 验收与质保 ===
    "acceptance_unclear": ("R-01", "民法典第六百二十一条 检验期间与质量异议"),
    "warranty_too_short": ("R-01", "民法典第六百二十一条 检验期间与质量异议"),
    # === 分包 ===
    "subcontract_unrestricted": ("R-01", "民法典第七百九十一条 建设工程转包与分包的禁止"),
}


def regulation_for(risk_type: str) -> tuple[str, str] | None:
    """按 risk_type 查法条映射；无映射返回 None（检索兜底）。"""
    return RISK_REGULATION_MAP.get(risk_type)

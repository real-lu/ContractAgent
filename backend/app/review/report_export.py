"""审查报告导出：报告 dict → Word(docx) / PDF。

版式：标题/元信息 → 关键字段表 → 风险清单（逐条证据建议）→ 引用核对。
字体查找复用 eval.format_render 的候选逻辑（Windows Fonts + macOS 系统字体）。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from backend.app.review.rules.constants import FIELD_LABELS

GRADE_LABELS = {"pass": "通过", "conditional_pass": "条件通过", "fail": "不通过"}
SEVERITY_LABELS = {"high": "高", "medium": "中", "low": "低"}

# 关键字段表展示顺序（缺失字段跳过，不写"无"占位）
_FIELD_ORDER = (
    "contract_kind",
    "buyer",
    "supplier",
    "signature_date",
    "effective_date",
    "expiry_date",
    "total_amount",
    "currency",
    "penalty_rate",
    "liability_cap",
    "warranty_months",
    "confidentiality_months",
    "ip_ownership",
    "governing_law",
    "termination_notice_days",
)


def _meta_rows(report: dict) -> list[tuple[str, str]]:
    """报告头元信息行：文件、模式、评级、政策库版本、生成时间。"""
    library = report.get("policy_library") or {}
    return [
        ("审查文件", Path(str(report.get("contract_file", ""))).name or "-"),
        ("审查模式", "双审盲审" if report.get("review_mode") == "double" else "单审"),
        ("整体评级", GRADE_LABELS.get(report.get("grade") or "", str(report.get("grade") or "-"))),
        ("政策库版本", f"{library.get('version', '-')}（{library.get('files', 0)} 份 / {library.get('units', 0)} 条）"),
        ("生成时间", datetime.now().strftime("%Y-%m-%d %H:%M")),
    ]


def _evidence_blocks(report: dict) -> list[tuple[str, list[str]]]:
    """法规依据与案例参考的报告文本块：[(标题, 行列表)]，Word/PDF 共用。

    法规=强制法律要求；案例=非强制风险信号（单独分类，不与法规混同）。
    空区块照常返回标题加"未检索到"，让三级结构在导出件里稳定可见。
    """
    blocks: list[tuple[str, list[str]]] = []
    reg_items = report.get("regulation_hits") or []
    reg_lines: list[str] = []
    seen_refs: set[str] = set()
    for item in reg_items:
        for hit in item.get("hits", []):
            ref = hit.get("regulation_ref") or "-"
            if (ref, hit.get("snippet")) in seen_refs:
                continue
            seen_refs.add((ref, hit.get("snippet")))
            reg_lines.append(f"{ref} {hit.get('snippet') or ''}")
    if not reg_lines:
        reg_lines.append("未检索到法规依据。")
    blocks.append(("法规依据（强制法律要求）", reg_lines))

    case_items = report.get("case_hits") or []
    case_lines: list[str] = []
    seen_cases: set[str] = set()
    for item in case_items:
        for hit in item.get("hits", []):
            ref = hit.get("case_ref") or "-"
            if (ref, hit.get("snippet")) in seen_cases:
                continue
            seen_cases.add((ref, hit.get("snippet")))
            case_lines.append(f"{ref} {hit.get('snippet') or ''}")
    if not case_lines:
        case_lines.append("未检索到参考案例。")
    blocks.append(("案例参考（非强制风险信号）", case_lines))
    return blocks


def _citation_items(report: dict) -> list:
    """引用核对条目：build_report 现行给 dict{summary, items}，兼容历史 list 形态。"""
    checks = report.get("citation_checks") or []
    if isinstance(checks, dict):
        return checks.get("items") or []
    return checks


def export_report_docx(report: dict, path: str | Path) -> Path:
    """报告 dict → Word（python-docx）：A4 竖版、宋体正文、黑体标题。"""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt

    doc = Document()
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    for side in ("top_margin", "bottom_margin"):
        setattr(section, side, Cm(2.54))
    for side in ("left_margin", "right_margin"):
        setattr(section, side, Cm(2.6))
    normal = doc.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(10.5)
    rfonts = normal.element.get_or_add_rPr().get_or_add_rFonts()
    rfonts.set(qn("w:eastAsia"), "宋体")

    def para(text, *, bold=False, size=10.5, align=None, before=0, after=3, font="宋体"):
        p = doc.add_paragraph()
        p.alignment = align if align is not None else WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.space_before = Pt(before)
        p.paragraph_format.space_after = Pt(after)
        run = p.add_run(text)
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.name = font
        run._element.rPr.rFonts.set(qn("w:eastAsia"), font)
        return p

    para("合同智能审查报告", bold=True, size=16, align=WD_ALIGN_PARAGRAPH.CENTER, after=10)
    for label, value in _meta_rows(report):
        para(f"{label}：{value}", after=2)

    para("一、关键字段", bold=True, size=12, before=10, after=4)
    extracted = report.get("extracted") or {}
    for key in _FIELD_ORDER:
        value = extracted.get(key)
        if value in (None, ""):
            continue
        para(f"{FIELD_LABELS.get(key, key)}：{value}", after=1)

    para("二、风险清单", bold=True, size=12, before=10, after=4)
    risks = report.get("risks") or []
    if not risks:
        para("未发现风险条目。", after=2)
    for i, risk in enumerate(risks, 1):
        severity = SEVERITY_LABELS.get(risk.get("severity") or "", risk.get("severity") or "-")
        para(f"{i}. [{severity}] {risk.get('label') or risk.get('risk_type')}　条款：{risk.get('clause_ref') or '-'}", bold=True, after=1)
        quote = risk.get("evidence_quote") or risk.get("evidence") or ""
        if quote:
            para(f"证据：{quote}", size=9.5, after=1)
        if risk.get("policy_ref"):
            para(f"政策依据：{risk['policy_ref']}", size=9.5, after=1)
        if risk.get("regulation_ref"):
            article = risk.get("regulation_article") or ""
            para(f"法条依据：{risk['regulation_ref']} {article}", size=9.5, after=1)
        if risk.get("suggestion"):
            para(f"建议：{risk['suggestion']}", size=9.5, after=4)

    para("三、引用核对", bold=True, size=12, before=10, after=4)
    checks = _citation_items(report)
    if not checks:
        para("本次报告无政策引用，无可核对项。", after=2)
    else:
        ok = sum(1 for c in checks if c.get("ok"))
        para(f"共 {len(checks)} 条引用，通过 {ok} 条。", after=2)
        for c in checks:
            if not c.get("ok"):
                para(f"未通过：{c.get('policy_ref') or '-'} {c.get('reason') or ''}", size=9.5, after=1)

    para("四、条款评定", bold=True, size=12, before=10, after=4)
    assessments = report.get("clause_assessments") or []
    if not assessments:
        para("无条款结构，未生成条款评定。", after=2)
    else:
        level_order = {"无风险": 0, "低": 1, "中": 2, "高": 3}
        for item in sorted(assessments, key=lambda x: -level_order.get(x.get("level") or "", 0)):
            head = f"{item.get('ref') or ''} {item.get('title')}".strip() or "前言"
            para(f"[{item.get('level')}] {head}", bold=True, after=1)

    para("五、法规依据与案例参考", bold=True, size=12, before=10, after=4)
    for title, lines in _evidence_blocks(report):
        para(title, bold=True, after=2)
        for line in lines:
            para(line, size=9.5, after=1)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def export_report_pdf(report: dict, path: str | Path) -> Path:
    """报告 dict → PDF（reportlab Platypus）：中文字体系统查找。"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    from backend.eval.format_render import _escape_pdf_text, _ensure_pdf_fonts

    fonts = _ensure_pdf_fonts()
    heading = ParagraphStyle("h", fontName=fonts["heading"], fontSize=16, leading=22, alignment=1, spaceAfter=10)
    h2 = ParagraphStyle("h2", fontName=fonts["heading"], fontSize=12, leading=16, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("b", fontName=fonts["body"], fontSize=10.5, leading=15, spaceAfter=2)
    small = ParagraphStyle("s", fontName=fonts["body"], fontSize=9.5, leading=13, spaceAfter=1)

    flow = [Paragraph(_escape_pdf_text("合同智能审查报告"), heading)]
    for label, value in _meta_rows(report):
        flow.append(Paragraph(_escape_pdf_text(f"{label}：{value}"), body))

    flow.append(Paragraph("一、关键字段", h2))
    extracted = report.get("extracted") or {}
    for key in _FIELD_ORDER:
        value = extracted.get(key)
        if value in (None, ""):
            continue
        flow.append(Paragraph(_escape_pdf_text(f"{FIELD_LABELS.get(key, key)}：{value}"), body))

    flow.append(Paragraph("二、风险清单", h2))
    risks = report.get("risks") or []
    if not risks:
        flow.append(Paragraph("未发现风险条目。", body))
    for i, risk in enumerate(risks, 1):
        severity = SEVERITY_LABELS.get(risk.get("severity") or "", risk.get("severity") or "-")
        flow.append(
            Paragraph(
                _escape_pdf_text(f"{i}. [{severity}] {risk.get('label') or risk.get('risk_type')}　条款：{risk.get('clause_ref') or '-'}"),
                body,
            )
        )
        quote = risk.get("evidence_quote") or risk.get("evidence") or ""
        if quote:
            flow.append(Paragraph(_escape_pdf_text(f"证据：{quote}"), small))
        if risk.get("policy_ref"):
            flow.append(Paragraph(_escape_pdf_text(f"政策依据：{risk['policy_ref']}"), small))
        if risk.get("regulation_ref"):
            article = risk.get("regulation_article") or ""
            flow.append(Paragraph(_escape_pdf_text(f"法条依据：{risk['regulation_ref']} {article}"), small))
        if risk.get("suggestion"):
            flow.append(Paragraph(_escape_pdf_text(f"建议：{risk['suggestion']}"), small))
        flow.append(Spacer(1, 0.15 * cm))

    flow.append(Paragraph("三、引用核对", h2))
    checks = _citation_items(report)
    if not checks:
        flow.append(Paragraph("本次报告无政策引用，无可核对项。", body))
    else:
        ok = sum(1 for c in checks if c.get("ok"))
        flow.append(Paragraph(_escape_pdf_text(f"共 {len(checks)} 条引用，通过 {ok} 条。"), body))
        for c in checks:
            if not c.get("ok"):
                flow.append(Paragraph(_escape_pdf_text(f"未通过：{c.get('policy_ref') or '-'} {c.get('reason') or ''}"), small))

    flow.append(Paragraph("四、条款评定", h2))
    assessments = report.get("clause_assessments") or []
    if not assessments:
        flow.append(Paragraph("无条款结构，未生成条款评定。", body))
    else:
        level_order = {"无风险": 0, "低": 1, "中": 2, "高": 3}
        for item in sorted(assessments, key=lambda x: -level_order.get(x.get("level") or "", 0)):
            head = f"{item.get('ref') or ''} {item.get('title')}".strip() or "前言"
            flow.append(Paragraph(_escape_pdf_text(f"[{item.get('level')}] {head}"), body))

    flow.append(Paragraph("五、法规依据与案例参考", h2))
    for title, lines in _evidence_blocks(report):
        flow.append(Paragraph(_escape_pdf_text(title), body))
        for line in lines:
            flow.append(Paragraph(_escape_pdf_text(line), small))

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        topMargin=2.0 * cm,
        bottomMargin=2.0 * cm,
        leftMargin=2.2 * cm,
        rightMargin=2.2 * cm,
    )
    doc.build(flow)
    return path

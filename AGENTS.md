# 项目架构索引

## 文档

- `docs/optimizations-2026-12.md`：2026-12 优化记录（政策库建设、检索实测、评测体系、时效过滤、条款评定、报告导出、法规库第二数据源、bug 修复）。

## 存储

- `backend/app/policy/rag.py`：政策库检索；当前后端是 Qdrant，Qdrant 不可用时退回内存。
- `backend/app/policy/regulations.py`：法规库（平台化第二数据源）；`data/regulations/*.md`（R-01 民法典合同编 / R-02 个保法 / R-03 数据安全法选编）→ Qdrant `contract_regulations`，`retrieve_regulations` 混合检索，`admin --sync --target regulations` 同步。
- `backend/app/tasks/store_mysql.py`：MySQL 任务登记簿和 LangGraph MySQL checkpoint；`DATABASE_URL` 留空时用内存。
- `backend/app/config.py`：集中读取 DeepSeek、本地 embedding/rerank、Qdrant、MySQL 配置。
- `backend/app/llm.py`：DeepSeek 对话模型、本地 embedding 和 rerank 客户端工厂。
- `data/policies/*.md`：政策库语料（P-01 至 P-15，内部演示规则库）；`backend/app/policy/admin.py --sync` 同步到 Qdrant，文件受 `.gitignore` 管控不进版本库。
- `backend/app/review/report_export.py`：审查报告导出 Word/PDF（`GET /api/tasks/{id}/report/export?format=docx|pdf`），字体查找兼容 Windows/macOS。
- `backend/app/review/pipeline.py build_clause_assessments`：条款四级评定（无风险/低/中/高），从条款切分 + 风险归属确定性推导，零 LLM 调用；报告带 `clause_assessments` 段。
- `backend/app/review/rules/regulation_map.py`：grounding 扩展，风险类型 → 法条映射（RISK_REGULATION_MAP），`_attach_regulation_refs` 在规则产出后集中填充 regulation_ref/regulation_article；无映射的留 None 由检索兜底。
- `backend/app/policy/cases.py`：案例库（平台化第三数据源）；`data/cases/*.md`（C-01~C-73 人民法院案例库参考案例）→ Qdrant `contract_cases`，`retrieve_cases` 混合检索，`ask_case` MCP 工具。
- 政策文件头「状态：现行有效/已废止」为时效过滤事实源；检索三条路径（Qdrant filter / MemoryStore / 混合融合结果兜底）都会排除废止文件。
- `backend/eval/`：评测闭环。检索评测 `run_retrieval_eval`（Recall@1/@3 + MRR，vector vs hybrid 对照）；全流程评测 `run_eval`（检出率/零误报/macro-F1/评级准确率/引用正确率），GT 在 `data/素材/合同变体/out/ground_truth.json`（38 份：26 samples + 12 variants），语料用 `generate_samples --md-only` 与变体文件重建。
- 检索统一按 policy_ref/R 编号去重（同法规/政策多单元只留最优一条），检索池为请求数 3 倍；防误报正例 OCR 文本在 `data/素材/ocr/text/`（合成正常样本，无真实扫描件时跳过相关测试）。

## 约定

- 新增存储字段时同步更新 `backend/app/tasks/store.py` 和 `backend/app/tasks/store_mysql.py`。
- 向量库和数据库相关变量统一使用 `QDRANT_*` 与 `DATABASE_URL`，不再保留 Milvus/Postgres 变量。

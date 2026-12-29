# ContractAgent 优化记录（2026-12）

本轮围绕「简历对齐 + 平台化」完成：政策库建设、检索质量优化与实测、评测体系重建、时效过滤、条款四级评定、报告导出、法规库第二数据源，外加三个 bug 修复。

## 1. 政策库建设（P-01 ~ P-15）

**背景**：规则引擎的 15 类风险需要可检索的政策原文依据，`data/policies/` 原为空。

**改动**：
- 15 份内部初审政策（演示规则库），每份文件头（编号/版本/生效日期/状态/归口/适用范围）+ 4 条条文（`## 第X条` 分块边界）
 - 阈值与规则引擎逐一对齐：预付款 30%、质保 12个月、保密 36个月、责任上限货物 50% / 技术 30%、日违约金 1%、上限触发 0.1%、担保门槛 100万元
 - 公开法律依据单独成条标注（民法典 497/501/509/585/621/791/860/861 条、个保法 21 条、数据出境办法、政采实施条例），内部阈值明确不构成法律强制性规定
- `backend/app/policy/admin.py --sync --yes` 同步到 Qdrant `contract_policies`，按单元增量（改一条只重算那一条）

**状态**：75 单元入库，磁盘 ↔ 索引核对一致，政策库版本 `PL-40eeda7969e0`。

## 2. 检索质量优化（同政策去重 + 多样性）

**背景**：检索评测发现唯一 miss——"预付款需要银行保函或保证金"查 P-08 时，top3 被 P-01 的三个检索单元占满。

**改动**：`backend/app/policy/rag.py`
- 检索池扩大为请求数 3 倍，返回前按 `policy_ref` 去重（同政策多单元只留最优一条），`_dedupe_by_policy`
- 条文细节不受影响：报告"查看完整条文"按 source 展开全文兜底

**实测（38 条标准答案集，`backend/eval/run_retrieval_eval`）**：

| 指标 | 优化前 | 优化后 |
| --- | --- | --- |
| Recall@3（向量 / 混合） | 0.9737 / 0.9737 | **1.0 / 1.0** |
| MRR（向量 / 混合） | 0.9298 / 0.9342 | **0.9474 / 0.9605** |
| Recall@1（混合） | 0.8947 | **0.9211** |

38 条查询零 miss。

## 3. 评测体系重建

**背景**：全流程评测语料与 GT（`data/素材/合同变体/out/ground_truth.json`）缺失，评测闭环跑不起来。

**改动**：
- `backend/eval/generate_samples.py`：26 份合成样本（01~09 基础 + 10~15 条款级 + 16~26 数据合规/免责/基数类）落盘 `data/contracts/`；新增 `--md-only` 只出评测语料；PDF 字体查找修复后 `--md-only` 不加时三格式齐出
- 新写 12 份变体合同 `data/素材/合同变体/out/variant_01~12`（每份注入确定性缺陷），与 26 份样本合成 38 条 GT（期望评级 + 期望风险类型，校验 0 问题）
- 防误报正例：8 份合规样本的 OCR 形态文本写入 `data/素材/ocr/text/`（`test_real_contracts_have_no_hits` 从 skip 恢复为运行且通过）

**实测（`backend/eval/run_eval --runs 1`，38 份全语料）**：

| 指标 | 结果 |
| --- | --- |
| 检出率 | **100%** |
| 零误报率 | **100%**（12 份正常对照零 high） |
| 风险类型 macro-F1 | **0.96** |
| 评级准确率 | **100%**（38/38） |
| 引用正确率 | **100%**（39/39 条引用对上政策原文） |
| 成本 | 每份 2 次 LLM 调用，全语料 443 秒 |

## 4. 政策时效过滤

**背景**：接法规库后失效引用风险出现（旧版法条被召回），内部政策库需要同样口径。

**改动**：`backend/app/policy/rag.py`
- 文件头「状态：现行有效/已废止」为单一事实源（`revoked_sources()` 扫盘）
- 四条防线：`load_policies` 跳过废止文件（BM25 语料）→ Qdrant `query_filter` 排除（must_not source）→ MemoryStore 过滤 → **混合融合结果兜底过滤**（`HybridRetriever._drop_revoked`，防检索器缓存的语料快照过时）

**验证**：标废止 P-13 → hybrid/vector 两路径均排除 → 恢复 → 召回，全链路通过（含缓存语料过时场景）。法规库同款机制（`revoked_regulation_sources`）。

## 5. 条款四级评定（无风险/低/中/高）

**背景**：原报告只列风险条目（high/medium/low 三级），缺少"无风险"档的条款全量视图。

**改动**：
- `backend/app/review/pipeline.py build_clause_assessments`：条款切分（`split_clauses`）+ 风险归属（clause_ref 前缀/包含匹配，失败按证据引文回退定位），每条款评定 = 范围内最高风险等级，无命中 = 无风险。**零 LLM 调用，确定性推导**
- `build_report` 带 `clause_assessments` 段（离线 pipeline 与图链路都传原文）
- 前端 `ReportPane.vue` 评定卡片（高→低排序、等级徽章着色）
- 测试 `backend/tests/test_clause_assessments.py`

## 6. 报告导出 Word/PDF

**背景**：前端只能导出 JSON，PDF/Word 是审查系统基本能力。

**改动**：
- 新模块 `backend/app/review/report_export.py`：报告 dict → docx（python-docx）/ PDF（reportlab），版式：元信息 → 关键字段 → 风险清单（逐条证据建议）→ 引用核对 → 条款评定
- 路由 `GET /api/tasks/{id}/report/export?format=docx|pdf`（报告未生成返回 409）
- 前端 `ReportPane.vue` 三个导出按钮（JSON/Word/PDF），`TaskView.vue downloadExport`
- PDF 已视觉验证（中文渲染正常）

## 7. 法规库第二数据源（平台化第一步）

**背景**：系统不应只依赖内部政策库，需要法规依据可检索。

**改动**：
- 数据 `data/regulations/`：R-01 民法典合同编选编（11 条文）、R-02 个人信息保护法选编（4 条文）、R-03 数据安全法选编（3 条文），标注效力级别/施行日期/现行有效
- 新模块 `backend/app/policy/regulations.py`：`load_regulations`（R-xx 前缀分条）→ Qdrant 独立集合 `contract_regulations`、`retrieve_regulations` 混合检索（同法规去重、废止兜底，未接 rerank 预留演进）
- `backend/app/policy/corpus.py`：扫描前缀参数化（P-xx / R-xx 共用一套分条与核对口径）；`_META_RE` 兼容法规的「施行日期」字段
- `admin --sync/--check --target regulations` 同步与核对

**状态**：19 单元入库一致；检索 5/5 命中预期条文（违约金→585 条、格式条款→496 条、委托处理→个保法 21 条、泄露通知→57 条、转包→791 条）。

**后续**：grounding 扩展"风险引用可挂法条"（规则侧登记 risk_type → 法条映射）未做，属下一轮演进。

## 8. 修复的 bug

| Bug | 位置 | 修复 |
| --- | --- | --- |
| **多值 payload 过滤拼成 AND（多值永假）**，按单元增量同步的删除路径从未生效，索引只增不减 | `rag.py _payload_filter` | 多值改 `MatchAny`（OR 语义），单值保持 `MatchValue`；补回归测试 |
| 集合不存在时 `iter_rows` 直接 scroll 报 404，首次同步必踩 | `rag.py QdrantStore.iter_rows` | 开头集合存在性检查，空库返回空列表 |
| PDF 中文字体只查 Windows Fonts，macOS 上崩溃 | `backend/eval/format_render.py` | 搜索目录加 `/System/Library/Fonts` 等，候选加 Songti/STHeiti |
| 状态行插入用 `startswith("生效日期：")` 匹配不到（与文件编号同行） | 政策批量脚本 | 改正则 `生效日期：\S+` 后插入 |

## 9. 全量验证

- 后端测试 **467 passed**（`pytest backend/tests --ignore=backend/tests/test_ocr_eval.py`），无 skip
 - 旧测试 3 处过时断言已对齐现行政策库（文件名、scope、条文数）；真实扫描件缺失时的防误报测试已由合成正例恢复
- 前端 `vue-tsc -b` 通过
- 服务重启后 health ok；政策库 `contract_policies` 75 条 / 法规库 `contract_regulations` 19 条核对一致

## 10. 遗留事项

1. ~~grounding 扩展：风险引用挂法条~~ ✅ 已完成（见第 11 节）
2. ~~案例库接入~~ ✅ 已完成（73 份人民法院案例库参考案例入库，MCP `ask_case` 工具，报告带 case_hits 段）
3. 法规库 rerank 未挂（`retrieve_regulations` 预留 reranker 参数）
4. 法规库独立版本号（当前 `--fingerprint` 只支持政策库口径）
5. 案例检索"责任上限过低"话题仍带出环境污染等弱相关案例（top2 改善但未消除）

## 11. 法规库补全 + grounding 扩展 + 检索调优（2026-12-29）

### 法规库补全（R-04 ~ R-08）

**背景**：原法规库只有 R-01~R-03 三份选编（民法典合同编 / 个保法 / 数据安全法），
合同审查涉及劳动、电商、消费、版权、广告等场景缺少法律依据。

**改动**：从官方来源抓取五部法律完整文本，按合同审查场景选编关键条文入库。

| 法规 | 编号 | 选编条文 | 施行日期 | 来源 |
| --- | --- | --- | --- | --- |
| 劳动合同法 | R-04 | 12 条（书面合同/违约金/无效情形/解除/经济补偿） | 2013-07-01 | 国家信访局 |
| 电子商务法 | R-05 | 12 条（平台义务/电子合同/消费者保护） | 2019-01-01 | 中央网信办（3 页合并） |
| 消费者权益保护法 | R-06 | 8 条（知情权/公平交易/格式条款/欺诈赔偿） | 2014-03-15 | echinalaw（2013 修正版 63 条） |
| 著作权法 | R-07 | 9 条（许可/转让/侵权/赔偿） | 2021-06-01 | 商务部知识产权库（2020 修正版 67 条） |
| 广告法 | R-08 | 8 条（虚假广告/代言人/法律责任） | 2015-09-01 | 商务部政策库（75 条完整版） |

**注意**：著作权法 2020 修正版实有 67 条（非 61 条）；广告法取 2015 修订版完整文本
（2018/2021 修正仅改动个别条款，核心条文未变）。

**状态**：`contract_regulations` 集合从 19 条扩展到 73 条；检索验证——违约金→民法典 585 条 +
劳动合同法 25 条、虚假广告→广告法 28 条 + 消保法 20 条均命中。

### grounding 扩展（风险 → 法条映射）

**背景**：法规检索是话题式的（按 query 检索 top N），报告依据层缺少"这条风险在法律上
对应哪个条文"的确定性引用。政策 P-xx 回指内部制度，法条 R-xx 回指法律依据，两者并存
才完整。

**改动**：
- 新模块 `backend/app/review/rules/regulation_map.py`：`RISK_REGULATION_MAP` 字典
  （risk_type → (法规编号, 条文说明)），覆盖 24 类核心风险
- `RiskItem` 新增 `regulation_ref` / `regulation_article` 字段
- `_attach_regulation_refs` 在规则产出后集中填充（离线 pipeline 与图链路都调用）；
  无映射的保持 None，由 `enrich_regulation_hits` 检索兜底
- 报告风险清单每条带法条依据；Word/PDF 导出新增"法条依据：R-xx 民法典第X条…"行

**实测**：sample_03（违约金超限 + 金额不一致）四条风险全部挂上法条：
- amount_inconsistency → R-01 民法典第五百七十七条（违约责任）
- liability_cap_too_low → R-01 民法典第五百八十四条（损失赔偿范围）
- penalty_rate_too_high → R-01 民法典第五百八十五条（违约金约定与司法调整）
- penalty_cap_missing → R-01 民法典第五百八十五条（违约金约定与司法调整）

### 检索相关性调优（法规/案例 query 改用风险标签）

**背景**：`_evidence_queries` 用修复建议文本（"建议协商下调违约金"）做 query，动作词
（"修改""下调""提高"）带出弱相关条文/案例。

**改动**：改用 `risk.label`（中文风险标签，如"违约金比例畸高"）做主题查询。

**效果**：违约金类检索从著作权法第三十六条（修改作品）改善为民法典第五百八十五条
（违约金约定与司法调整）+ 劳动合同法第二十五条（违约金）；案例从环境污染/信用卡纠纷
改善为合同纠纷类。

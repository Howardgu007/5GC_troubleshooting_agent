# 3GPP RAG 检索评测 qrels 出题清单模板

> v0.1 · 2026-12-09（北京时间）
> 用途：为本地 14 份 Rel-17 规范语料，人工标注检索评测集（qrels），供 FTS5 / 向量 / 混合 / 换模型 对照实验复用。
> 输出两个产物：`queries.jsonl`（题目卡）+ `qrels.jsonl`（题目 → 相关条款及等级）。

---

## 1. 语料范围（固定，评测期间不要变）

| 规范 | 版本 | 角色（Stage） | 可答主题 |
| --- | --- | --- | --- |
| **23.501** | 17.15.0 | 系统架构（Stage 2） | NF 职责划分、AMF/SMF/UPF、N1/N2/N3/N4 参考点、标识（SUPI/SUCI/5G-GUTI）、切片概念 |
| **23.502** | 17.15.0 | 流程（Stage 2） | Registration / Service Request / PDU Session Establishment / N2 与 NAS 流程、触发条件 |
| **23.503** | 17.11.0 | 策略与计费控制（Stage 2） | PCC 规则、URSP、QoS 规则、计费 |
| **24.501** | 17.18.1 | NAS 协议（Stage 3） | 5GMM/5GSM 消息、IE、5GMM cause 值、定时器、安全上下文 |
| **33.501** | 17.16.0 | 安全（Stage 2/3） | 5G-AKA、EAP-AKA'、密钥层级、鉴权失败处理 |
| **38.413** | 17.15.0 | NGAP / N2（Stage 3） | NG 消息、UE context、PDU session 资源管理、cause |
| **29.500** | 17.16.0 | SBA 技术实现（Stage 3） | 服务化接口通用原则、错误处理、NF service framework |
| **29.502** | 17.14.0 | Nsmf 会话管理服务 | SMF 服务操作、PDU session SBI |
| **29.503** | 17.22.0 | Nudm UDM 服务 | 签约数据、UE context、鉴权数据获取 |
| **29.507** | 17.11.0 | Npcf_AMPolicyControl | 接入与移动性策略关联/更新 |
| **29.509** | 17.12.0 | Nausf AUSF 服务 | UE 鉴权服务、5G-AKA/EAP-AKA' |
| **29.510** | 17.16.0 | Nnrf NRF 服务 | NF 注册 / 发现 / 订阅 |
| **29.518** | 17.18.0 | Namf AMF 服务 | AMF 暴露服务（communication、event exposure） |
| **29.531** | 17.12.0 | Nnssf NSSF 服务 | 网络切片选择 |

**两条硬约束（会影响评分，必须记住）：**

1. **23.502 的向量索引是 AMF 过滤的**（只 297 条，来自 111 个 AMF 条款），而 SQLite FTS5 有全部 859 条。→ 评测题目要么限定在 AMF 相关流程，要么先在报告里单独标注"23.502 非 AMF 条款只有词法路可召回"。不要在 23.502 非 AMF 条款上比较"向量 vs 词法"，那测的是"入库范围"，不是"检索质量"。
2. **全部是 Rel-17、控制面子集**，不含 RAN 物理层（38.2xx/38.3xx）和其他 SDO。→ 凡答案落在这些范围的题，一律归入 `no_answer`，不计入 Recall 分母。

---

## 2. 题目卡（queries）字段定义

每条题一个 JSON 对象，按 `queries.jsonl` 一行一条保存。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `qid` | string | ✅ | 唯一，如 `Q-0001` |
| `query` | string | ✅ | 实际查询文本（尽量贴近真实提问，不要过度雕琢） |
| `query_lang` | enum | ✅ | `en` / `zh` / `mix` |
| `query_type` | enum | ✅ | `exact_clause` / `term` / `paraphrase_zh` / `cross_ref` / `no_answer` |
| `spec_id` | string | ✅ | 目标规范号（`no_answer` 也填"最可能的目标"，供切片统计） |
| `release` | int | ✅ | 固定 `17` |
| `version` | string | ✅ | 固定为该规范上表的版本 |
| `difficulty` | enum | ✅ | `easy` / `medium` / `hard` |
| `source` | enum | ✅ | 题目来源：`clause-title` / `cross-ref` / `manual` / `real-log` / `CR` |
| `gold_clauses` | array | ✅ | 见下（`no_answer` 为空数组） |
| `reference_answer` | string | ✅ | 人工参考答案（供后续生成级评测用，本轮检索级可简写） |
| `notes` | string | ⬜ | 出题依据、争议点、待复核标记 |

### `gold_clauses` 元素字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `spec_id` | string | 相关条款所在规范（跨规范题可多条） |
| `version` | string | 该规范固定版本 |
| `clause` | string | 条款号，如 `4.2.2.2.2` |
| `relevance` | int | `3` 直接支撑 / `2` 部分支撑 / `1` 主题提及 / `0` 无关 |
| `version_error` | bool | 默认 `false`；命中条款号对但版本错时 `true`（按等级 0 且记为关键缺陷） |

---

## 3. 相关性等级 rubric（沿用阶段 1–3 设计）

| 等级 | 含义 | 3GPP 判定规则 |
| --- | --- | --- |
| **3 直接支撑** | 该条款直接给出查询所需流程/条件/动作，能定位到原文 | 能单独回答题目 |
| **2 部分支撑** | 提供一个必要步骤或前置条件，需与其他条款合并 | 需要多条款组合才完整 |
| **1 主题提及** | 提到同一术语，但不足以回答所问步骤/条件 | 相关但不答问 |
| **0 无关** | 主题无关、范围不符或版本错误 | 不相关 |

> 检索指标口径：**Recall / Hit / MRR 以等级 ≥2 算"相关"**；nDCG 用增益 `2^grade − 1`。版本错误单独统计，不进 Recall 分母。

---

## 4. 五类查询及出题方法

| 类型 | 出题方法 | 判定要点 | 示例 |
| --- | --- | --- | --- |
| `exact_clause` | 直接给完整条款号 | 只测"精确回查"，gold 就是该条款，难度 easy | `query="4.2.2.2.2"` |
| `term` | 英文标准术语 / 标题 / 缩写 | 测词法+语义召回，gold 1–3 条 | `query="general registration"` |
| `paraphrase_zh` | 中文口语/同义改写，不出现规范原文词 | 测语义与跨语言，gold 与等价 `term` 题一致 | `query="手机注册过程中，鉴权这一步失败会怎么样"` |
| `cross_ref` | 答案要先命中源条款、再顺引用到目标规范 | gold 含源条款（2）+目标条款（3）；标注引用路径 | 23.502 注册流程 → 24.501 NAS cause |
| `no_answer` | 问语料内不存在的内容 | gold 空，正确行为是空结果，单独算"空结果正确率" | `query="PDCCH 的 CCE-to-REG 映射"` |

> `paraphrase_zh` 与 `term` 建议成对出（同一 gold，两种问法），这样能单独量化"跨语言增益"，正是 FTS5 弱、向量强的地方。

---

## 5. 目标分布（50 题起步，可扩到 100）

按规范 × 类型分配，保证覆盖面与可切片统计：

| 规范 | exact | term | para_zh | cross_ref | no_answer | 小计 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 23.501 | 1 | 2 | 2 | 1 | — | 6 |
| 23.502 | 1 | 3 | 3 | 2 | — | 9 |
| 23.503 | — | 1 | 1 | — | 1 | 3 |
| 24.501 | 1 | 3 | 3 | 2 | — | 9 |
| 33.501 | — | 2 | 2 | 1 | 1 | 6 |
| 38.413 | — | 1 | 1 | 1 | 1 | 4 |
| 29.502 | — | 1 | 1 | — | — | 2 |
| 29.503 | — | 1 | — | — | 1 | 2 |
| 29.509 | — | 1 | 1 | — | — | 2 |
| 29.510 | — | 1 | — | — | — | 1 |
| 29.518 | — | 1 | 1 | — | — | 2 |
| 29.500/507/531 | — | 1 | — | 1 | 1 | 3 |
| **合计** | 4 | 18 | 15 | 8 | 5 | **50** |

> 比例意图：`term`+`paraphrase_zh` 约 2/3（主测召回）、`cross_ref` 测引用补查、`no_answer` 测诚实降级、`exact_clause` 保回归。

---

## 6. 出题硬性规则

1. **单一、无歧义锚点**：每题 gold 必须能落到 `spec + clause`（可多条），否则弃题。
2. **防泄漏**：题目不要照抄条款原文句子，`paraphrase_zh` 尤其要改写；`term` 题允许用标准术语，但避免整句复刻。
3. **版本固定**：所有 gold 版本锁到第 1 节表内版本；同号不同版本命中算 `version_error`。
4. **可机判**：gold clause 用入库时的实际条款号字符串，评分脚本按 `spec_id + clause` 精确匹配（不模糊）。
5. **跨引用标路径**：`cross_ref` 题在 `notes` 里写清 `源条款 → [引用号] → 目标条款`，便于回溯和排查。
6. **no_answer 要真实**：确认该主题确实不在这 14 份内（如 RAN 物理层、其他 SDO、或已过滤的 23.502 非 AMF 条款），不要用"我觉得查不到"充数。

---

## 7. 完整示例（2 条）

### 示例 A · term（直接支撑）

```json
{
  "qid": "Q-0001",
  "query": "general registration procedure",
  "query_lang": "en",
  "query_type": "term",
  "spec_id": "23.502",
  "release": 17,
  "version": "17.15.0",
  "difficulty": "easy",
  "source": "clause-title",
  "gold_clauses": [
    {"spec_id": "23.502", "version": "17.15.0", "clause": "4.2.2.2.2", "relevance": 3, "version_error": false}
  ],
  "reference_answer": "TS 23.502 §4.2.2.2.2 General Registration 定义一般注册流程",
  "notes": "等价中文改写题 Q-0002：『手机开机注册的通用流程在哪个条款』，gold 相同"
}
```

### 示例 B · cross_ref（跨规范，注册→NAS cause）

```json
{
  "qid": "Q-0024",
  "query": "注册时 AMF 收到 Authentication Failure，UE 应回什么、5GMM cause 查哪里",
  "query_lang": "zh",
  "query_type": "cross_ref",
  "spec_id": "23.502",
  "release": 17,
  "version": "17.15.0",
  "difficulty": "hard",
  "source": "real-log",
  "gold_clauses": [
    {"spec_id": "23.502", "version": "17.15.0", "clause": "4.2.2.2.2", "relevance": 2, "version_error": false},
    {"spec_id": "24.501", "version": "17.18.1", "clause": "<5GMM cause 相关条款，以实际入库条款号为准>", "relevance": 3, "version_error": false}
  ],
  "reference_answer": "注册流程见 23.502 §4.2.2.2.2；Authentication Failure 的 5GMM cause 语义见 24.501 的 5GMM cause IE",
  "notes": "引用路径：23.502 注册流程 → [TS 24.501] → 5GMM cause IE。目标条款号待对照实际入库记录后回填"
}
```

---

## 8. 质量门槛与验收

- **起步 50 题**，人工标注后至少**第二名评审者交叉复核**，优先讨论 1/2 边界、版本差异、争议项。
- 双标一致可算 **Cohen's κ**；保留异议、证据与裁决记录，**评分脚本只消费冻结后的标签**。
- 冻结前不跑任何调参（避免"对着答案调"）；另留一组**未参与调参的题**做最终验收。
- 标注完成度要报告：Top-K 并集里未判定的条目，不要默认判无关；Recall 以"已标注相关条款"为分母。

---

## 9. 交付物清单

- [ ] `queries.jsonl`（题目卡，50 条起）
- [ ] `qrels.jsonl`（qid → 相关条款 + 等级，可由题目卡派生）
- [ ] `corpus_manifest.json`（14 份规范版本、条款数、向量数、模型摘要的冻结快照）
- [ ] 人工复核记录（争议项 + 裁决）
- [ ] 评测脚本（读上述文件，输出 Recall@5 / MRR@5 / nDCG@5 / Precision@5 / Hit@5 / 版本泄漏率 / 空结果正确率）

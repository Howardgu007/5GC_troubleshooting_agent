# 3GPP RAG 检索评测（rag-eval）

> 本目录提供「free5GC × 3GPP 排障 Agent」的条款检索、历史案例检索和四域回放评测。
> 结论可复现、口径明确，供简历引用与面试佐证。

## 历史案例检索与四域回放

在仓库根目录运行。Python 包、固定版本的 MCP 目录和本地 Git 对象按 [Agent README](../README.md) 准备。

```bash
python rag-eval/eval_history_cases.py
python rag-eval/replay_four_domains.py \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git
```

- [冻结的历史查询与标注](history-case-qrels-v1.json)对应仓库里 13 张公开案例卡。分别统计有相关案例时的 Hit@3、宏平均 Recall@3，在库内没有相关案例时返回候选的次数，以及适用判断高于或低于预期的次数。离线入口测 Agent 当前使用的 BM25，样本涵盖术语、自然改写、已观测鉴权事件和无相关案例。
- 四域回放包含全证据对照、移除 cause 行、AMF 提交冲突、3GPP 版本未索引、历史库不可用。验证真正的版本错误及独立证据保留。运行时提供 TS 23.502 V17.15.0，V17.99.0 用作未索引对照。
- 两条命令都可用 `--out path.json` 保存逐条结果。这些口径与下方 3GPP 条款检索评测分别记录。

### 四域引用审计

按 [Agent README](../README.md#validation-and-scope) 准备固定规范版本和 Git 对象，包括冲突对照用的另一条 AMF commit。

```bash
python rag-eval/audit_four_domains.py \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git \
  --out audit-replays.json
```

原始报告是正对照。修改报告时保持可信来源固定，分别错引另一 UE 的日志行、篡改规范版本和摘录、替换为另一个真实 AMF commit，以及交换历史案例链接。另有报告内运行版本与源码引用同时被改的对照。回源不可用组保留报告，分别撤去案例库和日志。验收要求审计通过原始报告，定位所有错配字段，并保留可独立核验的其他证据。

### 历史案例向量对照

启动本地 Ollama 并确认已安装 `qwen3-embedding:0.6b` 与 `bge-m3:latest`。从仓库根目录运行，`--model` 可指定单个已安装模型。

```bash
python rag-eval/compare_history_retrieval.py --out history-retrieval.json
python -m unittest discover -s rag-eval -p test_compare_history_retrieval.py -v
```

沿用同一份 13 张卡、18 道题及现场日志衍生的查询上下文。两路以标题、观测和术语锚点检索，在排名前过滤实现和已观测的鉴权阶段。向量使用原文和余弦相似度。混合将各路前 3 名等权融合，RRF 常数为 60。各路结果共用版本、鉴权协议和 NAS cause 的适用判断。结果 JSON 记录模型摘要、向量维度、输入 SHA-256 和逐题候选。

下表是一次本地运行的参考结果。中文改写组共 8 题，整体召回按 15 道有相关案例的查询取宏平均。

| 检索方法 | Hit@3 | Recall@3 | 中文改写 Hit@3 | 未命中的有相关案例查询 |
| --- | ---: | ---: | ---: | --- |
| SQLite BM25 | 13/15 | 86.67% | 6/8 | P04、P07 |
| Qwen3 0.6B 向量 | 14/15 | 93.33% | 7/8 | P08 |
| BM25 + Qwen3 0.6B RRF | 14/15 | 93.33% | 7/8 | P04 |
| BGE-M3 向量 | 14/15 | 93.33% | 7/8 | P04 |
| BM25 + BGE-M3 RRF | 14/15 | 93.33% | 7/8 | P04 |

五种配置的适用判断均与标注一致。三道无相关案例的查询在各配置下都返回了仅供参考的候选，因此这组结果只覆盖候选召回及适用判断。Qwen 向量召回 P04 后，等权 RRF 将它推到前三之外。Agent 继续使用 SQLite BM25，向量对照通过独立脚本运行。

## 3GPP 条款检索概览

**一句话结论**：在自建 50 题（46 道有答案、覆盖 6 份规范）评测集上，混合检索（BM25 + 稠密向量 + RRF）**Recall@5 = 81.16%、MRR@5 = 0.7152**，生产 FTS5 基线为 49.64%，提升 +31.5pp（≈1.64x），版本泄漏为 0。

---

## 一、语料

14 份 Release-17 规范（AMF/5GC 控制面子集），SQLite 6,043 条款、Milvus 6,897 向量片段。

| 规范 | 版本 | 条款 | 向量片段 |
| --- | --- | ---: | ---: |
| 23.501 | 17.15.0 | 679 | 985 |
| 23.502 | 17.15.0 | 859 | 297* |
| 23.503 | 17.11.0 | 128 | 237 |
| 24.501 | 17.18.1 | 960 | 1,406 |
| 29.500 | 17.16.0 | 181 | 251 |
| 29.502 | 17.14.0 | 265 | 406 |
| 29.503 | 17.22.0 | 778 | 862 |
| 29.507 | 17.11.0 | 67 | 83 |
| 29.509 | 17.12.0 | 130 | 143 |
| 29.510 | 17.16.0 | 300 | 413 |
| 29.518 | 17.18.0 | 500 | 611 |
| 29.531 | 17.12.0 | 104 | 122 |
| 33.501 | 17.16.0 | 329 | 258 |
| 38.413 | 17.15.0 | 763 | 823 |
| **合计** | — | **6,043** | **6,897** |

\* 23.502 的向量是 AMF 过滤子集（`amf-v1`），其余为 `amf-text-v1` 全文本。

## 二、评测集（qrels）

- 文件：`3gpp-rag-qrels-v0.1.json`，50 题。
- 46 道有答案 + 4 道无答案（范围外）。
- 类型：`exact_clause`(3) / `term`(27) / `paraphrase_zh`(10) / `cross_ref`(6) / `no_answer`(4)。
- 70 条 gold 条款，其中 60 条落在目标规范内（本轮计分）、12 条异规范（跨规范检索，另测）。
- 有答案题覆盖 6 份规范：23.501/23.502/23.503/24.501/33.501/38.413。
- 相关性 4 档（0–3），Recall/MRR/nDCG 以 ≥2 计相关；评分用复合键 `(spec_id, version, clause)`，错版错规范零得分并计泄漏。

## 三、复现命令

```powershell
# 词法基线 + 混合检索（Qwen dense 默认）
python design_res\rag-eval\eval_retrieval.py --top-k 5

# BGE-M3 dense 对照
python design_res\rag-eval\eval_retrieval.py --model bge-m3:latest --receipt-name bge-m3-receipt.json --top-k 5

# sparse 对照（先构建 sparse 索引）
python design_res\rag-eval\build_bge_m3_sparse.py
python design_res\rag-eval\eval_sparse.py --top-k 5

# 逐题 Top-5 + 状态落盘（可审计）
python design_res\rag-eval\eval_retrieval.py --top-k 5 --out perquery.jsonl
```

词法路默认走生产 `spec_rag.index.query_clauses`（`--lexical prod`），可用 `--lexical simple` 切换本地简化实现。

## 四、最终结果（Recall@5 / MRR@5 / nDCG@5）

| 模式 | Recall@5 | MRR@5 | nDCG@5 |
| --- | ---: | ---: | ---: |
| FTS5（生产 query_clauses） | 0.4964 | 0.4529 | 0.4542 |
| Qwen dense | 0.6630 | 0.5714 | 0.5660 |
| BGE-M3 dense | 0.7029 | 0.5659 | 0.5899 |
| BGE-M3 sparse | 0.7065 | 0.5391 | 0.5631 |
| dense + sparse | 0.7609 | 0.5975 | 0.6292 |
| **dense + FTS5（Qwen 与 BGE 相同）** | **0.8116** | **0.7152** | **0.7148** |

**分类型 Recall@5（词法 / dense / dense+sparse / dense+FTS5）：**

| 类型 | FTS5 | dense | dense+sparse | dense+FTS5 |
| --- | ---: | ---: | ---: | ---: |
| exact_clause | 1.0000 | 0.0000 | 0.3333 | **1.0000** |
| term | 0.5494 | 0.8333 | 0.8333 | **0.9074** |
| paraphrase_zh | 0.0000 | 0.6833 | 0.6500 | **0.6833** |
| cross_ref | 0.0000 | 0.5000 | **0.8333** | 0.5000 |

## 五、关键结论

1. **混合检索（dense + BM25）是默认最优**：Recall@5 0.81，比 FTS5 单路高 +31.5pp，比 dense 单路高 +10.9pp。
2. **换 dense 模型不是关键变量**：Qwen 与 BGE-M3 dense 的混合 Recall 都停在 0.81；BGE 在英文术语更强（0.73→0.83），Qwen 在跨引用与 MRR 更强。检索架构（哪条路做词法）比 embedding 模型影响更大。
3. **BGE-M3 原生 sparse 是更强的词法路**（0.71 vs FTS5 0.50，中文改写从 0→0.5、跨引用从 0→0.67），但 `dense+sparse`(0.76) 仍不如 `dense+FTS5`(0.81)——因为 dense 与 sparse 出自同一模型、信号相关，融合吃不到多样性红利；FTS5 的精确条款号/标题加权才是更互补的第三路。
4. **精确条款号该走结构化查询，不走融合**：剔除 3 道精确查号题后，dense+FTS5 与 dense+sparse 仅差 0.78pp（79.85% vs 79.07%）。生产 MCP 已按条款号做精确匹配，融合策略应只看自然语言查询。

## 六、已知边界（诚实口径）

- 评测集为**自建、单人标注**，尚未做双标一致性（Cohen's κ）；属本地探索性结果。
- 有答案题覆盖 **6/14 份规范**；`cross_ref` 的 12 条异规范 gold 本轮未计分（跨规范检索另测）。
- `no_answer` 题当前指向**未入库规范**，属空范围检查；近邻干扰（已入库但无答案）待补。
- 23.502 向量为 AMF 过滤子集，向量单路对 23.502 非 AMF 条款无覆盖（宏观覆盖上限 41/46）。
- 全部为单机本地验证，非多用户/生产环境。

## 七、文件清单

| 文件 | 作用 |
| --- | --- |
| `3gpp-rag-qrels-v0.1.json` | 评测集（50 题 / 70 gold） |
| `3gpp-rag-qrels-template-v0.1.md` | 出题清单模板 |
| `eval_retrieval.py` | 主评测（词法/向量/混合 + 绑定校验 + 逐题状态） |
| `eval_sparse.py` | sparse 五路对照评测 |
| `build_bge_m3_index.py` | BGE-M3 dense 索引构建（独立集合） |
| `build_bge_m3_sparse.py` | BGE-M3 sparse 索引构建（FlagEmbedding） |
| `5gca-rag-project-assessment-and-dod-2026-12-09.md` | 项目评估与完成定义 |
| `5gca-rag-eval-review-2026-12-09.md` | 外部评审意见与 P0/P1 发现 |

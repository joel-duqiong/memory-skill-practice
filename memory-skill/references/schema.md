# 存储模型、时序与召回公式

## SQLite 表

- `episodes`：一次写入的原始出处（source、occurred_at、content）；
- `entities`：scope 内的实体及别名（用于查询解析和过滤）；
- `facts`：带有效期的事实/偏好/决策/经验；
- `observations`：观察与心智模型（带 `evidence_ids`、`expires_at`）；
- `embeddings`：可选的本地 embedding 向量（`object_id`、`model`、`dim`、`vector` BLOB）；
- `documents`：摄入的长文档（如 OpenSpec 的 proposal/design/tasks/spec），带 `change_id`、`doc_type`、`summary`；
- `changes`：OpenSpec Change 记录（`scope`、`change_id`、`status=active/archived`、`archived_at`、`source_path`）；
- `facts_fts` / `observations_fts` / `documents_fts`：FTS5 trigram 全文索引。

## facts 关键字段

| 字段 | 含义 |
| --- | --- |
| `scope` | 隔离边界，如 `project:foo`、`user:default` |
| `kind` | `fact` / `preference` / `decision` / `experience` / `rule` / `workflow` / `test_case` |
| `subject`, `relation`, `object` | 结构化槽位；`subject_key`、`relation_key` 为归一化值 |
| `text` | 自包含事实文本 |
| `valid_from`, `valid_to` | 半开时间区间 `[valid_from, valid_to)`；`valid_to = null` 表示当前有效 |
| `recorded_at` | 写入时间 |
| `source`, `episode_id` | 出处与原始 episode |
| `confidence`, `importance` | 0–1 权重 |
| `status` | `active` / `superseded` / `invalidated` / `forgotten` |
| `superseded_by` | 接替它的事实 id |
| `functional` | 是否单值槽位；只有单值槽位才会触发冲突失效 |
| `verification_status` | `unverified`（默认）/ `verified` / `disputed` |
| `verified_at` | 最近一次验证时间；`dispute` 时清空 |
| `verification_note` | 验证说明或争议原因 |
| `source_trust` | 来源可信度 0–1，默认 0.7；参与召回微调 |

## 时序与状态规则

- 当前查询：`status IN ('active','superseded') AND valid_from <= at AND (valid_to IS NULL OR valid_to > at)`；
- 历史查询：同上，把 `at` 换成 `--as-of`；
- 变化查询：`valid_from > since` 或 `valid_to > since`（且时间不超过 `at`）；
- `forgotten` / `invalidated` 不进入普通召回；`evidence` 仍可查；
- `superseded` 的旧事实保留历史区间，所以历史查询仍可召回；
- `disputed` 事实仍在时间线上，但召回扣 0.20 分并进入 `warnings`，`--exclude-disputed` 可排除；
- `verified` 事实加 0.02 分；`source_trust` 以 0.7 为基准，按 `0.03 * (trust - 0.7)` 微调；
- `review` 默认返回 `disputed`，以及 `confidence < 0.75` 或 `source_trust < 0.5` 的 `unverified` 事实，并同时报告当前有效冲突。

## recall 打分

当前实现（`scripts/memory.py`）：

```text
score(fact) = 0.50 * lexical      # 词项/中文 bigram+trigram 匹配；FTS 命中加 0.15（无词法命中时给 0.30 保底）
            + 0.20 * entity       # 查询中出现的实体与 subject_key 精确匹配
            + 0.10 * recency      # 1 / (1 + days/90)，基于 valid_from
            + 0.15 * (confidence + importance)/2
            + 0.05 * kind_bonus   # preference/decision=1.0，其余 0.8
```

观察/心智模型：

```text
score(obs) = 0.55 * lexical
           + 0.15 * recency(updated_at)
           + 0.15 * confidence
           + 0.10 * min(evidence_count, 5)/5
           + 0.05 * kind_bonus     # mental_model=1.0，observation=0.8
```

### 可选混合召回（`recall --hybrid`）

先用 Ollama 的 `bge-m3` 把查询、事实、观察转成向量（已归一化，余弦相似度），把余弦映射到 0–1：

```text
semantic = clamp((cosine - 0.25) / 0.55, 0, 1)
```

混合打分：

```text
score_fact_hybrid = 0.30*lexical + 0.30*semantic + 0.15*entity
                  + 0.08*recency + 0.12*confidence_importance + 0.05*kind_bonus

score_obs_hybrid  = 0.35*lexical + 0.30*semantic + 0.12*recency
                  + 0.10*confidence + 0.08*evidence + 0.05*kind_bonus
```

候选门槛：有词法/实体命中，或 `semantic_cosine >= 0.35`；没有查询向量或没有存储向量时自动回退到纯词法/实体公式。输出会附带 `hybrid_active`、`embedding_model`、`notes`，命中混合模式时每条结果带 `semantic_cosine`。

召回步骤：

1. 解析 `--scope`、`--mode`、`--as-of/--since`、`--kind`；
2. 预过滤 scope、时间窗口、状态；
3. 候选：SQLite 过滤后的全部有效事实 + FTS5 命中 + 实体命中；
4. 词法打分（ASCII 词 + 中文 2/3-gram，中文不依赖分词器）；
5. 排序、截断 `-k`，并检测同一 `subject+relation` 下多个当前对象；
6. 返回带 id、来源、有效期、分数的 JSON。

## OpenSpec 知识飞轮

`ingest-openspec` 把 OpenSpec Change 目录转成：

| 来源 | 写入 |
| --- | --- |
| `proposal.md` / `design.md` / `tasks.md` / `specs/**/*.md` | `documents` + `documents_fts` |
| `### Requirement:`（ADDED/MODIFIED） | `facts.kind=rule`，`subject=capability`，`relation=requirement:<slug>` |
| `#### Scenario:` | `facts.kind=test_case`，`relation=scenario:<req_slug>:<scenario_slug>` |
| `## REMOVED Requirements` | 对应 `rule` 与相关 `test_case` 标 `invalidated`，`valid_to=生效日期` |
| `design.md` 的 `Decision:` / `决策` 小节 | `facts.kind=decision` |
| `design.md` 的 `Workflow:` / `流程` 小节 | `facts.kind=workflow` |
| capability + 反引号标识符 | `entities` |
| Change 目录 | `changes` 记录（`active` 或 `archived`） |

- 生效日期：归档目录 `archive/YYYY-MM-DD-<change-id>/` 自动取日期；否则取 `--effective-date` 或当天；
- 重复摄入：文档按 `scope+change_id+path` 更新，事实按原去重/冲突逻辑处理；
- 修改需求时，同 `subject(capability)+relation(requirement:<slug>)` 的新 `object` 会覆盖旧规则，保留历史 `as_of` 查询；
- `search-docs`：默认词法 + FTS5；加 `--hybrid` 时把文档按标题/段落切成 `doc_id#i` 分块，使用 `embeddings` 表中 `object_type='document_chunk'` 的向量，公式为 `0.50*lexical + 0.35*semantic + 0.075*recency + 0.075*verification`，并返回最相关分块作为 `snippet`；
- `review` 额外输出 `potential_rule_conflicts`：对 active 且非 disputed 的 `rule` 两两比较，若文本极性相反（允许/可以 vs 禁止/不能/不得/不允许等）且 token Jaccard ≥ 0.35，则提示潜在语义冲突；属于启发式候选，不替代人工/Agent 判断。

## P0 门禁

- `retain`：只接受 `verification_status` 缺省或 `unverified`；`verified/disputed` 必须通过 `verify`/`dispute` 单独变更；
- `openspec-bundle`：每篇文档输出 `anchors`（`rel_path#Heading`）；
- `validate-extraction --bundle ... --extraction ...`：
  - 字段白名单：未知字段报错；
  - `kind` 属于 `FACT_KINDS`，`text` 非空且 <= 2000 字符，疑似密钥拒绝；
  - `valid_from` 必填且合法，`valid_to > valid_from`；
  - `source_ref` 必填且必须存在于 bundle anchors；
  - 覆盖率：每个非 REMOVED 的 `Requirement:` → 至少一个 `rule`，`Scenario:` → 至少一个 `test_case`，design 的 `Decision:`/`Workflow:` → `decision`/`workflow`；
  - 失败时输出 JSON 报告并退出码 2；
- `check`：检查 SQLite `integrity_check`/`foreign_key_check`、悬空 `episode_id`/`superseded_by`、observation 证据、facts/documents FTS 一致性、active 功能冲突、verified 缺时间戳、孤儿文档、悬空 embedding、`events.jsonl` 合法性；失败退出码 2；
- `run_checks.sh`：统一跑 `py_compile` + 全部测试 + 现有 store 的 `check`。

## P1 门禁

- `sync-openspec --scope ... --openspec-dir ... [--include-active]`：扫描 `openspec/changes/archive/*`（默认）或 `active → archive` 顺序（`--include-active`），逐个调用 ingest；归档目录自动取日期；可重复执行（文档 upsert、事实去重）；
- `openspec_archive_hook.sh <scope> <openspec_dir>`：归档 hook 包装脚本，先执行 `sync-openspec`，再执行 `check --scope`；`MEMORY_DIR` 环境变量指定 store；
- `check-answer --scope ... (--text ... | --file ...)`：
  - 提取 `[F-xxxx]` / `[O-xxxx]` / `[D-xxxx]` 引用并查库；
  - errors（退出码 2）：`unknown_citation`、`inactive_citation`（forgotten/invalidated）、`disputed_citation_without_warning`（引用 disputed 但正文无“有争议/待确认/待核实/未确认/不确定/disputed/needs review”标记）；
  - warnings：`cites_superseded_fact`、`cites_expired_observation`、`out_of_scope_citation`、`no_citations`、`unresolved_conflict_in_scope`；
- 对抗测试：`test_16_adversarial_extraction_cases` 覆盖漏 Requirement、假日期（2026-02-30 / valid_to <= valid_from）、假 anchor、自盖 verified、未知字段、疑似密钥、错误/真实规则冲突。

## P2 门禁

- `review --semantic`：先用 `split_rule_condition_action` 按极性词（可以/不得/不能/禁止/允许/shall/must/...）切出条件与动作，再用本地 Ollama `bge-m3` 批量计算条件相似度与动作相似度；仅当极性相反且 `condition_cosine >= 0.85`、`action_cosine >= 0.85` 时输出语义冲突候选（`method=semantic`）；与词法命中合并为 `lexical+semantic`；Ollama 不可用时跳过语义部分并给出 `semantic_note`；
- 条件/动作拆分避免仅因“订单/取消”等共享领域词误报，例如“未支付订单可以取消” vs “已发货订单不能取消”不会被判冲突；
- `evaluate_gates.py` 自动产出 `gate-report.json` + `gate-report.md`：
  - 抽取门禁 8 个样例（合法、漏需求、漏工作流、伪造 anchor、缺 source_ref、假日期、自盖 verified、密钥+未知字段）；
  - 指标：`valid_extraction_coverage`、`mean_extraction_coverage`、`anchor_hallucination_rate`、`gate_decision_accuracy`；
  - 冲突评测 6 条规则、2 个真冲突对（1 个语义改写、1 个词法反极性），指标：`conflict_detection_rate`、`baseline_lexical_conflict_detection_rate`、`conflict_precision`、`conflict_false_positive_count`；
  - 当前合成样例报告：coverage=1.0、mean_coverage=0.917、anchor_hallucination_rate=0.0435、gate_accuracy=1.0、conflict_recall=1.0（词法基线 0.5）、precision=1.0、fp=0（`semantic_enabled=true` 时）。

## P3 门禁

- `check-answer --semantic`：按句子拆出引用所在句，去掉 `[F-...]` 标记后与证据做 `bge-m3` 余弦（文档取各分块最大值）：
  - `< 0.58` → error `citation_low_support`（退出码 2）
  - `[0.58, 0.70)` → warning `citation_weak_support`
  - `>= 0.70` → 通过
  - 输出每个 citation 的 `support_cosine` 与 `support_thresholds`；可用环境变量 `MEMORY_SUPPORT_LOW_THRESHOLD` / `MEMORY_SUPPORT_WEAK_THRESHOLD` 覆盖；Ollama 不可用时 `semantic_support_unavailable` warning；
  - 真实校准（`test-project/calibrate_thresholds.py`，只读本地真实资产库，默认 `~/prompts/prompts`）：109 篇真实资产卡、97 篇有可用段落、161 正例 / 161 同分类困难负例；正例 median 0.815、负例 median 0.604；旧阈值 0.45/0.60 的负例放行率 51.5%，新阈值 0.58/0.70 将负例放行率降到 11.8%，正例误报率保持 0.0%；
- `gate --scope ... [--bundle ... --extraction ...] [--answer-text/--answer-file ...] [--semantic]`：统一编排 `db_check` → `extraction_validation` → `conflict_review` → `answer_check`，任一失败退出码 2；
- `gate-config.json` + `evaluate_gates.py --check`：阈值化门禁（`valid_extraction_coverage >= 0.95`、`mean_extraction_coverage >= 0.85`、`anchor_hallucination_rate <= 0.10`、`gate_decision_accuracy >= 1.0`、`conflict_detection_rate >= 0.90`、`conflict_precision >= 0.99`、`conflict_false_positive_count <= 0`、要求语义冲突可用）；任一失败退出码 2；支持 `--config`、`--json-out`、`--md-out`。

## 升级方向

- 数据量大时：把候选生成改为 SQL + FTS5 + `sqlite-vec`/FAISS/Chroma 等向量索引；当前小规模由 SQLite BLOB + 纯 Python 余弦计算；
- 中文检索：当前 Python 词法打分已覆盖常见短句；`--hybrid` 已接入本地 Ollama `bge-m3`，可覆盖改写/同义表达；
- 多跳查询：基于 `entities` 和事实做 1 跳扩展；当前版本未实现图遍历；
- reflect：当前由 Agent 基于 `reflect` 证据包生成观察后写回，避免在召回路径里调用 LLM。

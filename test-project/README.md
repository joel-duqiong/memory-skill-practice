# memory-skill 独立测试项目

这个目录用于验证 `../memory-skill/` 是否能作为独立 Skill 包工作，不会修改主 Prompt 资产库。

## 目录

```text
test-project/
├── tests/test_memory_skill.py   # 端到端测试（subprocess 调 CLI）
├── fixtures/openspec/           # OpenSpec Change 测试样例（含 archive）
├── demo.py                      # 演示脚本：写入、召回、反思、导出
├── show_effect.py               # 演示脚本：词法 vs 混合召回对照
├── show_openspec_flywheel.py    # 演示脚本：OpenSpec 知识飞轮
├── benchmark_recall.py          # 词法 vs 本地 embedding 混合召回小评测
├── benchmark-results.json       # 最近一次召回评测结果（含逐条明细）
├── evaluate_gates.py            # P2 门禁评测：覆盖率 / anchor 幻觉率 / 冲突检出率
├── calibrate_thresholds.py      # 用本地真实资产卡校准引用支撑阈值（默认 ~/prompts/prompts）
├── calibration-report.json      # 真实校准结果（分布、阈值、指标、样例）
├── calibration-report.md        # 真实校准报告（Markdown）
├── gate-config.json             # P3 阈值门禁配置
├── gate-report.json             # P2/P3 评测结果（含阈值判定与逐条样例）
├── gate-report.md               # 评测报告（Markdown 表格）
├── demo-memory/                 # demo.py 生成的数据（可随时删除重建）
├── effect-memory/               # show_effect.py 生成的数据
├── openspec-memory/             # show_openspec_flywheel.py 生成的数据
└── benchmark-memory/            # benchmark_recall.py 生成的数据
```

## 运行测试

```bash
cd test-project
python3 -m unittest discover -s tests -v
```

当前测试覆盖：

1. `init`、启发式抽取写入、中文/英文检索、scope 隔离、无关查询；
2. 时序事实：历史 `as_of` 召回、重复去重、冲突失效旧事实、`changed` 查询、别名实体匹配、`evidence` 溯源；
3. 多值关系（`functional: false`）不互相覆盖、不误报冲突；
4. `reflect` 证据包、观察/心智模型写入与召回、按类型过滤、过期观察不召回；
5. `correct` 纠错、`forget` 遗忘、Markdown 导出、`events.jsonl` 审计；
6. 独立抽取器 CLI、无结构自由文本事实、自由文本去重；
7. 可选本地 embedding：若 Ollama 可用，测 `embed` 和 `--hybrid` 语义召回；不可用则自动跳过；
8. `verify / dispute / review`：验证状态、来源可信度、争议降权与召回警告、`--exclude-disputed`、低置信待复核、`reflect` 排除争议事实；
9. OpenSpec 知识飞轮：摄入 `proposal/design/tasks/specs`，生成 `rule / test_case / decision / workflow`、实体与文档索引；验证重复摄入去重、归档 `MODIFIED / REMOVED` 的时序覆盖、文档检索和移除失效；
10. `openspec-bundle` + 文档分块 embedding + `search-docs --hybrid`（本地 Ollama 可用时）；
11. 规则潜在冲突检测：正反极性 + 高词法重叠，`review.potential_rule_conflicts`；被 `dispute` 后不再参与冲突提示；
12. P0 抽取门禁：`retain` 拒绝自声明 `verified/disputed`；`validate-extraction` 校验 Schema、anchor、字段白名单、OpenSpec 覆盖率，缺覆盖/伪造 anchor/自声明 verified 均失败退出 2；
13. P0 健康检查：`check` 检测悬空 `episode_id`/`superseded_by`、有效功能冲突等并返回退出码 2；
14. P1 归档 hook：`sync-openspec --include-active` 按 active → archive 顺序摄入；`openspec_archive_hook.sh` 摄入后自动 `check`；
15. P1 答案校验：`check-answer` 拒绝未知引用、`forgotten/invalidated` 引用、引用 disputed 但无争议标记；对 superseded/过期/无引用给 warning；
16. 对抗样例：漏 Requirement 覆盖、假日期 2026-02-30、`valid_to <= valid_from`、假 anchor、自盖 verified、未知字段、疑似密钥、真实/无关规则冲突；
17. P2 语义冲突：`review --semantic` 使用本地 `bge-m3`，命中“已支付订单可以申请退款” vs “完成付款的订单不得办理退款”改写冲突，且不误报共享“订单/取消”的非冲突规则；
18. P2 自动评测报告：`evaluate_gates.py` 生成 `gate-report.json/.md`，校验覆盖率、anchor 幻觉率、门禁判定准确率、冲突 recall/precision/false positives；
19. P3 引用支撑度：`check-answer --semantic` 正确引用高 cosine 通过，张冠李戴引用报 `citation_low_support` 退出 2；
20. P3 阈值门禁：`evaluate_gates.py --check` 正常阈值通过；严格不可能阈值（mean coverage >= 0.99）退出码 2 并报告 failing metric；
21. P3 统一 gate：`memory.py gate` 串联 db_check / extraction_validation / conflict_review / answer_check；抽取或答案任一失败整体退出 2；
22. 真实数据校准同步：读取 `calibration-report.json`，校验 109 篇真实资产卡 / 161+161 样本、阈值 0.58/0.70 与 `memory.py` 常量一致。

总门禁脚本在实践根目录：`../run_checks.sh`（py_compile + 22 个测试 + 现有 store 的 `check` + `evaluate_gates.py --check`）。

## 真实数据阈值校准（引用支撑度）

`calibrate_thresholds.py` 只读本地真实资产库（默认 `~/prompts/prompts`，可用 `--corpus` 或 `MEMORY_CALIBRATION_CORPUS` 覆盖）：

- 语料：109 篇 Markdown，97 篇有 >=2 个段落块；
- 样本：161 正例（真实句子 ↔ 同资产证据块，Jaccard ≥ 0.08）+ 161 困难负例（同分类他资产最相似块）；
- 分布：正例 median 0.815 / P10 0.669；负例 median 0.604 / P90 0.702；
- 阈值规则：low 取“正例误报率 ≤ 1%”下的最大值；weak 取“正例通过率 ≥ 80%”下的最大值（尽量压低负例放行）。

| 阈值 | 正例误报(<low) | 正例通过(>=weak) | 负例误报(<low) | 负例放行(>=weak) |
| --- | ---: | ---: | ---: | ---: |
| 旧 0.45 / 0.60 | 0.0% | 98.8% | 3.1% | 51.5% |
| 校准 0.58 / 0.70 | 0.0% | 80.8% | 41.0% | 11.8% |

说明：这是基于真实资产文本的代理标签（非人工蕴含标注），困难负例本身主题也很接近；它校准的是“引用相关性/支撑度”，不是逻辑蕴含矛盾判断。

## P2 门禁评测结果（合成样例）

| 指标 | 结果 |
| --- | ---: |
| 有效抽取覆盖率 | 1.000 |
| 平均抽取覆盖率（全部样例） | 0.917 |
| anchor 幻觉率（缺/假 source_ref 占比） | 0.0435（2/46） |
| 门禁判定准确率 | 1.000 |
| 冲突检出率（语义升级） | 1.000 |
| 冲突检出率（纯词法基线） | 0.500 |
| 冲突 precision | 1.000 |
| 冲突误报数 | 0 |

## 运行本地 embedding 评测

前置：本机 Ollama 已有 `bge-m3`（`ollama list` 可见）。

```bash
python3 benchmark_recall.py
```

当前小评测（22 条事实、28 条查询，其中 12 条关键词型、16 条语义改写型；**自建合成集，只用于相对比较，不等同 LongMemEval/LoCoMo**）：

| 方法 | 总体 Recall@1 | 总体 Recall@3 | 总体 MRR | 语义改写 Recall@1 | 语义改写 Recall@3 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 纯词法/实体 | 0.500 | 0.500 | 0.500 | 0.125 | 0.125 |
| `bge-m3` 混合 | 0.893 | 1.000 | 0.940 | 0.812 | 1.000 |

- 关键词/实体型 12 条：两种模式都是 Recall@1 = 1.0；
- 平均单次 recall（含进程启动）：纯词法约 40 ms，混合约 112 ms；
- 首次给 22 条事实补向量约 0.7 s（本机 `bge-m3`，Ollama `/api/embed`）。

说明：这不是生产准确率，只是验证“加本地 embedding 是否有收益”的小样本对照；你的真实数据需要建自己的评测集。

## 运行 OpenSpec 知识飞轮演示

```bash
python3 show_openspec_flywheel.py
```

会摄入 `fixtures/openspec/changes/add-order-cancel`，再摄入归档的 `2026-12-19-update-order-cancel`，输出：

- 4 篇文档（proposal/design/tasks/specs）与 6 条自动抽取事实（rule/test_case/decision/workflow）；
- `search-docs` 命中 design 文档；
- 归档后 `Order cancellation` 规则被新版本覆盖，`as_of 2026-12-15` 仍能召回旧规则；
- `Order audit log` 被 `REMOVED` 后当前召回为 0。

## 运行演示

```bash
python3 demo.py
```

会重建 `demo-memory/`，并验证：

- 当前召回使用新偏好；
- `as_of 2026-12-01` 召回旧偏好；
- `changed since 2026-12-14` 同时看到旧事实失效和新事实生效；
- 观察层在“协作偏好”查询中排在事实之前；
- 旧事实的 `evidence` 能追溯来源 episode；
- 生成 `demo-memory/memory.md`。

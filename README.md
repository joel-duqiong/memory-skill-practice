# Memory Skill 实践项目

本目录是一个独立实践区，**与个人 Prompt 资产库完全分离**：

- `memory-skill/`：可直接使用的本地时序记忆 Skill 包；
- `test-project/`：独立的测试项目，所有测试与演示数据只写入 `test-project` 自己下面。

## 一键运行

```bash
cd test-project
python3 -m unittest discover -s tests -v   # 22 个端到端测试（含对抗样例与校准同步）
python3 demo.py                            # 示例写入 demo-memory/ 并导出 memory.md
python3 show_effect.py                     # 查看词法 vs 混合召回对照
python3 show_openspec_flywheel.py          # 查看 OpenSpec 知识飞轮
python3 benchmark_recall.py                # 重跑 22 条事实 / 28 条查询的小评测
python3 calibrate_thresholds.py            # 用本地真实资产卡校准引用支撑阈值（默认读取 ~/prompts/prompts）
python3 evaluate_gates.py --check          # P2/P3 门禁评测 + 阈值检查 → gate-report.json/.md
../run_checks.sh                           # 总门禁：py_compile + 22 测试 + store check + 阈值评测
```

## Memory Skill 用法

```bash
export MEMORY_DIR="/你的/知识库/memory"
python3 memory-skill/scripts/memory.py init
```

核心命令：

| 命令 | 作用 |
| --- | --- |
| `retain` | 写入事实/偏好/决策/经验，自动去重、处理时间冲突 |
| `recall` | 当前召回、历史 `as_of` 召回、变化 `changed` 召回 |
| `reflect` | 取证据包，或写入带证据的观察/心智模型 |
| `verify` / `dispute` | 标记事实已验证/有争议，可调来源可信度 |
| `review` | 查看待复核队列（争议、低置信、有效冲突） |
| `correct` / `forget` | 纠错与遗忘 |
| `evidence` | 查看事实和原始 episode 出处 |
| `embed` | 可选：用本地 Ollama `bge-m3` 给事实/观察补 embedding 向量 |
| `recall --hybrid` | 可选：词法/实体 + 本地 embedding 混合召回 |
| `ingest-openspec` | 摄入 OpenSpec Change，自动抽规则/测试场景/决策/流程和文档 |
| `openspec-bundle` | 输出 OpenSpec 文档 + anchors + 抽取 Schema + 指令，交给 Agent 自己抽取 |
| `validate-extraction` | P0 门禁：校验 Schema、source_ref anchor、OpenSpec 覆盖率、禁止自声明 verified |
| `sync-openspec` / `openspec_archive_hook.sh` | P1：归档 Change 批量摄入 + 自动 check |
| `check-answer` | P1：答案引用校验、disputed 未标注检查、历史/过期/冲突提示 |
| `review --semantic` | P2：bge-m3 条件/动作语义冲突检测（与词法合并） |
| `evaluate_gates.py --check` | P2/P3：自动产出评测报告并按 `gate-config.json` 阈值判定，失败退出 2 |
| `check-answer --semantic` | P3：引用支撑度校验（bge-m3 句子 vs 证据，阈值 0.58/0.70 已用真实资产库校准） |
| `calibrate_thresholds.py` | 用本地真实资产卡校准引用支撑阈值，生成 `calibration-report.json/.md` |
| `gate` | P3：统一编排 db_check / extraction_validation / conflict_review / answer_check |
| `search-docs` | 检索摄入的长文档；`--hybrid` 使用文档分块 embedding |
| `review` | 待复核队列 + 潜在规则冲突检测 |
| `check` | P0 健康检查：完整性、悬空引用、FTS、有效冲突、事件日志、embedding 引用 |
| `export` / `stats` | 导出 Markdown、查看统计 |

## 设计说明

- 数据只落在本地 `memory.sqlite3` + `events.jsonl`，不依赖 MCP 或常驻服务；
- 事实带 `valid_from` / `valid_to`，新事实覆盖旧事实时旧事实失效而不删除；
- 默认由 Agent 按 `memory-skill/references/extraction.md` 的 Schema 抽取事实；
  `--text` 的启发式抽取用于演示/简单句子；
- Embedding 是可选的：不装/不用不影响核心写入、去重、时序与词法/实体召回；
  启用后仅增加语义改写查询的召回能力；当前用 SQLite BLOB 存向量，未依赖 `sqlite-vec`；
- P0 门禁：`retain` 只能写 `unverified`；Agent 抽取必须通过 `validate-extraction`（Schema + anchor + 覆盖率）；`run_checks.sh` 统一跑测试和 `check`；
- P1 门禁：`sync-openspec` 归档包装 + `openspec_archive_hook.sh`；`check-answer` 校验答案引用与争议标注；测试集含伪造 anchor、漏需求、假日期、自盖 verified、错误冲突等对抗样例；
- P2 门禁：`review --semantic` 用本地 `bge-m3` 对规则“条件 + 动作”做语义冲突检测；`evaluate_gates.py` 输出 `gate-report.json/.md`（覆盖率、anchor 幻觉率、冲突检出率）；
- P3 门禁：`check-answer --semantic` 校验引用支撑度；`gate` 统一编排四类检查；`gate-config.json` 阈值化门禁（`evaluate_gates.py --check` 失败退出 2）；
- 详细操作规则见 `memory-skill/SKILL.md`。

## License

MIT — see [LICENSE](LICENSE).

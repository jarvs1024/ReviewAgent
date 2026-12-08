# Changelog

格式参考 [Keep a Changelog](https://keepachangelog.com/)，版本号遵循语义化版本。
本文件记录**用户可见**的变更；内部重构细节见 `.superpowers/sdd/` 下的任务记录。

## Unreleased

### Added

- **人工重试失败的检视命令**：新增 `POST /api/v1/telemetry/mrs/{project}/{iid}/retry`
  （body `{command, run_id?, actor_username?}`），供 TestMate 看板在运行历史里对
  `failed` 的 run 点「重试」。行为：只入队（`triggered_by=manual-retry`），复用
  `/webhook` 的 chain job 与同 MR 去重/lock；带 `run_id` 时校验归属与状态，已有在途
  任务返回 409。注意重跑按 MR **当前 HEAD** 执行，不是重放失败那次的旧 commit。

### Fixed

- **历史忽略现在真正注入当前 MR 的后续检视**：修复 dismissal context 未传规则键、
  导致检索条件为空的问题，并把忽略指纹限定到 `project_id + mr_iid`；chunk、batch、
  单文件三条 prompt 路径都会注入当前 MR 的历史忽略，不跨 MR 复用。
- **单文件 MR 未变更时不再重复调用 LLM**：单文件捷径移到增量复用判断之后；文件 blob
  未变时直接复用上轮结果，文件真正变化时仍走原基类捷径，避免重复 push 或 `/adopt`
  后内容未变触发全量检视。
- **improve 全部 LLM 分片失败时不再冒充「成功 / 未发现问题」**：失败分片此前只打日志、
  用空结果占位，`merge_chunks` 把空结果包装成「未发现问题」，run 仍记 `success` ——
  实测 MR !1312 在 qoder-sdk 额度耗尽时，describe 正确 failed，improve 却报
  success（0 token / 0 建议）并照常发布汇总 note，故障被静默掩盖。现在：
  全部 chunk 失败 → 抛出最后一次的错误，run 记 `failed`（不再发布汇总）；
  部分分片失败仍是 success，但汇总 note 会注明「N/M 个分片调用失败，检视结果可能不完整」。
- **检视汇总的「采纳率」不再出现两个口径**：`/api/v1/telemetry/mr/{proj}/{iid}/stats`
  此前用 `adopted / processed`（不含待处理），而「检视汇总」note 与周报用
  `applied / 总建议数`（含待处理）—— 同一份数据能算出两个数：
  实测 MR !8 是 7.1% vs 25.0%、MR !9 是 20.0% vs 50.0%、p31 项目级是 5.5% vs 50.0%
  （差 9 倍）。现在 `/stats` 与汇总表**同源同口径**：数据统一走
  `list_latest_by_cohort`（同 cohort 只算最新一条、排除 superseded），
  采纳率统一为 `applied / 总建议数`。`processed` 字段保留（它表达「已处理建议数」，
  与采纳率分母语义不同）。
- **检视汇总不再丢掉「HEAD <短码>」行**：`/dismiss`、`/adopt`、UI Apply、
  GitLab 直接 resolve、`auto_detect_applied`、reconciler 这 6 条状态迁移路径
  刷新汇总时都不传 `head_sha`，导致汇总表底部的 commit 标记被整行抹掉 ——
  用户看到「2 条已采纳」却无法确认这是基于哪个 commit。实测 p31 MR !9：
  `/dismiss` 前有 `HEAD e866ffc`、`/dismiss` 后消失。存量 52 个有汇总 note 的 MR 里
  **19 个已中招（36.5%）**。现在 `publish_overview` 在 `head_sha` 缺失时自动补当前
  MR head（一处改动覆盖全部 6 个调用点 + 运维脚本），取不到时降级、不阻塞发布。
- **运维脚本 `refresh_overviews.py` 不再抹掉「最后新增 N 条」**：重刷时原先固定传
  `inline_posted_count=0`，把用户判断「这轮检视新增了几条」的唯一线索清零；
  现在原样保留已发布的数值。同时判定逻辑新增「缺 HEAD 行也算对不上」——
  旧判定只比对「总建议数」，那 19 个存量 MR 的总数是一致的，
  **修复比例 0/19**，永远挑不出来。
- **看板作者分布 / MR 数被 200 条窗口截断**：`/metrics/authors` 改为全表 SQL 聚合
  （新增 `merged_count`、建议状态计数、`runs_by_command`），`/metrics/overview` 增加
  全表 `mrs` 状态计数；TestMate 网关的作者分布与顶部 MR 卡片改为直连这两个字段，
  不再拉 `/mrs?limit=200` 自行汇总。MR 超过 200 后统计不再少算。
- **安全类不再误报**：`ssd-python-autotest` 场景（内网测试台上的仓库内部自动化测试代码，
  无对外攻击面）下，命令 / SQL 注入、明文凭据、越权、路径穿越、不安全反序列化、弱哈希、
  敏感信息外泄、文件权限过宽等**安全类**候选不再产出 suggestion；三方依赖未锁版本、
  强绑系统独有命令无多系统兼容兜底等**依赖环境类**同样不报。
  **不受影响**：硬件数据类（`R-DATA` / `R-NVME`）与全部强制例外（数据/硬件损坏、
  假通过假失败、资源泄漏、caller 失配、会误导的注释、仓库自定义规则）**照常报**。
  口径写在 `profiles/ssd-python-autotest/rules/noise_boundary.md`，逐条实测记录见
  `docs/VERIFICATION.md` §16.1 / §16.3。
- **note 触发的命令不再并发写 MR 标题**：`/describe` / `/improve` 经评论入口触发时，
  现在与链式路径**共用同一把 per-MR 锁**（拿不到锁就拒绝执行，不裸跑）。
  此前 note 路径不取锁，cooldown 只挡入队不挡执行 —— 排队中的 note 任务与链式任务
  重叠跑时，GitLab 标题与 telemetry 标题的「最后写入者」可能不同，造成两者永久漂移。
- **周报目标项目修正**：`REVIEWAGENT_WEEKLY_TARGET_PROJECT_ID` 由 `34` 改为 `31`
  （`config/instance.env` 与入库的 `config/examples/instance.env.example` 同步）。
  原值指向一个已被删除的 E2E 临时项目，GitLab 上已 404。
- **E2E 的 Apply 模拟用错范围语义**：`apply_closure` 特性此前按 `target_line_end`
  （存的是**新代码**跨度）打补丁，1→N 多行替换时会多删原代码之外的行、把文件改坏，
  导致特性误报红。改为按 `existing_code` 的实际行数替换 —— 与 GitLab 真实 Apply 同语义。
- **生产侧 agent 注册表物化与漂移校验闭环**：`deploy.sh` 第 8 步此前**只在**
  `LLM_PROVIDER=qodercli` 时同步 `.qoder/agents`，生产推荐的 `qoder-sdk` 整个跳过；
  而 `.qoder/` 在 `.gitignore` 里，`git pull` / `rsync` 也不会把它带到生产机 ——
  结果是**生产永远没有子代理注册表**，且没有任何校验会报。现在改为无条件物化，
  物化后按**内容**校验漂移（`scripts/ops/check_agent_drift.py`），**漂移即中止部署**；
  `deploy/verify.sh` 新增对应的部署后复检项，`deploy/preflight.sh` 的注册表体检
  也从 provider 分支里提出来（两种 provider 都需要它）。
- **`/adopt` 统计口径**：校验失败（`same-head` / `content-unavailable` /
  `target-unchanged`）或目标已 dismissed/resolved 的 `/adopt` 仍保留审计行，
  但不再计入 `suggestion_stats` / `suggestion_metrics` 的 `action_counts.adopted`，
  避免采纳数虚高（原始行仍可用 `list_suggestion_actions` 追溯）。
- **检视发现不再"降级为摘要文字"**：通用规则 prompt 要求 diff 内每个发现都产出
  suggestion（数量 / 单文件上限由程序截断，模型不再自行把 medium/low 降级）；
  validation 的 `ℹ️ 另有 N 条…` 截断提示、`> 跨文件影响:` / `> 无法自动应用:`
  行现在会保留在「改进总览 V{N}」里，不再静默丢失。
- **显式 `/describe` 可刷新**：评论触发的 `/describe`（`triggered_by=note`）不再被
  "已生成过描述"的一次性守卫拦截；自动链（open/push）仍然只改一次标题 / 描述。

### Changed

- **`/review` 命令不再规划**：深度代码检视命令确定不实现，README 的「未实现」标注与
  路线图条目已删除。该命令**从未有过实现**（无 `commands/review.py`、webhook 不识别
  `/review`、`prompts/` 下无对应规划），因此本次只涉及文档与一处注释，无代码行为变化。
- **周报规则动作单一来源**：`rules/rule_actions.yaml` 成为规则键 → 跟进动作的
  唯一来源，周报确定性渲染与 `weekly_inspection_summary` 的 LLM user prompt
  均从该文件注入；删除 prompt 内重复的动作清单、`telemetry.py` 的规则键列表和
  `renderer.py` 里硬编码的 `R-OTHER` 动作。动作表补充 `R-OTHER` 兜底项。
- **规则相关文件统一到 `rules/`**：`dynamic_rules.yaml` 与 `rule_actions.yaml`
  从场景包根目录 / `reporting/` 迁入 `rules/`，删除 `reporting/` 目录与
  `profile.yaml` 的 `reporting` 声明块。规则动作表改为固定路径
  `rules/rule_actions.yaml`（存在即加载并计入 profile 指纹），`reporting`
  仅保留 review.yaml 的展示/扫描调参。
- **场景包 prompt 归类**：`prompts/` 根目录只保留对外 prompt（`improve` / `describe` /
  `weekly_*`），内部装配片段收进 `prompts/blocks/`，按 `<!-- @section:name -->`
  分节存放在 `review.md`（chunk / batch / rules_*）、`source.md`（源码上下文变体）、
  `dynamic.md`（跨文件引用）三个文件里；模板数从 19 降到 9，渲染结果逐字节不变
  （golden / legacy 对照全绿）。`dynamic_rules.yaml` 的模板字段支持 `path#section`，
  `sync_qoder_agents` 也不会再把内部片段物化成伪 agent。
- **文档与代码对齐**：README / QUICKSTART / DEPLOYMENT / LLM_PROVIDER_ADAPTER 补充
  `qoder-sdk`、场景包 prompt 路径（`profiles/<profile>/prompts/`）、`deploy.sh`
  十阶段与各配置键的平面归属/必填范围；`telemetry` README 修正 `triggered_by` 取值、
  credits 来源与测试计数；`instance.env.example` 的 `LOG_ROTATION` 可选值改为
  `single|none`。
- **prompt 只保留场景库一份**：删除 `reviewagent/prompts/` 兼容门面（`loader.py`
  与 6 个与场景库逐字节重复的 prompt）及场景库中已失效的
  `prompts/_general_rules_block.md`。prompt 统一由 `reviewagent/scenario/prompts.py`
  按 `profile.prompts` 解析；通用规则正文的唯一来源是 RuleSet 的 `verbatim_body`
  （`_general_rules_text` 不再回退旧 loader，resolver 异常直接抛出）。
- **仓库规则目录与前缀全部配置化**：规则只来自被检仓库根目录下 `repo_context_rules_dir`
  配置的目录（默认 `.agents/rules`，`REPO_CONTEXT_RULES_DIR` 可改，空=关闭），
  运行时**递归扫描**其中所有 `.md`（≤60 个文件、单文件 ≤512KB），不再读取
  `AGENTS.md` 或跟随 Markdown 链接。运行时生成 `<rule_index>`（键/级别/标题），
  截断时模型仍能拿到完整键清单。规则键前缀以 `rule_keys.repo_prefix`
  （`RULE_KEY_PREFIX` / `review.yaml`）为唯一来源：默认 `auto` 识别任意
  `<大写前缀>-RULE-<键>`，也可配 `SSD` / `SSD-RULE`（归一化等价），并同步约束
  装配校验、严重度豁免、评分与规则索引抽取。`review.yaml` 新增开放
  `rule_keys.repo_prefix`；`repo_context.files` 与 `REPO_CONTEXT_FILES` 移除。
  仓库规则新增/删除/改写无需改工具代码；规则来源随被检仓库默认分支实时生效。
- **场景配置两层收敛（删除 preset/extends 层）**：`profiles/_presets/` 与
  `profile.yaml` 的 `extends` 继承机制移除——其全部取值与 schema 默认值逐项相同，
  属纯重复定义。生效优先级收敛为 **schema 默认值 <
  `config/profiles/<name>/review.yaml` < env**；`profile.yaml` 只保留身份 + 内容键
  （含从 preset 提升的顶层 `test_paths`），调参组写入 `profile.yaml` 会启动报错并
  提示迁移；`_shared/` prompt 兜底目录一并删除。`config show --sources` 来源标签
  收敛为 `env / config / profile / default`。

### Added

- **运维脚本 `scripts/ops/`**：
  - `check_agent_drift.py` —— 核对部署态 `.qoder/agents/*.md`（QoderCLI ACP server 启动时
    读取的**子代理注册表**）与 `profiles/<profile>/prompts/*.md` 是否一致，按**内容**比对
    （不看 mtime，因为物化脚本本身就是按 mtime 增量写的）；退出码 `0` = 一致，`1` = 缺失 /
    内容漂移。已接进 `scripts/restart_local.sh`（漂移即中止启动）、`deploy.sh` 第 8 步
    （漂移即中止部署）与 `deploy/verify.sh`（部署后复检）。
  - `refresh_overviews.py` —— cohort 口径迁移后重刷历史 MR 的「检视汇总」note；
    默认 dry-run（只报告哪些 MR 的汇总数字对不上），`--apply` 才真的重刷，幂等。
- **`/readyz` 回显生效场景包指纹**：200 响应新增 `profile` / `profile_fingerprint`
  （服务进程实际加载的内容），可与磁盘当前指纹核对；全量档 E2E 预检据此新增
  `profile.freshness` 检查——改完 prompts/profile 忘记重启本地栈时立即失败并提示
  重启，而不是等队列 job 被 `job.profile_mismatch` 拒绝后超时。
- **`profile list` / `profile switch` CLI**：`reviewagent profile list` 列出可用
  场景包（`*` 标记当前生效）；`reviewagent profile switch <name>` 校验目标场景包
  后原位改写 `instance.env` 的 `REVIEW_PROFILE` / `REVIEWAGENT_DATA_DIR`（保留注释
  /顺序/权限，原子替换），目标数据目录已绑定其它场景包时拒绝执行，并按平台打印
  重启提示——换场景不再需要手改 env 文件。
- **`config/` 用户配置目录**：用户改配置只需看 `config/`。`config/instance.env`
  （实例平面，含密钥、不入库）承载 GitLab / LLM / Redis / 周报投递；
  `config/profiles/<name>/review.yaml`（场景平面，可入库）覆盖检视范围 / 打分 /
  限额 / 上下文；模板见 `config/examples/instance.env.example`，配置地图见
  `config/README.md`。只写非默认值，注释必须单独成行（systemd 不剥离行尾 `#`）。
- **场景包（profile packs）**：`profiles/` 下的 profile 包（`profile.yaml` + prompts +
  规则 + 动态规则）在启动时装配，由 `REVIEW_PROFILE` 选择；新增场景只需加数据，
  不改引擎代码。首期内置 `ssd-python-autotest`。
- **单一配置 schema 与三平面**：`reviewagent/settings/schema.py` 是默认值的唯一来源，
  `binder` 是唯一 env 解析入口。实例平面（`config/instance.env`）/ 场景平面（profile
  + `review.yaml`）/ 规则平面（规则包）分离；`reviewagent config check` / `config show`
  提供启动前校验与生效值核对（来源新增 `config`）。周报的 16 个 env 并入同一 schema
  （短名 `DINGTALK_WEBHOOK` 保留为别名）。
- **静态 / 动态规则拆分**：静态规则包支持 `verbatim` 与 `structured` 两种渲染、
  键命名空间校验、共享包语言声明；动态规则（`DYN-*`）按 provider 加载并 fail-fast 校验。
  `reviewagent rules check` 输出规则索引与 `ruleset_fingerprint` / `render_checksum`。
- **日志治理**：`LOG_FORMAT=text|json`（json 为单行机读，含脱敏 header dump）、
  `LOG_ROTATION=single|none`；启动日志固定输出 `config.resolved` / `bootstrap.ready`
  （含 `profile_fingerprint` / `config_fingerprint` / 规则指纹）。
- **运行时一致性**：RQ job manifest 携带 profile / 配置 / 规则 / 动态规则指纹，
  worker 接受 job 前校验；`/readyz` 汇总 profile / RuleSet / instance / SQLite / Redis。
- **运维文档与演练**：`docs/CONFIG.md`（生成）、`docs/RULES.md`（最小规则包模板，
  示例由 CI 实际解析）、`docs/BACKUP_RESTORE.md`（`VACUUM INTO` 备份 + drain + 恢复校验）；
  `tests/runtime/test_ops_drill.py` 覆盖备份恢复往返与孤儿 run 清扫。
- 实例配置模板迁到 `config/examples/instance.env.example`（原 `.env.example` 移除），
  其余字段指向 `docs/CONFIG.md`。
- **统一端到端验证**：`scripts/e2e/run_e2e.py` 提供两档验证——`--tier fast` 在进程内
  跑完整配置生效性审计（92 个 schema 字段逐条 witness + 21 组行为 delta，无需外部
  服务），`--tier full` 用临时 GitLab 项目/分支/MR 跑 describe、improve、自动链、
  adopt/dismiss、UI Apply 识别、Telemetry API、周报共 8 个功能，并用真实 suggestions
  断言限额/严重度/规则键等配置确实作用到产物。全量档新增真实 diff 规划断言
  （`scripts/e2e/real_config.py`）：用 MR `/changes` 与抽样分支的 compare 数据直接跑
  `planner.plan()`，逐条证明 `review_mode`、`priority_paths`、`full_files`、
  `test_sample_*` 在真实文件集合上生效，并从真实仓库拉取 `AGENTS.md` + rules_dir。
  报告落在 `logs/e2e/report-*.json`；`verify_e2e.py` 保留为全量档兼容入口。
- **遥测字段级审计**：全量档新增 `scripts/e2e/telemetry_audit.py`，在功能用例跑完后
  用真实 GitLab 产物 × DB 直读 × 读接口三方对账，输出
  `telemetry:mr_activity` / `review_runs` / `suggestions` / `actions` / `file_state` /
  `api_params` 6 项断言（字段逐条覆盖见 `reviewagent/telemetry/README.md`）。
  E2E 不再在 auto_chain 前清空 `review_runs`（默认上限 30 本就够用），保留
  "哪个 run 产出了哪些 suggestion" 的证据；空 `improved_code` 按删除整段的合法
  形态校验（`existing_code` 非空 + note 含 suggestion 块），非空时与 note 正文比对。
- **一键部署与部署体检**：`deploy.sh` 幂等完成 venv / Redis / 数据目录 / unit 安装 /
  `enable --now`（开机自启）/ 部署后验证，支持 `--check` 与 `--no-verify`；
  新增 `deploy/preflight.sh`（systemd、python、磁盘、端口、密钥、GitLab API、Redis、
  目录属主、config/rules check）与 `deploy/verify.sh`（is-enabled、is-active、
  `/health`、`/readyz`、telemetry、API 与 worker 的配置指纹一致性）。
- **worker 模板与常驻 reconciler**：`reviewagent-worker@.service` 按 `RQ_WORKER_COUNT`
  实例化（`@1..N`，调小后自动下线多余实例）；新增 `reviewagent-reconciler.service`
  + `.timer`（开机 2min 后每 60s 同步 ✓ 状态并清扫孤儿 running），Linux 生产不再依赖
  macOS launchd。

### Changed

- `improve` 拆分为 planner / assembly / context / runner / validation 分层，Publishing
  按 profile 渲染；prompt golden 逐字节保持，检视效果不变。
- 周报标题默认值改由 `profile.reporting.weekly_title` 提供（`REVIEWAGENT_WEEKLY_REPORT_TITLE`
  为空时生效），env 覆盖行为不变。
- 配置文件系统布局统一到 `REVIEWAGENT_DATA_DIR`（生产 `/var/lib/reviewagent`）；
  systemd unit 增加 `REVIEW_PROFILE` / `REVIEWAGENT_DATA_DIR` 与
  `ExecStartPre=... reviewagent config check`。
- **systemd worker 改为 env 驱动**：队列名与 Redis 地址在 `ExecStart` 里从
  `config/instance.env` 展开（`$${RQ_QUEUE_NAME:-review}` / `$${REDIS_URL:-...}`，
  周报队列缺省派生 `<主队列>-weekly`），unit 不再硬编码 `review` / `6379`；
  `TimeoutStopSec=1300` ≥ `RQ_WORKER_TIMEOUT`，重启不再 SIGKILL 执行中的 job。
- `deploy.sh` 首次引导改用 `config/examples/instance.env.example`（`.env.example`
  已删除），venv 与数据/工作树目录统一以服务账号创建，Redis 端口跟随 `REDIS_URL`。
- 日志与运维文档的事件名以代码为准：`chain.lock_timeout`、`improve.record_suggestion failed`。
- 非法配置值改为启动即失败（`config check` / binder 校验），不再静默回退默认值。
- `review.yaml` 支持嵌套键校验，并开放 `repo_context` 与 `reporting`（仅
  `weekly_title` / `repo_scan_*` 展示类键）两组；env 压过 `review.yaml` 时记录
  `config.env_shadowed` 告警。

### Fixed

- **仓库规则表接入运行期 RuleSet**：此前仓库规则只作为 prompt 文本注入，
  `parse_repo_overlay` / `RuleSet.with_repo` 仅测试覆盖。现在检视时把规则文件
  中的结构化表格解析为请求级规则（同键覆盖场景规则的 severity/title，新键按
  priority 1000 追加），`ruleset_fingerprint` 追加 `:repo:<摘要>`——仓库规则
  改写会使增量复用失效并触发整文件重检；自由文本仍只作为 prompt 上下文，
  场景规则正文（`verbatim_body`）与渲染字节不变。规则读取失败降级为基础
  规则集（`improve.repo_overlay_failed` WARNING），不阻塞检视。
- **数据采集补漏**：`review_runs.rule_keys_cited` / `suggestion_count`、
  `suggestions.score` / `severity_source`、`suggestion_actions.head_sha_posted`
  现在由真实 improve / adopt / dismiss 链路写入；webhook upsert 不再把事件操作者
  当成 MR 作者，`[no_more_review]` 标记不再污染 `mr_activity.title`，真实 webhook
  的 `created_at` / `updated_at` / `merged_at` 正确落库。
- **遥测读接口参数**：`/runs` 与 `/dismissals` 的 `total` 改为过滤条件整表计数
  （原为当前页大小）；`/mrs` 时间窗口改按 `created_at` 并支持 `until`
  （原按 `updated_at`，窗口外 MR 会泄漏）；`/dismissals` 的 `rule_key` 匹配
  `suggestions.rule_keys`、`until` 按 `dismissed_at`、`offset` 生效；
  `/metrics/rules` 改按真实规则键聚合（原按 severity 兜底）；
  `/metrics/authors` 合并 run 计数与 MR 计数。

- 三个"改了不生效"的配置接线：`REVIEWAGENT_WEEKLY_TIMEZONE` 现在真正参与周报周边界
  计算（非法 IANA 名启动失败）、`REVIEWAGENT_WEEKLY_CRON_SCHEDULE` 由
  `services_ops.sh` 渲染为 systemd timer drop-in、`review_config_dir` 的 Config 值
  （非仅 env）也参与用户配置目录解析。
- worktree 路径增加每次运行唯一的后缀，并在创建前清理超过 6 小时的孤儿目录；
  链锁丢失导致同一 MR/SHA 的并发链不再互相删除工作区（表现为 `worktree 不存在`
  与 `output not JSON` 的 describe 失败）。
- **部署脚本三处失败路径**：首次引导引用已删除的 `.env.example`；成功路径因未初始化
  的 `MISSING_DEPLOY_UNITS` 在 `set -u` 下退出 1；`/tmp/reviewagent-worktrees` 以 root
  创建导致 worker `permission denied`（现统一 `install -d -o workflow`）。
- **单 worker 与并发配置脱节**：旧 `reviewagent-worker.service` 只起 1 个进程而
  `RQ_WORKER_COUNT=3`；升级时自动 `disable --now` 旧 unit，改由模板实例承接。
- 清理 `scripts/` 下 5 个写死在已失效开发机路径上的一次性脚本（provider 验证脚本等），
  文档引用同步更新。

### Known limits

- `verify_job` **不比较** `dynamic_rules_fingerprint`：动态规则热改不会触发 job 校验，
  修改动态规则后需重启 API 与 worker 并重新入队。
- api / worker / weekly / reconciler 入口**尚未接线 `bind_context`**（spec §8.1 的
  entry binding 未完成）：部分入口日志缺少结构化上下文字段。
- **磁盘水位拒绝（`E_STORAGE`）、API drain 端点、secret 轮换后自动重投未实现**
  （本期明确不做）：备份/恢复的 drain 按 `docs/BACKUP_RESTORE.md` 手写步骤执行；
  磁盘需外部监控。
- **反向上线顺序风险**：升级必须「先新 worker、后新 API」。旧 worker 不识别新 manifest
  kwargs，若先上新 API，排队中的 job 会因 `unexpected keyword argument` 失败；
  回滚顺序相反（先回 API，再回 worker）。
- 文档中的事件名以代码为准：`chain.lock_timeout`、`improve.record_suggestion failed`
  （spec 早期草稿的 `review.lock_timeout` / `telemetry.write_fail` 为旧命名，
  日志与运维文档不再使用）。

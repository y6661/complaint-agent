# V2.1：通用平台接入与部署交付（交接文档）

产品定位：**Complaint Agent，通用型 AI 内容安全与平台治理引擎**。任何业务系统（社区、电商评价、游戏聊天、工单系统等）都可以通过标准事件接口接入。微信小程序论坛是第一个接入案例（默认平台 `default`），核心服务不再依赖微信。

计划见 [V21_PLAN.md](V21_PLAN.md)；安装、升级、卸载见 [INSTALL.md](INSTALL.md)；接入步骤见 [INTEGRATION.md](INTEGRATION.md)；接口见 [API.md](API.md) 的「V2.1」一节。

**安全开关没有变化**：`mode=human_confirm_all`、`auto_punish_authorized=false`、`auto_enabled_scenes={}`、`fusion.shadow_signals=true`。生产工作流仍然只做影子运行。回推给业务平台的只是结论和建议动作（`external_write=false`），不调用任何平台的处罚接口。V2.1 没有调用付费模型，没有购买外部服务，也没有配置真实生产密钥。

## 1. 能力状态一览

图例：

- **已实现**：代码在仓库里。
- **已测试**：有自动化测试或本机端到端验证，括号里是对应用例。
- **需真实环境验证**：本机条件做不到，或者需要真实的第三方系统、生产数据才能确认。

| 能力 | 已实现 | 已测试 | 需真实环境验证 |
|---|---|---|---|
| P1 平台令牌登录（不依赖微信），密钥只显示一次，可停用和轮换 | ✓ | ✓（test_v21_platform P1Identity，4 个用例） | 真实业务系统用自己的后端签发令牌 |
| production 不配置微信也能启动；微信两项要么都填要么都不填 | ✓ | ✓（test_batch1_security） | — |
| P2 单库 + platform_id 逻辑隔离：读、写、检索、缓存、任务、导出、权限 | ✓ | ✓（P2Isolation，8 个用例，见第 2 节） | 多个真实租户、真实数据量下的性能 |
| P3 标准事件接口 `/v1/events`：签名、防重放、幂等、限流、大小限制 | ✓ | ✓（P3Events） | 公网部署时的反向代理和 TLS |
| P3 举报 → 建案 → 研判 → 人工确认 → 回推建议 | ✓ | ✓（test_report_flow_recommendation_push_only） | 真实平台收到回推后的处理 |
| P4 只读拉取适配器（只发 GET，路径白名单，不跟随重定向） | ✓ | ✓（test_readonly_adapter_boundaries_and_sync，用假传输层） | 对接一个真实的只读事件接口 |
| P4 Python SDK（`examples/generic-platform/ca_client.py`） | ✓ | ✓（test_sdk_interoperates） | 其他语言的 SDK 没有提供 |
| P5 回推 Outbox：签名、退避重试、放弃后人工重投、平台主动拉取 | ✓ | ✓（test_push_delivery_signed_with_backoff，用假 HTTP） | 真实回调地址（HTTPS、超时、对方签名校验） |
| 后台「业务平台」页（新建、改、停用、轮换、立即拉取、回推记录） | ✓ | ✓（AdminPage 静态检查 + 本机浏览器操作） | — |
| P6 免 Key 演示模式（DEMO_MODE=1，独立数据目录，不调用模型） | ✓ | ✓（test_v21_demo，4 个用例；本机浏览器打开） | — |
| P6 首次启动配置向导（只允许本机、一次性配置码、5 次锁定） | ✓ | ✓（test_v21_setup，6 个用例；Windows 安装包里浏览器实测） | — |
| P7 Docker 镜像与 docker-compose | ✓ | 只做了静态检查（test_v21_deploy） | **本机没有 Docker：镜像构建和容器运行都没有实际跑过** |
| 升级保护：迁移前自动备份数据库，拒绝用旧程序打开新数据 | ✓ | ✓（test_backup_before_upgrade_and_refuse_downgrade；安装包端到端用 V2.0 真实数据验证） | 大数据库的备份耗时 |
| P8 Windows 安装包（内置官方 Python 3.12.10，无需另装 Python） | ✓ | ✓（installer/verify_install.py 44 项全过 + 4 个单元测试） | **全新 Windows 虚拟机、SmartScreen 提示、杀毒软件误报**（见第 5 节） |

## 2. 租户隔离（Aris 决策 1）

做法：单个 SQLite 数据库，业务表加 `platform_id` 列。默认平台的编号保持原样；其他平台的编号一律存成 `<平台>:<外部编号>`，所以两个平台用同一个外部编号也不会混。

| 链路 | 怎么隔离 | 用例 |
|---|---|---|
| 写入 | 事件接口只接受签名平台自己的数据，编号自动加平台前缀；用户、内容、私信、违规、通知、案件、审计、风险事件、纠错都记录 platform_id | test_same_external_ids_never_cross |
| 读取 | `community.find_user / get_content`、相似内容、案件详情都只查本平台；`/v1/cases/{no}` 查别的平台的案件返回 404 | 同上、test_signature_replay_and_idempotency |
| 检索 / RAG | `vec_items.platform_id`：`''` 是公共政策知识（社区规则文档），其他是租户私有；检索只返回「公共 + 本平台」；不能用别的平台的 ref 覆盖条目 | test_rag_vectors_are_platform_scoped |
| 知识库纠错 | 人工纠错带平台，客服检索只看本平台的纠错；研判 Agent 查规则时不读纠错 | test_kb_corrections_scoped |
| Agent 调查工具 | 研判工具按案件所属平台取数；绑定论坛账号的工具对非默认平台用户关闭；能力注册中心的 kb_search / assets_match 都要平台参数 | test_investigator_tools_cannot_reach_other_platform |
| 风险资产与特征 | `risk_assets.platform_id`：`''` 是公共资产；处罚确认后学到的标识只写本平台；哈希库命中、实体扩散只看本平台；默认平台的「已知诈骗名单」不下发给其他平台 | test_assets_features_and_hash_library_scoped |
| 缓存 | 向量索引缓存、风险资产缓存里虽然是全量数据，但每次查询都按平台过滤后才返回；大模型结果缓存的键是完整提示词，只有输入完全相同才会命中，不会带出别的平台的数据 | 同上（查询层） |
| 定时任务 | 风险事件巡检按平台分别做；事件之间的关联、合并拒绝跨平台；只读拉取和回推按平台进行 | test_patrol_and_events_scoped |
| 导出 | 标注、风险资产、向量条目导出都可以按平台筛选，每行都带 platform_id | test_audit_and_exports_carry_platform |

私有资产的自动校验仅统计本平台数据，并检查本平台与公共名单的冲突。旧校验结果显示为待重新核对，资产原有审核状态保留。风险资产 CSV 导出会将公式样式的字段写为文本，`_escaped_text` 列用来在重新导入时还原这些字段。JSON 导出保留原值。
| 权限 | 员工数据范围新增 `platforms`；被限定平台的员工只能访问已经适配平台过滤的接口（白名单 `PLATFORM_AWARE_ROUTES`），**其他接口一律 403（默认拒绝）**；对象级检查和分配列表也按平台过滤 | test_staff_platform_scope_fail_closed |

公共与私有的划分：

- 公共政策知识：`server/knowledge/*.md`（社区规则文档）。在向量库里 `platform_id=''`，所有平台都能检索到。
- 租户私有：其余全部业务数据。包括用户、内容、案件、审计、纠错、学到的风险标识、风险事件、标注，以及默认平台的已知诈骗名单。

已知限制：

- 管理员（admin）不受平台范围限制，这是有意的设计。
- 规则、模型、提示词这些治理对象，第一版仍然是全平台共用（计划 P2 的决定）。
- 如果以后要做物理隔离（每个租户一个库），需要另行决定。

## 3. 各阶段改了什么（代码入口）

| 阶段 | 新增 | 主要改动 |
|---|---|---|
| P1 身份 | `app/platforms.py`（平台表、派生密钥、令牌签发和校验） | `main.login` 支持 `platform_token`；`config.validate_http_config` 不再强制要求微信 |
| P2 隔离 | `staff_access.platform_gate` 等 | community / rules / vectors / kb / assets / features / events / ml / agent / labels 加平台参数 |
| P3 事件 | `app/events_api.py`（`/v1`） | `community.upsert_*`；`rules.create_case` 支持「平台 + 外部编号」 |
| P4 适配器 | `app/adapters.py`、`examples/` | 调度器按平台拉取（默认不定时） |
| P5 回推 | `app/outbox.py`、`app/admin_v21.py` | `rules.audit` 里遇到处罚、驳回、申诉结论时自动入队 |
| P6 演示与向导 | `app/demo.py`、`app/setup_wizard.py`、`app/setup_cli.py` | `config`：DEMO_MODE、`config.local.json`、`needs_setup()` |
| P7 Docker | `Dockerfile`、`docker-compose.yml`、`deploy/docker.env.example`、`requirements-core-lock.txt` | `app/version.py`、`db._upgrade_guard` |
| P8 安装包 | `installer/`（build.ps1、ComplaintAgent.iss、launcher.py、verify_install.py） | `config.PACKAGED` |

和计划不一样的地方，以代码为准：

- 身份没有单独做 `identity.py`，而是放在 `platforms.py` 和 `main.login` 里。
- 幂等用事件体里的 `event_id`，没有用 `Idempotency-Key` 请求头。
- 适配器是一个模块 `adapters.py`，没有拆成 `adapters/` 目录。
- 向导没有替用户创建第一个平台。平台在后台「业务平台」页创建，这样密钥只在那里显示一次。

## 4. 测试

V2.1 新增 4 套测试，均已加入 `test.bat`：

| 测试套 | 用例数 | 覆盖内容 |
|---|---|---|
| test_v21_platform | 18 | P1–P5 和后台页面 |
| test_v21_demo | 4 | 演示模式 |
| test_v21_setup | 6 | 首次配置向导 |
| test_v21_deploy | 9 | Docker 静态检查、升级与降级、打包模式、安装脚本约束、启动器进程保护 |

另外：

- 安装包端到端验证：`installer/verify_install.py`。说明见 [INSTALL.md](INSTALL.md) 第 5 节。
- 全部测试用模拟模型，不花钱。

## 5. 仍需真实环境验证

1. **Docker**：本机没有 Docker。需要在有 Docker 的机器上验证四件事：
   - `docker compose build` 和 `up`；
   - 健康检查；
   - `read_only` 文件系统下能正常运行；
   - 数据卷在升级后保留。
2. **全新 Windows 虚拟机**：本机验证用了清理过的环境变量和沙箱目录，PATH 里没有 Python；也确认了内置 Python 不读取用户目录下的 pip 包。但这仍然是同一个 Windows 用户。还需要在一台从没装过 Python 的 Windows 10/11 虚拟机上走一遍：安装 → 启动 → 配置 → 升级 → 卸载。
3. **SmartScreen 与杀毒软件**：安装包**没有代码签名**（Aris 决定暂不购买证书）。从网上下载后运行时，Windows 会提示「未知发布者」，需要点「更多信息 → 仍要运行」。个别杀毒软件可能误报。这些在本机都测不到，因为本地文件不带下载标记。
4. **真实第三方平台**：以下都只用假传输层测过：
   - 事件签名的互通（用 SDK 测过）；
   - 回调投递（假 HTTP）；
   - 只读拉取（假传输层）。

   需要一个真实的业务系统，把对方的签名校验、超时、重试和幂等都跑一遍。
5. **公网部署**：服务默认只监听 127.0.0.1。对外提供 `/v1` 需要：
   - 反向代理和 TLS；
   - 设置 CORS_ORIGINS；
   - 后台只允许内网访问。

   这些都没有在真实网络环境里配置过。
6. **规模**：单库多租户在大数据量下的查询性能没有压测。

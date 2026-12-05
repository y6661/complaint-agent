# V2.1 开发计划：通用接入与部署交付

产品定位：**Complaint Agent，通用型 AI 内容安全与平台治理引擎**（AI-powered Trust & Safety Platform）。微信小程序是第一个接入案例，不再是核心服务的必要依赖。（Aris，2026-12-06）

不变的约束：

- 自动处罚的安全开关全部保持原状：`human_confirm_all`、`auto_punish_authorized=false`、`auto_enabled_scenes={}`、`shadow_signals=true`。
- 不购买外部服务，不泄露凭据。
- 复用现有模块，不做没有必要的重构。
- 每项改动都要有测试。

## 一、现状（读代码得出）

| 方面 | 现在的实现 | 和目标的差距 |
|---|---|---|
| 终端用户身份 | `main.login` 只支持两种方式：一是微信 `jscode2session`，用户 ID 为 `wx_<openid>`；二是开发模式的设备 ID，用户 ID 为 `dev_`。登录后发 HMAC 签名的 Bearer token（`sign` / `current_user`）。在 staging 和 production 环境，`config.validate_http_config()` 要求**必须配置 WX_APPID**，否则服务起不来。 | 核心服务被微信绑定。其他平台无法让自己的用户登录，也无法以服务对服务的方式接入。 |
| 业务数据 | `community.py` 是一个模拟论坛：`c_users`、`c_posts`、`c_messages`、`c_violations` 等表。规则引擎和研判 Agent 只通过这里的函数读写论坛数据，文件头已经写明「正式接入时换成真实接口」。`rules.create_case` 用正则 `P/C/M + 数字` 识别举报目标。 | 只有一个平台。内容编号格式写死；平台内容无法通过接口推进来。 |
| 数据导入 | `ingest.py` 支持只读连接器（文件 / HTTP GET 白名单），流程为标准化 → 脱敏 → 去重。导入的历史数据只用于标注和评测，不建案件。 | 有现成的标准化和脱敏可以复用，但缺少实时业务事件的入口。 |
| 处罚执行 | `executions.py` 和 `penalty.py` 有执行计划和动作库，但 `external_write=false`，只改本地模拟论坛的数据。 | 缺少把处置结果回传给业务平台的通道。 |
| 多平台 / 租户 | 完全没有平台或租户的概念。数据范围（`staff_scopes`）只按场景、环境、操作类型限制。 | 需要新增平台维度，并做数据隔离。 |
| 部署 | 只有 `start.bat`、`test.bat`、`demo.bat`，需要先在本机装 Python，再创建 venv。 | 没有 Docker，也没有 Windows 安装包。 |
| 首次配置 | 手动编辑 `server/.env`。 | 没有配置向导。 |
| 演示 | `tests/demo_server.py` 用写死的研判结果跑 4 条举报，口令 `demo-admin`，数据放在临时目录。 | 不在正式代码里，场景太少，也没有演示数据的业务事件入口。 |
| 发布 | 代码在 GitHub 上，但没有打版本号，没有 Release、升级说明、卸载说明。 | 需要补齐。 |

## 二、阶段与依赖

```
P1 通用身份 ──┬─> P2 平台 / 租户隔离 ──> P3 标准事件 API ──> P4 适配器 ──┐
              │                                                          ├─> P7 Docker ──> P8 Windows 安装包 ──> P9 Release 与文档
              └─> P6 首次启动向导 ──────────────────────────────────────┤
P5 免 Key 演示模式（P3 完成后接上事件入口） ──────────────────────────────┘
```

### P1 通用身份认证（无前置依赖）

- 新增 `identity.py`，提供三种登录方式。微信不再是必需项，只在配置了 WX_APPID 时启用。
  - `wechat`：现有的小程序登录逻辑原样搬过来，用户 ID 仍是 `wx_<openid>`，老用户不受影响；
  - `platform_token`：业务平台的后端用平台密钥签发短期用户令牌（HMAC，带平台 ID、外部用户 ID、过期时间），我们只负责验签。适合网页、App 等任何业务系统；
  - `dev`：仍然只在开发环境可用。
- 改 `config.validate_http_config`：生产环境不再强制要求 WX_APPID，改为要求至少启用一种非开发模式的登录方式。
- 复用现有的 `sign` / `current_user` 和 `users`、`sessions` 表。新用户的 ID 格式为 `p:<平台>:<外部ID>`。
- 测试：
  - 不配置 WX 时，production 能正常启动；
  - 平台令牌的签名错误、过期、跨平台冒用都会被拒绝；
  - 小程序的老流程不受影响。

### P2 多业务平台与租户数据隔离（依赖 P1）

- 新增 `platforms` 表，字段包括：编号、名称、状态、API 密钥哈希、回调地址、事件签名密钥的环境变量名、配置。现有数据全部归入默认平台 `default`，不迁移、不覆盖。
- 用 `db.add_columns` 给案件、审计、社区内容等核心表加一列 `platform_id`，默认值为 `default`。
- 隔离方式：所有按对象读取和列表查询都带上平台条件。复用现有的数据范围机制，在 `staff_scopes` 里新增 `platforms` 这个范围键，后台账号只能看到授权平台的数据，管理员不受限。
- 规则、模型、知识库等治理对象**第一版仍然全平台共用**，以后再按需支持按平台覆盖，避免这一步动到生命周期。
- 建议：先用单库加 platform_id 的方式（改动最小，备份和容灾直接复用）。如果以后需要物理隔离，再做每个租户一个库。
- 测试：
  - A 平台的账号读不到 B 平台的案件；
  - 回调和事件都带平台签名校验；
  - 旧数据全部可见于 default 平台。

### P3 标准化业务事件接入 API（依赖 P1、P2）

- 新增接口 `POST /v1/events`，用平台 API 密钥加 HMAC 签名鉴权，用 `Idempotency-Key` 防止重复处理。事件类型有四种：
  - `content.upsert`：内容和编辑历史；
  - `user.upsert`：用户资料和等级；
  - `report.created`：举报，会建案并走现有的处理流程；
  - `appeal.created`：申诉，走现有的申诉复核。
- 复用 `ingest.to_standard` 的字段校验、`textnorm` 和 `privacy` 的脱敏逻辑，以及 `rules.create_case` 和 `create_appeal`。
- 把 `create_case` 里写死的内容编号正则改成「平台 + 外部 ID」。旧的 P/C/M 编号继续兼容，只用于 default 平台。
- 回传：案件结论和处置计划写入 `platform_outbox` 表（参照 alerting 外发记录的做法），按平台回调地址签名推送，失败时重试。**默认只推送结论和建议动作，平台自己决定是否执行**。我们仍然不直接调用平台的处罚接口，`external_write=false` 不变。
- 新增 `GET /v1/cases/{no}`，供平台查询案件状态。
- 测试：
  - 签名错误、重放、超大载荷、未知事件类型都会被拒绝；
  - 同一个 Idempotency-Key 不会重复建案；
  - 举报事件可以走完整条处理流程；
  - 回调签名正确，失败后会重试。

### P4 第三方业务系统适配器（依赖 P3）

- 新增 `adapters/` 目录，把 `community.py` 现有的读写函数提成一个接口，方法包括 `get_content`、`get_user`、`get_thread`、`get_message` 和可选的 `apply_action`。
  - 内置三种实现：
    - `local`：就是现在的模拟论坛，演示和测试用；
    - `http_readonly`：平台提供只读查询接口，我们只发 GET，路径在白名单内，凭据从环境变量读取，复用 `ingest` HTTP 连接器的边界；
    - `pushed`：只使用 P3 推送进来的数据。
- 研判 Agent 的工具和规则引擎改为通过「当前案件所属平台的适配器」取数。`community` 原有函数保留，作为 local 适配器的实现。
- 把微信小程序整理成第一个接入案例：放在 `examples/wechat-miniprogram/` 下，配一份对接说明。
- 测试：不同平台的适配器互不串数据；只读适配器不能发出写请求；研判 Agent 的查询范围限制仍然生效。

### P5 无需 API Key 的完整演示模式（可以和 P1 并行，P3 完成后补上事件入口）

- 把 `tests/demo_server.py` 提升为正式功能 `app/demo.py`，用 `DEMO_MODE=1` 开启：
  - 内置一个演示平台，以及覆盖 9 个场景的演示数据和预设研判结果，不调用任何模型；
  - 后台显示「演示模式」横幅；
  - 数据放在独立的目录；
  - 永远不允许真实执行，也不允许外发告警和回调；
  - 提供一个事件模拟器，可以一键产生举报、申诉、双人复核、SLA 超时等流程。
- `demo.bat`、Docker 和安装包都可以一键进入演示模式。
- 测试：演示模式下没有模型调用，不发外部请求，安全开关不变。

### P6 首次启动配置向导（依赖 P1、P2）

- 服务启动时，如果发现没有管理员口令也没有完成过初始化，就进入初始化模式：
  - 控制台打印一次性初始化码；
  - 只有本机能打开 `/setup` 页面。
- 向导要完成的事情：
  - 设置管理员口令（也可以自动生成）；
  - 选择运行环境；
  - 创建第一个平台，并生成 API 密钥，密钥只显示一次；
  - 选择登录方式；
  - 可选填写模型接口。不填就运行在无模型模式，案件全部转人工。
- 配置写入 `data/config.local.json`，密钥类字段权限设为仅本用户可读。`.env` 继续可用，而且优先级更高。完成后向导自动关闭，并写审计记录。
- 测试：
  - 初始化完成后不能再进入向导；
  - 非本机访问会被拒绝；
  - 初始化码错误会被拒绝；
  - 生成的配置能通过 `validate_http_config`。

### P7 Docker Compose 一键部署（依赖 P5、P6）

- 新增 `Dockerfile`：基于 python-slim，只装必需依赖，用构建参数 `WITH_ML` / `WITH_BACKUP` 选装可选依赖，以非 root 用户运行，自带健康检查。
- 新增 `docker-compose.yml`：
  - 只有一个服务，数据放在卷里；
  - 端口只绑定 127.0.0.1；
  - 附带 `.env.example`；
  - 提供 `demo` profile，可以一键启动演示模式。
- 测试：在本机构建并启动（如果这台机器装了 Docker），检查健康检查、演示模式、数据持久化，以及删除容器后数据仍在。

### P8 Windows 独立安装包（依赖 P6、P7）

- 方案：用 Python 官方 embeddable 版加上预先下载好的依赖 wheel，用户不需要另外安装 Python，然后用 Inno Setup 打包成安装程序。两者都免费。
  - 安装程序会创建开始菜单快捷方式：启动服务、打开后台、演示模式；
  - 首次启动自动打开配置向导；
  - 卸载时默认**保留数据目录**，需要勾选才删除。
- 体积：只带必需依赖的版本大约几十 MB。可选的 ML 依赖（torch 等）单独做扩展包，不放进基础安装包。
- 需要你同意：下载 Inno Setup 和 Python embeddable，这两个都是免费工具。安装包没有代码签名证书（证书要花钱），Windows 会提示「未知发布者」，文档里会说明。

### P9 GitHub Releases、安装、升级与卸载（依赖全部）

- 打版本号（`v2.1.0`），整理 Release 说明。产物包括源码、Windows 安装包和 Docker 构建说明。
- 升级：服务启动时检查数据库架构版本，升级前自动做一次全量备份（复用 `dr.backup_all`）。迁移只增加内容，不删除；附一份回退说明。
- 文档：
  - `INSTALL.md`：Docker、Windows、源码三种安装方式；
  - `UPGRADE.md`；
  - `UNINSTALL.md`；
  - `INTEGRATION.md`：事件 API、签名方法、回调格式、适配器开发，以及小程序案例；
  - README 改写成通用产品定位。
- 推送到 GitHub 是公开发布，**每次 Release 前先让你确认**。

## 三、建议的执行顺序

1. P1，P5 可以同时开始；
2. P2；
3. P3；
4. P4；
5. P6；
6. P7；
7. P8；
8. P9。

每个阶段完成后都跑一次全部测试再合并。

## 四、需要你决定的事

- 租户隔离方式：建议先用单库加 platform_id，改动最小，也能直接复用备份和容灾。
- Windows 安装包用 Inno Setup 加 Python embeddable，需要下载这两个免费工具；没有代码签名证书。
- 每次发布 GitHub Release 之前都会单独请你确认。

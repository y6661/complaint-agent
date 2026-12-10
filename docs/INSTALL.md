# 安装、升级与卸载（V2.3）

有三种部署方式，任选一种：

| 方式 | 适合 | 需要事先安装 |
|---|---|---|
| Windows 安装包 | 单机试用、本机运营 | 不需要（安装包自带 Python） |
| Docker Compose | Linux 服务器 | Docker |
| 源码运行 | 开发 | Python 3.10+ |

所有方式的共同规则：

- 服务默认只监听 `127.0.0.1`。
- 真实自动处罚关闭，所有处罚都需要人工确认。
- 不填模型 Key 也能运行：案件全部转人工，不产生任何模型费用。

## 1. Windows 安装包

文件名：`ComplaintAgent-Setup-<版本>-x64.exe`（标准版，A 决定案件去向）或 `ComplaintAgent-B-Setup-<版本>-x64.exe`（B 版，B 决定案件去向，开始菜单名「Complaint Agent B」，数据在 `%LOCALAPPDATA%\ComplaintAgentB\data`，默认端口 8796，可和标准版同时装），支持 Windows 10 / 11 64 位。首次配置完成后会进入后台「接入引导」。旁边的 `.sha256` 文件可以用来核对安装包是否完整：

```powershell
Get-FileHash .\ComplaintAgent-Setup-2.4.0-x64.exe -Algorithm SHA256
```

**安装包没有代码签名。** 从网上下载后双击，Windows 可能提示「Windows 已保护你的电脑 / 未知发布者」。请先核对 SHA-256，然后点「更多信息 → 仍要运行」。

安装：

1. 双击安装包。默认只为当前用户安装，不需要管理员权限，程序装到 `%LOCALAPPDATA%\Programs\ComplaintAgent`。安装向导里也可以选择「为所有用户安装」，那样需要管理员权限，程序装到 `Program Files`。
2. 安装完成后勾选「启动 Complaint Agent」，或者从开始菜单打开「Complaint Agent」。会出现一个控制台窗口，关掉这个窗口服务就停止。
3. 第一次启动时，浏览器会自动打开 `http://127.0.0.1:8790/setup`。控制台里会显示一次性配置码，配置码也保存在数据目录的 `setup-code.txt` 里。在页面上设置管理员口令（至少 16 位）后保存，再进入后台登录。
4. 模型 Key、微信小程序等可选项，可以在向导里填，也可以以后编辑数据目录里的 `config.local.json`。环境变量的优先级更高。

数据目录是 `%LOCALAPPDATA%\ComplaintAgent\data`（每个 Windows 用户各一份）。里面有：

- 数据库 `complaint.db`
- 签名密钥 `secret.key`
- 本地配置 `config.local.json`
- 规则 `rules.json`
- 社区规则文档 `knowledge\`
- 升级备份 `backups\`

开始菜单里有「Complaint Agent 数据目录」的快捷方式。设置环境变量 `DATA_DIR` 可以改用别的目录，设置 `CA_PORT` 可以改端口。

开始菜单里还有：

- 「停止 Complaint Agent」：只会结束本安装启动的那个服务进程（会同时核对进程号和程序路径），不会影响其他 Python 程序。
- 卸载入口：也可以在「设置 → 应用」里卸载。

不用网页做首次配置时，可以在命令行完成：

```powershell
& "$env:LOCALAPPDATA\Programs\ComplaintAgent\python\python.exe" "$env:LOCALAPPDATA\Programs\ComplaintAgent\launcher.py" --setup-cli
```

## 2. Docker Compose

```
cp deploy/docker.env.example deploy/docker.env    # 至少填 ADMIN_TOKEN（16 位以上）
docker compose up -d                              # http://127.0.0.1:8790/admin
docker compose --profile demo up -d demo          # 免 Key 演示：http://127.0.0.1:8791/demo
```

- 如果没填 ADMIN_TOKEN，容器会以配置模式启动。网页向导只允许在本机打开，进不了容器，所以要用命令行配置：`docker compose exec app python -m app.setup_cli`，完成后执行 `docker compose restart app`。
- 数据放在命名卷 `ca-data` 里。`docker compose down` 会保留数据，`down -v` 会删除数据。
- 容器的安全设置：以非 root 用户运行、只读根文件系统、去掉全部 capabilities、`no-new-privileges`。
- 可选依赖在构建时决定：`WITH_ML=1` 装机器学习依赖，`WITH_BACKUP=1` 装加密备份依赖。
- **注意：开发机上没有 Docker，镜像构建和运行还没有实际验证过。** 见 [V21_PLATFORM.md](V21_PLATFORM.md) 第 5 节。

## 3. 源码运行

见 [04_SETUP_AND_OPERATIONS.md](04_SETUP_AND_OPERATIONS.md)：

- `start.bat`：正式运行；
- `demo.bat`：演示模式，端口 8791，不需要任何 Key；
- `test.bat`：全部测试。

## 4. 升级

升级时数据会保留，而且程序会先备份再迁移。

- **Windows**：直接运行新版本的安装包。
  1. 安装程序先停掉正在运行的旧服务。
  2. 删除旧的程序文件（`python\` 和 `server\`），装上新版本。
  3. 数据目录不在程序目录里，所以完全不受影响。
- **Docker**：拉取新代码后执行 `docker compose build && docker compose up -d`。数据在数据卷里，会保留。
- **源码**：`git pull` 之后重启。

新版本第一次启动时，会比较数据目录里 `version.json` 记录的数据结构版本：

- 程序比数据新：先用 SQLite 在线备份，把数据库复制到 `backups\pre-upgrade-schema<旧>-to<新>-<时间>.db`，同时复制 `secret.key` 和 `config.local.json`，然后再迁移。迁移只加表、加列，不删除数据。
- 数据比程序新（也就是降级）：拒绝启动，避免旧程序写坏新数据。要回到旧版本，就从对应的升级备份恢复。
- V2.0 及更早的数据没有 `version.json`，会被当作结构版本 0 处理：先备份，再迁移。旧数据全部归入默认平台 `default`。

从升级备份恢复（以 Windows 为例）：

1. 停止服务。
2. 把数据目录里的 `complaint.db` 改名留存。
3. 把 `backups\pre-upgrade-...db` 复制成 `complaint.db`；同名的 `.secret.key` 和 `.config.local.json` 也一起复制回去。
4. 删除 `version.json`。
5. 安装和这份备份对应的旧版本。

## 5. 卸载

- **Windows**：在开始菜单或「设置 → 应用」里卸载。
  1. 卸载程序先停止服务，再删除程序文件。
  2. 然后询问「是否同时删除数据目录」，**默认是「否」（保留）**。
  3. 静默卸载（`/VERYSILENT`）永远保留数据。
  4. 重新安装后会继续使用保留的数据，不需要重新配置。
- **Docker**：`docker compose down` 保留数据卷；只有明确执行 `down -v` 才会删除数据。

## 6. 安装包是怎么验证的

用 `installer/verify_install.py` 对真实的安装包做端到端检查，2026-12-06 在开发机上 44 项全部通过。

运行环境：

- 一个沙箱目录；
- PATH 里只保留 Windows 系统目录，没有任何 Python；
- 清除了 PYTHONHOME / PYTHONPATH；
- LOCALAPPDATA 指向沙箱，所以数据也在沙箱里；
- 端口用 8795，不影响开发服务。

检查内容：

| 环节 | 检查项 |
|---|---|
| 安装 | 安装成功；内置 Python 自成一体（不读取系统或用户目录的包）；程序目录里没有数据和密钥 |
| 首次启动 | 进入配置模式；完成配置后立即生效；管理员能登录；能新建平台 |
| 带服务升级 | 用旧版本号的安装包装上后，运行中直接装新版本：旧服务被停掉，卸载信息变成新版本，数据、口令、平台都还在 |
| V2.0 数据升级 | 用 `main` 分支（V2.0）的代码生成一份真实数据库，交给安装版打开：先生成迁移前备份（备份是未迁移的原样），再迁移；原有记录保留 |
| 降级拒绝 | 标记为更新版本的数据被拒绝打开，数据库文件没有被改动 |
| 停止命令 | 只结束本安装的进程；指向别的程序的进程号不会被结束 |
| 带服务卸载 | 服务被停止；程序文件和卸载信息被删除；数据保留 |
| 重新安装 | 直接复用原来的数据，不需要重新配置，原口令能登录 |

另外，在内置浏览器里实际操作过一遍：从配置向导填表，到登录后台。

还没有验证的：

- 全新 Windows 虚拟机；
- 从网上下载后触发的 SmartScreen 提示；
- 杀毒软件的反应。

自己构建安装包的方法见 [../installer/README.md](../installer/README.md)。

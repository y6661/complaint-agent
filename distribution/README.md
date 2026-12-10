# Complaint Agent 下载与启动

当前版本 **V2.3.0**（2026-12-10）。三个下载包都在 [v2.3.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.3.0)，都从同一个主线提交打出来，包含 MIT License。

## 1. 下载

| 下载 | 是什么 | 适合 |
|---|---|---|
| [ComplaintAgent-Setup-2.3.0-x64.exe](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Setup-2.3.0-x64.exe)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Setup-2.3.0-x64.exe.sha256)） | Windows 安装包，完整服务（方案 A），自带 Python | 想在一台 Windows 电脑上直接用的人 |
| [ComplaintAgent-Source-2.3.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Source-2.3.0.zip)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Source-2.3.0.zip.sha256)） | 完整源码。`start.bat` 是 A，`start-ab.bat` 是 A+B | 开发、部署到服务器、想看 B 和 A 对比 |
| [ComplaintAgent-Plan-B-Source-2.3.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Plan-B-Source-2.3.0.zip)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Plan-B-Source-2.3.0.zip.sha256)） | 方案 B 调查引擎独立版，只用 Python 标准库 | 单独研究 B 的调查方法 |

想要最新的未发布代码，直接下载 [main 分支 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/main)。

**安装包没有代码签名**，Windows 可能提示未知发布者。请先核对 SHA-256：

```powershell
Get-FileHash .\ComplaintAgent-Setup-2.3.0-x64.exe -Algorithm SHA256
```

## 2. 启动

### Windows 安装包

双击安装，第一次启动会打开配置页设管理员口令。详见 [安装、升级与卸载](../docs/INSTALL.md)。从 2.1.0 或 2.2.0 升级时直接装新版即可，数据保留，第一次启动会先把数据库备份到数据目录的 `backups\` 再升级。

### 完整源码（A 和 A+B）

需要 Python 3.10+。解压后在根目录：

| 命令 | 作用 |
|---|---|
| `demo.bat` | 免 Key 演示：独立数据目录，不调用模型 |
| `start.bat` | 正式服务（A），后台 `http://127.0.0.1:8790/admin`，第一次运行会建 `server\.venv` 装依赖 |
| `start-ab.bat` | A+B：同 `start.bat`，另外开启 B 调查 Agent 影子运行 |
| `test.bat` | 全部测试（不调用模型） |

**A+B 是什么**：A 照常决定每个案件的去向；A 研判完后，B 再独立调查同一个案件，结论只记录在 `agent_b_shadow` 表里，后台接口 `GET /admin/api/agent-b/shadow` 可以看两者是否一致。B 不改变任何结果，但**每案会多花约 0.013 元模型费用**（V2.3.0 快判版，DeepSeek 高峰价；V2.2.0 的旧 B 约 0.11 元），所以默认不开。其他系统上设环境变量 `AGENT_B_SHADOW=1` 再启动服务效果相同。

模型 Key 写在 `server\.env`（`LLM_API_KEY`），不填时案件全部转人工，不产生费用。接入其他业务系统见 [业务平台接入指南](../docs/INTEGRATION.md)。

### 方案 B 独立版

需要 Python 3.10+，不用装第三方依赖。Windows 解压后双击 `run-b.bat`；其他系统在解压目录运行：

```sh
python -m research.plan_b --cognitive-demo
python -m research.plan_b --evaluate-cognition
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning research.plan_b.test_cognition -v
python -m research.plan_b --event alert-and-snapshot.json --scope approved-scope.json --journal reviews.sqlite
```

演示用离线模拟回调，不调用付费模型。输入格式见包里的 `research/plan_b/DEVELOPMENT.md`。独立版只有调查引擎，不是完整的举报处理服务，也不做自动处罚。

## 3. 验证情况

| 包 | 已验证 | 还没验证 |
|---|---|---|
| Windows 安装包 | 开发机隔离沙箱端到端检查（安装、配置、升级、数据迁移、拒绝降级、卸载保留数据、重装） | 全新 Windows 虚拟机、SmartScreen / 杀毒软件 |
| 完整源码 | 全部自动化测试；2026-12-10 用真实模型跑了 300 条合成案件的 A/B 对比，以及新 B 在 50 条人工复核案件上的对比 | 真实业务数据、真实第三方平台联调、Docker 实际运行 |
| B 独立版 | 48 项专项测试，离线演示 | 真实模型在陌生业务上的效果、生产数据 |

A/B 对比结果（50 条人工复核答案）：A 38/50，V2.2.0 的旧 B 26/50，V2.3.0 的新 B 48/50；新 B 不回答“拿不准”，每案约 0.013 元、2.3 秒（A 0.037 元、6.8 秒）。审核口径是看着这 50 条写的，分数偏乐观，还需要新考试集验证；B 仍是影子运行。早先 300 条（按生成的标准答案）：A 75%、旧 B 74%。详见 [A/B 对比评测](../eval/agent-b/README.md)。测试通过只说明测试范围内的行为正确，不等于真实业务效果已经证明。

## 4. 旧版下载

- [v2.2.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.2.0)（2026-12-10，旧版 B）。
- [v2.1.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0)（2026-12-06 安装包，及 12 月 9 日的三个源码包）。
- 其中的 A+B 联合版（分支 `research/plan-ab-distribution`）是按事件类型把异常预警分给 B 的旧接法，停在 12 月 9 日，不再更新。主线现在的 A+B 是上面的影子对比方式。

## 5. 自己打包

在仓库根目录（Git 检出）：

```sh
python distribution/build.py --ref HEAD --output dist
```

从已提交的内容打出完整源码包和 B 独立版两个 ZIP，各带 `.sha256`，不包含工作区里未提交的文件。Windows 安装包在 Windows 上用 `installer\build.ps1` 打，再用 `installer\verify_install.py` 做端到端检查，见 [installer/README.md](../installer/README.md)。

## 6. 相关文档

- [主 README](../README.md)
- [安装、升级与卸载](../docs/INSTALL.md)
- [业务平台接入指南](../docs/INTEGRATION.md)
- [A/B 对比评测](../eval/agent-b/README.md)
- [更新日志](../CHANGELOG.md)

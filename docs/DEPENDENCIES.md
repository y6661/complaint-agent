# 依赖清单

## 必需（`server/requirements.txt`）

| 包 | 版本（本机） | 用途 |
|---|---|---|
| fastapi | 0.165.1 | Web 框架 |
| uvicorn[standard] | 0.55.0 | 服务进程 |
| openai | 3.63.0 | OpenAI 兼容接口调用 DeepSeek 等模型 |
| python-dotenv | 1.2.4 | 读 `.env` |
| httpx | 0.29.0 | HTTP 客户端 / 测试 |

只装这些就能完整运行：内容模型用纯 Python 版，向量用哈希向量。

## 可选（`server/requirements-ml.txt`，V1.1，已经你同意安装）

| 包 | 版本 | 用途 | 安装后体积 |
|---|---|---|---|
| scikit-learn | 1.9.1 | 内容模型 sklearn 后端（TF-IDF + 逻辑回归） | 45 MB |
| numpy / scipy / joblib | 2.5.5 / 1.18.1 / 1.6.0 | sklearn 依赖；模型权重用 joblib 存 | 34 MB / 115 MB / 小 |
| lightgbm | 4.7.0 | 行为 / 恶意举报模型 | 4.8 MB |
| torch（CPU 版） | 2.15.0+cpu | 句向量推理 | 552 MB |
| sentence-transformers | 6.3.0 | 加载句向量模型（依赖 transformers 5.26.0、tokenizers 0.23.3、safetensors 0.8.0） | 6 MB + transformers 128 MB |

模型文件（不进 Git，放 `server/data/models/embedder/`）：

| 模型 | 来源 | 大小 | 维度 |
|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | Hugging Face | 权重 92 MB（下载目录约 184 MB，含 safetensors 和 bin 两种格式） | 512 |

安装方法见 `requirements-ml.txt` 文件头。没装或模型目录不存在时，系统自动退回纯 Python / 哈希向量，并在日志里写明原因，不会中断服务。

## 可选（`server/requirements-backup.txt`，2026-12-06 经你同意安装）

| 包 | 版本 | 用途 | 没装时 |
|---|---|---|---|
| cryptography | 51.0.1 | 异地加密备份（Fernet） | 异地备份显示「不可用」，拒绝写副本，不会写明文 |

## 许可

scikit-learn（BSD-3）、LightGBM（MIT）、PyTorch（BSD 风格）、sentence-transformers（Apache-2.0）。bge-small-zh-v1.5 的许可以其 Hugging Face 模型页为准（下载的文件里没有许可说明），商用前请确认。

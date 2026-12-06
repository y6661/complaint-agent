"""命令行版首次配置（V2.1 P7）：给 Docker / 无桌面服务器用，效果与 /setup 网页相同。

    docker compose exec app python -m app.setup_cli
    .venv\\Scripts\\python -m app.setup_cli

能进到服务器 / 容器的命令行本身就证明是本机管理员，所以不需要配置码。只在还没有任何后台口令时可用；
写入 DATA_DIR/config.local.json 后需要重启服务（docker compose restart app）。口令输入不回显。
"""
from __future__ import annotations

import getpass
import sys


def main() -> int:
    from . import config, setup_wizard
    if not config.needs_setup() or setup_wizard._completed():
        print("已经配置过（或环境变量里已有管理员口令），不需要再次配置。")
        return 1
    pw = getpass.getpass("管理员口令（至少 16 位，不回显）：")
    if pw != getpass.getpass("再输一次："):
        print("两次输入不一致")
        return 2
    body = setup_wizard.SetupIn(code="cli", admin_password=pw, app_env=input("运行环境 [production]：").strip() or "production",
                                community_name=input("社区名称（可空）：").strip())
    try:
        env = setup_wizard._validate(body)
    except ValueError as e:
        print("配置不合法：", e)
        return 2
    setup_wizard._write_local(env)
    print(f"已写入 {config.LOCAL_CONFIG}。模型 Key、微信等可选项请在后台或 config.local.json 里补充。请重启服务。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

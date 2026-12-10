"""产品版本与数据结构版本（V2.1 P9）。

VERSION：产品版本，发布时更新。
SCHEMA：数据结构版本。只要有新表 / 新列（add_columns、新 CREATE TABLE）就 +1。
启动时 db.py 比较数据目录里记录的版本：
- 数据比程序新（降级）→ 拒绝启动，避免旧程序误写新数据；
- 程序比数据新（升级）→ 先用 SQLite 在线备份把数据库复制到 DATA_DIR/backups/pre-upgrade-*.db，再做迁移。
"""
VERSION = "2.4.0"
SCHEMA = 22

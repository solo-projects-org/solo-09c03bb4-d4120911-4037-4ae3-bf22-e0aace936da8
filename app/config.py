"""运行配置：通过环境变量 DB_PATH 指定 SQLite 文件位置。"""
import os

# 容器内默认落在挂载卷 /data 上；本地裸跑默认落在当前目录
DEFAULT_DB_PATH = "warehouse.db"


def get_db_path() -> str:
    return os.environ.get("DB_PATH", DEFAULT_DB_PATH)

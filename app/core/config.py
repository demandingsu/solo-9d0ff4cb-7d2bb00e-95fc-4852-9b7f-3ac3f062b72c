"""运行期配置。

数据库路径可用环境变量 CORE_DB_PATH 覆盖，Docker Compose 中指向挂载卷，
默认放在工作目录下的 data/core.db。
"""
import os
from pathlib import Path

DEFAULT_DB_PATH = Path(os.environ.get("CORE_DB_PATH", "data/core.db"))


def get_db_path() -> Path:
    path = Path(os.environ.get("CORE_DB_PATH", str(DEFAULT_DB_PATH)))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path

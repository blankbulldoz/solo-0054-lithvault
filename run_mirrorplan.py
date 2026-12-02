#!/usr/bin/env python3
"""独立启动入口，支持 `python3 -I run_mirrorplan.py ...`。

放在仓根目录，脚本自身目录进入 sys.path[0]，-I 隔离模式下也能导入
mirrorplan 包，且不依赖 PYTHONPATH 环境变量。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mirrorplan.cli import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())

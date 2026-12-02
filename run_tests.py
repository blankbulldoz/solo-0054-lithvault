#!/usr/bin/env python3
"""测试入口：python3 -I run_tests.py [-v]

在隔离模式下把仓根加入 sys.path，再委托 unittest 发现 tests/ 下的用例。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

if __name__ == '__main__':
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / 'tests'))
    result = unittest.TextTestRunner(verbosity=2 if '-v' in sys.argv else 1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)

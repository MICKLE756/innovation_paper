# -*- coding: utf-8 -*-
"""兼容转接：实现已移到 papers/common/bootstrap.py。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common.bootstrap import load_shared_env  # noqa: F401,E402

# -*- coding: utf-8 -*-
"""
检查 scienceorg_v2 运行所需文件是否齐全（不发起采集）。

用法（在 scienceorg 目录）:
  python verify_scienceorg_deploy.py
"""
from __future__ import annotations

import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from scienceorg_bootstrap import common_modules_missing_hint, ensure_innovation_common_on_path

REQUIRED_IN_PARENT = (os.path.join("common", "rows.py"),)
OPTIONAL_IN_PARENT = (os.path.join("common", "mysql.py"),)


def main() -> int:
    print("scienceorg 部署检查", flush=True)
    print("  scienceorg 目录:", _SCRIPT_DIR, flush=True)
    root = ensure_innovation_common_on_path(_SCRIPT_DIR)
    print("  公共模块搜索根:", root, flush=True)

    missing = []
    for name in REQUIRED_IN_PARENT:
        path = os.path.join(root, name)
        ok = os.path.isfile(path)
        print("  [%s] %s" % ("OK" if ok else "缺失", path), flush=True)
        if not ok:
            missing.append(name)

    for name in OPTIONAL_IN_PARENT:
        path = os.path.join(root, name)
        ok = os.path.isfile(path)
        print("  [%s] %s（无则关闭 MySQL 或设 INNOVATION_MYSQL_DISABLE=1）"
              % ("OK" if ok else "可选缺失", path), flush=True)

    cookie = os.environ.get("SCIENCEORG_COOKIE_FILE") or os.path.join(
        _SCRIPT_DIR, "scienceorg_cookies.txt"
    )
    print("  Cookie 文件:", cookie, "存在=", os.path.isfile(cookie), flush=True)

    if missing:
        print("\n缺少文件: %s" % ", ".join(missing), flush=True)
        print("只需上传缺失项到: %s" % root, flush=True)
        print("  scp -r common root@服务器:%s/" % root, flush=True)
        if len(missing) < len(REQUIRED_IN_PARENT):
            print("（其余公共模块已存在，不必重复上传）\n", flush=True)
        print(common_modules_missing_hint(_SCRIPT_DIR), flush=True)
        return 1

    try:
        from common import rows as com  # noqa: F401
        import scienceorg_v2 as so  # noqa: F401
        print("\n导入 scienceorg_v2 成功，可运行: python scienceorg_v2.py", flush=True)
        return 0
    except Exception as e:
        print("\n导入失败:", e, flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())

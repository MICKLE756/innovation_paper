#!/usr/bin/env python3
"""
run.py —— 创新资讯 innovation 清洗流程统一入口（一个命令跑全程 / 分步 / 自检 / 小批测试）
（本套仅处理 innovation；paper 将来是独立的一套：paper_* + aiot_spider_paper_middle）

常用：
  python run.py check          # 自检：依赖、数据库连接、middle 表、待处理条数
  python run.py init           # 建 middle 表（若不存在）并打印表结构
  python run.py test           # 小批试跑：dedup 预览(不写库) + clean 前 30 条，验证落库字段
  python run.py all            # 【每天就跑这个】先全量去重(写库) 再对新代表打分入库
  python run.py dedup          # 只跑去重
  python run.py clean          # 只跑打分入库

分步/调参示例：
  python run.py dedup --dry-run                 # 只报告分组、不写库
  python run.py dedup --threshold 0.8 --write   # 阈值 0.8，真正写库
  python run.py clean --max-total 30            # 每站点只处理 30 条（小批验证）
  python run.py clean --translate-content       # 同时翻译正文 content_cn

说明：
- 去重(dedup)纯本地、不花 GPT；只有 clean 里给“代表”打分/翻译才用 GPT。
- 正确顺序永远是先 dedup 再 clean（all 已经帮你按这个顺序）。
- 数据库连接读环境变量 INNOVATION_MYSQL_*（见 .env）。
"""
from __future__ import annotations

import argparse
import os
import sys

# 让 `spider/innovation_spider/` 在 sys.path，以便 `from common.env import ...`
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
_INNOVATION_DIR = os.path.join(_PROJECT_ROOT, "spider", "innovation_spider")
if os.path.isdir(_INNOVATION_DIR) and _INNOVATION_DIR not in sys.path:
    sys.path.insert(0, _INNOVATION_DIR)

try:
    try:
        from common.env import load_env_file  # 项目内：innovation/common/env.py
    except Exception:
        from env_loader import load_env_file  # 旧服务器顶层 env_loader.py
except Exception:  # 无 env_loader 时的极简回退（测试用；整合进爬虫项目后自动改用项目内的 env_loader，不必删）
    def load_env_file(*_a, **_k):
        import os as _os
        for _d in (_os.path.dirname(_os.path.abspath(__file__)), _os.getcwd()):
            _p = _os.path.join(_d, ".env")
            if _os.path.isfile(_p):
                with open(_p, encoding="utf-8") as _f:
                    for _ln in _f:
                        _ln = _ln.strip()
                        if _ln and not _ln.startswith("#") and "=" in _ln:
                            _key, _val = _ln.split("=", 1)
                            _os.environ.setdefault(_key.strip(), _val.strip().strip('"').strip("'"))
                break



def _need(mod_hint: str, e: Exception):
    print(f"[缺依赖/模块] {mod_hint}\n  详细: {e}\n  请先: pip install pymysql openai scikit-learn pandas openpyxl")
    return 2


def cmd_check(_args) -> int:
    print("== 自检 ==")
    # 1) 依赖
    missing = []
    for name in ["pymysql", "openai", "sklearn", "pandas", "openpyxl"]:
        try:
            __import__(name)
        except Exception:
            missing.append(name)
    print(f"依赖: {'全部就绪' if not missing else '缺少 ' + ', '.join(missing)}")
    if missing:
        print("  安装: pip install pymysql openai scikit-learn pandas openpyxl")

    # 2) 环境变量
    envs = ["INNOVATION_MYSQL_HOST", "INNOVATION_MYSQL_USER", "INNOVATION_MYSQL_DATABASE"]
    try:
        load_env_file()
    except Exception:
        pass
    miss_env = [e for e in envs if not os.environ.get(e)]
    print(f"数据库环境变量: {'已配置' if not miss_env else '缺少 ' + ', '.join(miss_env)}")

    # 3) 数据库连接 + 表 + 计数
    try:
        import innovation_mysql_middle as db
    except Exception as e:
        return _need("innovation_mysql_middle", e)
    try:
        exists = db.table_exists()
        print(f"middle 表({db.MIDDLE_TABLE}): {'存在' if exists else '不存在（先运行 python run.py init）'}")
        if exists:
            st = db.middle_stats()
            print(f"  middle 现有: 共 {st['total']} 行 | relevant=1 {st['relevant']} | is_duplicate=1 {st['duplicate']}")
            pend = db.count_pending_by_site()
            total_pending = sum(pend.values())
            print(f"  待处理(源表未进 middle): 共 {total_pending} 条 -> {pend if pend else '（无）'}")
    except Exception as e:
        print(f"[数据库连接失败] {e}")
        print("  检查 INNOVATION_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE，以及网络是否可达。")
        return 1
    print("自检完成。")
    return 0


def cmd_init(_args) -> int:
    try:
        import innovation_mysql_middle as db
    except Exception as e:
        return _need("innovation_mysql_middle", e)
    print("将创建 middle 表（若已存在则不改动）。建议结构：")
    print(db.MIDDLE_DDL)
    try:
        db.ensure_middle_table()
        print(f"[OK] {db.MIDDLE_TABLE} 已就绪。")
        return 0
    except Exception as e:
        print(f"[失败] 建表出错：{e}")
        return 1


def _set_env_from_dedup_args(args):
    if getattr(args, "dry_run", False):
        os.environ["INNOVATION_DEDUP_DRY_RUN"] = "1"
    if getattr(args, "write", False):
        os.environ["INNOVATION_DEDUP_DRY_RUN"] = "0"
    if getattr(args, "threshold", None) is not None:
        os.environ["INNOVATION_DEDUP_THRESHOLD"] = str(args.threshold)
    if getattr(args, "anchor", None) is not None:
        os.environ["INNOVATION_DEDUP_ANCHOR_DAYS"] = str(args.anchor)
    if getattr(args, "scope", None):
        os.environ["INNOVATION_DEDUP_SCOPE"] = args.scope


def _set_env_from_clean_args(args):
    if getattr(args, "max_total", None) is not None:
        os.environ["INNOVATION_CLEAN_MAX_TOTAL"] = str(args.max_total)
    if getattr(args, "translate_content", False):
        os.environ["INNOVATION_TRANSLATE_CONTENT"] = "1"


def cmd_dedup(args) -> int:
    _set_env_from_dedup_args(args)
    try:
        import innovation_dedup as dedup
    except Exception as e:
        return _need("innovation_dedup", e)
    return dedup.run()


def cmd_clean(args) -> int:
    _set_env_from_clean_args(args)
    try:
        import innovation_clean as clean
    except Exception as e:
        return _need("innovation_clean", e)
    return clean.run()


def cmd_all(args) -> int:
    # 每日流程：先去重(写库) 再打分入库
    os.environ.setdefault("INNOVATION_DEDUP_DRY_RUN", "0")      # all 默认真正写库
    os.environ.setdefault("INNOVATION_DEDUP_ANCHOR_DAYS", "all")  # 增量对全量代表查重
    _set_env_from_dedup_args(args)
    _set_env_from_clean_args(args)

    print("========== 步骤 1/2：去重 ==========")
    try:
        import innovation_dedup as dedup
    except Exception as e:
        return _need("innovation_dedup", e)
    rc = dedup.run()
    if rc != 0:
        print("[停止] 去重失败，未进行打分。")
        return rc

    print("\n========== 步骤 2/2：打分入库 ==========")
    try:
        import innovation_clean as clean
    except Exception as e:
        return _need("innovation_clean", e)
    return clean.run()


def cmd_test(args) -> int:
    # 小批试跑：先清空 middle -> dedup 真写库(小批) -> clean 前 N 条，验证落库与去重效果
    n = args.max_total or 30
    print(f"== 小批试跑：清空 middle + dedup + clean 每站点前 {n} 条 ==\n")
    try:
        import innovation_mysql_middle as db
        import innovation_dedup as dedup
        import innovation_clean as clean
    except Exception as e:
        return _need("innovation_dedup/clean/middle", e)

    # test 每次都重置 middle，保证是干净的重新录入
    c = input(f"⚠ test 会先清空 {db.MIDDLE_TABLE}（仅测试数据）。确认？(Y/n): ").strip().lower()
    if c in ("n", "no"):
        print("已取消。")
        return 0
    try:
        db.truncate_middle()
        print("[已清空 middle 表]")
    except Exception as e:
        print(f"[清空失败] {e}")
        return 1

    # 小批也真正写库去重（这样 clean 的“已判重复跳过”能被验证到）
    os.environ["INNOVATION_DEDUP_DRY_RUN"] = "0"
    os.environ.setdefault("INNOVATION_DEDUP_ANCHOR_DAYS", "all")

    print("---- dedup（真写库，重复项 relevant=0/is_duplicate=1）----")
    rc = dedup.run()
    if rc != 0:
        return rc
    print("\n---- clean 小批打分（真正写入 middle，用于核对字段）----")
    os.environ["INNOVATION_CLEAN_MAX_TOTAL"] = str(n)
    if getattr(args, "translate_content", False):
        os.environ["INNOVATION_TRANSLATE_CONTENT"] = "1"
    rc = clean.run()
    if rc == 0:
        print(f"\n[提示] 请到 {os.environ.get('INNOVATION_MYSQL_DATABASE','库')}.{db.MIDDLE_TABLE} "
              f"抽查这 {n} 条的 relevant / is_duplicate / 三分数 / title_cn 是否正确；"
              f"没问题后用 `python run.py all` 跑全量。")
    return rc


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="创新资讯清洗流程入口")
    sub = p.add_subparsers(dest="cmd")  # 不带命令时不报错，main() 里默认走 check

    sub.add_parser("check", help="自检：依赖/数据库/表/待处理条数").set_defaults(func=cmd_check)
    sub.add_parser("init", help="建 middle 表并打印结构").set_defaults(func=cmd_init)

    pd = sub.add_parser("dedup", help="只跑去重（纯本地，不花 GPT）")
    pd.add_argument("--dry-run", action="store_true", help="只报告分组，不写库")
    pd.add_argument("--write", action="store_true", help="真正写库（覆盖 dry-run）")
    pd.add_argument("--threshold", type=float, help="相似度阈值，默认 0.85")
    pd.add_argument("--anchor", help="增量锚点：all(默认)/0(关闭)/N(近N天)")
    pd.add_argument("--scope", choices=["global", "site"], help="global 跨站点 / site 仅同站")
    pd.set_defaults(func=cmd_dedup)

    pc = sub.add_parser("clean", help="只跑打分入库（用 GPT）")
    pc.add_argument("--max-total", type=int, help="每站点最多处理条数（小批验证用）")
    pc.add_argument("--translate-content", action="store_true", help="同时翻译正文 content_cn")
    pc.set_defaults(func=cmd_clean)

    pa = sub.add_parser("all", help="【每天跑这个】先去重再打分入库")
    pa.add_argument("--threshold", type=float)
    pa.add_argument("--anchor")
    pa.add_argument("--scope", choices=["global", "site"])
    pa.add_argument("--max-total", type=int)
    pa.add_argument("--translate-content", action="store_true")
    pa.set_defaults(func=cmd_all)

    pt = sub.add_parser("test", help="小批试跑：dedup 预览 + clean 前 N 条")
    pt.add_argument("--max-total", type=int, default=30, help="clean 每站点条数，默认 30")
    pt.add_argument("--translate-content", action="store_true")
    pt.set_defaults(func=cmd_test)

    return p


def _interactive() -> int:
    """无参数直接运行时的交互菜单（适合在 PyCharm 里点 Run）。"""
    menu = [
        ("1", "check", "自检（依赖 / 数据库 / 待处理条数）"),
        ("2", "init", "建 middle 表并打印结构"),
        ("3", "test", "小批试跑（dedup 预览 + clean 前 30 条）"),
        ("4", "all", "每日全量（先去重，再对新代表打分入库）★"),
        ("5", "dedup", "只跑去重（不花 GPT）"),
        ("6", "clean", "只跑打分入库"),
        ("0", "exit", "退出"),
    ]
    print("\n==== 创新资讯清洗流程 ====")
    for key, cmd, desc in menu:
        print(f"  {key}) {cmd:6s} {desc}")
    sel = input("请输入数字并回车: ").strip()
    mapping = {key: cmd for key, cmd, _ in menu}
    cmd = mapping.get(sel)
    if cmd is None:
        print("无效选择。")
        return 2
    if cmd == "exit":
        return 0
    if cmd == "all":
        c = input("⚠ all 会对全量新数据打分，消耗 GPT token。确认执行？(y/N): ").strip().lower()
        if c not in ("y", "yes"):
            print("已取消。")
            return 0
    # 复用子命令解析，拿到该命令的默认参数后执行
    args = build_parser().parse_args([cmd])
    return args.func(args)


def main() -> int:
    argv = sys.argv[1:]
    if not argv:
        return _interactive()  # 直接运行 -> 弹菜单
    args = build_parser().parse_args(argv)
    if not getattr(args, "cmd", None):
        return _interactive()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

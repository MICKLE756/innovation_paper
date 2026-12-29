"""pipeline 公共模块：项目根、环境、建表、爬虫清单、去重清洗编排。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 本文件位于 <项目根>/pipeline/，spider/、clean_v1/、.env、logs/ 都在项目根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
_INNOVATION_SPIDER = os.path.join(ROOT, "spider", "innovation_spider")
_PAPER_SPIDER = os.path.join(ROOT, "spider", "papers_spider")
_CLEAN_INNOVATION = os.path.join(ROOT, "clean_v1", "innovation_cleaning")
_CLEAN_PAPER = os.path.join(ROOT, "clean_v1", "paper_cleaning")

for _p in (ROOT, PIPELINE_DIR, _INNOVATION_SPIDER, _PAPER_SPIDER, _CLEAN_INNOVATION, _CLEAN_PAPER):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import daily_log  # noqa: E402

_LOG_LOCK = threading.Lock()
_FINAL_TABLES = (
    ("aiot_spider_innovation_middle_v1", "aiot_spider_innovation_final"),
    ("aiot_spider_paper_middle_v1", "aiot_spider_paper_final"),
)

INNOVATION_SPIDERS = [
    ("arstechnica", os.path.join(_INNOVATION_SPIDER, "arstechnica", "arstechnica_v2.py")),
    ("engadget", os.path.join(_INNOVATION_SPIDER, "engadget", "engadget_v2.py")),
    ("scienceorg", os.path.join(_INNOVATION_SPIDER, "scienceorg", "scienceorg_v2.py")),
    ("techcrunch", os.path.join(_INNOVATION_SPIDER, "techcrunch", "techcrunch_v2.py")),
    ("technode", os.path.join(_INNOVATION_SPIDER, "technode", "technode_v2.py")),
    ("theverge", os.path.join(_INNOVATION_SPIDER, "theverge", "verge_v2.py")),
    ("2firsts", os.path.join(_INNOVATION_SPIDER, "2firsts", "2firsts_v2.py")),
]

PAPER_SPIDERS = [
    ("ieee_spectrum", os.path.join(_PAPER_SPIDER, "ieee_spectrum", "ieee_spectrum_v2.py")),
    ("nature", os.path.join(_PAPER_SPIDER, "nature", "nature_v2.py")),
    ("phyorg", os.path.join(_PAPER_SPIDER, "phyorg", "phyorg_v2.py")),
    ("quantamagazine", os.path.join(_PAPER_SPIDER, "quantamagazine", "quantamagazine_v2.py")),
    ("scientific_american", os.path.join(_PAPER_SPIDER, "scientific_american", "scientific_american_v2.py")),
]


def log(msg: str) -> None:
    step = (os.environ.get("INFOPAPER_LOG_STEP") or "pipeline").strip() or "pipeline"
    with _LOG_LOCK:
        daily_log.append_daily(ROOT, step, msg)


def load_env_file() -> None:
    env_path = os.path.join(ROOT, ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def target_db() -> str:
    """目标库只读 .env 的 INNOVATION_MYSQL_DATABASE。"""
    name = (os.environ.get("INNOVATION_MYSQL_DATABASE") or "").strip()
    if not name:
        raise RuntimeError("未配置 INNOVATION_MYSQL_DATABASE，请在项目 .env 中填写目标库名")
    if not all(ch.isalnum() or ch == "_" for ch in name):
        raise RuntimeError("INNOVATION_MYSQL_DATABASE 只能包含字母、数字和下划线")
    return name


def bind_target_db() -> str:
    """加载 .env，并把论文库连接补齐到同一套 INNOVATION_MYSQL_*。"""
    load_env_file()
    db = target_db()
    os.environ["INNOVATION_MYSQL_DATABASE"] = db
    os.environ["PAPER_MYSQL_DATABASE"] = db
    for src, dst in (
        ("INNOVATION_MYSQL_HOST", "PAPER_MYSQL_HOST"),
        ("INNOVATION_MYSQL_PORT", "PAPER_MYSQL_PORT"),
        ("INNOVATION_MYSQL_USER", "PAPER_MYSQL_USER"),
        ("INNOVATION_MYSQL_PASSWORD", "PAPER_MYSQL_PASSWORD"),
    ):
        if not (os.environ.get(dst) or "").strip() and (os.environ.get(src) or "").strip():
            os.environ[dst] = os.environ[src]
    return db


def resolve_window(
    days: int | None = None,
    start: str | None = None,
    end: str | None = None,
) -> tuple[str, str, int, bool]:
    """解析采集窗口。给了 --start 时按起止日；否则按 --days 从今天往前推。"""
    end_d = date.fromisoformat(end) if end else date.today()
    if start:
        start_d = date.fromisoformat(start)
        backfill = True
    else:
        if days is None or days < 1:
            raise ValueError("days 至少为 1")
        start_d = end_d - timedelta(days=days)
        backfill = days > 7
    if start_d > end_d:
        raise ValueError("开始日期不能晚于结束日期")
    span_days = (end_d - start_d).days + 1
    return start_d.isoformat(), end_d.isoformat(), span_days, backfill


def apply_window(
    days: int | None = None,
    start: str | None = None,
    end: str | None = None,
) -> tuple[str, str]:
    """加载 .env 后设置日期窗口和各站翻页策略。目标库保持 .env 中的库名。"""
    bind_target_db()
    start_s, end_s, span_days, backfill = resolve_window(days=days, start=start, end=end)
    os.environ["INNOVATION_START_DATE"] = start_s
    os.environ["INNOVATION_END_DATE"] = end_s
    os.environ["PAPER_START_DATE"] = start_s
    os.environ["INNOVATION_OUTPUT_DIR"] = os.path.join(ROOT, "output", "daily", "innovation")
    os.environ["PAPER_OUTPUT_DIR"] = os.path.join(ROOT, "output", "daily", "papers")
    os.environ["INNOVATION_SKIP_SOURCE"] = "mysql"
    os.environ["PAPER_SKIP_SOURCE"] = "mysql"
    os.environ["SCIENCEORG_SKIP_SOURCE"] = "mysql"
    os.environ["SCIENCEORG_COOKIE_AUTO_SAVE"] = "0"
    os.environ.setdefault("PHYORG_ENABLE_RSS", "1")
    os.environ.setdefault("PHYORG_SLEEP_MIN", "3")
    os.environ.setdefault("PHYORG_SLEEP_MAX", "6")
    os.environ.setdefault("NATURE_LIST_EMPTY_PAGES", "2")
    os.environ.setdefault("SCIENCEORG_EMPTY_NEW_PAGE_STREAK", "2")
    if backfill:
        os.environ["INFOPAPER_BACKFILL"] = "1"
        os.environ["INNOVATION_FULL_BACKFILL"] = "1"
        os.environ["VERGE_FULL_BACKFILL"] = "1"
        os.environ["ENGADGET_FULL_BACKFILL"] = "1"
        os.environ["TC_FULL_BACKFILL"] = "1"
        os.environ["TC_STOP_ON_PAGE_ALL_EXIST"] = "0"
        os.environ["SCIENCEORG_FULL_BACKFILL"] = "1"
        os.environ["SCIENCEORG_STOP_ON_PAGE_ALL_EXIST"] = "0"
        os.environ["TECHNODE_LIST_MODE"] = os.environ.get("TECHNODE_LIST_MODE") or "auto"
        os.environ["PHYORG_ARCHIVE_RECENT_DAYS"] = "0"
        os.environ["NATURE_SKIP_SITEMAP"] = "0"
        os.environ["IEEE_SKIP_SITEMAP"] = "0"
        os.environ["SA_SKIP_SITEMAP"] = "0"
        os.environ.setdefault("VERGE_MAX_LIST_PAGES", "800")
        os.environ.setdefault("ARSTECH_MAX_LIST_PAGES_SAFETY", "8000")
        os.environ.setdefault("SCIENCEORG_MAX_PAGES_PER_CHUNK", "80")
        os.environ.setdefault("NATURE_LIST_MAX_PAGES", "280")
        os.environ.setdefault("IEEE_TOPIC_MAX_PAGES", "20")
        os.environ.setdefault("PREPRINT_ARXIV_PAGES", str(max(30, span_days * 15)))
        os.environ.setdefault("PREPRINT_BIO_PAGES", str(max(200, span_days * 8)))
        os.environ.setdefault("CRAWL_SITE_TIMEOUT", "0")
        for key in (
            "ENGADGET_MAX_PAGES",
            "TC_MAX_API_PAGES",
            "TC_MAX_HTML_PAGES",
            "PAPER_MAX_PAGES",
        ):
            os.environ.pop(key, None)
    else:
        os.environ["INFOPAPER_BACKFILL"] = "0"
        os.environ["INNOVATION_FULL_BACKFILL"] = "0"
        os.environ.setdefault("VERGE_FULL_BACKFILL", "0")
        os.environ.setdefault("VERGE_MAX_LIST_PAGES", "8")
        os.environ.setdefault("ENGADGET_FULL_BACKFILL", "0")
        os.environ.setdefault("ENGADGET_MAX_PAGES", "25")
        os.environ.setdefault("TC_FULL_BACKFILL", "0")
        os.environ.setdefault("TC_STOP_ON_PAGE_ALL_EXIST", "1")
        os.environ.setdefault("TC_MAX_API_PAGES", "15")
        os.environ.setdefault("TC_MAX_HTML_PAGES", "20")
        os.environ.setdefault("ARSTECH_MAX_LIST_PAGES_SAFETY", "20")
        os.environ.setdefault("TECHNODE_LIST_MODE", "rss")
        os.environ["SCIENCEORG_FULL_BACKFILL"] = "0"
        os.environ["SCIENCEORG_STOP_ON_PAGE_ALL_EXIST"] = "1"
        os.environ.setdefault("SCIENCEORG_MAX_PAGES_PER_CHUNK", "5")
        os.environ.setdefault("PHYORG_ARCHIVE_RECENT_DAYS", str(days or span_days))
        os.environ.setdefault("NATURE_LIST_MAX_PAGES", "8")
        os.environ.setdefault("IEEE_TOPIC_MAX_PAGES", "3")
        os.environ.setdefault("PAPER_MAX_PAGES", "10")
        os.environ.setdefault("PREPRINT_ARXIV_PAGES", "30")
        os.environ.setdefault("PREPRINT_BIO_PAGES", "40")
        os.environ.setdefault("CRAWL_SITE_TIMEOUT", "7200")
    os.makedirs(os.environ["INNOVATION_OUTPUT_DIR"], exist_ok=True)
    os.makedirs(os.environ["PAPER_OUTPUT_DIR"], exist_ok=True)
    return start_s, end_s


def _connect(database: str | None):
    import pymysql

    return pymysql.connect(
        host=os.environ.get("INNOVATION_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("INNOVATION_MYSQL_PORT", "3306")),
        user=os.environ.get("INNOVATION_MYSQL_USER", ""),
        password=os.environ.get("INNOVATION_MYSQL_PASSWORD", ""),
        database=database,
        charset="utf8mb4",
        autocommit=True,
    )


def _table_exists(cur, database: str, name: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema=%s AND table_name=%s",
        (database, name),
    )
    return int(cur.fetchone()[0]) > 0


def _load_module(mod_name: str, mod_path: str):
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_innovation_mysql():
    """按独立包名加载资讯源表模块，避免和 pipeline.common 撞名。"""
    pkg_name = "_infopaper_innovation_common"
    pkg_dir = os.path.join(_INNOVATION_SPIDER, "common")
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            os.path.join(pkg_dir, "__init__.py"),
            submodule_search_locations=[pkg_dir],
        )
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg
        spec.loader.exec_module(pkg)
    mod_name = pkg_name + ".mysql"
    if mod_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            mod_name,
            os.path.join(pkg_dir, "mysql.py"),
        )
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = pkg_name
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[mod_name]


def ensure_schema() -> str:
    """库不存在则创建；源表、middle、final 不存在则按代码结构创建。
    已有源表和数据不动。已有 middle/final 只补缺失的打分列。"""
    db = bind_target_db()
    conn = _connect(None)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        conn.close()
    log(f"目标库已就绪: {db}")

    if _PAPER_SPIDER not in sys.path:
        sys.path.insert(0, _PAPER_SPIDER)
    innovation_mysql = _load_innovation_mysql()
    import paper_mysql

    source_mods = (
        ("aiot_spider_innovation", innovation_mysql),
        ("aiot_spider_paper", paper_mysql),
    )
    conn = _connect(db)
    try:
        with conn.cursor() as cur:
            existed = {name: _table_exists(cur, db, name) for name, _mod in source_mods}
    finally:
        conn.close()
    for name, mod in source_mods:
        if existed[name]:
            log(f"表已存在，保持不动: {db}.{name}")
            continue
        src_conn = mod._connect()
        try:
            mod.ensure_table(src_conn)
        finally:
            src_conn.close()
        log(f"已按代码结构建源表: {db}.{name}")

    middle_mods = {}
    for mod_name, mod_path in (
        ("innovation_mysql_middle", os.path.join(_CLEAN_INNOVATION, "innovation_mysql_middle.py")),
        ("paper_mysql_middle", os.path.join(_CLEAN_PAPER, "paper_mysql_middle.py")),
    ):
        mod = _load_module(mod_name, mod_path)
        middle_mods[mod.MIDDLE_TABLE] = mod
        existed = mod.table_exists()
        mod.ensure_middle_table()
        if existed:
            log(f"middle 表已就绪: {db}.{mod.MIDDLE_TABLE}")
        else:
            log(f"已按代码结构建 middle 表: {db}.{mod.MIDDLE_TABLE}")

    conn = _connect(db)
    try:
        with conn.cursor() as cur:
            existed_final = {
                final: _table_exists(cur, db, final) for _middle, final in _FINAL_TABLES
            }
            for middle, final in _FINAL_TABLES:
                if not existed_final[final]:
                    cur.execute(f"CREATE TABLE IF NOT EXISTS `{final}` LIKE `{middle}`")
                    log(f"已按 middle 结构建 final 表: {db}.{final}")
    finally:
        conn.close()
    for middle, final in _FINAL_TABLES:
        added = middle_mods[middle].ensure_score_columns(final)
        if existed_final[final] and added:
            log(f"已给 final 表补打分列: {db}.{final} ({', '.join(added)})")
        elif existed_final[final]:
            log(f"final 表已就绪: {db}.{final}")
    return db


def _run_script(script_path: str, script_dir: str, name: str) -> bool:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    log(f"  启动: {name}")
    try:
        result = subprocess.run(
            [sys.executable, script_path],
            cwd=script_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3600,
        )
        for line in result.stdout.splitlines():
            if line.strip():
                log(f"    {line}")
        for line in result.stderr.splitlines():
            if line.strip():
                log(f"    [stderr] {line}")
        if result.returncode != 0:
            log(f"  [失败] {name} 退出码={result.returncode}")
            return False
        log(f"  [完成] {name}")
        return True
    except subprocess.TimeoutExpired:
        log(f"  [超时] {name} 超过 3600s")
        return False
    except Exception as exc:
        log(f"  [异常] {name}: {exc}")
        return False


def refresh_scienceorg_login_cookie() -> bool:
    script = os.path.join(_INNOVATION_SPIDER, "scienceorg", "refresh_scienceorg_cookie_daily.py")
    if not os.path.isfile(script):
        log("  [跳过] 未找到 scienceorg 每日 Cookie 脚本")
        return False
    log("  Science.org：先检测现有 Cookie，不可用再登录")
    return _run_script(script, os.path.dirname(script), "innovation/scienceorg-cookie")


def _run_site(name: str, script: str, extra: dict | None = None, argv: list[str] | None = None) -> bool:
    run_env = os.environ.copy()
    run_env["PYTHONIOENCODING"] = "utf-8"
    run_env["PYTHONUNBUFFERED"] = "1"
    if extra:
        run_env.update(extra)
    log(f"  启动: {name}")
    proc = subprocess.Popen(
        [sys.executable, "-u", script] + list(argv or []),
        cwd=os.path.dirname(script),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def _pump() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            text = line.rstrip()
            if text:
                log(f"    [{name}] {text}")

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    timeout_s = int(os.environ.get("CRAWL_SITE_TIMEOUT", "7200") or "7200")
    try:
        rc = proc.wait(timeout=None if timeout_s <= 0 else timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        reader.join(timeout=5)
        log(f"  [超时] {name} 超过 {timeout_s}s")
        return False
    reader.join(timeout=5)
    if rc != 0:
        log(f"  [失败] {name} 退出码={rc}")
        return False
    log(f"  [完成] {name}")
    return True


def _refresh_cookie_with_retry() -> bool:
    times = int(os.environ.get("SCIENCEORG_COOKIE_RETRY_TIMES", "2") or "2")
    gap_min = float(os.environ.get("SCIENCEORG_COOKIE_RETRY_GAP_MIN", "20") or "20")
    for attempt in range(max(0, times) + 1):
        if refresh_scienceorg_login_cookie():
            return True
        if attempt >= times:
            return False
        log(f"  [警告] scienceorg Cookie 未更新，{gap_min:g} 分钟后重试（第 {attempt + 1}/{times} 次）")
        time.sleep(gap_min * 60)
    return False


def _run_scienceorg_with_cookie(
    name: str, script: str, extra: dict | None = None, argv: list[str] | None = None
) -> bool:
    log(f"  {name}: Cookie 自检（能用则跳过登录，不阻塞其他站点）")
    if not _refresh_cookie_with_retry():
        log(f"  [警告] {name} Cookie 未更新，用现有文件开爬")
    return _run_site(name, script, extra, argv)


def run_sites(jobs: list[tuple[str, str, dict | None, list[str] | None]], workers: int) -> list[str]:
    if not jobs:
        return []
    workers = max(1, min(workers, len(jobs)))
    log(f"并发爬取: {workers} 路，共 {len(jobs)} 个站点")
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {}
        for name, script, extra, argv in jobs:
            if name.endswith("scienceorg"):
                fut = ex.submit(_run_scienceorg_with_cookie, name, script, extra, argv)
            else:
                fut = ex.submit(_run_site, name, script, extra, argv)
            futs[fut] = name
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                ok = fut.result()
            except Exception as exc:
                log(f"  [失败] {name}: {exc}")
                failed.append(name)
                continue
            if not ok:
                failed.append(name)
    return failed


def run_clean_module(module_path: str, name: str, env_overrides: dict | None = None) -> bool:
    if env_overrides:
        os.environ.update(env_overrides)
    log(f"  启动: {name}")
    try:
        spec = importlib.util.spec_from_file_location(name, module_path)
        mod = importlib.util.module_from_spec(spec)
        old_path = sys.path[:]
        sys.path.insert(0, os.path.dirname(module_path))
        try:
            spec.loader.exec_module(mod)
            rc = mod.run()
        finally:
            sys.path = old_path
        if rc != 0:
            log(f"  [失败] {name} 返回码={rc}")
            return False
        log(f"  [完成] {name}")
        return True
    except Exception as exc:
        log(f"  [异常] {name}: {exc}")
        return False


def run_innovation_clean(max_total: int = 0) -> bool:
    dedup_env = {
        "INNOVATION_DEDUP_DRY_RUN": "0",
        "INNOVATION_DEDUP_ANCHOR_DAYS": "0",
        "INNOVATION_DEDUP_SCOPE": "site",
    }
    clean_env = {
        "INNOVATION_TRANSLATE_CONTENT": "0",
        "INNOVATION_CLEAN_MAX_TOTAL": str(max_total),
    }
    if not run_clean_module(os.path.join(_CLEAN_INNOVATION, "innovation_dedup.py"), "innovation_dedup", dedup_env):
        return False
    return run_clean_module(os.path.join(_CLEAN_INNOVATION, "innovation_clean.py"), "innovation_clean", clean_env)


def run_paper_clean(max_total: int = 0) -> bool:
    dedup_env = {
        "PAPER_DEDUP_DRY_RUN": "0",
        "PAPER_DEDUP_ANCHOR_DAYS": "0",
        "PAPER_DEDUP_SCOPE": "site",
    }
    clean_env = {
        "PAPER_TRANSLATE_CONTENT": "0",
        "PAPER_CLEAN_MAX_TOTAL": str(max_total),
    }
    if not run_clean_module(os.path.join(_CLEAN_PAPER, "paper_dedup.py"), "paper_dedup", dedup_env):
        return False
    return run_clean_module(os.path.join(_CLEAN_PAPER, "paper_clean.py"), "paper_clean", clean_env)

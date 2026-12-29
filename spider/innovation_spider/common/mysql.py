"""
创新资讯各站 v2 共用：将文章行写入 MySQL（与 Excel 列一致）。

增量策略：仅插入库中尚不存在的 (website + 详情页URL)；已存在的行不修改、不覆盖（INSERT IGNORE）。

表名默认 innovation_news；可用环境变量 INNOVATION_MYSQL_TABLE 覆盖。
关闭写入：INNOVATION_MYSQL_DISABLE=1

使用前请在 MySQL 中创建库（若尚无）：CREATE DATABASE spider CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

数据库连接优先读环境变量（便于生产不落盘密码）：
INNOVATION_MYSQL_HOST / PORT / USER / PASSWORD / DATABASE
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from . import rows as _com_v2

# 与 Excel 共用同一列定义，保证表与 xlsx 不含已下线字段（如 发布时间ISO、图片文件夹、来源页面）
_ROW_KEYS = list(_com_v2.OUTPUT_COLUMNS)

TABLE_NAME = os.environ.get("INNOVATION_MYSQL_TABLE", "aiot_spider_innovation").strip() or "aiot_spider_innovation"

# 数据库列名统一改为英文：代码/Excel 仍保持中文键，写库时做映射即可
# 如需兼容旧表（中文列名），建议用新表名（INNOVATION_MYSQL_TABLE）新建英文结构后迁移数据。
_COL_MAP_ZH_TO_EN: dict[str, str] = {
    "标题": "title",
    "发布时间": "publish_time",
    "发布日期": "publish_date",
    "作者": "author",
    "摘要": "summary",
    "详情页URL": "detail_url",
    "板块来源": "section_source",
    "标签": "tags",
    "文章类型": "article_type",
    "原文内容": "content",
}

# 写入表时使用的英文列顺序（与 _ROW_KEYS 一一对应）
_DB_COLS: list[str] = [_COL_MAP_ZH_TO_EN.get(k, k) for k in _ROW_KEYS]

# 生产环境建议仅用环境变量提供密码，勿将真实密码提交到版本库
DB_CONFIG: dict[str, Any] = {
    "host": os.environ.get("INNOVATION_MYSQL_HOST", "10.101.22.206"),
    "port": int(os.environ.get("INNOVATION_MYSQL_PORT", "3306")),
    "user": os.environ.get("INNOVATION_MYSQL_USER", "agent"),
    "password": os.environ.get("INNOVATION_MYSQL_PASSWORD", "Smoore2026@"),
    "database": os.environ.get("INNOVATION_MYSQL_DATABASE", "aiot_agent"),
    "charset": "utf8mb4",
}

_table_ensured = False
_pymysql_missing_warned = False


def _backtick(col: str) -> str:
    return "`" + col.replace("`", "``") + "`"


def _mysql_col_type(db_col: str) -> str:
    # 统一按英文列名判断类型
    if db_col == "detail_url":
        return "VARCHAR(2048) NOT NULL"
    if db_col == "publish_date":
        return "VARCHAR(64)"
    if db_col == "article_type":
        return "VARCHAR(512)"
    if db_col == "content":
        return "MEDIUMTEXT"
    return "TEXT"


def _build_create_sql() -> str:
    body_lines = [
        "  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,",
        "  `website` VARCHAR(128) NOT NULL COMMENT '子项目目录名',",
    ]
    for db_c in _DB_COLS:
        body_lines.append(f"  {_backtick(db_c)} {_mysql_col_type(db_c)},")
    body_lines.extend(
        [
            "  `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '首次插入时间（仅 INSERT，不因重复键更新）',",
            "  PRIMARY KEY (`id`),",
            "  UNIQUE KEY `uk_website_detail_url` (`website`, `detail_url`(512))",
        ]
    )
    inner = "\n".join(body_lines)
    return f"CREATE TABLE IF NOT EXISTS `{TABLE_NAME}` (\n{inner}\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;"


_CREATE_SQL = _build_create_sql()


def _connect():
    import pymysql

    return pymysql.connect(
        host=DB_CONFIG["host"],
        port=int(DB_CONFIG["port"]),
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        database=DB_CONFIG["database"],
        charset=DB_CONFIG.get("charset", "utf8mb4"),
        autocommit=False,
    )


def ensure_table(conn) -> None:
    global _table_ensured
    with conn.cursor() as cur:
        cur.execute(_CREATE_SQL)
    conn.commit()
    _table_ensured = True


def _row_tuple(website: str, row: Mapping[str, Any]) -> tuple:
    if not (row.get("详情页URL") or "").strip():
        raise ValueError("详情页URL 为空，无法写入 MySQL")
    vals: list[Any] = [website]
    for k in _ROW_KEYS:
        v = row.get(k, "")
        if v is None:
            v = ""
        vals.append(str(v))
    return tuple(vals)


def fetch_detail_urls(website: str, exclude_placeholder: bool = False) -> set[str]:
    """读取库中已有 detail_url，供爬虫增量跳过（与 INSERT IGNORE 策略一致）。
    exclude_placeholder=True 时排除详情未抓到的降级行（正文为空、摘要=正文、或空摘要且正文=标题），
    让这类 URL 在后续运行中被重采。只读，不改已有行。"""
    w = (website or "").strip()
    if not w:
        return set()
    flag = (os.environ.get("INNOVATION_MYSQL_DISABLE") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return set()
    try:
        import pymysql  # noqa: F401
    except ImportError:
        return set()
    try:
        conn = _connect()
        try:
            if not _table_ensured:
                ensure_table(conn)
            sql = (
                f"SELECT `detail_url` FROM `{TABLE_NAME}` "
                "WHERE `website`=%s AND `detail_url` IS NOT NULL AND `detail_url`<>''"
            )
            params: tuple = (w,)
            if exclude_placeholder:
                # 正文为空一律待重采。摘要=正文只对新闻降级行重采；
                # 期刊付费文用摘要当正文（板块来源不含 News），算已采。
                sql += (
                    " AND NOT ("
                    " `content` IS NULL OR `content`=''"
                    " OR ("
                    " (`section_source` IS NULL OR `section_source`='' OR `section_source` LIKE '%%News%%')"
                    " AND ("
                    " (`summary` IS NOT NULL AND `summary`<>'' AND `summary`=`content`)"
                    " OR ((`summary` IS NULL OR `summary`='') AND `title` IS NOT NULL"
                    " AND `title`<>'' AND `title`=`content`)"
                    " )"
                    " )"
                    ")"
                )
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall() or []
        finally:
            conn.close()
        out = set()
        for r in rows:
            u = (r[0] if r else "") or ""
            u = str(u).strip()
            if u:
                out.add(u)
        return out
    except Exception as e:
        print(f"  MySQL 读取已有 URL 失败: {e}")
        return set()


def upsert_article_rows(rows: list[dict], website: str) -> int:
    """
    将多行（已为 build_excel_row 结构）增量插入：仅当 (website, 详情页URL) 尚不存在时插入；
    已存在的记录不修改。返回本批实际新插入的行数。
    """
    global _pymysql_missing_warned, _table_ensured
    if not rows:
        return 0
    # 同一批内重复 URL 只保留最后一条，避免单条 INSERT 多行撞唯一索引
    by_url: dict[str, dict] = {}
    for row in rows:
        u = (row.get("详情页URL") or "").strip()
        if u:
            by_url[u] = row
    rows = list(by_url.values())
    if not rows:
        return 0
    flag = (os.environ.get("INNOVATION_MYSQL_DISABLE") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return 0
    try:
        import pymysql  # noqa: F401
    except ImportError:
        if not _pymysql_missing_warned:
            print("  MySQL：未安装 pymysql，跳过数据库写入（pip install pymysql）")
            _pymysql_missing_warned = True
        return 0

    cols_sql = ", ".join(["`website`"] + [_backtick(c) for c in _DB_COLS])
    placeholders = ", ".join(["%s"] * (1 + len(_ROW_KEYS)))
    sql = f"INSERT IGNORE INTO `{TABLE_NAME}` ({cols_sql}) VALUES ({placeholders})"

    batch: list[tuple] = []
    for row in rows:
        try:
            batch.append(_row_tuple(website, row))
        except ValueError:
            continue
    if not batch:
        return 0

    try:
        conn = _connect()
        try:
            if not _table_ensured:
                ensure_table(conn)
            inserted = 0
            with conn.cursor() as cur:
                for tup in batch:
                    cur.execute(sql, tup)
                    if cur.rowcount and cur.rowcount > 0:
                        inserted += int(cur.rowcount)
            conn.commit()
        finally:
            conn.close()
        return inserted
    except Exception as e:
        print(f"  MySQL 写入失败（已保留 Excel）: {e}")
        if "1045" in str(e) or "Access denied" in str(e):
            print(
                "  提示：在 MySQL 上为该应用主机授权，或设置环境变量 "
                "INNOVATION_MYSQL_HOST / USER / PASSWORD / DATABASE；"
                "仅写 Excel 可设 INNOVATION_MYSQL_DISABLE=1"
            )
        return 0

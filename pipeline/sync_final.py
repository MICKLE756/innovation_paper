# -*- coding: utf-8 -*-
"""middle 表 relevant=1 行 → final 表镜像同步。

每次清洗完成后调用：
- middle 里 relevant=1 的新 URL → INSERT 进 final；
- 已有 URL → UPDATE（重洗后分数/译文可能变化）；
- final 里已不再是 relevant=1 的 URL → DELETE（镜像语义）。

关联键：website + detail_url（middle 的 source_id 全为 NULL，不能用）。
目标库由调用方指定；未指定时读 .env 的 INNOVATION_MYSQL_DATABASE。只读写该库。

独立运行：
  python pipeline/sync_final.py
"""
from __future__ import annotations

import os

import pymysql

_PAIRS = (
    ("aiot_spider_innovation_middle_v1", "aiot_spider_innovation_final"),
    ("aiot_spider_paper_middle_v1", "aiot_spider_paper_final"),
)

# id 各自自增；created_at/updated_at 由 final 表自己维护（建表默认值）
_SKIP_COLS = {"id", "created_at", "updated_at"}


def _connect(database: str):
    return pymysql.connect(
        host=os.environ.get("INNOVATION_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("INNOVATION_MYSQL_PORT", "3306")),
        user=os.environ.get("INNOVATION_MYSQL_USER", ""),
        password=os.environ.get("INNOVATION_MYSQL_PASSWORD", ""),
        database=database,
        charset="utf8mb4",
        autocommit=False,
    )


def _align_final_columns(cur, middle: str, final: str) -> None:
    """final 缺 middle 已有的列时补上，保证同步列一致。不改已有行。"""
    cur.execute(f"SHOW COLUMNS FROM `{middle}`")
    middle_cols = cur.fetchall()
    cur.execute(f"SHOW COLUMNS FROM `{final}`")
    final_names = {r[0] for r in cur.fetchall()}
    for field, col_type, nullable, _key, _default, _extra in middle_cols:
        if field in final_names or field in _SKIP_COLS:
            continue
        null_sql = "NULL" if nullable == "YES" else "NOT NULL"
        cur.execute(f"ALTER TABLE `{final}` ADD COLUMN `{field}` {col_type} {null_sql}")


def _sync_pair(cur, middle: str, final: str, log) -> None:
    cur.execute(f"CREATE TABLE IF NOT EXISTS `{final}` LIKE `{middle}`")
    _align_final_columns(cur, middle, final)
    cur.execute(f"SHOW COLUMNS FROM `{middle}`")
    cols = [r[0] for r in cur.fetchall() if r[0] not in _SKIP_COLS]
    col_list = ", ".join(f"`{c}`" for c in cols)

    cur.execute(f"SELECT {col_list} FROM `{middle}` WHERE relevant=1")
    src = {}
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        src[(d["website"], d["detail_url"])] = d

    cur.execute(f"SELECT website, detail_url FROM `{final}`")
    dst_keys = set(cur.fetchall())

    inserted = updated = deleted = 0
    placeholders = ",".join(["%s"] * len(cols))
    upd_cols = [c for c in cols if c not in ("website", "detail_url")]
    assignments = ", ".join(f"`{c}`=%s" for c in upd_cols)

    for key, d in src.items():
        if key not in dst_keys:
            cur.execute(
                f"INSERT INTO `{final}` ({col_list}) VALUES ({placeholders})",
                [d[c] for c in cols],
            )
            inserted += 1
        else:
            cur.execute(
                f"UPDATE `{final}` SET {assignments} WHERE website=%s AND detail_url=%s",
                [d[c] for c in upd_cols] + [key[0], key[1]],
            )
            updated += 1

    for w, u in sorted(dst_keys - set(src)):
        cur.execute(
            f"DELETE FROM `{final}` WHERE website=%s AND detail_url=%s", (w, u)
        )
        deleted += 1

    log(
        f"  {final}: 新增 {inserted} 更新 {updated} 删除 {deleted}"
        f"（middle relevant=1 共 {len(src)} 条）"
    )


def sync_final_tables(target_db: str | None = None, log=print) -> None:
    """把两张 middle 表的 relevant=1 行镜像同步到 final 表。整体一个事务。"""
    db = (target_db or os.environ.get("INNOVATION_MYSQL_DATABASE") or "").strip()
    if not db:
        raise RuntimeError("未指定目标库（target_db 或 INNOVATION_MYSQL_DATABASE）")
    conn = _connect(db)
    try:
        with conn.cursor() as cur:
            log(f"---- relevant=1 镜像同步 final（库={db}）----")
            for middle, final in _PAIRS:
                _sync_pair(cur, middle, final, log)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _load_env_file() -> None:
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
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


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="middle relevant=1 → final 镜像同步")
    parser.add_argument("--database", default="", help="目标库；留空则读 .env 的 INNOVATION_MYSQL_DATABASE")
    args = parser.parse_args()
    _load_env_file()
    database = (args.database or os.environ.get("INNOVATION_MYSQL_DATABASE") or "").strip()
    sync_final_tables(database)

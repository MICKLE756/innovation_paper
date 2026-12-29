# -*- coding: utf-8 -*-
"""
探测 7 本与电子烟/HNB 相关的 Science 期刊当期目录，抓详情并写入 txt。
只读：不写 MySQL / Excel / Cookie。

付费或需订阅时，原文内容改为作者 Abstract 全文（SCIENCEORG_FULL_ABSTRACT=1），不截断。
每本期刊一个 txt：innovation/scienceorg/probe_output/

运行（在 inforpaper 目录）:
  C:\\Software\\miniconda3\\envs\\infopaper1\\python.exe -X utf8 innovation\\scienceorg\\probe_science_journal.py

可选: PROBE_N=3  每本刊只抓前 N 篇；默认 0 表示该 feed 全部条目
"""
from __future__ import annotations

import os
import re
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

os.environ.setdefault("INNOVATION_MYSQL_DISABLE", "1")
os.environ.setdefault("INNOVATION_MYSQL_BATCH_SIZE", "0")
os.environ.setdefault("SCIENCEORG_COOKIE_AUTO_SAVE", "0")
os.environ["SCIENCEORG_FULL_ABSTRACT"] = "1"

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from scienceorg_bootstrap import ensure_innovation_common_on_path  # noqa: E402

ensure_innovation_common_on_path(_SCRIPT_DIR)

import feedparser  # noqa: E402
import scienceorg_v2 as site  # noqa: E402

# 电子烟/HNB 相关的 7 本。付费刊拿不到全文时，原文内容用作者 Abstract。
JOURNALS = [
    ("stm", "Science Translational Medicine"),
    ("science", "Science"),
    ("sciadv", "Science Advances"),
    ("bmef", "BME Frontiers"),
    ("adi", "Advanced Devices & Instrumentation"),
    ("energymatadv", "Energy Material Advances"),
    ("bmr", "Biomaterials Research"),
]

FEED_TMPL = "https://www.science.org/action/showFeed?type=etoc&feed=rss&jc=%s"
OUT_DIR = os.path.join(_SCRIPT_DIR, "probe_output")
PROBE_N = int(os.environ.get("PROBE_N", "0"))
FULLTEXT_MIN = 8000

_PAYWALL_MARKERS = (
    "access the full article",
    "already a subscriber",
    "view all access options to continue reading",
    "sign in as an individual or via your institution",
)


def _rss_kind(entry):
    for key in ("dc_type", "prism_section", "category"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            return str(val[0])[:80]
    return ""


def _is_subscription_wall(text):
    low = re.sub(r"\s+", " ", (text or "").lower())
    return any(marker in low for marker in _PAYWALL_MARKERS)


def _safe_filename(jc, label):
    name = re.sub(r'[<>:"/\\|?*]', "_", label).strip()
    name = re.sub(r"\s+", "_", name)
    return "%s__%s.txt" % (jc, name)


def _clip_line(text, n=70):
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s[:n]


def _article_block(idx, journal, kind, status, row):
    lines = [
        "",
        "=" * 72,
        "[%s] %s" % (idx, status),
        "期刊: %s" % journal,
        "文章类型: %s" % (kind or row.get("文章类型") or ""),
        "标题: %s" % (row.get("标题") or ""),
        "发布时间: %s" % (row.get("发布时间") or ""),
        "作者: %s" % (row.get("作者") or ""),
        "详情页URL: %s" % (row.get("详情页URL") or ""),
        "摘要:",
        (row.get("摘要") or "").strip(),
        "原文内容:",
        (row.get("原文内容") or "").strip(),
        "",
    ]
    return "\n".join(lines)


def _apply_paywall_policy(row):
    """订阅墙正文改成摘要。返回状态说明。"""
    content = (row.get("原文内容") or "").strip()
    summary = (row.get("摘要") or "").strip()
    if _is_subscription_wall(content):
        row["原文内容"] = summary
        return "订阅墙，原文内容已改用摘要"
    if len(content) >= FULLTEXT_MIN:
        return "全文"
    if content:
        return "正文"
    if summary:
        row["原文内容"] = summary
        return "无正文，原文内容已改用摘要"
    return "无正文也无摘要"


def _entries_for_journal(feed):
    picked = []
    for entry in feed.entries:
        link = site._normalize_url((entry.get("link") or "").strip())
        if "/doi/" not in link or "10." not in link:
            continue
        picked.append((entry, link))
        if PROBE_N > 0 and len(picked) >= PROBE_N:
            break
    return picked


def _crawl_journal(do_get, jc, label, out_path):
    feed_url = FEED_TMPL % jc
    print("[%s] Feed %s" % (label, feed_url), flush=True)
    n_full = n_abs = n_fail = n_body = 0
    try:
        xml = site._fetch_rss_direct(feed_url)
        feed = feedparser.parse(xml)
    except Exception as e:
        text = "期刊: %s\nFeed: %s\n拉取失败: %s\n" % (label, feed_url, e)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
        print("[%s] RSS 失败: %s" % (label, str(e)[:120]), flush=True)
        return {"label": label, "path": out_path, "entries": 0, "full": 0, "abstract": 0, "body": 0, "fail": 1}

    items = _entries_for_journal(feed)
    print("[%s] RSS %s 条，抓取 %s 篇" % (label, len(feed.entries), len(items)), flush=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("期刊: %s\nFeed: %s\nRSS条目: %s\n计划抓取: %s\n\n" % (
            label, feed_url, len(feed.entries), len(items),
        ))
        f.flush()
        for idx, (entry, link) in enumerate(items, 1):
            rss_row = site._article_dict_from_rss_entry(entry, section=label)
            kind = _rss_kind(entry)
            if kind:
                rss_row["文章类型"] = kind
            title = rss_row.get("标题") or ""
            row = rss_row
            try:
                d = site._parse_detail(do_get, link, section=label)
                merged = site._merge_article_fields(d, rss_row)
                if kind:
                    merged["文章类型"] = kind
                status = _apply_paywall_policy(merged)
                row = merged
                if status.startswith("订阅墙") or status.startswith("无正文"):
                    n_abs += 1
                elif status == "全文":
                    n_full += 1
                else:
                    n_body += 1
            except Exception as e:
                n_fail += 1
                row = rss_row
                if not (row.get("原文内容") or "").strip():
                    row["原文内容"] = (row.get("摘要") or "").strip()
                status = "详情失败，原文内容使用 RSS 摘要（%s）" % str(e)[:80]
                print("  %s/%s 失败 %s" % (idx, len(items), str(e)[:80]), flush=True)
            f.write(_article_block(idx, label, kind, status, row))
            f.flush()
            print("  %s/%s %s | %s" % (idx, len(items), status.split("，")[0], _clip_line(title)), flush=True)
            time.sleep(0.15)
        f.write("\n汇总: 全文 %s，正文 %s，摘要代替 %s，详情失败 %s\n" % (n_full, n_body, n_abs, n_fail))
    print("[%s] 已写入 %s  全文 %s 正文 %s 摘要 %s 失败 %s" % (
        label, out_path, n_full, n_body, n_abs, n_fail,
    ), flush=True)
    return {
        "label": label,
        "path": out_path,
        "entries": len(items),
        "full": n_full,
        "body": n_body,
        "abstract": n_abs,
        "fail": n_fail,
    }


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print("输出目录: %s" % OUT_DIR, flush=True)
    print("每刊篇数上限: %s" % ("全部" if PROBE_N <= 0 else PROBE_N), flush=True)
    session, do_get, engine, cloud = site._session_and_getter()
    site._bind_http_session(session)
    print("HTTP 后端: %s" % engine, flush=True)
    site._warmup_session(do_get, curl_sess=session, cloud_sess=cloud)

    reports = []
    for jc, label in JOURNALS:
        path = os.path.join(OUT_DIR, _safe_filename(jc, label))
        reports.append(_crawl_journal(do_get, jc, label, path))

    index_path = os.path.join(OUT_DIR, "_index.txt")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write("期刊\t抓取\t全文\t正文\t摘要代替\t失败\t文件\n")
        for r in reports:
            f.write("%s\t%s\t%s\t%s\t%s\t%s\t%s\n" % (
                r["label"], r["entries"], r["full"], r["body"], r["abstract"], r["fail"],
                os.path.basename(r["path"]),
            ))
    print("索引: %s" % index_path, flush=True)
    print("完成: %s 本期刊" % len(reports), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

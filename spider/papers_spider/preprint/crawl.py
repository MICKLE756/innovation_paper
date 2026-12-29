"""预印本采集：按日期窗口取数，全量写入论文源表。
不调用GPT。默认只导出本地文件；加 --write-mysql 时写入 aiot_spider_paper。
留扔由后续 paper_clean 的 v2 论文规则决定，爬虫不做关键词召回。
任一来源失败、限流、冷却或分页截断时退出码为 1，便于总控识别未采齐。
Python 3.10+，依赖：requests、feedparser、beautifulsoup4；写库另需 pymysql。

全文抓取（写库 content 字段）：
- arXiv:   https://arxiv.org/abs/{id}  →  https://arxiv.org/html/{id}（无HTML版时回退摘要）
- bioRxiv: https://www.biorxiv.org/content/{doi}v{N}.full
- medRxiv: https://www.medrxiv.org/content/{doi}v{N}.full-text（302 到 .full）
"""
import argparse
import csv
import hashlib
import html
import json
import logging
import math
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import feedparser
import requests
from bs4 import BeautifulSoup

CONTACT_EMAIL = ""
BASE_DIR = Path(__file__).resolve().parent

# arXiv默认5秒一次且单线程；bioRxiv/medRxiv沿用较保守的3.2秒。
REQUEST_INTERVALS = {"arxiv": 5.0, "other": 3.2}
LAST_REQUEST = {"arxiv": 0.0, "other": 0.0}
ARXIV_COOLDOWN_HOURS = 6

EXPORT_FIELDS = [
    "source", "paper_id", "version", "doi", "title", "abstract", "authors",
    "published", "updated", "category", "url", "pdf_url", "xml_url",
    "license", "published_doi", "fetched_at",
]
DB_FIELDS = [
    "website", "title", "publish_time", "publish_date", "author", "summary",
    "detail_url", "source", "tags", "article_type", "content", "updated_at",
]
SOURCE_NAMES = {
    "arxiv": "arXiv预印本",
    "biorxiv": "bioRxiv预印本",
    "medrxiv": "medRxiv预印本",
}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "IndustryPreprintMonitor/4.0" + (
        f" (mailto:{CONTACT_EMAIL})" if CONTACT_EMAIL else ""
    )
})


class ArxivRateLimitError(RuntimeError):
    def __init__(self, message, cooldown_hours=ARXIV_COOLDOWN_HOURS):
        super().__init__(message)
        self.cooldown_hours = cooldown_hours


def clean(value):
    # 保留原文中的<、>，只清除常见展示标签，避免误删数学表达。
    value = html.unescape(str(value or ""))
    value = re.sub(
        r"</?(?:p|br|div|span|i|b|em|strong|sub|sup)(?:\s[^>]*)?\s*/?>",
        " ", value, flags=re.I,
    )
    return re.sub(r"\s+", " ", value).strip()


def retry_after_seconds(response):
    value = response.headers.get("Retry-After", "").strip()
    if value.isdigit():
        return max(0.0, float(value))
    if value:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return 0.0


def request(url, params, raw_dir, label):
    is_arxiv = "arxiv.org" in url
    host = "arxiv" if is_arxiv else "other"
    max_attempts = 2 if is_arxiv else 5
    last_error = None

    for attempt in range(max_attempts):
        pause = REQUEST_INTERVALS[host] - (time.monotonic() - LAST_REQUEST[host])
        if pause > 0:
            time.sleep(pause)
        LAST_REQUEST[host] = time.monotonic()

        try:
            response = SESSION.get(url, params=params, timeout=(15, 90))
        except requests.RequestException as exc:
            last_error = exc
            if attempt + 1 >= max_attempts:
                break
            wait = min(120, 10 * (2 ** attempt))
            logging.warning("%s 网络异常，第%d/%d次，%.0f秒后重试：%s",
                            label, attempt + 1, max_attempts, wait, exc)
            time.sleep(wait)
            continue

        if response.status_code == 429:
            wait = max(60 * (2 ** attempt), retry_after_seconds(response))
            response.close()
            if is_arxiv and attempt + 1 >= max_attempts:
                # 单查询限流：记冷却，但不再暂停本轮后续查询（后续查询仍按间隔尝试）
                hours = max(ARXIV_COOLDOWN_HOURS, math.ceil(wait / 3600))
                raise ArxivRateLimitError(
                    f"arXiv返回429，本查询失败；"
                    f"建议至少等待{wait:.0f}秒，程序将冷却{hours}小时。"
                    "等待不保证自动解除限制。", hours)
            if not is_arxiv and attempt + 1 >= max_attempts:
                raise RuntimeError(f"{label} 持续返回429，停止本次请求")
            logging.warning("%s 返回429，第%d/%d次，%.0f秒后重试",
                            label, attempt + 1, max_attempts, wait)
            time.sleep(wait)
            continue

        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            last_error = exc
            status = response.status_code
            retryable = status == 408 or status >= 500
            wait = max(min(120, 10 * (2 ** attempt)), retry_after_seconds(response))
            response.close()
            if not retryable:
                break
            if attempt + 1 >= max_attempts:
                if is_arxiv and status >= 500:
                    raise ArxivRateLimitError(
                        f"arXiv服务暂不可用（HTTP {status}），本查询失败", 1)
                break
            logging.warning("%s 服务异常，第%d/%d次，%.0f秒后重试：%s",
                            label, attempt + 1, max_attempts, wait, exc)
            time.sleep(wait)
            continue

        digest = hashlib.sha256(response.url.encode("utf-8")).hexdigest()[:16]
        safe_label = re.sub(r"[^\w.-]", "_", label)[:80]
        (raw_dir / f"{safe_label}_{digest}.txt").write_bytes(response.content)
        return response

    raise RuntimeError(f"{label} 请求最终失败：{last_error}")


# ---------- 全文抓取：abs/摘要页 → 全文页 ----------

FULLTEXT_MIN_LEN = 1500  # 全文低于该长度视为无效，回退摘要


def fulltext_url(row):
    """按来源拼全文页 URL（规则由用户确认）：
    arXiv abs→html；bioRxiv 尾加 .full；medRxiv 尾加 .full-text（302 到 .full）。
    """
    source = clean(row.get("source") or row.get("website")).lower()
    if source == "arxiv":
        abs_url = clean(row.get("url") or row.get("detail_url"))
        if "/abs/" not in abs_url:
            return ""
        return abs_url.replace("arxiv.org/abs/", "arxiv.org/html/")
    if source in ("biorxiv", "medrxiv"):
        doi = clean(row.get("doi") or row.get("paper_id"))
        if not doi:
            # detail_url 是 https://doi.org/{doi} 时反解 DOI
            url = clean(row.get("url") or row.get("detail_url"))
            m = re.search(r"doi\.org/(.+)$", url)
            doi = m.group(1).strip("/") if m else ""
        if not doi:
            return ""
        version = clean(row.get("version"))
        if not version or version == "unknown":
            m = re.search(r"版本:(\d+)", clean(row.get("tags")))
            version = m.group(1) if m else ""
        suffix = f"v{version}" if version else ""
        tail = ".full" if source == "biorxiv" else ".full-text"
        return f"https://www.{source}.org/content/{doi}{suffix}{tail}"
    return ""


# bioRxiv/medRxiv 全文页尾部的声明样板（仅摘要公开的页面，.full 里只有摘要+这些）；
# 行首匹配，出现即截断
_BIO_TAIL_RE = re.compile(
    r"(?im)^\s*(?:competing interest statement|funder information declared|"
    r"author declarations|data availability)\b"
)


def _truncate_bio_tail(text):
    """截掉 bioRxiv/medRxiv 正文尾部的利益声明/基金/IRB 等样板段落。"""
    t = text or ""
    m = _BIO_TAIL_RE.search(t)
    return t[:m.start()].strip() if m else t.strip()


def extract_fulltext(page_html, source):
    """从全文页 HTML 提取正文纯文本。
    arXiv 用 ar5iv 的 article.ltx_document（剔参考文献/导航）；
    bioRxiv/medRxiv 用 HighWire 的 div.article，并截断尾部声明样板。
    """
    source = (source or "").lower()
    soup = BeautifulSoup(page_html, "html.parser")
    if source == "arxiv":
        root = soup.select_one("article.ltx_document") or soup.select_one("div.ltx_page_main")
    else:
        root = (soup.select_one("div.article") or soup.select_one("div.article-body")
                or soup.select_one("main") or soup.select_one("article"))
    if root is None:
        return ""
    for tag in root.select(
        "script, style, nav, header, footer, aside, form, "
        ".ltx_biblist, .ltx_navigation, .ltx_header, .ltx_footer, "
        ".article-tools, .highwire-ad, .pane-highwire-ad"
    ):
        tag.decompose()
    text = root.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if source in ("biorxiv", "medrxiv"):
        text = _truncate_bio_tail(text)
    return text


def fetch_fulltext_for_row(row, raw_dir):
    """抓全文写入 row['content']；失败留空（写库时回退摘要）。返回状态串。"""
    source = clean(row.get("source") or row.get("website")).lower()
    url = fulltext_url(row)
    if not url:
        return "no_url"
    try:
        resp = request(url, None, raw_dir, f"fulltext_{source}")
    except Exception as exc:
        logging.warning("全文抓取失败 %s：%s", url, str(exc)[:150])
        return "fetch_failed"
    text = extract_fulltext(resp.text, source)
    if len(text) < FULLTEXT_MIN_LEN:
        logging.info("全文过短（%d 字符），回退摘要：%s", len(text), url)
        return "too_short"
    row["content"] = text
    logging.info("全文 %d 字符：%s", len(text), url)
    return "ok"


def enrich_fulltext(rows, raw_dir):
    """给窗口内论文逐条补全文（写进 row['content']）。返回统计。
    连续抓取失败时停止剩余全文，避免限流把已采到的记录挡在源表之外。
    """
    stats = {"ok": 0, "too_short": 0, "fetch_failed": 0, "no_url": 0, "skipped": 0}
    consecutive_fail = 0
    for index, row in enumerate(rows):
        if consecutive_fail >= 3:
            stats["skipped"] = len(rows) - index
            logging.warning("全文连续失败，跳过剩余 %d 条，继续写入源表", stats["skipped"])
            break
        status = fetch_fulltext_for_row(row, raw_dir)
        stats[status] = stats.get(status, 0) + 1
        consecutive_fail = consecutive_fail + 1 if status == "fetch_failed" else 0
    logging.info("全文补采完成：%s", stats)
    return stats


def init_db(path):
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS papers (
            source TEXT NOT NULL, paper_id TEXT NOT NULL, version TEXT NOT NULL,
            payload TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            PRIMARY KEY (source, paper_id, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS query_runs (
            source TEXT NOT NULL, label TEXT NOT NULL, query_hash TEXT NOT NULL,
            window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            run_date TEXT NOT NULL, saved INTEGER NOT NULL,
            PRIMARY KEY (source, label, query_hash, window_start, window_end, run_date)
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS arxiv_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def set_arxiv_cooldown(conn, hours):
    until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    conn.execute("INSERT OR REPLACE INTO arxiv_state VALUES ('cooldown_until', ?)", (until,))
    conn.commit()
    return until


def arxiv_cooldown_until(conn):
    row = conn.execute("SELECT value FROM arxiv_state WHERE key='cooldown_until'").fetchone()
    if row and datetime.fromisoformat(row[0]) > datetime.now(timezone.utc):
        return row[0]
    return None


def save_paper(conn, row):
    if not row.get("source") or not row.get("paper_id"):
        raise ValueError("论文缺少来源或标识，停止保存以避免错误去重")
    row["version"] = str(row.get("version") or "unknown")
    now = datetime.now(timezone.utc).isoformat()
    row["fetched_at"] = now
    conn.execute("""
        INSERT INTO papers (source, paper_id, version, payload, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, paper_id, version)
        DO UPDATE SET payload=excluded.payload, last_seen=excluded.last_seen
    """, (row["source"], row["paper_id"], row["version"],
          json.dumps(row, ensure_ascii=False), now, now))
    conn.commit()


def arxiv_date_filter(start_date, end_date):
    # submittedDate按首次提交时间，GMT，分钟精度。
    return f"submittedDate:[{start_date.replace('-', '')}0000 TO {end_date.replace('-', '')}2359]"


def fetch_arxiv(conn, start_date, end_date, max_pages, raw_dir, ignore_cooldown=False):
    statuses = []
    queries = {"日期窗口": arxiv_date_filter(start_date, end_date)}

    until = None if ignore_cooldown else arxiv_cooldown_until(conn)
    if until:
        logging.warning("arXiv冷却中，截止 %s UTC，本轮跳过全部arXiv查询", until)
        return [{"source": "arxiv", "query": label, "status": "cooldown",
                 "saved_observations": 0, "error": f"冷却至 {until}"} for label in queries]

    run_date = datetime.now(timezone.utc).date().isoformat()
    for label, query in queries.items():
        query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()
        done = conn.execute("""
            SELECT saved FROM query_runs
            WHERE source='arxiv' AND label=? AND query_hash=?
              AND window_start=? AND window_end=? AND run_date=?
        """, (label, query_hash, start_date, end_date, run_date)).fetchone()
        if done:
            logging.info("arxiv / %s：今天已完成相同窗口查询，跳过", label)
            statuses.append({"source": "arxiv", "query": label, "status": "cached_today",
                             "saved_observations": done[0]})
            continue

        count, complete, total = 0, False, None
        seen_pages = set()
        try:
            for page in range(max_pages):
                response = request("https://export.arxiv.org/api/query", {
                    "search_query": query, "start": page * 100, "max_results": 100,
                    "sortBy": "submittedDate", "sortOrder": "descending",
                }, raw_dir, f"arxiv_{label}_{page}")
                feed = feedparser.parse(response.content)
                if feed.get("bozo"):
                    raise ValueError(f"Atom解析异常：{feed.get('bozo_exception')}")
                if not feed.get("version"):
                    raise ValueError("响应不是有效的RSS/Atom")
                entries = feed.entries
                if any("/api/errors" in e.get("id", "") for e in entries):
                    raise ValueError("; ".join(e.get("summary", "") for e in entries))
                raw_total = feed.feed.get("opensearch_totalresults", feed.get("opensearch_totalresults"))
                total = int(raw_total) if str(raw_total or "").isdigit() else total
                if not entries:
                    complete = True
                    break
                signature = tuple(e.get("id", "") for e in entries)
                if signature in seen_pages:
                    raise ValueError("arXiv重复返回页面，停止避免死循环")
                seen_pages.add(signature)

                for entry in entries:
                    published = entry.get("published", "")
                    updated = entry.get("updated", "")
                    day = (published or updated)[:10]
                    if not day:
                        raise ValueError("arXiv记录缺少日期")
                    if not start_date <= day <= end_date:
                        continue
                    full_id = entry.get("id", "").split("/abs/")[-1]
                    match = re.search(r"v(\d+)$", full_id)
                    pdf_url = next((link.get("href", "") for link in entry.get("links", [])
                                    if link.get("type") == "application/pdf" or link.get("title") == "pdf"), "")
                    save_paper(conn, {
                        "source": "arxiv", "paper_id": re.sub(r"v\d+$", "", full_id),
                        "version": match.group(1) if match else "unknown",
                        "doi": entry.get("arxiv_doi", ""),
                        "title": clean(entry.get("title")), "abstract": clean(entry.get("summary")),
                        "authors": "; ".join(a.get("name", "") for a in entry.get("authors", [])),
                        "published": published, "updated": updated,
                        "category": "; ".join(t.get("term", "") for t in entry.get("tags", [])),
                        "url": f"https://arxiv.org/abs/{full_id}", "pdf_url": pdf_url,
                        "xml_url": "", "license": "", "published_doi": "",
                    })
                    count += 1

                logging.info("arxiv / %s / 第%d页，保存%d条，接口总数=%s", label, page + 1, count, total)
                if len(entries) < 100 or (total is not None and (page + 1) * 100 >= total):
                    complete = True
                    break

            if complete:
                conn.execute("INSERT OR REPLACE INTO query_runs VALUES ('arxiv', ?, ?, ?, ?, ?, ?)",
                             (label, query_hash, start_date, end_date, run_date, count))
                conn.commit()
            statuses.append({"source": "arxiv", "query": label,
                             "status": "complete" if complete else "truncated",
                             "saved_observations": count, "query_total": total})
        except ArxivRateLimitError as exc:
            logging.error("arxiv / %s 被限流或服务异常：%s", label, exc)
            if exc.cooldown_hours:
                set_arxiv_cooldown(conn, exc.cooldown_hours)
            statuses.append({"source": "arxiv", "query": label, "status": "rate_limited",
                             "error": str(exc), "saved_observations": count})
            # 继续后续查询：拉长间隔后再试，不再整轮跳过
            logging.warning("arXiv 限流后等待 %.0f 秒继续下一查询", max(60.0, REQUEST_INTERVALS["arxiv"] * 6))
            time.sleep(max(60.0, REQUEST_INTERVALS["arxiv"] * 6))
        except Exception as exc:
            logging.exception("arxiv / %s 采集失败", label)
            statuses.append({"source": "arxiv", "query": label, "status": "failed",
                             "error": str(exc), "saved_observations": count})
    return statuses


def _save_bio_paper(conn, server, paper, start_date, end_date):
    """按 bioRxiv/medRxiv API 的字段结构落库一条；日期不在窗口内返回 False。"""
    doi = clean(paper.get("doi"))
    published = clean(paper.get("date"))
    if not doi or not published or not start_date <= published[:10] <= end_date:
        return False
    save_paper(conn, {
        "source": server, "paper_id": doi,
        "version": clean(paper.get("version")) or "unknown", "doi": doi,
        "title": clean(paper.get("title")), "abstract": clean(paper.get("abstract")),
        "authors": clean(paper.get("authors")), "published": published,
        "updated": published, "category": clean(paper.get("category")),
        "url": f"https://doi.org/{doi}", "pdf_url": "",
        "xml_url": paper.get("jats xml path", "") or "",
        "license": paper.get("license", "") or "",
        "published_doi": paper.get("published", "") or "",
    })
    return True


def fetch_bio(conn, server, start_date, end_date, max_pages, raw_dir):
    cursor, count = 0, 0
    seen_pages = set()
    try:
        for page in range(max_pages):
            url = f"https://api.biorxiv.org/details/{server}/{start_date}/{end_date}/{cursor}/json"
            response = request(url, None, raw_dir, f"{server}_{cursor}")
            try:
                data = response.json()
            except ValueError as exc:
                raise ValueError(f"API返回非JSON（HTTP {response.status_code}）") from exc
            messages = data.get("messages") or [{}]
            msg = messages[0]
            status = str(msg.get("status", "")).lower()
            if status and status not in ("ok", "success"):
                if status in ("no papers found", "no posts found"):
                    return [{"source": server, "status": "complete", "saved_observations": count}]
                raise ValueError(f"API状态异常：{messages}")
            collection = data.get("collection")
            if not isinstance(collection, list):
                raise ValueError(f"响应缺少collection：{messages}")
            if not collection:
                return [{"source": server, "status": "complete", "saved_observations": count}]
            signature = tuple((p.get("doi"), str(p.get("version"))) for p in collection)
            if signature in seen_pages:
                raise ValueError("API重复返回页面，停止以避免死循环")
            seen_pages.add(signature)

            for paper in collection:
                if _save_bio_paper(conn, server, paper, start_date, end_date):
                    count += 1

            cursor += len(collection)
            logging.info("%s / 第%d页，已保存%d条", server, page + 1, count)
            total = msg.get("total")
            if total is not None and cursor >= int(total):
                return [{"source": server, "status": "complete", "saved_observations": count}]
        return [{"source": server, "status": "truncated", "saved_observations": count}]
    except Exception as exc:
        logging.exception("%s 采集失败", server)
        return [{"source": server, "status": "failed", "error": str(exc), "saved_observations": count}]


def _fetch_bio_rss_recent(server, raw_dir):
    """备用通道：抓 medRxiv/bioRxiv 近期列表 RSS，返回 (doi, version) 列表。
    API 故障时用来拿到窗口内 DOI，再逐条走 API 详情补字段。"""
    url = f"https://www.{server}.org/content/early/recent"
    try:
        resp = request(url, None, raw_dir, f"{server}_recent_rss")
    except Exception as exc:
        logging.warning("%s 备用 RSS 请求失败：%s", server, str(exc)[:150])
        return []
    feed = feedparser.parse(resp.content)
    if feed.bozo and not feed.entries:
        logging.warning("%s 备用 RSS 解析失败：%s", server, getattr(feed, "bozo_exception", ""))
        return []
    items = []
    for entry in feed.entries:
        link = (entry.get("link") or "").strip()
        m = re.search(r"/content/(10\.\d{4,9}/[^\s?#]+?)(v\d+)?(?:\.full)?/?$", link)
        if not m:
            continue
        items.append((m.group(1), (m.group(2) or "").lstrip("v") or "unknown"))
    logging.info("%s 备用 RSS 拿到 %d 个候选 DOI", server, len(items))
    return items


def _fetch_bio_detail_by_doi(server, doi, version, raw_dir):
    """按 DOI 走 API 详情端点取完整字段（备用通道的字段补全）。"""
    url = f"https://api.biorxiv.org/details/{server}/{doi}/na/json"
    data = request(url, None, raw_dir, f"{server}_doi").json()
    collection = data.get("collection")
    if not isinstance(collection, list) or not collection:
        return None
    if version and version != "unknown":
        for paper in collection:
            if clean(paper.get("version")) == str(version):
                return paper
    return collection[-1]


def fetch_bio_with_fallback(conn, server, start_date, end_date, max_pages, raw_dir):
    """主通道 API 按日期分页；失败时 medRxiv/bioRxiv 用近期 RSS 拿 DOI 再逐条补详情。"""
    statuses = fetch_bio(conn, server, start_date, end_date, max_pages, raw_dir)
    primary = statuses[0] if statuses else {}
    if primary.get("status") in ("complete", "cached_today"):
        return statuses

    logging.warning("%s 主通道失败（%s），尝试备用通道：近期 RSS + 按 DOI 补详情",
                    server, primary.get("status"))
    fallback_count = 0
    seen_doi = set()
    for doi, version in _fetch_bio_rss_recent(server, raw_dir):
        key = (doi, version)
        if key in seen_doi:
            continue
        seen_doi.add(key)
        try:
            paper = _fetch_bio_detail_by_doi(server, doi, version, raw_dir)
        except Exception as exc:
            logging.warning("%s 备用通道 DOI 详情失败 %s：%s", server, doi, str(exc)[:120])
            continue
        if not paper:
            continue
        if _save_bio_paper(conn, server, paper, start_date, end_date):
            fallback_count += 1
    logging.info("%s 备用通道入库 %d 条（窗口 %s~%s）", server, fallback_count, start_date, end_date)
    if fallback_count > 0:
        statuses.append({"source": server, "status": "complete",
                         "saved_observations": fallback_count,
                         "error": "备用通道：近期RSS+按DOI补详情"})
    else:
        statuses.append({"source": server, "status": "failed",
                         "saved_observations": 0,
                         "error": "备用通道无新增（RSS 失败或窗口内无匹配）"})
    return statuses


def import_existing_csv(conn, path):
    count = 0
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"source", "paper_id", "title", "abstract", "url"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("输入CSV不是原monitor导出格式，缺少必要列")
        for row in reader:
            save_paper(conn, row)
            count += 1
    return count


def csv_safe(value):
    # 防止Excel把以公式字符开头的文本当作公式；JSON保持原文。
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: csv_safe(value) for key, value in row.items()})


def in_window(row, start_date, end_date):
    days = {str(row.get("published", ""))[:10], str(row.get("updated", ""))[:10]}
    return any(day and start_date <= day <= end_date for day in days)


def export_csv(conn, output_dir, start_date, end_date, selected_sources=None):
    rows = []
    for (payload,) in conn.execute("SELECT payload FROM papers"):
        row = json.loads(payload)
        if selected_sources and row.get("source") not in selected_sources:
            continue
        if in_window(row, start_date, end_date):
            rows.append(row)
    rows.sort(key=lambda r: (r.get("updated", ""), r.get("published", "")), reverse=True)
    write_csv(output_dir / "all_papers.csv", rows, EXPORT_FIELDS)
    (output_dir / "all_papers.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows


def map_to_database(row, imported_at):
    source = clean(row.get("source")).lower()
    title, url = clean(row.get("title")), clean(row.get("url"))
    if not source or not title or not url:
        raise ValueError("缺少来源、标题或详情链接")
    published = clean(row.get("published"))
    tags = []
    for name, key in [("论文编号", "paper_id"), ("版本", "version"), ("DOI", "doi"),
                      ("论文更新时间", "updated"), ("分类", "category")]:
        if clean(row.get(key)):
            tags.append(f"{name}:{clean(row.get(key))}")
    record = {
        "website": source, "title": title, "publish_time": published,
        "publish_date": published[:10], "author": clean(row.get("authors")),
        "summary": clean(row.get("abstract")), "detail_url": url,
        "source": SOURCE_NAMES.get(source, source), "tags": "；".join(tags),
        "article_type": "科研论文-预印本", "content": clean(row.get("content")),
        "updated_at": imported_at,
    }
    for field, limit in {"website": 128, "publish_date": 64, "detail_url": 2048, "article_type": 512}.items():
        if len(record[field]) > limit:
            raise ValueError(f"{field}超出数据库字段长度{limit}")
    return record


def export_database_files(rows, output_dir):
    imported_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    records, errors = [], []
    for row in rows:
        try:
            records.append(map_to_database(row, imported_at))
        except Exception as exc:
            errors.append({"paper_id": row.get("paper_id"), "title": row.get("title"), "error": str(exc)})
    write_csv(output_dir / "db_papers.csv", records, DB_FIELDS)
    (output_dir / "db_papers.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    (output_dir / "db_export_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(records), len(errors)


def main():
    exit_code = 0
    parser = argparse.ArgumentParser(description="预印本按日期窗口采集并写入论文源表，不调用GPT")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--start", help="开始日期 YYYY-MM-DD")
    parser.add_argument("--end", help="结束日期 YYYY-MM-DD")
    parser.add_argument("--sources", nargs="+", choices=["arxiv", "biorxiv", "medrxiv"],
                        default=["arxiv", "biorxiv", "medrxiv"])
    parser.add_argument("--arxiv-pages", type=int, default=30)
    parser.add_argument("--bio-pages", type=int, default=200)
    parser.add_argument("--arxiv-interval", type=float, default=5.0, help="arXiv请求间隔秒数，不能低于3")
    parser.add_argument("--ignore-arxiv-cooldown", action="store_true", help="忽略本地冷却记录；不建议在刚被限流后使用")
    parser.add_argument("--output", default=str(BASE_DIR / "preprint_data"))
    parser.add_argument("--input-csv", help="导入已有CSV，不联网；未传start/end则处理输入全部日期")
    parser.add_argument(
        "--write-mysql",
        action="store_true",
        help="将窗口内论文 INSERT IGNORE 写入 aiot_spider_paper（读 PAPER_MYSQL_*；可用 PAPER_MYSQL_DISABLE=1 关闭）",
    )
    parser.add_argument(
        "--no-fulltext",
        action="store_true",
        help="跳过全文补采（默认对窗口内论文抓 arXiv HTML / bioRxiv .full / medRxiv .full-text 写入 content）",
    )
    args = parser.parse_args()

    if min(args.days, args.arxiv_pages, args.bio_pages) < 1:
        parser.error("days和分页上限必须大于0")
    if args.arxiv_interval < 3:
        parser.error("arxiv-interval不能低于3秒")
    REQUEST_INTERVALS["arxiv"] = args.arxiv_interval

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=args.days - 1)
    if start > end:
        parser.error("开始日期不能晚于结束日期")
    start_date, end_date = start.isoformat(), end.isoformat()
    if args.input_csv:
        start_date = args.start or "0001-01-01"
        end_date = args.end or "9999-12-31"

    root = Path(args.output).resolve()
    run_dir = root / ("run_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    raw_dir = run_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(run_dir / "monitor.log", encoding="utf-8")],
                        force=True)
    logging.info("导出日期窗口：%s 至 %s", start_date, end_date)
    logging.info("窗口内论文全部导出；留扔由后续论文清洗决定")

    conn = init_db(":memory:" if args.input_csv else root / "papers.sqlite")
    statuses = []
    try:
        if args.input_csv:
            count = import_existing_csv(conn, args.input_csv)
            statuses.append({"source": "local_csv", "status": "complete", "saved_observations": count})
        else:
            if "arxiv" in args.sources:
                statuses.extend(fetch_arxiv(conn, start_date, end_date, args.arxiv_pages, raw_dir,
                                            args.ignore_arxiv_cooldown))
            for source in ("biorxiv", "medrxiv"):
                if source in args.sources:
                    statuses.extend(fetch_bio_with_fallback(
                        conn, source, start_date, end_date, args.bio_pages, raw_dir))

        rows = export_csv(conn, run_dir, start_date, end_date,
                          None if args.input_csv else args.sources)
        fulltext_stats = None
        if not args.no_fulltext and not args.input_csv:
            fulltext_stats = enrich_fulltext(rows, raw_dir)
            write_csv(run_dir / "all_papers.csv", rows, EXPORT_FIELDS)
            (run_dir / "all_papers.json").write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        db_count, db_errors = export_database_files(rows, run_dir)
        mysql_stats = None
        if args.write_mysql:
            from mysql_writer import write_papers_to_mysql

            mysql_stats = write_papers_to_mysql(rows)
            (run_dir / "mysql_write_status.json").write_text(
                json.dumps(mysql_stats, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            logging.info(
                "MySQL写入：映射%d条，新插入%d条，表=%s，库=%s，分站=%s",
                mysql_stats.get("mapped", 0),
                mysql_stats.get("inserted_total", 0),
                mysql_stats.get("table"),
                mysql_stats.get("database"),
                mysql_stats.get("inserted"),
            )
            if mysql_stats.get("errors"):
                logging.warning("MySQL映射异常%d条，见 mysql_write_status.json", len(mysql_stats["errors"]))

        report = {
            "start": start_date, "end": end_date, "sources": statuses,
            "exported_unique_versions": len(rows),
            "database_rows": db_count, "database_export_errors": db_errors,
            "fulltext": fulltext_stats,
            "mysql_write": mysql_stats,
            "note": ("complete/cached_today只表示对应查询分页已完成。"
                     "arXiv使用submittedDate首次提交时间过滤，会漏掉旧论文在窗口内的新版本。"
                     "联网模式从累计SQLite按日期和来源导出，可能包含历史已入库记录。"
                     "窗口内论文全部写入导出文件；留扔由后续论文清洗决定。"
                     + ("已按 --write-mysql 写入源表（INSERT IGNORE）。"
                        if args.write_mysql else
                        "默认不写 MySQL；需要时加 --write-mysql。")),
        }
        (run_dir / "run_status.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        logging.info("导出完成：%d个论文版本，%d条数据库映射；目录：%s",
                     len(rows), db_count, run_dir)
        # 同一来源只要有一条 complete/cached_today 即视为已采到；主通道失败但备用通道成功不算未完成
        ok_sources = {s.get("query") or s.get("source") for s in statuses
                      if s.get("status") in ("complete", "cached_today")}
        incomplete = [s for s in statuses
                      if s.get("status") not in ("complete", "cached_today")
                      and (s.get("query") or s.get("source")) not in ok_sources]
        mysql_failed = bool(mysql_stats and mysql_stats.get("errors"))
        if incomplete:
            logging.error("存在失败、限流、冷却或分页截断，请检查run_status.json")
            exit_code = 1
        if mysql_failed or db_errors:
            logging.error("数据库映射或 MySQL 写入异常，请检查导出文件")
            exit_code = 1
        if not rows:
            logging.warning("没有导出数据；请区分接口失败和窗口无数据")
    finally:
        conn.close()
        SESSION.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

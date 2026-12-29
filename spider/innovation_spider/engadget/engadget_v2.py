# -*- coding: utf-8 -*-
"""
Engadget crawler v2: Support multiple categories with AJAX pagination.

Categories:
- /category/news/
- /category/ai/
- /category/apps/
- /category/computing/
- /category/mobile/
- /category/social-media/
- /category/transportation-evs/

Pagination: ?ajax=1&offset=N&action=more-stories (offset increments by 27)

全量补录（默认开启）：从 START_DATE 翻页直到列表最旧文章早于 START_DATE；跳过 URL 以 MySQL+Excel 并集为准（只补库中缺的）。
- 环境变量：ENGADGET_START_DATE / ENGADGET_END_DATE、ENGADGET_SKIP_SOURCE=mysql|excel|both
- ENGADGET_FULL_BACKFILL=0 关闭深翻页；ENGADGET_MAX_PAGES 限制页数
"""
from __future__ import annotations

import os
import re
import sys
import time
import random
from datetime import datetime as dt_class
from urllib.parse import urljoin

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd
import requests
from bs4 import BeautifulSoup

from common import rows as com
from common import config as cfg

START_DATE = "2025-01-01"
END_DATE = ""
OUTPUT_FILE = cfg.get_output_file("engadget", default_name="engadget_articles_v2.xlsx")
WEBSITE_KEY = "engadget"
INCREMENTAL_MODE = True
# True：按 START_DATE~END_DATE 区间补全，翻页直到触及起始日前一天为止
FULL_BACKFILL_MODE = cfg.get_full_backfill_enabled("engadget", default=True)

# 首页汇总 + 各分类（首页与分类有重叠，按 URL 去重）
CATEGORIES = [
    "https://www.engadget.com/",
    "https://www.engadget.com/category/news/",
    "https://www.engadget.com/category/ai/",
    "https://www.engadget.com/category/apps/",
    "https://www.engadget.com/category/computing/",
    "https://www.engadget.com/category/mobile/",
    "https://www.engadget.com/category/social-media/",
    "https://www.engadget.com/category/transportation-evs/",
]

ARTICLES_PER_PAGE = 27  # Each page/ajax request returns 27 articles

# 旧版: /163946647/slug/  新版: /mobile/smartphones/slug-163946647.html
_LEGACY_ARTICLE_RE = re.compile(r"/\d{6,}/")
_SLUG_ID_HTML_RE = re.compile(r"-\d{6,}\.html(?:\?.*)?$", re.I)
_SKIP_HREF_MARKERS = (
    "/category/", "/tag/", "/author/", "/about/", "/deals/",
    "/newsletter", "/video/", "/gallery/", "/liveblog/",
    "/podcasts/", "engadget-podcast", "engadget-podcasts",
)

_AJAX_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "X-Requested-With": "XMLHttpRequest",
}


def _is_article_href(href):
    if not href or href.startswith("#") or href.startswith("javascript:"):
        return False
    path = href.split("?")[0].split("#")[0]
    if any(m in path for m in _SKIP_HREF_MARKERS):
        return False
    if _LEGACY_ARTICLE_RE.search(path):
        return True
    if _SLUG_ID_HTML_RE.search(path):
        return True
    return False


def _normalize_article_url(href):
    full = urljoin("https://www.engadget.com", href)
    u = full.split("?")[0].split("#")[0]
    if u.endswith(".html"):
        return u
    return u.rstrip("/")


def _log(msg):
    print(msg, flush=True)


def _load_skip_urls(existing_df):
    """全量补录：跳过 MySQL/Excel 中已有 URL，仅采集并入库缺失条目。"""
    source = cfg.get_skip_source(WEBSITE_KEY, default="both")
    urls = set()
    n_excel = n_mysql = 0
    if source in ("excel", "both", ""):
        if existing_df is not None and not existing_df.empty and "详情页URL" in existing_df.columns:
            for u in existing_df["详情页URL"].dropna().astype(str).str.strip():
                if u:
                    urls.add(_normalize_article_url(u))
            n_excel = len(urls)
    if source in ("mysql", "both", ""):
        try:
            from common import mysql as inno_db

            db_urls = inno_db.fetch_detail_urls(WEBSITE_KEY)
            before = len(urls)
            for u in db_urls:
                urls.add(_normalize_article_url(u))
            n_mysql = len(urls) - before
        except Exception as e:
            _log("读取 MySQL 已有 URL 失败: %s" % e)
    _log("跳过 URL：Excel %s、MySQL 新增跳过 %s、合并 %s" % (n_excel, n_mysql, len(urls)))
    return urls


def _row_from_list_item(title, url, section):
    return {
        "标题": title or url,
        "作者": "",
        "发布时间": "",
        "摘要": "",
        "详情页URL": url,
        "板块来源": section,
        "原文内容": title or "",
    }


def _page_oldest_date(article_links):
    dates = []
    for _, _, pub in article_links:
        d = com.parse_date(pub)
        if d:
            dates.append(d)
    return min(dates) if dates else None


def _full_backfill_enabled():
    if (os.environ.get("ENGADGET_FULL_BACKFILL") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    if (os.environ.get("ENGADGET_FULL_BACKFILL") or "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return FULL_BACKFILL_MODE


def _refetch_existing():
    return (os.environ.get("ENGADGET_REFETCH_EXISTING") or "").strip().lower() in ("1", "true", "yes", "on")


def _max_pages_limit():
    """补全模式默认不限制页数；日常可设 ENGADGET_MAX_PAGES=100。"""
    raw = (os.environ.get("ENGADGET_MAX_PAGES") or "").strip()
    if not raw:
        return None if _full_backfill_enabled() else 100
    try:
        n = int(raw)
        return n if n > 0 else None
    except ValueError:
        return None if _full_backfill_enabled() else 100


def _parse_list_pub(art_el):
    time_tag = art_el.select_one("time[datetime]")
    if not time_tag:
        return ""
    dt_attr = (time_tag.get("datetime") or "").strip()
    text_raw = time_tag.get_text(strip=True) if time_tag else ""
    pub_disp, _ = com.normalize_publication_fields(dt_attr, text_raw)
    return pub_disp


def _extract_article_links(soup):
    """从列表/AJAX HTML 提取文章链接（兼容旧 /id/slug/ 与新 slug-id.html）。"""
    seen = set()
    links = []

    def _add(full, title, pub, art_el=None):
        if not full or full in seen:
            return
        seen.add(full)
        if not title and art_el:
            h = art_el.select_one("h2, h3, h4")
            title = h.get_text(strip=True)[:80] if h else ""
        links.append((full, title or "", pub))

    # 优先从 <article> 卡片提取（每张卡片内取第一个合法文章链）
    for art in soup.select("article"):
        pub = _parse_list_pub(art)
        h = art.select_one("h2, h3, h4")
        card_title = h.get_text(strip=True)[:80] if h else ""
        picked = False
        for a in art.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not _is_article_href(href):
                continue
            full = _normalize_article_url(href)
            title = (a.get_text(strip=True)[:80] or card_title)
            _add(full, title, pub, art)
            picked = True
            break
        if not picked and card_title:
            for a in art.select("a[href]"):
                href = (a.get("href") or "").strip()
                if href and "engadget.com" in urljoin("https://www.engadget.com", href):
                    full = _normalize_article_url(href)
                    if any(m in full for m in _SKIP_HREF_MARKERS):
                        continue
                    if re.search(r"-\d{5,}\.html", full, re.I):
                        _add(full, card_title, pub, art)
                        break

    # 全页补充（AJAX 片段常无 article 包裹，或混用新 URL 格式）
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not _is_article_href(href):
            continue
        full = _normalize_article_url(href)
        parent = a.find_parent("article")
        pub = _parse_list_pub(parent) if parent else ""
        title = a.get_text(strip=True)[:80] or ""
        _add(full, title, pub, parent)

    return links


_SKIP_AUTHOR_LABELS = frozenset(
    {
        "",
        "unknown",
        "staff",
        "engadget staff",
        "engadget",
        "yahoo",
    }
)


def _clean_author_name(name):
    n = re.sub(r"\s+", " ", (name or "")).strip()
    if n.lower().startswith("by "):
        n = n[3:].strip()
    return n


def _is_valid_author(name):
    low = _clean_author_name(name).lower()
    return bool(low) and low not in _SKIP_AUTHOR_LABELS and len(low) < 120


def _author_from_byline(text):
    """By Anna Washenko June 9, 2026 ... -> Anna Washenko"""
    t = _clean_author_name(text)
    if not t:
        return ""
    m = re.match(
        r"^(.+?)\s+(?:"
        r"January|February|March|April|May|June|July|August|September|October|November|December"
        r"|\d{1,2}[,\s/])",
        t,
        flags=re.I,
    )
    if m:
        name = m.group(1).strip(" ,|·")
        return name if _is_valid_author(name) else ""
    if len(t) < 80 and not re.search(r"\d{4}", t):
        return t if _is_valid_author(t) else ""
    return ""


def _authors_from_json_ld(soup):
    import json

    names = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            auth = node.get("author")
            if not auth:
                continue
            items = auth if isinstance(auth, list) else [auth]
            for a in items:
                if isinstance(a, dict) and (a.get("name") or "").strip():
                    names.append(a["name"].strip())
                elif isinstance(a, str) and a.strip():
                    names.append(a.strip())
    out = []
    seen = set()
    for n in names:
        n = _clean_author_name(n)
        if not _is_valid_author(n):
            continue
        key = n.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
    return "; ".join(out)


def _extract_detail_author(soup):
    """Engadget 新版页面：article:author / byline / JSON-LD；旧版 editors 链接作兜底。"""
    meta = soup.select_one('meta[property="article:author"]')
    if meta and (meta.get("content") or "").strip():
        name = _clean_author_name(meta.get("content"))
        if _is_valid_author(name):
            return name

    ld_auth = _authors_from_json_ld(soup)
    if ld_auth:
        return ld_auth

    for sel in (
        '[class*="byline"] a',
        'a[rel="author"]',
        'a[data-ylk*="elm:author"]',
        'a[href*="/about/editors/"]',
        '[class*="author"] a',
    ):
        for el in soup.select(sel):
            name = _clean_author_name(el.get_text(" ", strip=True))
            if _is_valid_author(name):
                return name

    for sel in ('[class*="byline"]', '[class*="Author"]', '[data-test-locator="author"]'):
        node = soup.select_one(sel)
        if not node:
            continue
        name = _author_from_byline(node.get_text(" ", strip=True))
        if name:
            return name

    for sel in ('meta[name="author"]', 'meta[name="parsely-author"]'):
        meta = soup.select_one(sel)
        if meta and (meta.get("content") or "").strip():
            name = _clean_author_name(meta.get("content"))
            if _is_valid_author(name):
                return name

    return "Unknown"


def _category_label(category_url):
    u = (category_url or "").rstrip("/")
    if u.endswith("engadget.com") or u.endswith("www.engadget.com"):
        return "Engadget Home"
    m = re.search(r"/category/([^/]+)", u)
    return ("Engadget " + m.group(1).replace("-", " ").title()) if m else "Engadget"


def _fetch_list_page(session, category_url, offset):
    """首屏 HTML；后续 AJAX 与首屏共用 fetch_html（Cookie/429 一致）。"""
    if offset <= 0:
        url = category_url
        return com.fetch_html(session, url, retries=3), url
    url = "%s?ajax=1&offset=%s&action=more-stories" % (category_url, offset)
    html = com.fetch_html(
        session,
        url,
        retries=3,
        merge_headers={**_AJAX_HEADERS, "Referer": category_url},
        request_sleep_min=0.5,
        request_sleep_max=1.2,
    )
    return html, url


def parse_detail(session, url, start_s, end_s, section="Engadget", check_range=True):
    """解析文章详情页。返回 (article_dict|None, too_old)。"""
    try:
        html = com.fetch_html(session, url, retries=3)
    except Exception:
        return None, False

    soup = BeautifulSoup(html, "html.parser")

    # Time
    time_tag = soup.select_one("time[datetime]")
    dt_attr = (time_tag.get("datetime") or "").strip() if time_tag else ""
    text_raw = time_tag.get_text(strip=True) if time_tag else ""
    pub_disp, pub_iso = com.normalize_publication_fields(dt_attr, text_raw)

    start_d = com.parse_date(start_s)
    if check_range and pub_disp:
        ad = com.parse_date(pub_disp)
        if ad and start_d and ad < start_d:
            return None, True
        if not com.is_date_in_range(pub_disp, start_s, end_s):
            return None, False

    # Title
    title_el = soup.find("h1")
    title = title_el.get_text(strip=True) if title_el else "No Title"

    # Author（新版 Engadget 用 article:author / byline，旧版 editors 链接已失效）
    author = _extract_detail_author(soup)

    # Content
    content_div = (
        soup.select_one("div[data-article-body='true']")
        or soup.select_one("article div[class*='body']")
        or soup.select_one("article")
    )
    content = ""
    if content_div:
        for tag in content_div.select("script, style, aside, .ad, .advertisement, .newsletter"):
            tag.decompose()
        paragraphs = content_div.find_all("p")
        if paragraphs:
            content = "\n\n".join(p.get_text(strip=True) for p in paragraphs if p.get_text(strip=True))

    # Summary
    summary = ""
    meta_desc = soup.select_one('meta[name="description"]')
    if meta_desc and meta_desc.get("content"):
        summary = meta_desc["content"].strip()
    if not summary and content:
        summary = content[:500]

    if not pub_disp.strip() and pub_iso:
        dtp = com.parse_pub_datetime(pub_iso)
        if dtp:
            pub_disp = com.format_pub_display(dtp)

    return {
        "标题": title,
        "作者": author,
        "发布时间": pub_disp,
        "摘要": summary,
        "详情页URL": url,
        "板块来源": section,
        "原文内容": content or "采集失败",
    }, False


def crawl_category(session, category_url, existing_urls, start_s, end_s, new_rows, mysql_sink, refetch_existing=False, full_backfill=True):
    """按分类/首页 AJAX 翻页采集；遇早于 START_DATE 的文章跳过，整页均过早才停。"""
    total_new = 0
    stop_signal = False
    offset = 0
    page = 1
    max_pages = _max_pages_limit()
    section = _category_label(category_url)
    empty_streak = 0
    dup_page_streak = 0
    prev_page_urls = None
    start_d = com.parse_date(start_s)
    end_d = com.parse_date(end_s)

    _log(f"\n=== Category: {category_url} ===")
    mp = "不限" if max_pages is None else str(max_pages)
    _log(f"  区间 {start_s} ~ {end_s} | {section} | 最多 {mp} 页")

    while (max_pages is None or page <= max_pages) and not stop_signal:
        try:
            html, url = _fetch_list_page(session, category_url, offset)
        except Exception as e:
            print(f"  列表请求失败: {e}")
            break

        _log(f"[Page {page}] offset={offset} | {url[:90]}")
        if len(html or "") < 100:
            _log(f"  响应过短 ({len(html or '')} bytes)")
            empty_streak += 1
            if empty_streak >= 2:
                break
            offset += ARTICLES_PER_PAGE
            page += 1
            continue

        soup = BeautifulSoup(html, "html.parser")
        article_links = _extract_article_links(soup)
        if not article_links:
            empty_streak += 1
            _log(f"  本页无文章链接（连续空页 {empty_streak}）")
            if empty_streak >= 2:
                break
            offset += ARTICLES_PER_PAGE
            page += 1
            continue
        empty_streak = 0

        page_urls = {u for u, _, _ in article_links}
        if prev_page_urls is not None and page_urls == prev_page_urls:
            dup_page_streak += 1
            _log(f"  与上一页链接相同（{dup_page_streak}/2）")
            if dup_page_streak >= 2:
                _log("  连续两页重复，停止该分类")
                break
            step = max(len(article_links), 1)
            offset += step
            page += 1
            continue
        dup_page_streak = 0
        prev_page_urls = page_urls

        dup_count = sum(1 for u, _, _ in article_links if u in existing_urls and not refetch_existing)
        todo = sum(1 for u, _, _ in article_links if u and (refetch_existing or u not in existing_urls))
        _log(f"  Found {len(article_links)} | 待处理 {todo} | 库中已有跳过 {dup_count}")

        page_new = 0
        n_skip_old = 0
        n_skip_range = 0
        n_fail = 0

        for full_url, list_title, list_pub in article_links:
            full_url = _normalize_article_url(full_url)
            if full_url in existing_urls and not refetch_existing:
                continue

            if list_pub and start_d:
                ld = com.parse_date(list_pub)
                if ld and ld < start_d:
                    n_skip_old += 1
                    continue
                if end_d and ld and ld > end_d:
                    n_skip_range += 1
                    continue

            try:
                art, too_old = parse_detail(session, full_url, start_s, end_s, section=section)
            except Exception as e:
                _log(f"    详情异常: {str(e)[:50]}")
                art, too_old = None, False
            if too_old:
                n_skip_old += 1
                continue
            if art is None:
                art = _row_from_list_item(list_title, full_url, section)
                n_fail += 1

            row = com.build_excel_row(art)
            if not row.get("发布日期") and list_pub:
                row["发布日期"] = com.derive_publish_date(list_pub, "")
            new_rows.append(row)
            mysql_sink.push(row)
            existing_urls.add(full_url)
            total_new += 1
            page_new += 1
            _log(f"    + {art['标题'][:50]}...")
            time.sleep(random.uniform(0.6, 1.2))

        _log(f"  本页入库 {page_new} | 过旧 {n_skip_old} | 超END {n_skip_range} | 详情失败用列表 {n_fail}")

        # 非补全模式：本页文章全部早于窗口起点，立即停翻页（7 天窗口不再深翻历史）
        if not full_backfill and article_links and start_d and n_skip_old >= len(article_links):
            _log(f"  本页文章均早于 {start_s}，停止该分类")
            stop_signal = True

        oldest = _page_oldest_date(article_links)
        if oldest and start_d and oldest < start_d:
            _log(f"  本页列表最旧 {oldest} < {start_s}，停止该分类")
            stop_signal = True
        elif not oldest and article_links and full_backfill:
            last_url, last_title, last_pub = article_links[-1]
            last_url = _normalize_article_url(last_url)
            ld = com.parse_date(last_pub) if last_pub else None
            if not ld:
                _, too_old = parse_detail(
                    session, last_url, start_s, end_s, section=section, check_range=True,
                )
                if too_old:
                    _log(f"  本页末条早于 {start_s}，停止该分类")
                    stop_signal = True
            elif start_d and ld < start_d:
                _log(f"  本页末条 {ld} 早于 {start_s}，停止该分类")
                stop_signal = True

        if max_pages is not None and page >= max_pages:
            _log(f"  已达 ENGADGET_MAX_PAGES={max_pages}")

        # 按本页实际条数推进 offset，避免首页仅 12 条时 offset=27 漏采
        step = max(len(article_links), 1)
        offset += step
        page += 1
        time.sleep(random.uniform(0.8, 1.5))

    return total_new


def run():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    start_s, end_s = cfg.get_date_range(WEBSITE_KEY, default_start=START_DATE, default_end=END_DATE)
    session = com.make_session({"Referer": "https://www.engadget.com/"})

    existing_df = pd.DataFrame()
    if INCREMENTAL_MODE and os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
            _log(f"Excel 已有 {len(existing_df)} 行")
        except Exception as e:
            _log(f"加载 Excel 失败: {e}")

    existing_urls = _load_skip_urls(existing_df)

    new_rows = []
    mysql_sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    total_new = 0

    refetch = _refetch_existing()
    if refetch:
        _log("ENGADGET_REFETCH_EXISTING=1：不跳过已有 URL，全部重抓详情")
    full_backfill = _full_backfill_enabled()
    max_p = _max_pages_limit()

    _log(f"Engadget v2 | 日期 {start_s} ~ {end_s} | 输出 {OUTPUT_FILE}")
    _log(f"分类数 {len(CATEGORIES)} | 全量补录={'是' if full_backfill else '否'} | 翻页上限={max_p or '不限'}")

    for category_url in CATEGORIES:
        n = crawl_category(
            session, category_url, existing_urls, start_s, end_s, new_rows, mysql_sink,
            refetch_existing=refetch,
            full_backfill=full_backfill,
        )
        total_new += n
        mysql_sink.flush()

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df, new_rows, OUTPUT_FILE,
        website=WEBSITE_KEY, skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    _log(f"\n完成：本次写入 Excel {len(new_rows)} 条，累计新增计数 {total_new} -> {OUTPUT_FILE}")
    _log("说明：MySQL 仅 INSERT 新 URL；重复跑安全，用于补 2025-01 至今库中缺失条目。")


if __name__ == "__main__":
    run()

"""
The Verge 采集 v2：纯 requests，Excel 列与 common_innovation_v2 统一。

普通长文用 time[datetime]、follow-author、duet 正文块；专题/打包页（如多入口 Apple @ 50）常无这些节点，
则从 meta（article:published_time 等）与 JSON-LD（NewsArticle）补全时间、作者、摘要与 articleBody 正文。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import random
from datetime import datetime as dt_class
from urllib.parse import urljoin, urlparse, unquote

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))
_env_root = (os.environ.get("INNOVATION_COMMON_ROOT") or "").strip()
if _env_root and _env_root not in sys.path:
    sys.path.insert(0, os.path.normpath(_env_root))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd
from bs4 import BeautifulSoup

try:
    from common import rows as com
except ModuleNotFoundError as e:
    raise ModuleNotFoundError(
        "缺少 common/rows.py（资讯公共包），请复制 common 目录到: %s\n"
        "（配置已内置在本脚本，无需 common/config.py）"
        % _ROOT
    ) from e


def _cfg_env_first(*keys: str) -> str:
    for k in keys:
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    return ""


def _cfg_iso_date(date_str: str) -> str:
    s = (date_str or "").strip().split()[0].replace("/", "-")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) != 3:
        return s
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        return dt_class(y, m, d).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return s


def _cfg_date_range(default_start: str = "2025-01-01", default_end: str = "") -> tuple[str, str]:
    raw_start = _cfg_env_first("VERGE_START_DATE", "INNOVATION_START_DATE") or default_start
    raw_end = _cfg_env_first("VERGE_END_DATE", "INNOVATION_END_DATE") or default_end
    start = _cfg_iso_date(raw_start) or "2025-01-01"
    end = _cfg_iso_date(raw_end) if raw_end else dt_class.today().strftime("%Y-%m-%d")
    return start, end


def _cfg_output_file(default_name: str) -> str:
    name = _cfg_env_first("VERGE_OUTPUT_FILE") or default_name
    out_dir = _cfg_env_first("INNOVATION_OUTPUT_DIR") or os.path.normpath(
        os.path.join(_SCRIPT_DIR, "..", "..", "..", "output", "daily", "innovation")
    )
    path = name if os.path.isabs(name) else os.path.join(out_dir, name)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def _cfg_full_backfill(default: bool = True) -> bool:
    raw = _cfg_env_first("VERGE_FULL_BACKFILL", "INNOVATION_FULL_BACKFILL")
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    return default

START_DATE = "2025-01-01"
END_DATE = ""
# 历史补采 gadgets（2025-01 至今）：保持仅 gadgets；翻页会进入 /archives/gadgets/年/月/日
# news 短讯更新快、常在列表第 2 页以后，须放前面优先翻页（勿只依赖 tech/gadgets）
TARGET_URLS = [
    "https://www.theverge.com/news",
    "https://www.theverge.com/tech",
    "https://www.theverge.com/column",
    "https://www.theverge.com/reviews",
    "https://www.theverge.com/science",
    "https://www.theverge.com/ai-artificial-intelligence",
    "https://www.theverge.com/features",
    "https://www.theverge.com/gadgets",
    "https://www.theverge.com/entertainment",
    "https://www.theverge.com/policy",
    "https://www.theverge.com/culture",
    "https://www.theverge.com/games",
    "https://www.theverge.com/streaming",
    "https://www.theverge.com/transportation",
    "https://www.theverge.com/podcasts",
    "https://www.theverge.com/buying-guides",
]
OUTPUT_FILE = _cfg_output_file("verge_articles_v2.xlsx")
WEBSITE_KEY = "theverge"
INCREMENTAL_MODE = True
# 全量补采：按列表最旧日期停翻页；单篇过旧不中断翻页（news 第 2 页可能有新文）
FULL_BACKFILL_MODE = _cfg_full_backfill(True)
MAX_LIST_PAGES = int((os.environ.get("VERGE_MAX_LIST_PAGES") or "800").strip() or "800")

EXTRA_HEADERS = {"Referer": "https://www.google.com/"}

_SKIP_LIST_PATH_MARKERS = (
    "/authors/",
    "/archives",
    "/newsletter",
    "/about",
    "/contact",
    "/privacy",
    "/ethics",
)


def _is_verge_article_url(url: str) -> bool:
    """判断是否为 The Verge 文章详情 URL（兼容旧 /YYYY/M/D/id 与新 /section/id/slug）。"""
    if not url or "theverge.com" not in url:
        return False
    path = urlparse(url.split("?")[0]).path.strip("/")
    if not path:
        return False
    low = f"/{path}/"
    if any(m in low for m in _SKIP_LIST_PATH_MARKERS):
        return False
    parts = path.split("/")
    # 旧版：2025/1/6/24335027/slug
    if parts[0].isdigit() and len(parts[0]) == 4:
        return len(parts) >= 4 and parts[3].isdigit()
    # 新版：tech/940587/slug、news/940588/slug、gadgets/940211/...
    return any(p.isdigit() and len(p) >= 5 for p in parts)


def _normalize_verge_article_url(href: str) -> str:
    """规范化文章 URL；去掉列表页常见的外链箭头 ↗ 等非法路径尾字符。"""
    full = urljoin("https://www.theverge.com", (href or "").strip())
    full = unquote(full.split("?")[0].split("#")[0])
    parsed = urlparse(full)
    path = parsed.path or ""
    # 箭头、零宽符等（部分卡片 href 会拼上 ↗，请求会 400）
    path = re.sub(r"[\u2190-\u21FF\u200B-\u200F\uFEFF↗→←↑↓]+", "", path)
    parts = [p for p in path.strip("/").split("/") if p]
    if parts:
        parts[-1] = re.sub(r"[^a-zA-Z0-9\-]+$", "", parts[-1])
        path = "/" + "/".join(parts)
    host = parsed.netloc or "www.theverge.com"
    return f"https://{host}{path}".rstrip("/")


def _verge_collect_permalinks_from_obj(obj, out: set[str]) -> None:
    """从 pageProps.hydration 等 GraphQL 嵌套结构收集 permalink。"""
    if isinstance(obj, dict):
        link = obj.get("permalink")
        if isinstance(link, str):
            full = _normalize_verge_article_url(link)
            if _is_verge_article_url(full):
                out.add(full)
        for v in obj.values():
            _verge_collect_permalinks_from_obj(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _verge_collect_permalinks_from_obj(item, out)


def _extract_verge_list_links(html: str, soup: BeautifulSoup) -> list[str]:
    """
    从列表页提取文章链接。
    The Verge 改版后列表在 __NEXT_DATA__.pageProps.hydration 中，旧 CSS 类选择器会失效。
    """
    seen: set[str] = set()

    nd = soup.find("script", id="__NEXT_DATA__")
    if nd and (nd.string or nd.get_text()):
        try:
            page_props = json.loads(nd.string or nd.get_text()).get("props", {}).get("pageProps", {})
            _verge_collect_permalinks_from_obj(page_props.get("hydration"), seen)
            _verge_collect_permalinks_from_obj(page_props.get("mostPopularArticles"), seen)
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        full = _normalize_verge_article_url(href)
        if _is_verge_article_url(full):
            seen.add(full)

    if not seen:
        for m in re.finditer(
            r'"(https://www\.theverge\.com/[^"]+)"',
            html or "",
        ):
            full = _normalize_verge_article_url(m.group(1))
            if _is_verge_article_url(full):
                seen.add(full)

    return list(seen)


def _extract_verge_list_meta(html: str, soup: BeautifulSoup) -> list[tuple[str, str]]:
    """列表页 (url, publishedAt)。"""
    items: list[tuple[str, str]] = []
    seen: set[str] = set()

    nd = soup.find("script", id="__NEXT_DATA__")
    if nd and (nd.string or nd.get_text()):
        try:
            pp = json.loads(nd.string or nd.get_text()).get("props", {}).get("pageProps", {})
            nodes = []
            try:
                node = pp["hydration"]["responses"][0]["data"]["node"]
                nodes = node.get("categoryLayoutPosts", {}).get("nodes", []) or []
            except (KeyError, TypeError, IndexError):
                nodes = []
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                link = n.get("permalink")
                if not link:
                    continue
                full = _normalize_verge_article_url(link)
                if not _is_verge_article_url(full) or full in seen:
                    continue
                seen.add(full)
                pub = (n.get("publishedAt") or n.get("originalPublishedAt") or "").strip()
                items.append((full, pub))
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass

    for link in _extract_verge_list_links(html, soup):
        if link not in seen:
            seen.add(link)
            items.append((link, ""))
    return items


def _filter_links_for_section(links: list[str], section_label: str) -> list[str]:
    """gadgets 列表页可能混入其它栏目链接，优先保留本栏目与旧式日期 URL。"""
    sec = (section_label or "").strip().lower()
    if not sec:
        return links
    kept: list[str] = []
    for u in links:
        path = urlparse(u).path.strip("/")
        parts = path.split("/") if path else []
        if parts and parts[0].lower() == sec:
            kept.append(u)
        elif parts and parts[0].isdigit() and len(parts[0]) == 4:
            kept.append(u)
    return kept if kept else links


def _date_from_article_url(url: str):
    m = re.search(r"/(\d{4})/(\d{1,2})/(\d{1,2})/", url)
    if not m:
        return None
    try:
        return dt_class(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def _page_oldest_date(items: list[tuple[str, str]], start_s: str):
    dates = []
    for url, pub in items:
        if pub:
            d = com.parse_date(pub[:10])
            if d:
                dates.append(d)
                continue
        d = _date_from_article_url(url)
        if d:
            dates.append(d)
    return min(dates) if dates else None


def _meta_pub_map(items: list[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for url, pub in items:
        out[_normalize_verge_article_url(url)] = pub
    return out


def _page_all_before_start(links: list[str], list_meta: list[tuple[str, str]], start_s: str) -> bool:
    """
    本页（栏目过滤后）是否全部早于起始日。
    news 等列表常混有旧文推荐，不能用 min(日期) 判断停翻页。
    """
    if not links:
        return False
    start_d = dt_class.strptime(start_s, "%Y-%m-%d").date()
    pub_map = _meta_pub_map(list_meta)
    for raw in links:
        url = _normalize_verge_article_url(raw)
        pub = pub_map.get(url, "")
        d = com.parse_date(pub[:10]) if pub else None
        if not d:
            d = _date_from_article_url(url)
        if not d:
            return False
        if d >= start_d:
            return False
    return True


def _list_meta_for_links(list_meta: list[tuple[str, str]], links: list[str]) -> list[tuple[str, str]]:
    """只保留本页实际采集链接的日期元数据（避免侧栏旧文拉低最旧日期）。"""
    want = {_normalize_verge_article_url(u) for u in links}
    return [(u, p) for u, p in list_meta if _normalize_verge_article_url(u) in want]


def _prev_month_archive_url(current_url: str, start_s: str) -> str | None:
    m = re.search(r"/archives/gadgets/(\d{4})/(\d{1,2})/", current_url)
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    if mo <= 1:
        y, mo = y - 1, 12
    else:
        mo -= 1
    start_d = dt_class.strptime(start_s, "%Y-%m-%d").date()
    if dt_class(y, mo, 1).date() < dt_class(start_d.year, start_d.month, 1).date():
        return None
    return f"https://www.theverge.com/archives/gadgets/{y}/{mo}/1"


def _resolve_list_next_url(soup: BeautifulSoup, current_url: str, start_s: str) -> str | None:
    nxt = soup.select_one('a[rel="next"]')
    if nxt and nxt.get("href"):
        return urljoin("https://www.theverge.com", nxt["href"])
    if re.search(r"/archives/gadgets/\d{4}/\d{1,2}/", current_url):
        return _prev_month_archive_url(current_url, start_s)
    return None


def _ld_iter_objects(data):
    if isinstance(data, list):
        for x in data:
            yield from _ld_iter_objects(x)
    elif isinstance(data, dict):
        if "@graph" in data:
            yield from _ld_iter_objects(data["@graph"])
        else:
            yield data


def _verge_jsonld_news_article(soup: BeautifulSoup) -> dict | None:
    """取 NewsArticle / Article 类型的 JSON-LD（专题页也常有，且无 time[datetime]）。"""
    picked: dict | None = None
    for script in soup.find_all(
        "script", type=lambda t: t and "ld+json" in str(t).lower()
    ):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _ld_iter_objects(payload):
            if not isinstance(obj, dict):
                continue
            typ = obj.get("@type")
            types = typ if isinstance(typ, list) else ([typ] if typ else [])
            if "NewsArticle" in types:
                return obj
            if "Article" in types and picked is None:
                picked = obj
            if typ == "WebPage" and "datePublished" in obj and picked is None:
                picked = obj
    return picked


def _verge_fallback_published_raw(soup: BeautifulSoup) -> str:
    for sel in (
        'meta[property="article:published_time"]',
        'meta[name="parsely-pub-date"]',
        'meta[property="article:modified_time"]',
    ):
        m = soup.select_one(sel)
        c = (m.get("content") or "").strip() if m else ""
        if c:
            return c
    return ""


def _verge_author_from_ld(ld: dict | None) -> str:
    if not ld or "author" not in ld:
        return ""
    auth = ld["author"]
    if isinstance(auth, list) and auth:
        auth = auth[0]
    if isinstance(auth, dict):
        return (auth.get("name") or "").strip()
    if isinstance(auth, str):
        return auth.strip()
    return ""


def _verge_extract_summary(soup: BeautifulSoup, ld: dict | None) -> str:
    # 摘要/dek：站内 dek 容器最优先（新版 _1y5ugvbe，旧版 duet--article--dek），
    # 其次 JSON-LD / og:description，最后标题后首段
    dek = soup.select_one("._1y5ugvbe") or soup.select_one("p.duet--article--dek, .duet--article--dek p")
    if dek:
        t = dek.get_text(" ", strip=True)
        if t:
            return t
    if ld and (ld.get("description") or "").strip():
        s = str(ld["description"]).strip()
        if len(s) > 15:
            return s
    for sel in (
        'meta[property="og:description"]',
        'meta[name="twitter:description"]',
    ):
        m = soup.select_one(sel)
        c = (m.get("content") or "").strip() if m else ""
        if len(c) > 25:
            return c
    # CS/专题页常在标题下直接给一句话引子（无标准 dek class）
    h1 = soup.find("h1")
    if h1:
        # 取标题后的首个短段落
        p = h1.find_next("p")
        if p:
            t = p.get_text(strip=True)
            if 15 <= len(t) <= 220:
                return t
    return ""


def _verge_find_byline_text(soup: BeautifulSoup) -> tuple[str, str]:
    """
    从页面可见文本中兜底提取作者/日期。
    适配 /cs/ 模板常见的：
    - "Updated Apr 17, 2025, 4:19 PM GMT+1"
    - "By: Camille Bromley" + "Date: Apr. 21, 2025"
    """
    text = soup.get_text("\n", strip=True)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    author = ""
    date_raw = ""
    for ln in lines[:120]:
        low = ln.lower()
        if not author and (low.startswith("by:") or low.startswith("by ")):
            author = ln.split(":", 1)[-1].strip() if ":" in ln else ln[3:].strip()
            continue
        if not date_raw and low.startswith("date:"):
            date_raw = ln.split(":", 1)[-1].strip()
            continue
        if not date_raw and low.startswith("updated "):
            date_raw = ln
            continue
    return author, date_raw


def _verge_author_from_follow_block(author_el) -> str:
    """从 follow-author 区块只取作者名，过滤 Close/Follow/Posts from this author 按钮文本。
    结构：li > span(role=button) > span(gnx4pm0...) > span(作者名)；aside 弹窗含 Close 按钮，跳过。"""
    if not author_el:
        return ""
    # 只取 role=button 的 span 内的文本（aside 弹窗不算）
    btn = author_el.select_one('span[role="button"]')
    if btn:
        # 作者名在最后一个 span 里（前面是 Follow 图标）
        spans = btn.select("span")
        if spans:
            t = spans[-1].get_text(strip=True)
            if t and t.lower() not in ("follow", "close", "posts from this author"):
                return t
        t = btn.get_text(strip=True)
        if t and t.lower() not in ("follow", "close", "posts from this author"):
            return t
    # 兜底：取第一个非 aside 的 a 标签
    for a in author_el.select("a"):
        if a.find_parent("aside"):
            continue
        t = a.get_text(strip=True)
        if t and t.lower() not in ("follow", "close", "posts from this author", "see all"):
            return t
    return ""


def _verge_section_from_url(url: str) -> str:
    """从文章 URL 第一级路径取板块：/tech/1014139/slug → tech。
    旧版日期型 /2025/1/6/id/slug 无板块段，返回空（退回列表标签）。"""
    parts = [p for p in urlparse(url).path.strip("/").split("/") if p]
    if parts and not parts[0].isdigit():
        return parts[0]
    return ""


def parse_detail(session, url, section_label, start_s, end_s):
    url = _normalize_verge_article_url(url)
    html = com.fetch_html(session, url, retries=3)
    soup = BeautifulSoup(html, "html.parser")
    ld = _verge_jsonld_news_article(soup)

    time_tag = soup.select_one("time[datetime]")
    dt_attr = (time_tag.get("datetime") or "").strip() if time_tag else ""
    text_raw = time_tag.get_text(strip=True) if time_tag else ""
    if not dt_attr:
        dt_attr = _verge_fallback_published_raw(soup)
    if not dt_attr and ld and ld.get("datePublished"):
        dt_attr = str(ld["datePublished"]).strip()
    if not dt_attr:
        # /cs/ 等模板：从可见文本里兜底
        _, date_raw = _verge_find_byline_text(soup)
        if date_raw:
            dt_attr = date_raw

    pub_disp, pub_iso = com.normalize_publication_fields(dt_attr, text_raw)

    if pub_disp:
        ad = com.parse_date(pub_disp)
        if ad:
            start_d = dt_class.strptime(start_s, "%Y-%m-%d").date()
            if ad < start_d:
                return None, True
        if not com.is_date_in_range(pub_disp, start_s, end_s):
            return None, False
    elif dt_attr:
        # 有原始时间串但 normalize 未出展示字段时，仍尝试区间过滤
        dtp = com.parse_pub_datetime(dt_attr)
        if dtp:
            pub_disp = com.format_pub_display(dtp)
            pub_iso = dt_attr if ("T" in dt_attr or "-" in dt_attr[:10]) else pub_iso
            ad = dtp.date()
            start_d = dt_class.strptime(start_s, "%Y-%m-%d").date()
            if ad < start_d:
                return None, True
            if not com.is_date_in_range(pub_disp, start_s, end_s):
                return None, False

    h1 = soup.find("h1")
    title = h1.get_text(strip=True) if h1 else "No Title"
    if (not title or title == "No Title") and ld and ld.get("headline"):
        title = str(ld["headline"]).strip()

    # 作者：JSON-LD 最干净，其次 follow-author 精确 span，再 meta，最后可见文本
    author = _verge_author_from_ld(ld) or "Unknown"
    if author == "Unknown":
        author_el = soup.select_one('[id^="follow-author-"]')
        author = _verge_author_from_follow_block(author_el) or "Unknown"
    if author == "Unknown":
        ma = soup.select_one('meta[name="author"], meta[property="article:author"]')
        if ma and ma.get("content"):
            author = (ma.get("content") or "").strip()
    if author == "Unknown":
        by_txt, _ = _verge_find_byline_text(soup)
        if by_txt:
            author = by_txt

    summary = _verge_extract_summary(soup, ld)

    # 正文：新版模板 _4ine553._4ine550 优先，旧版 duet--article--article-body-component 兜底
    content_divs = soup.select("._4ine553._4ine550") or soup.select("div.duet--article--article-body-component")
    parts = []
    for div in content_divs:
        for el in div.find_all(["p", "h2"]):
            t = el.get_text(" ", strip=True)
            if t:
                parts.append(t)
    content = "\n".join(parts)

    if not content.strip() and ld and ld.get("articleBody"):
        content = str(ld["articleBody"]).strip()

    if not content.strip():
        main = soup.select_one("main")
        if main:
            for el in main.find_all(["p", "h2"]):
                t = el.get_text(" ", strip=True)
                if t and len(t) > 25:
                    parts.append(t)
            content = "\n".join(parts)

    return (
        {
            "标题": title,
            "作者": author,
            "发布时间": pub_disp,
            "发布时间ISO": pub_iso,
            "摘要": summary,
            "详情页URL": url,
            "板块来源": _verge_section_from_url(url) or section_label,
            "原文内容": content or "采集失败",
        },
        False,
    )


def _parse_seed_urls_env() -> list[str]:
    """环境变量 VERGE_SEED_URLS：逗号分隔，用于补采列表未覆盖的详情 URL。"""
    raw = (os.environ.get("VERGE_SEED_URLS") or "").strip()
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.replace(";", ",").split(","):
        u = _normalize_verge_article_url(part.strip())
        if not u or not _is_verge_article_url(u) or u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def _load_existing_urls(existing_df) -> set[str]:
    """Excel + MySQL 已有详情 URL。"""
    urls: set[str] = set()
    if existing_df is not None and not getattr(existing_df, "empty", True):
        if "详情页URL" in existing_df.columns:
            for u in existing_df["详情页URL"].dropna().astype(str):
                u = _normalize_verge_article_url(str(u).strip())
                if u:
                    urls.add(u)
    try:
        from common import mysql as inno_db

        db_urls = inno_db.fetch_detail_urls(WEBSITE_KEY) or set()
        for u in db_urls:
            nu = _normalize_verge_article_url(str(u).strip())
            if nu:
                urls.add(nu)
    except Exception as e:
        print("  合并 MySQL 已有 URL 失败（仅 Excel）: %s" % e)
    return urls


def _crawl_seed_urls(
    session, seed_urls, existing_urls, start_s, end_s, new_rows, mysql_sink, total_new_holder
):
    if not seed_urls:
        return
    print("\n=== 指定 URL 补采 (VERGE_SEED_URLS) ===")
    for link in seed_urls:
        link = _normalize_verge_article_url(link)
        if link in existing_urls:
            print("  已在库: %s" % link[:72])
            continue
        try:
            art, too_old = parse_detail(session, link, "seed", start_s, end_s)
        except Exception as e:
            print("  跳过(请求失败): %s | %s" % (link[:72], e))
            continue
        if too_old:
            print("  跳过(早于 %s): %s" % (start_s, link[:72]))
            continue
        if art is None:
            print("  跳过(晚于 %s 或日期解析失败): %s" % (end_s, link[:72]))
            continue
        row = com.build_excel_row(art)
        new_rows.append(row)
        mysql_sink.push(row)
        existing_urls.add(link)
        total_new_holder[0] += 1
        print("  ✓ %s" % (art["标题"][:48],))


def crawl_section(session, start_url, section_label, existing_urls, start_s, end_s, new_rows, mysql_sink, total_new_holder):
    current = start_url
    page_no = 0
    full_backfill = FULL_BACKFILL_MODE
    if (os.environ.get("VERGE_FULL_BACKFILL") or "").strip().lower() in ("0", "false", "no", "off"):
        full_backfill = False
    if (os.environ.get("VERGE_FULL_BACKFILL") or "").strip().lower() in ("1", "true", "yes", "on"):
        full_backfill = True

    while current:
        page_no += 1
        if page_no > MAX_LIST_PAGES:
            print(f"  已达 VERGE_MAX_LIST_PAGES={MAX_LIST_PAGES}，停止翻页")
            break
        print(f"  列表[{page_no}]: {current}")
        try:
            html = com.fetch_html(session, current, retries=3)
        except Exception as e:
            print(f"  失败: {e}")
            break
        soup = BeautifulSoup(html, "html.parser")
        list_meta = _extract_verge_list_meta(html, soup)
        links = _filter_links_for_section([u for u, _ in list_meta], section_label)
        if not links:
            links = _filter_links_for_section(_extract_verge_list_links(html, soup), section_label)
        if not links:
            print("  无链接")
            break

        page_new = 0
        n_skip_old = 0
        for link in links:
            link = _normalize_verge_article_url(link)
            if link in existing_urls:
                continue
            try:
                art, too_old = parse_detail(session, link, section_label, start_s, end_s)
            except Exception as e:
                print(f"    跳过(请求失败): {link[:72]}... | {e}")
                continue
            if too_old:
                n_skip_old += 1
                continue
            if art is None:
                print("    跳过(晚于 %s 或解析失败): %s" % (end_s, link[:72]))
                continue
            row = com.build_excel_row(art)
            new_rows.append(row)
            mysql_sink.push(row)
            existing_urls.add(link)
            total_new_holder[0] += 1
            page_new += 1
            print(f"    ✓ {art['标题'][:32]}...")
            time.sleep(random.uniform(1.0, 2.2))

        section_meta = _list_meta_for_links(list_meta, links)
        oldest = _page_oldest_date(section_meta, start_s)
        if oldest:
            print(f"  本页最旧约 {oldest} | 新增 {page_new} | 过旧跳过 {n_skip_old}")
            if _page_all_before_start(links, list_meta, start_s):
                print(f"  本页栏目文均已早于 {start_s}，停止 {section_label} 翻页")
                break
        else:
            print(f"  本页新增 {page_new} | 过旧跳过 {n_skip_old}")

        # 兜底：本页 0 新增且绝大多数详情因过旧被跳过，说明已进入历史归档区，停翻页
        if not full_backfill and links and page_new == 0 and n_skip_old * 2 >= len(links):
            print(f"  本页 {n_skip_old}/{len(links)} 条详情过旧且无新增，停止 {section_label} 翻页")
            break

        # 增量模式：本页无任何新入库且链接均已在库，可提前停（避免空翻页）
        if (
            not full_backfill
            and page_new == 0
            and links
            and all(_normalize_verge_article_url(u) in existing_urls for u in links)
        ):
            print("  本页均已存在，停止 %s 翻页" % section_label)
            break

        nxt_url = _resolve_list_next_url(soup, current, start_s)
        if not nxt_url:
            print("  无下一页")
            break
        current = nxt_url
    return


def run():
    start_s, end_s = _cfg_date_range(START_DATE, END_DATE)
    session = com.make_session(EXTRA_HEADERS)
    print(
        "The Verge 采集 | 日期 %s ~ %s | 全量翻页=%s | 增量去重=%s"
        % (start_s, end_s, "开" if FULL_BACKFILL_MODE else "关", "开" if INCREMENTAL_MODE else "关")
    )
    print("  gadgets 历史补采：列表约 15 页 + 按月归档 /archives/gadgets/年/月/日，耗时可能数小时")

    existing_df = pd.DataFrame()
    existing_urls: set[str] = set()
    if INCREMENTAL_MODE and os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
            print(f"✓ 历史 Excel {len(existing_df)} 条")
        except Exception as e:
            print(f"加载历史失败: {e}")
    if INCREMENTAL_MODE:
        existing_urls = _load_existing_urls(existing_df)
        print(f"✓ 跳过 URL {len(existing_urls)} 条（Excel + MySQL）")

    new_rows = []
    mysql_sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    total_new_holder = [0]

    seed_urls = _parse_seed_urls_env()
    if seed_urls:
        _crawl_seed_urls(
            session, seed_urls, existing_urls, start_s, end_s, new_rows, mysql_sink, total_new_holder
        )

    for su in TARGET_URLS:
        label = su.rstrip("/").split("/")[-1] or "home"
        print(f"\n=== 板块: {label} ===")
        crawl_section(session, su, label, existing_urls, start_s, end_s, new_rows, mysql_sink, total_new_holder)
        time.sleep(3)

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print(f"\n完成，新增 {total_new_holder[0]} 条 -> {OUTPUT_FILE}")


if __name__ == "__main__":
    run()

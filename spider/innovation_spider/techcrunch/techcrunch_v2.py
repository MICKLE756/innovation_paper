"""
TechCrunch 采集 v2：区间补全默认 HTML 翻页 https://techcrunch.com/latest/page/N/（约 490+ 页覆盖 2025-01 至今）。
非补全模式可走 WordPress REST；REST 失败时回退 HTML。

环境变量：
  TC_FULL_BACKFILL=0 关闭补全（改用 API，HTML 最多 120 页）
  TC_MAX_HTML_PAGES=550 列表页上限（0=不限，建议 500~600）
  TC_USE_HTML_ONLY=1 强制仅 HTML
  TC_START_DATE / TC_END_DATE 日期区间

代理：HTTPS_PROXY / HTTP_PROXY。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import random
from datetime import datetime
from urllib.parse import urljoin, urlparse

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
OUTPUT_FILE = cfg.get_output_file("techcrunch", default_name="techcrunch_articles_v2.xlsx")
WEBSITE_KEY = "techcrunch"
INCREMENTAL_MODE = True
# 区间补全：/latest/page/N/ 需约 490+ 页才能覆盖 2025-01-01 至今（站点约 15~20 条/页）
FULL_BACKFILL_MODE = True
DEFAULT_MAX_LIST_PAGES = 550
DEFAULT_MAX_API_PAGES = 550
PER_PAGE = 20
# API：连接超时、读取超时（秒）；弱网可调大 TC_API_TIMEOUT（默认 120）
API_CONNECT_TIMEOUT = int(os.environ.get("TC_API_CONNECT_TIMEOUT", "30"))
API_READ_TIMEOUT = int(os.environ.get("TC_API_TIMEOUT", "120"))
API_RETRIES = int(os.environ.get("TC_API_RETRIES", "4"))
# 默认关闭 _embed=1（嵌入作者/标签体积极大，易读超时）；需要嵌入时设 TC_API_EMBED=1
USE_API_EMBED = os.environ.get("TC_API_EMBED", "0").strip().lower() in ("1", "true", "yes")

API_URL = "https://techcrunch.com/wp-json/wp/v2/posts"
BASE_URL = "https://techcrunch.com"
LIST_START_URL = "https://techcrunch.com/latest/"

# 部分网络下 REST 需带站点 Referer；否则 403


def _full_backfill_enabled():
    flag = (os.environ.get("TC_FULL_BACKFILL") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    return cfg.get_full_backfill_enabled(WEBSITE_KEY, default=FULL_BACKFILL_MODE)


def _max_api_pages():
    raw = (os.environ.get("TC_MAX_API_PAGES") or "").strip()
    if not raw:
        return DEFAULT_MAX_API_PAGES if _full_backfill_enabled() else 200
    try:
        n = int(raw)
        return n if n > 0 else 9999
    except ValueError:
        return DEFAULT_MAX_API_PAGES


def _max_html_list_pages():
    raw = (os.environ.get("TC_MAX_HTML_PAGES") or "").strip()
    if not raw:
        return DEFAULT_MAX_LIST_PAGES if _full_backfill_enabled() else 120
    try:
        n = int(raw)
        return n if n > 0 else 9999
    except ValueError:
        return DEFAULT_MAX_LIST_PAGES


def _stop_when_page_all_exist():
    return (os.environ.get("TC_STOP_ON_PAGE_ALL_EXIST") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _list_page_url(page_num: int) -> str:
    """与站点一致：https://techcrunch.com/latest/page/498/"""
    if page_num <= 1:
        return LIST_START_URL
    return urljoin(BASE_URL, f"/latest/page/{page_num}/")


def _parse_list_page_num(url: str) -> int:
    m = re.search(r"/latest/page/(\d+)", url or "")
    if m:
        return int(m.group(1))
    if (url or "").rstrip("/").endswith("/latest"):
        return 1
    return 1

API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://techcrunch.com/",
    "Origin": "https://techcrunch.com",
}

HTML_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://techcrunch.com/",
}


def make_tc_session():
    s = com.make_session()
    s.headers.update(HTML_HEADERS)
    # 支持系统代理环境变量
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        v = os.environ.get(k)
        if v:
            s.proxies = {"http": v, "https": v}
            break
    return s


def strip_html(html_fragment):
    if not html_fragment:
        return ""
    return BeautifulSoup(html_fragment, "html.parser").get_text(separator="\n", strip=True)


_ARTICLE_PATH_RE = re.compile(r"/\d{4}/\d{1,2}/\d{1,2}/")


def _is_article_url(href: str) -> bool:
    if not href or href.startswith("#"):
        return False
    if any(x in href for x in ("/category/", "/tag/", "/author/", "/newsletters/", "/events/")):
        return False
    path = urlparse(urljoin(BASE_URL, href)).path
    return bool(_ARTICLE_PATH_RE.search(path))


def _parse_loop_card(card) -> dict | None:
    """新版列表：div.loop-card（/latest/page/330/ 等页均为该结构）。"""
    title_link = card.select_one("a.loop-card__title-link") or card.select_one("h3.loop-card__title a")
    if not title_link:
        title_link = card.select_one("h3 a, h2 a")
    if not title_link:
        return None
    href = (title_link.get("href") or "").strip()
    if not _is_article_url(href):
        return None
    title = title_link.get_text(strip=True)
    if not title or len(title) < 4:
        return None

    authors = []
    for a in card.select("a.loop-card__author, ul.loop-card__authors a"):
        n = a.get_text(strip=True)
        if n and n not in authors:
            authors.append(n)

    tags = []
    cat = card.select_one("a.loop-card__cat")
    if cat:
        t = cat.get_text(strip=True)
        if t:
            tags.append(t)
    for a in card.select("ul.loop-card__terms a, a[rel='tag']"):
        t = a.get_text(strip=True)
        if t and t not in tags:
            tags.append(t)

    article_type = tags[0] if tags else ""

    list_pub = ""
    time_el = card.select_one("time.loop-card__time, time[datetime]")
    if time_el:
        list_pub, _ = com.normalize_publication_fields(
            (time_el.get("datetime") or "").strip(),
            time_el.get_text(strip=True),
        )

    return {
        "标题": title,
        "作者": "; ".join(authors),
        "发布时间": list_pub,
        "标签": "; ".join(tags),
        "文章类型": article_type,
        "摘要": "",
        "详情页URL": urljoin(BASE_URL, href),
    }


def _parse_rapid_read_card(card) -> dict | None:
    """旧版列表：li.wp-block-techcrunch-rapid-read__item。"""
    title_link = card.select_one("h3.wp-block-techcrunch-rapid-read__item-title a")
    if not title_link:
        title_link = card.select_one("h3 a, h2 a")
    if not title_link:
        return None
    href = (title_link.get("href") or "").strip()
    if not _is_article_url(href):
        return None
    title = title_link.get_text(strip=True)
    if not title:
        return None

    authors = []
    for a in card.select("ul.wp-block-techcrunch-rapid-read__item-authors a"):
        n = a.get_text(strip=True)
        if n:
            authors.append(n)

    tags = []
    for a in card.select("ul.wp-block-techcrunch-rapid-read__item-terms a"):
        t = a.get_text(strip=True)
        if t and t not in tags:
            tags.append(t)

    article_type = ""
    te = card.select_one("span.wp-block-techcrunch-rapid-read__item-type")
    if te:
        article_type = te.get_text(strip=True)

    list_pub = ""
    time_el = card.select_one("time[datetime]")
    if time_el:
        list_pub, _ = com.normalize_publication_fields(
            (time_el.get("datetime") or "").strip(),
            time_el.get_text(strip=True),
        )

    return {
        "标题": title,
        "作者": "; ".join(authors),
        "发布时间": list_pub,
        "标签": "; ".join(tags),
        "文章类型": article_type,
        "摘要": "",
        "详情页URL": urljoin(BASE_URL, href),
    }


def parse_list_cards_from_html(html: str) -> list[dict]:
    """解析 /latest/page/N/ 列表（优先 loop-card，兼容旧 rapid-read）。"""
    soup = BeautifulSoup(html, "html.parser")
    seen_urls = set()
    articles = []

    def _add(item: dict | None):
        if not item:
            return
        u = item.get("详情页URL", "")
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        articles.append(item)

    for card in soup.select("div.loop-card.loop-card--post-type-post, div.loop-card--post-type-post"):
        _add(_parse_loop_card(card))

    if len(articles) < 3:
        for card in soup.select("li.wp-block-techcrunch-rapid-read__item"):
            _add(_parse_rapid_read_card(card))
        for card in soup.select("li[data-wp-bind--class='context.post.class']"):
            _add(_parse_rapid_read_card(card))

    if len(articles) < 3:
        main = soup.select_one("main") or soup.select_one("[role='main']") or soup
        for a in main.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not _is_article_url(href):
                continue
            title = a.get_text(strip=True)
            if not title or len(title) < 8:
                continue
            _add({
                "标题": title,
                "作者": "",
                "发布时间": "",
                "标签": "",
                "文章类型": "",
                "摘要": "",
                "详情页URL": urljoin(BASE_URL, href),
            })

    return articles


def resolve_next_list_url(soup: BeautifulSoup, current_url: str) -> str | None:
    """优先数字页码 +1（与 /latest/page/498/ 一致），其次 rel=next。"""
    cur = _parse_list_page_num(current_url)
    return _list_page_url(cur + 1)


def _author_link_in_noise_container(tag) -> bool:
    """侧栏、Related、页脚等区域内的 /author/ 链接视为噪音（避免采到推荐位其他文章作者）。"""
    noise_name = frozenset({"aside", "footer", "nav"})
    noise_sub = ("related", "recirc", "river", "sidebar", "more-stories", "read-next", "latest-feed")
    for p in tag.parents:
        n = (p.name or "").lower()
        if n in noise_name:
            return True
        cls = p.get("class") or []
        if isinstance(cls, str):
            cls = [cls]
        blob = " ".join(cls).lower()
        if any(s in blob for s in noise_sub):
            return True
        pid = (p.get("id") or "").lower()
        if pid and any(s in pid for s in noise_sub):
            return True
    return False


def _add_author_links_from_scope(scope, seen: set[str], out: list[str], use_noise: bool) -> int:
    """从容器内收集指向 /author/slug/ 的链接，返回新增作者人数。"""
    before = len(out)

    def add(name: str) -> None:
        n = (name or "").strip()
        if not n or n in seen:
            return
        low = n.lower()
        if low in ("staff", "techcrunch staff", "subscribe", "contact us", "view bio", "bio"):
            return
        seen.add(n)
        out.append(n)

    for a in scope.select('a[href*="/author/"]'):
        if use_noise and _author_link_in_noise_container(a):
            continue
        href = (a.get("href") or "").strip()
        if not href:
            continue
        path = urlparse(href).path
        if not re.search(r"/author/[^/]+/?$", path):
            continue
        n = a.get_text(strip=True)
        if n and len(n) < 120:
            add(n)
    return len(out) - before


def _extract_authors_from_detail_soup(soup: BeautifulSoup) -> list[str]:
    """详情页作者。新版 TechCrunch 常去掉 rel=author，需兜底 /author/ 链接、meta、JSON-LD。"""
    seen: set[str] = set()
    out: list[str] = []

    def add(name: str) -> None:
        n = (name or "").strip()
        if not n or n in seen:
            return
        low = n.lower()
        if low in ("staff", "techcrunch staff", "subscribe", "contact us", "view bio", "bio"):
            return
        seen.add(n)
        out.append(n)

    # 兜底：新版常把作者放在作者卡片块里（例如 wp-block-tc23-author-card）
    # 你提供的结构示例：div.wp-block-tc23-author-card-name a.wp-block-tc23-author-card-name__link
    for a in soup.select(
        "div.wp-block-tc23-author-card a.wp-block-tc23-author-card-name__link, "
        "div.wp-block-tc23-author-card a[href*='/author/']"
    ):
        txt = a.get_text(strip=True)
        if txt and len(txt) < 120:
            add(txt)

    for a in soup.select("a[rel='author']"):
        add(a.get_text(strip=True))

    article = soup.select_one("article")
    if article:
        n_links = _add_author_links_from_scope(article, seen, out, use_noise=False)
    else:
        n_links = 0
    if n_links == 0:
        main_el = soup.select_one("main") or soup.select_one("[role='main']") or soup
        _add_author_links_from_scope(main_el, seen, out, use_noise=True)

    for meta in soup.select('meta[property="article:author"], meta[name="author"]'):
        add((meta.get("content") or "").strip())

    def _ld_objects(data):
        if isinstance(data, list):
            for x in data:
                yield from _ld_objects(x)
        elif isinstance(data, dict):
            if "@graph" in data:
                yield from _ld_objects(data["@graph"])
            else:
                yield data

    def _ld_add_author_field(val) -> None:
        if isinstance(val, str):
            add(val)
        elif isinstance(val, dict):
            nm = val.get("name")
            if nm:
                add(str(nm))
        elif isinstance(val, list):
            for item in val:
                _ld_add_author_field(item)

    for script in soup.find_all("script", attrs={"type": lambda t: t and "ld+json" in str(t).lower()}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _ld_objects(payload):
            if not isinstance(obj, dict):
                continue
            for key in ("author", "authors"):
                if key in obj:
                    _ld_add_author_field(obj[key])

    return out


def _extract_summary_from_detail_soup(soup, content="", title=""):
    """详情页摘要：meta description → JSON-LD → 正文首段。"""
    title_norm = (title or "").strip().lower()

    for sel in (
        'meta[name="description"]',
        'meta[property="og:description"]',
        'meta[name="twitter:description"]',
    ):
        node = soup.select_one(sel)
        if node and (node.get("content") or "").strip():
            t = node.get("content").strip()
            if t and t.lower() != title_norm:
                return t[:1200]

    for script in soup.find_all("script", attrs={"type": lambda t: t and "ld+json" in str(t).lower()}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                nodes.extend(node["@graph"] if isinstance(node["@graph"], list) else [node["@graph"]])
                continue
            desc = (node.get("description") or "").strip()
            if desc and desc.lower() != title_norm:
                return desc[:1200]

    content_div = soup.select_one("div.entry-content, div.wp-block-post-content")
    if content_div:
        for p in content_div.find_all("p", recursive=True):
            t = p.get_text(" ", strip=True)
            if not t or len(t) < 40:
                continue
            if title_norm and t.lower().startswith(title_norm[: min(50, len(title_norm))]):
                continue
            return t[:1200]

    body = (content or "").strip()
    if len(body) >= 40:
        return body[:500]
    return ""


def parse_detail_html(session, article_url: str) -> dict:
    """详情页纯 HTML 解析（对齐 techcrunch.py）。"""
    content = ""
    full_tags = []
    pub_disp, pub_iso = "", ""

    html = com.fetch_html(session, article_url, retries=2)
    soup = BeautifulSoup(html, "html.parser")

    time_elem = soup.select_one("time[datetime]")
    if time_elem:
        pub_iso = (time_elem.get("datetime") or "").strip()
        text_raw = time_elem.get_text(strip=True) if time_elem else ""
        pub_disp, pub_iso = com.normalize_publication_fields(pub_iso, text_raw)

    full_authors = _extract_authors_from_detail_soup(soup)

    for a in soup.select("a[rel='tag']"):
        t = a.get_text(strip=True)
        if t and t not in full_tags:
            full_tags.append(t)

    content_div = soup.select_one("div.entry-content, div.wp-block-post-content")
    if content_div:
        for unwanted in content_div.select(
            "script, style, .ad-unit, .inline-cta, "
            ".wp-block-techcrunch-event-cta, .wp-block-techcrunch-social-share, "
            ".wp-block-tc23-author-card, iframe"
        ):
            unwanted.decompose()
        content = content_div.get_text(separator="\n", strip=True)

    h1 = soup.find("h1")
    title = h1.get_text(strip=True) if h1 else ""
    summary = _extract_summary_from_detail_soup(soup, content=content, title=title)

    return {
        "标题": title,
        "作者": "; ".join(full_authors),
        "发布时间": pub_disp,
        "发布时间ISO": pub_iso,
        "摘要": summary,
        "详情页URL": article_url,
        "标签": "; ".join(full_tags),
        "文章类型": "",
        "原文内容": content or "采集失败",
    }


def parse_post_json(post, session, start_s, end_s, existing_urls):
    link = post.get("link") or ""
    if not link or link in existing_urls:
        return None, False, True

    raw_date = post.get("date") or post.get("date_gmt") or ""
    pub_disp, pub_iso = com.normalize_publication_fields(raw_date, "")

    if pub_disp:
        ad = com.parse_date(pub_disp)
        if ad and ad < datetime.strptime(start_s, "%Y-%m-%d").date():
            return None, True, False
        if not com.is_date_in_range(pub_disp, start_s, end_s):
            return None, False, False

    title = strip_html((post.get("title") or {}).get("rendered", ""))
    summary = strip_html((post.get("excerpt") or {}).get("rendered", ""))
    content_html = (post.get("content") or {}).get("rendered", "") or ""
    body = strip_html(content_html)

    authors = []
    emb = post.get("_embedded") or {}
    for a in emb.get("author", []) or []:
        n = a.get("name")
        if n:
            authors.append(n)
    # 兜底：部分 TechCrunch REST 不带 _embedded.author，而是返回 creator 字段（如 ['Julie Bort']）
    if not authors:
        creator = post.get("creator")
        if isinstance(creator, str):
            creator = [creator]
        if isinstance(creator, list):
            for n in creator:
                s = str(n).strip() if n is not None else ""
                if s and s.lower() not in ("staff", "techcrunch staff"):
                    authors.append(s)

    tags = []
    category = ""
    terms = emb.get("wp:term", [])
    for group in terms:
        for t in group or []:
            name = (t.get("name") or "").strip()
            if not name:
                continue
            tax = t.get("taxonomy")
            if tax == "post_tag":
                tags.append(name)
            elif tax == "category" and not category:
                category = name

    # 文章类型与 HTML 路径统一：取首分类；REST 的 post["type"] 恒为 "post" 无信息量
    article_type = category

    # REST 常缺作者（_embedded.author / creator 均为空）：补一次详情页，顺带校正时间/摘要/标签
    if not authors and link:
        try:
            detail = parse_detail_html(session, link)
        except Exception as e:
            print(f"  作者补采详情失败: {str(e)[:60]}")
            detail = None
        if detail:
            if detail.get("作者"):
                authors = [a.strip() for a in detail["作者"].split(";") if a.strip()]
            if detail.get("发布时间"):
                pub_disp = detail["发布时间"]
                pub_iso = detail.get("发布时间ISO") or pub_iso
            if not summary and detail.get("摘要"):
                summary = detail["摘要"]
            if not tags and detail.get("标签"):
                tags = [t.strip() for t in detail["标签"].split(";") if t.strip()]

    article = {
        "标题": title,
        "作者": "; ".join(authors),
        "发布时间": pub_disp,
        "发布时间ISO": pub_iso,
        "摘要": summary,
        "详情页URL": link,
        "标签": "; ".join(dict.fromkeys(tags)),
        "文章类型": article_type,
        "板块来源": category,
        "原文内容": body or "采集失败",
    }
    return article, False, False


def _api_params(page: int, per_page: int) -> dict:
    p = {"page": page, "per_page": per_page}
    if USE_API_EMBED:
        p["_embed"] = 1
    return p


def api_request_with_retry(session, page: int, per_page: int):
    """带重试的 GET；超时/断连会退避重试。"""
    timeout = (API_CONNECT_TIMEOUT, API_READ_TIMEOUT)
    hdrs = {**dict(session.headers), **API_HEADERS}
    last_err = None
    for attempt in range(API_RETRIES):
        try:
            if attempt:
                wait = min(60, 5 * (2 ** (attempt - 1)))
                print(f"  API 第 {page} 页重试 {attempt + 1}/{API_RETRIES}，等待 {wait}s…")
                time.sleep(wait)
            else:
                time.sleep(random.uniform(0.4, 1.0))
            return session.get(
                API_URL,
                params=_api_params(page, per_page),
                headers=hdrs,
                timeout=timeout,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_err = e
            continue
    raise last_err


def probe_api(session) -> bool:
    """轻量探测，避免与正式分页同样长的多轮重试拖死启动。"""
    timeout = (15, min(60, API_READ_TIMEOUT))
    hdrs = {**dict(session.headers), **API_HEADERS}
    for attempt in range(2):
        try:
            r = session.get(
                API_URL,
                params={"per_page": 1, "page": 1},
                headers=hdrs,
                timeout=timeout,
            )
            return r.status_code == 200
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            if attempt == 0:
                time.sleep(4)
    return False


def run_api_loop(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink) -> bool:
    page = 1
    max_pages = _max_api_pages()
    full_bf = _full_backfill_enabled()
    print(f"API 分页 | 最多 {max_pages} 页 | 区间补全={'是' if full_bf else '否'}")

    while page <= max_pages:
        try:
            r = api_request_with_retry(session, page, PER_PAGE)
        except Exception as e:
            print(f"API 第 {page} 页多次超时/失败: {e}")
            print("将改用 HTML 列表继续（已写入的 API 数据会保留，重复 URL 会跳过）")
            return False

        if r.status_code == 400:
            print("API 无更多页")
            break
        if r.status_code != 200:
            print(f"API HTTP {r.status_code}，停止 API 分页")
            break

        try:
            posts = r.json()
        except Exception:
            print("API 返回非 JSON")
            break

        if not posts:
            break

        n_skip_dup = 0
        n_fetched = 0
        page_all_too_old = True
        for post in posts:
            art, too_old, skipped_exist = parse_post_json(post, session, start_s, end_s, existing_urls)
            if skipped_exist:
                n_skip_dup += 1
                continue
            n_fetched += 1
            if too_old:
                continue
            page_all_too_old = False
            if art is None:
                continue
            row = com.build_excel_row(art)
            new_rows.append(row)
            mysql_sink.push(row)
            existing_urls.add(art["详情页URL"])
            total_new[0] += 1
            print(f"  ✓ [API] {art['标题'][:40]}...")

            time.sleep(random.uniform(0.4, 1.0))

        if n_fetched > 0 and page_all_too_old:
            print(f"API 第 {page} 页新抓文章均早于 {start_s}，停止 API")
            break
        if len(posts) > 0 and n_skip_dup == len(posts) and _stop_when_page_all_exist():
            print(f"第 {page} 页均已存在，停止（TC_STOP_ON_PAGE_ALL_EXIST=1）")
            break
        page += 1

    return True


def run_html(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink):
    max_pages = _max_html_list_pages()
    start_d = com.parse_date(start_s)
    full_bf = _full_backfill_enabled()
    print(
        f"HTML 模式 | /latest/page/N/ | 最多 {max_pages} 页 | 区间补全={'是' if full_bf else '否'}"
    )

    page_num = 1
    empty_streak = 0

    while page_num <= max_pages:
        current = _list_page_url(page_num)
        print(f"\n列表第 {page_num} 页: {current}")
        try:
            html = com.fetch_html(session, current, retries=3)
        except Exception as e:
            print(f"列表请求失败: {e}")
            break

        cards = parse_list_cards_from_html(html)
        if not cards:
            empty_streak += 1
            print(f"  未解析到文章卡片（连续空页 {empty_streak}）")
            if empty_streak >= 2:
                break
            page_num += 1
            continue
        empty_streak = 0
        print(f"  解析到 {len(cards)} 条列表文章")

        n_skip = 0
        n_skip_old = 0
        n_skip_range = 0
        page_new = 0
        fetched_new = 0
        all_fetched_too_old = True
        end_d = com.parse_date(end_s)

        for item in cards:
            url = item.get("详情页URL", "")
            if not url or url in existing_urls:
                if url in existing_urls:
                    n_skip += 1
                continue

            list_pub = (item.get("发布时间") or "").strip()
            if list_pub and start_d:
                ld = com.parse_date(list_pub)
                if ld and ld < start_d:
                    n_skip_old += 1
                    continue
                if end_d and ld and ld > end_d:
                    n_skip_range += 1
                    continue

            try:
                detail = parse_detail_html(session, url)
            except Exception as e:
                print(f"  详情失败，用列表: {url[:55]} | {str(e)[:40]}")
                detail = {
                    "标题": item.get("标题", ""),
                    "作者": item.get("作者", ""),
                    "发布时间": list_pub,
                    "发布时间ISO": "",
                    "摘要": "",
                    "详情页URL": url,
                    "标签": item.get("标签", ""),
                    "文章类型": item.get("文章类型", ""),
                    "原文内容": "采集失败",
                }
            fetched_new += 1
            if detail.get("标题"):
                item["标题"] = detail["标题"] or item.get("标题", "")

            pub_disp = detail.get("发布时间") or list_pub or ""
            if pub_disp:
                ad = com.parse_date(pub_disp)
                if ad and start_d and ad < start_d:
                    n_skip_old += 1
                    continue
                if end_d and ad and ad > end_d:
                    n_skip_range += 1
                    continue

            all_fetched_too_old = False
            merged = {**item, **detail}
            merged["详情页URL"] = url
            merged["发布时间"] = pub_disp or merged.get("发布时间", "")
            merged["作者"] = detail.get("作者") or item.get("作者", "")
            merged["标签"] = detail.get("标签") or item.get("标签", "")
            merged["摘要"] = detail.get("摘要") or item.get("摘要", "")
            merged["板块来源"] = "TechCrunch Latest"

            row = com.build_excel_row(merged)
            if not row.get("发布日期") and list_pub:
                row["发布日期"] = com.derive_publish_date(list_pub, detail.get("发布时间ISO", ""))

            new_rows.append(row)
            mysql_sink.push(row)
            existing_urls.add(url)
            total_new[0] += 1
            page_new += 1
            print(f"  ✓ [HTML] {merged['标题'][:40]}...")

            time.sleep(random.uniform(0.6, 1.5))

        print(
            f"  本页新增 {page_new}，跳过已有 {n_skip}，"
            f"过旧 {n_skip_old}，超 END {n_skip_range}"
        )

        if fetched_new > 0 and all_fetched_too_old:
            print(f"本页新抓详情均早于 {start_s}，停止 HTML 翻页")
            break

        list_dates = [com.parse_date((c.get("发布时间") or "").strip()) for c in cards]
        list_dates = [d for d in list_dates if d]
        if list_dates and min(list_dates) < start_d and page_new == 0:
            print(f"本页列表最旧 {min(list_dates)} 早于 {start_s}，停止 HTML 翻页")
            break

        if len(cards) > 0 and n_skip == len(cards):
            if _stop_when_page_all_exist():
                print("本页链接均已收录，停止（TC_STOP_ON_PAGE_ALL_EXIST=1）")
                break
            if full_bf:
                print("本页均已存在，继续下一页（补全模式）")

        page_num += 1
        time.sleep(random.uniform(0.8, 1.5))


def run():
    start_s, end_s = cfg.get_date_range(WEBSITE_KEY, default_start=START_DATE, default_end=END_DATE)
    session = make_tc_session()

    existing_df = pd.DataFrame()
    existing_urls = set()
    if INCREMENTAL_MODE and os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
            if "详情页URL" in existing_df.columns:
                existing_urls = set(existing_df["详情页URL"].dropna().astype(str).tolist())
            print(f"✓ 历史 {len(existing_df)} 条")
        except Exception as e:
            print(f"加载失败: {e}")

    new_rows = []
    mysql_sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    total_new = [0]

    print(f"TechCrunch v2 | 日期 {start_s}~{end_s}")
    print(
        f"API 超时: 连接 {API_CONNECT_TIMEOUT}s / 读取 {API_READ_TIMEOUT}s，"
        f"重试 {API_RETRIES} 次；嵌入 _embed={'1' if USE_API_EMBED else '0'}（TC_API_EMBED=1 可开）"
    )

    use_html_only = (os.environ.get("TC_USE_HTML_ONLY") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    if use_html_only or _full_backfill_enabled():
        if _full_backfill_enabled() and not use_html_only:
            print("区间补全：HTML /latest/page/N/（默认最多 %s 页，约覆盖 2025-01 至今）" % _max_html_list_pages())
        else:
            print("TC_USE_HTML_ONLY=1，仅使用 /latest/page/N/ HTML 翻页")
        run_html(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink)
    elif probe_api(session):
        print("REST API 可用，使用 JSON 分页（TC_FULL_BACKFILL=0 时）")
        api_ok = run_api_loop(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink)
        if not api_ok:
            run_html(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink)
    else:
        print(f"REST 不可用，使用 HTML：/latest/page/N/（从 {LIST_START_URL} 起）")
        run_html(session, start_s, end_s, existing_urls, new_rows, total_new, mysql_sink)

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print(f"\n完成，新增 {total_new[0]} 条 -> {OUTPUT_FILE}")


if __name__ == "__main__":
    run()

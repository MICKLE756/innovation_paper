"""
Nature（v2）论文/文章采集 —— 多栏目 + 搜索 API 全量覆盖

旧版只采 research-articles 一个栏目，列表页有限，导致数据量少。
新版策略（时间倒序：从当前最新 → 直至 PAPER_START_DATE）：
1. 栏目列表页翻页（sort=PubDate，第 1 页最新；翻到早于起始日停止）
2. RSS（最新条目在前）
3. 按年列表翻页（从今年 → 起始年，每年内 page 1 最新）
4. 按月 Sitemap 回补（从本月 → 起始月）

环境变量：
- PAPER_START_DATE：起始日期（默认 2024-01-01，含当日）
- PAPER_MAX_PAGES：每个栏目最大翻页数（调试用）
- PAPER_OUTPUT_FILE：输出文件名
- NATURE_SEARCH_ONLY：设为 1 只用搜索 API 不走列表页
- NATURE_SKIP_SEARCH：设为 1 跳过 RSS/按月补充，只走列表页
- NATURE_LIST_EMPTY_PAGES：连续无新增页数上限后停止翻页（默认 5）
- NATURE_LIST_MAX_PAGES：列表页每栏目最多翻页数（默认 80，抓最新）
- NATURE_SKIP_SITEMAP：设为 1 跳过按月 Sitemap 回补
- NATURE_SKIP_YEAR_CRAWL：设为 1 跳过按年翻页回补
- NATURE_USE_CURL_CFFI：设为 0 关闭 curl_cffi（Chrome TLS 指纹）优先请求
"""

import calendar
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone, date
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)  # papers
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bootstrap

bootstrap.load_shared_env(_ROOT)


import common_paper_v2 as com
from common import html as com_html

WEBSITE_KEY = "nature"
BASE_URL = "https://www.nature.com"
OUTPUT_FILE = os.environ.get("PAPER_OUTPUT_FILE", "nature_papers_v2.xlsx")

# 多栏目采集（news / news-and-views / reviews 已 404，合并为 reviews-and-analysis）
LIST_SECTIONS = [
    "https://www.nature.com/nature/research-articles",
    "https://www.nature.com/nature/articles",
    "https://www.nature.com/nature/reviews-and-analysis",
]

# 连续多少页无新增才停止列表翻页（避免第 1 页已存在就误停）
LIST_EMPTY_PAGE_TOLERANCE = int(os.environ.get("NATURE_LIST_EMPTY_PAGES", "5"))
LIST_MAX_PAGES = int(os.environ.get("NATURE_LIST_MAX_PAGES", "80"))

SEARCH_ONLY = os.environ.get("NATURE_SEARCH_ONLY", "0").strip().lower() in ("1", "true", "yes")
SKIP_SEARCH = os.environ.get("NATURE_SKIP_SEARCH", "0").strip().lower() in ("1", "true", "yes")
SKIP_SITEMAP = os.environ.get("NATURE_SKIP_SITEMAP", "0").strip().lower() in ("1", "true", "yes")
SKIP_YEAR_CRAWL = os.environ.get("NATURE_SKIP_YEAR_CRAWL", "0").strip().lower() in ("1", "true", "yes")

SITEMAP_INDEX_URL = f"{BASE_URL}/nature/sitemap.xml"
YEAR_CRAWL_SECTIONS = ["research-articles", "articles", "reviews-and-analysis"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _sleep():
    com_html.sleep_jitter(0.8, 1.8)


# WAF 按「UA 自称 Chrome 但 TLS 指纹是 Python」拦截时返回这些状态码
# （2026-10-20 实测本机列表/RSS/sitemap/详情全 403，与 engadget 同类）
SITE_BLOCKED_STATUS = {401, 403, 405}
# 命中后依次尝试的 TLS 指纹（可用 NATURE_CURL_IMPERSONATE 指定首选）
_IMPERSONATE_FALLBACKS = ("chrome131", "chrome124", "chrome120", "chrome110", "safari17_0", "edge101")


def _http_status(err):
    """从异常链提取 HTTP 状态码（无响应时从消息文本兜底）。"""
    cur = err
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        resp = getattr(cur, "response", None)
        if resp is not None:
            code = getattr(resp, "status_code", None)
            if code:
                return int(code)
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    m = re.search(r"\b([45]\d{2})\b", str(err))
    return int(m.group(1)) if m else None


def _proxy_url():
    # NATURE_PROXY 优先：站点级代理，避免全局 HTTPS_PROXY 把其他直连正常的站点也赶进代理
    for key in ("NATURE_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return ""


def _looks_like_js_challenge(text):
    """F5/Shape 等 JS 挑战页（`/_fs-ch-` 资源路径，几 KB 小页返回 200），非真实内容页。
    实测：经代理访问 nature 时 curl_cffi 指纹会命中该挑战，requests 走 idp Cookie 跳转反能拿到正文。"""
    if not text:
        return False
    head = text[:5000].lower()
    if "_fs-ch-" in head:
        return True
    if "just a moment" in head or "请稍候" in head:
        return True
    return False


def _fetch_with_curl_cffi(url):
    """用 Chrome TLS 指纹请求；未安装/被禁用返回 None，全部指纹非 200 时抛带状态码的 HTTPError。"""
    flag = (os.environ.get("NATURE_USE_CURL_CFFI") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return None
    try:
        from curl_cffi import requests as curl_requests
    except Exception:
        return None
    preferred = (os.environ.get("NATURE_CURL_IMPERSONATE") or "").strip()
    candidates = ((preferred,) + _IMPERSONATE_FALLBACKS) if preferred else _IMPERSONATE_FALLBACKS
    last_status = None
    for imp in dict.fromkeys(candidates):
        try:
            r = curl_requests.get(
                url,
                headers=HEADERS,
                timeout=30,
                impersonate=imp,
                proxy=_proxy_url() or None,
            )
        except Exception:
            continue
        status = int(getattr(r, "status_code", 0) or 0)
        if status == 200 and (r.text or "").strip():
            if _looks_like_js_challenge(r.text):
                return None  # JS 挑战页非真实内容，交给 requests 回退路径
            return r.text
        last_status = status
        if status in SITE_BLOCKED_STATUS:
            continue
        break
    if last_status:
        raise requests.exceptions.HTTPError(
            "%s Client Error for url: %s" % (last_status, url)
        )
    return None


def _fetch_html(session, url):
    """统一请求入口：curl_cffi 优先（过 TLS 指纹拦截）；命中拦截码即停；
    curl_cffi 不可用或拿到 JS 挑战页时回退 requests（代理环境下 requests 反而能过 idp 流程）。"""
    try:
        text = _fetch_with_curl_cffi(url)
        if text:
            return text
    except Exception as e:
        if _http_status(e) in SITE_BLOCKED_STATUS:
            raise
    proxy = _proxy_url()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    r = session.get(url, headers=HEADERS, timeout=30, proxies=proxies)
    r.raise_for_status()
    if _looks_like_js_challenge(r.text):
        raise RuntimeError("站点返回 JS 验证页（F5 challenge），curl_cffi/requests 均无法执行 JS，需换出口")
    return r.text


def _get_soup(session, url):
    return BeautifulSoup(_fetch_html(session, url), "html.parser")


def _build_list_url(section_url, page, year=None):
    """Nature 列表翻页需带 searchType=journalSearch&sort=PubDate。"""
    base = section_url.rstrip("/")
    params = "searchType=journalSearch&sort=PubDate"
    if year is not None:
        params += f"&year={year}"
    if page <= 1:
        return f"{base}?{params}" if year is not None else base
    return f"{base}?{params}&page={page}"


def _is_article_url(url):
    return "nature.com" in url and "/articles/" in url


def _parse_list_date(list_date_str):
    """解析列表页 time[datetime]，失败返回 None。"""
    if not (list_date_str or "").strip():
        return None
    try:
        from dateutil import parser as dp
        return dp.parse(list_date_str.strip(), fuzzy=True).date()
    except Exception:
        return None


def _list_page_oldest_date(links):
    """列表页上能解析到的最早日期（倒序翻页时用于判断是否已越过起始日）。"""
    dates = [_parse_list_date(it.get("list_date")) for it in links]
    dates = [d for d in dates if d is not None]
    return min(dates) if dates else None


def _list_page_reached_start_boundary(links, start_date_str):
    """
    列表按 PubDate 倒序时：若本页最早一篇已早于起始日，说明后续页更旧，可停止翻页。
    """
    oldest = _list_page_oldest_date(links)
    if oldest is None:
        return False
    return com.is_publish_date_too_old(oldest.strftime("%Y-%m-%d"), start_date_str)


def _pick_text(soup, selectors):
    return com_html.pick_text(soup, selectors)


def _meta_content(soup, *selectors):
    return com_html.meta_content(soup, *selectors)


def _iter_json_ld(soup):
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    yield item
        elif isinstance(payload, dict):
            yield payload


def _normalize_author_field(author_val):
    names = []
    if isinstance(author_val, str):
        name = author_val.strip()
        if name:
            names.append(name)
    elif isinstance(author_val, dict):
        name = (author_val.get("name") or "").strip()
        if name:
            names.append(name)
    elif isinstance(author_val, list):
        for item in author_val:
            names.extend(_normalize_author_field(item))
    return names


def _article_entity_from_json_ld(soup):
    """解析 JSON-LD：News & Views 等栏目的 description/keywords 常在 mainEntity。"""
    for block in _iter_json_ld(soup):
        candidates = []
        main = block.get("mainEntity")
        if isinstance(main, dict):
            candidates.append(main)
        candidates.append(block)
        for ent in candidates:
            if not isinstance(ent, dict):
                continue
            atype = ent.get("@type")
            if isinstance(atype, list):
                types = {str(t).lower() for t in atype}
            else:
                types = {str(atype or "").lower()}
            if types & {"newsarticle", "scholarlyarticle", "article", "report"} or ent.get("headline"):
                return ent
    return {}


def _extract_json_ld_fields(soup):
    ent = _article_entity_from_json_ld(soup) or {}
    description = (ent.get("description") or "").strip()
    authors = "; ".join(_normalize_author_field(ent.get("author")))
    article_type = ent.get("@type") or ""
    if isinstance(article_type, list):
        article_type = article_type[0] if article_type else ""
    publish_time = (ent.get("datePublished") or ent.get("dateModified") or "").strip()
    keywords = ent.get("keywords") or []
    if isinstance(keywords, str):
        tags = keywords.strip()
    else:
        tags = "; ".join([str(k).strip() for k in keywords if str(k).strip()])
    return {
        "description": description,
        "authors": authors,
        "article_type": str(article_type).strip(),
        "publish_time": publish_time,
        "tags": tags,
    }


def _datalayer_text(soup):
    dl = soup.select_one('script[data-test="dataLayer"]')
    return (dl.get_text() if dl else "") or ""


def _extract_datalayer_fields(soup):
    dl_txt = _datalayer_text(soup)
    if not dl_txt:
        return {}
    out = {}
    m = re.search(r'"contentType"\s*:\s*"([^"]+)"', dl_txt)
    if m:
        out["article_type"] = m.group(1).strip()
    m = re.search(r'"authors"\s*:\s*\[(.*?)\]', dl_txt, flags=re.S)
    if m:
        names = re.findall(r'"([^"]+)"', m.group(1))
        names = [n.strip() for n in names if n.strip()]
        if names:
            out["authors"] = "; ".join(names)
    return out

def _parse_list_page(soup):
    """从列表页解析文章链接，附带列表页发布时间（若有）。"""
    items = []
    cards = soup.select("article") or []
    for card in cards:
        a = (
            card.select_one('a[data-track-action="view article"]')
            or card.select_one("a.c-card__link")
            or card.select_one("a[href]")
        )
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(BASE_URL, href)
        if not _is_article_url(url):
            continue
        title = a.get_text(" ", strip=True)
        if not title:
            title = _pick_text(card, ["h3", "h2", ".c-card__title"])
        list_date = ""
        tnode = card.select_one("time[datetime]")
        if tnode and tnode.get("datetime"):
            list_date = tnode.get("datetime").strip()
        if title and len(title) >= 4:
            items.append({"url": url, "title": title, "list_date": list_date})
    seen = set()
    out = []
    for it in items:
        u = it["url"]
        if u not in seen:
            seen.add(u)
            out.append(it)
    return out


# Nature 付费墙页正文（div.c-article-body）里混入的订阅/购买提示；出现即截断，
# 其后全部是 Access options / Buy article PDF / 参考文献等垃圾
_PAYWALL_JUNK_MARKERS = (
    "this is a preview of subscription content",
    "access options",
    "buy article pdf",
    "rent this article",
    "subscribe to journal",
    "subscribe to nature",
    "log in via an institution",
    "check access",
    "get shareable link",
    "subscribe and save",
    "tax calculation will be finalised",
    "price includes vat",
    "immediate online access",
)


def _strip_paywall_junk(text):
    """在最早出现的付费墙标记处截断，返回剩余有效正文。"""
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    cut = len(t)
    for marker in _PAYWALL_JUNK_MARKERS:
        idx = low.find(marker)
        if idx >= 0:
            cut = min(cut, idx)
    return t[:cut].strip()


def _content_usable(content, summary=""):
    """正文是否可用：过短、只剩参考文献、或比摘要还短（截断后的残句）时，用摘要代正文。"""
    t = (content or "").strip()
    if len(t) < 150:
        return False
    if re.match(r"(?i)^references\b", t):
        return False
    s = (summary or "").strip()
    if s and len(t) < max(150, int(len(s) * 0.6)):
        return False
    return True


def _looks_like_reference(text):
    """判断是否参考文献引文（Research Highlight 页的 c-article-section__content 是参考文献区，
    摘要选择器曾误采 'Conti, B. & de Cabo, R. Nature Aging 5, 740–749 (2025).' 这类引文）。"""
    t = (text or "").strip()
    if not t:
        return False
    if re.search(r"(?i)\b(Google Scholar|PubMed|CrossRef)\b", t):
        return True
    # 典型引文: "Surname, A. B. & Surname, C. Journal 5, 123–129 (2025)."
    if re.match(r"^[\w\-'’]+,\s*[A-Z](?:\.|\b)", t) and re.search(r"\(\d{4}\)\.?\s*$", t):
        return True
    return False


def _parse_detail(session, url):
    """抓取详情页，提取全部字段。"""
    soup = _get_soup(session, url)
    ld = _extract_json_ld_fields(soup)
    dl = _extract_datalayer_fields(soup)

    title = _pick_text(soup, ["h1.c-article-title", "h1"])
    if not title:
        ent = _article_entity_from_json_ld(soup) or {}
        title = (ent.get("headline") or "").strip()

    # 发布时间：优先 dataLayer 的 publishedAt 时间戳
    publish_time = ""
    try:
        dl_txt = _datalayer_text(soup)
        m = re.search(r'"publishedAt"\s*:\s*(\d{9,13})', dl_txt)
        if m:
            ts = int(m.group(1))
            if ts > 10_000_000_000:
                ts //= 1000
            bj_tz = timezone(timedelta(hours=8))
            publish_time = (
                datetime.fromtimestamp(ts, tz=timezone.utc)
                .astimezone(bj_tz)
                .strftime("%Y-%m-%d %H:%M:%S")
            )
    except Exception:
        pass

    if not publish_time:
        t = soup.select_one("time[datetime]")
        if t and t.get("datetime"):
            publish_time = t.get("datetime")
    if not publish_time:
        publish_time = ld.get("publish_time") or _pick_text(soup, ["time"])

    # 作者（Research Article 有作者列表；News & Views 等栏目常无个人作者）
    # li 下的 ORCID 链接与上标序号/共同一作标记（na1）会被误当作者，逐一过滤
    authors = ""
    auth_nodes = soup.select(
        "a[data-test='author-name'], a.c-article-author-list__link, "
        "li.c-article-author-list__item a"
    )
    names = []
    for n in auth_nodes:
        name = " ".join(n.get_text(" ", strip=True).split())
        href = (n.get("href") or "").strip()
        if not name:
            continue
        if "orcid.org" in href or name.lower().startswith("orcid"):
            continue
        if re.fullmatch(r"(na)?\d+", name):
            continue
        if name not in names:
            names.append(name)
    if names:
        authors = "; ".join(names)
    if not authors:
        authors = _pick_text(soup, [".c-article-author-list", ".c-author-list"])
    if not authors:
        authors = dl.get("authors") or ld.get("authors") or ""

    # 摘要：Research 用 Abs1；News & Views / Research Highlight 用 JSON-LD/meta description。
    # 不再用 c-article-section__content：Research Highlight 页该容器是参考文献区，会采回引文
    summary = _pick_text(
        soup,
        [
            "div#Abs1 p",
            "div[data-test='article-description']",
            "p.c-article-lead",
        ],
    )
    if not summary or _looks_like_reference(summary):
        summary = ld.get("description") or ""
    if not summary or _looks_like_reference(summary):
        summary = _meta_content(
            soup,
            "meta[property='og:description']",
            "meta[name='description']",
            "meta[name='dc.description']",
        )
    if _looks_like_reference(summary):
        summary = ""
    if summary and len(summary) > 1200:
        summary = summary[:1200]

    # 正文（勿用 main 兜底，付费墙页会混入订阅/分享按钮文案）
    content_div = soup.select_one("div.c-article-body")
    content = ""
    if content_div:
        for tag in content_div.select("script, style, figure, noscript, form"):
            tag.decompose()
        content = content_div.get_text("\n", strip=True)
    if not content:
        # Research Highlight / News & Views 页无 c-article-body，正文是主列头部之后、
        # Access options 付费框之前的段落（p.article__teaser 等）。
        # 剔除头部/尾部杂块；Access options 及其后全部交由 _strip_paywall_junk 截断
        main_col = soup.select_one("div.c-article-main-column")
        if main_col:
            for tag in main_col.select(
                "script, style, figure, noscript, form, aside, nav, header, "
                ".c-article-header, .c-article-extras-additional-links, "
                ".app-masthead-save-research, .c-grade-c-banner, "
                ".c-article-author-affiliation__list, .c-article-authors-listing, "
                ".c-reading-companion, .c-article-metrics, "
                ".c-article-references__container, .c-article-references, "
                "section[data-title='References'], section[data-title='Author information'], "
                ".c-article-competing-interests__container, .c-article-rights, "
                "[data-test='related-articles-list'], .c-article-subjects, "
                ".c-article-latest-content__container, .js-jobs-career-wrapper"
            ):
                tag.decompose()
            content = main_col.get_text("\n", strip=True)
    content = _strip_paywall_junk(content)
    # 去掉残留的 doi: https://doi.org/... 行
    content = "\n".join(
        ln for ln in content.split("\n")
        if not re.match(r"(?i)^doi:\s*https?://", ln.strip())
    ).strip()
    if not _content_usable(content, summary) and summary:
        content = summary

    # 标签
    tags = ""
    tag_nodes = soup.select("a.c-article-subject-list__subject")
    if tag_nodes:
        tags = "; ".join(
            [n.get_text(" ", strip=True) for n in tag_nodes if n.get_text(strip=True)]
        )
    if not tags:
        tags = ld.get("tags") or ""

    # 文章类型：dataLayer contentType 优先（如 news & views）
    article_type = dl.get("article_type") or ld.get("article_type") or "Research Article"
    if not dl.get("article_type"):
        try:
            m = re.search(r'"contentType"\s*:\s*"([^"]+)"', _datalayer_text(soup))
            if m:
                article_type = m.group(1).strip()
        except Exception:
            pass

    return {
        "url": url,
        "title": title,
        "publish_time": publish_time,
        "authors": authors,
        "summary": summary,
        "content": content,
        "source": "Nature",
        "tags": tags,
        "article_type": article_type,
    }


# ============================================================
# 通用：抓取单篇并写入
# ============================================================

def _collect_article(session, url, existing_urls, new_rows, mysql_sink, start_date, list_date=""):
    if url in existing_urls:
        return False, False
    if list_date and com.is_publish_date_too_old(list_date, start_date):
        return False, True
    d = _parse_detail(session, url)
    row = com.build_excel_row(d)
    if not row.get("详情页URL"):
        return False, False
    if com.is_publish_date_too_old(row.get("发布日期", ""), start_date):
        return False, True
    new_rows.append(row)
    mysql_sink.push(row)
    existing_urls.add(url)
    print(f"  + {row.get('标题', '')[:60]}")
    return True, False


# ============================================================
# Phase 1: 多栏目列表页采集
# ============================================================

def _crawl_section(session, section_url, existing_urls, new_rows, mysql_sink, start_date, max_pages):
    """采集单个栏目列表页：第 1 页最新，逐页向历史翻，直至触及起始日期。"""
    section_name = section_url.rsplit("/", 1)[-1]
    print(f"\n  --- 栏目: {section_name} ---")
    total_new = 0
    consecutive_empty_pages = 0
    page_limit = max_pages if max_pages is not None else LIST_MAX_PAGES

    page = 1
    while True:
        if page > page_limit:
            break
        list_url = _build_list_url(section_url, page)
        try:
            soup = _get_soup(session, list_url)
        except Exception as e:
            status = _http_status(e)
            if status in SITE_BLOCKED_STATUS:
                print(f"  列表页被站点拦截（{status}），停止本栏目翻页: {list_url[:80]}")
            else:
                print(f"  列表页失败 page={page}: {e}")
            break

        links = _parse_list_page(soup)
        if not links:
            print(f"  page={page}: 无文章链接，停止")
            break

        page_new = 0
        for it in links:
            url = it["url"]
            if url in existing_urls:
                continue
            try:
                added, _ = _collect_article(
                    session,
                    url,
                    existing_urls,
                    new_rows,
                    mysql_sink,
                    start_date,
                    list_date=it.get("list_date") or "",
                )
                if added:
                    page_new += 1
                    total_new += 1
            except Exception as e:
                print(f"  详情页失败: {url[:60]} | {e}")
            _sleep()

        if page_new == 0:
            consecutive_empty_pages += 1
            print(
                f"  page={page}: 本页无新增 ({consecutive_empty_pages}/"
                f"{LIST_EMPTY_PAGE_TOLERANCE})"
            )
            if consecutive_empty_pages >= LIST_EMPTY_PAGE_TOLERANCE:
                print("  连续多页无新增，停止该栏目")
                break
        else:
            consecutive_empty_pages = 0
            print(f"  page={page}: +{page_new}")

        if _list_page_reached_start_boundary(links, start_date):
            print(f"  page={page}: 本页最早文章已早于 {start_date}，停止向更早翻页")
            break

        page += 1

    return total_new


# ============================================================
# Phase 2: RSS/Atom Feed 补充
# ============================================================

# Nature 提供多个 RSS feed，覆盖不同内容类型
RSS_FEEDS = [
    "https://www.nature.com/nature.rss",
    "https://www.nature.com/nature/research-articles.rss",
    "https://www.nature.com/nature/articles.rss",
    "https://www.nature.com/nature/reviews-and-analysis.rss",
]


def _crawl_rss(session, existing_urls, new_rows, mysql_sink, start_date_str):
    """通过 RSS feed 补充文章，特别是最新内容。"""
    try:
        import feedparser
    except ImportError:
        print("  RSS 跳过：未安装 feedparser（pip install feedparser）")
        return 0

    from dateutil import parser as dp
    start_d = dp.parse(start_date_str).date()
    total_new = 0

    for feed_url in RSS_FEEDS:
        feed_name = feed_url.rsplit("/", 1)[-1]
        try:
            feed = feedparser.parse(_fetch_html(session, feed_url))
            if feed.bozo and not feed.entries:
                continue
            feed_new = 0
            for entry in feed.entries:
                link = (entry.get("link") or "").strip()
                if not link or link in existing_urls:
                    continue
                # 日期过滤
                pub_raw = entry.get("published") or entry.get("updated") or ""
                if pub_raw:
                    try:
                        pub_d = dp.parse(pub_raw, fuzzy=True).date()
                        if pub_d < start_d:
                            continue
                    except Exception:
                        pass

                if not _is_article_url(link):
                    continue
                try:
                    added, _ = _collect_article(
                        session, link, existing_urls, new_rows, mysql_sink, start_date_str
                    )
                    if added:
                        feed_new += 1
                        total_new += 1
                except Exception as e:
                    status = _http_status(e)
                    if status in SITE_BLOCKED_STATUS:
                        print(f"  详情页被站点拦截（{status}），停止 RSS 补充")
                        return total_new
                    print(f"  详情页失败: {link[:60]} | {e}")
                _sleep()

            if feed_new > 0:
                print(f"  {feed_name}: +{feed_new}")
            time.sleep(random.uniform(0.5, 1.5))
        except Exception as e:
            print(f"  RSS 异常: {feed_url} | {e}")

    return total_new


# ============================================================
# Phase 3: 按月 Sitemap 回补（2024-01 至今主通道）
# ============================================================

def _month_overlaps_range(year, month, start_d, end_d):
    """该自然月是否与 [start_d, end_d] 有交集。"""
    last_day = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, last_day)
    return month_end >= start_d and month_start <= end_d


def _crawl_sitemap_monthly(session, existing_urls, new_rows, mysql_sink, start_date_str):
    """从 nature/sitemap/YYYY/M/articles.xml 枚举文章 URL。"""
    from dateutil import parser as dp

    start_d = dp.parse(start_date_str).date()
    end_d = date.today()
    total_new = 0

    try:
        idx_root = ET.fromstring(_fetch_html(session, SITEMAP_INDEX_URL).encode("utf-8"))
    except Exception as e:
        status = _http_status(e)
        tag = "被站点拦截（%s）" % status if status in SITE_BLOCKED_STATUS else "失败"
        print(f"  Sitemap 索引{tag}: {e}")
        return 0

    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    month_maps = []
    for loc in idx_root.findall(".//sm:loc", ns):
        if not loc.text:
            continue
        m = re.search(r"/nature/sitemap/(\d{4})/(\d{1,2})/articles\.xml", loc.text)
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if _month_overlaps_range(year, month, start_d, end_d):
            month_maps.append((year, month, loc.text.strip()))

    # 倒序：从最近月份向历史回补
    month_maps.sort(reverse=True)
    if month_maps:
        y0, m0 = month_maps[0][0], month_maps[0][1]
        y1, m1 = month_maps[-1][0], month_maps[-1][1]
        print(f"  待处理月份 Sitemap: {len(month_maps)} 个（{y0}-{m0:02d} → {y1}-{m1:02d}）")
    else:
        print("  待处理月份 Sitemap: 0 个")
        return 0

    for year, month, sm_url in month_maps:
        print(f"\n  --- Sitemap: {year}-{month:02d} ---")
        try:
            sm_root = ET.fromstring(_fetch_html(session, sm_url).encode("utf-8"))
        except Exception as e:
            status = _http_status(e)
            tag = "被站点拦截（%s）" % status if status in SITE_BLOCKED_STATUS else "失败"
            print(f"  跳过（{tag}）: {e}")
            continue

        urls = []
        for u_node in sm_root.findall(".//sm:url", ns):
            loc = u_node.find("sm:loc", ns)
            if loc is None or not (loc.text or "").strip():
                continue
            url = loc.text.strip()
            if _is_article_url(url):
                urls.append(url)

        month_new = 0
        for url in urls:
            if url in existing_urls:
                continue
            try:
                added, _ = _collect_article(
                    session, url, existing_urls, new_rows, mysql_sink, start_date_str
                )
                if added:
                    month_new += 1
                    total_new += 1
            except Exception as e:
                print(f"  详情页失败: {url[:60]} | {e}")
            _sleep()

        print(f"  {year}-{month:02d}: 链接 {len(urls)}，新增 {month_new}")
        time.sleep(random.uniform(0.3, 0.8))

    return total_new


# ============================================================
# Phase 4: 按年 journalSearch 翻页回补（year=YYYY，勿用 month）
# ============================================================

def _crawl_by_year(session, existing_urls, new_rows, mysql_sink, start_date_str):
    """按年 + 页码翻页：年份从新到旧，每年内 page 从新到旧。"""
    from dateutil import parser as dp

    start_d = dp.parse(start_date_str).date()
    today = date.today()
    total_new = 0

    for year in range(today.year, start_d.year - 1, -1):
        print(f"\n  --- 按年列表: {year}（倒序）---")
        for section in YEAR_CRAWL_SECTIONS:
            section_url = f"{BASE_URL}/nature/{section}"
            page = 1
            consecutive_empty = 0
            while page <= 280:
                list_url = _build_list_url(section_url, page, year=year)
                try:
                    soup = _get_soup(session, list_url)
                except Exception as e:
                    if "404" in str(e):
                        break
                    status = _http_status(e)
                    if status in SITE_BLOCKED_STATUS:
                        print(f"  {section} page={page} 被站点拦截（{status}），停止本栏目今年翻页")
                    else:
                        print(f"  {section} page={page} 失败: {e}")
                    break

                links = _parse_list_page(soup)
                if not links:
                    break

                page_new = 0
                for it in links:
                    if it["url"] in existing_urls:
                        continue
                    try:
                        added, _ = _collect_article(
                            session,
                            it["url"],
                            existing_urls,
                            new_rows,
                            mysql_sink,
                            start_date_str,
                            list_date=it.get("list_date") or "",
                        )
                        if added:
                            page_new += 1
                            total_new += 1
                    except Exception as e:
                        print(f"  详情页失败: {it['url'][:60]} | {e}")
                    _sleep()

                if page_new == 0:
                    consecutive_empty += 1
                    if consecutive_empty >= 3:
                        break
                else:
                    consecutive_empty = 0
                    if page % 20 == 0:
                        print(f"    {section} page={page}: +{page_new}（累计运行新增见日志）")

                if _list_page_reached_start_boundary(links, start_date_str):
                    print(f"    {section} page={page}: 已触及起始日 {start_date_str}，停止该栏本年翻页")
                    break

                page += 1

    return total_new


# ============================================================
# Main
# ============================================================

def run():
    session = requests.Session()
    existing_df = com.load_existing_excel(OUTPUT_FILE)
    existing_urls = com.existing_detail_urls(existing_df)
    new_rows = []
    mysql_sink = com.MysqlBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    max_pages = com.parse_optional_max_pages_env()
    start_date = com.parse_paper_start_date_env()

    print("Nature 采集 v2（时间倒序：最新 → 起始日）")
    print(f"起始日期（下限）: {start_date}")
    print(f"已有: {len(existing_urls)} 条")
    print("=" * 50)

    total = 0

    if not SEARCH_ONLY:
        print("\n=== Phase 1: 栏目列表页（最新优先，翻页至起始日）===")
        for section_url in LIST_SECTIONS:
            n = _crawl_section(
                session, section_url, existing_urls, new_rows, mysql_sink, start_date, max_pages
            )
            total += n
            print(f"  栏目小计: +{n}")

    if not SKIP_SEARCH:
        print("\n=== Phase 2: RSS Feed（最新优先）===")
        n = _crawl_rss(session, existing_urls, new_rows, mysql_sink, start_date)
        total += n
        print(f"  RSS 小计: +{n}")

    if not SKIP_YEAR_CRAWL and not SEARCH_ONLY:
        print("\n=== Phase 3: 按年列表翻页（今年 → 起始年）===")
        n = _crawl_by_year(session, existing_urls, new_rows, mysql_sink, start_date)
        total += n
        print(f"  按年小计: +{n}")
    elif SKIP_YEAR_CRAWL:
        print("\n=== Phase 3: 按年翻页已跳过 (NATURE_SKIP_YEAR_CRAWL=1) ===")

    if not SKIP_SITEMAP:
        print("\n=== Phase 4: 按月 Sitemap（本月 → 起始月）===")
        n = _crawl_sitemap_monthly(session, existing_urls, new_rows, mysql_sink, start_date)
        total += n
        print(f"  Sitemap 小计: +{n}")
    else:
        print("\n=== Phase 4: Sitemap 已跳过 (NATURE_SKIP_SITEMAP=1) ===")

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print(f"\n完成：新增 {total} 条，输出 {OUTPUT_FILE}")


if __name__ == "__main__":
    run()

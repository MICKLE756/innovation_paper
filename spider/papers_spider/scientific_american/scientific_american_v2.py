"""
Scientific American（v2）论文/文章采集

- 输出字段统一：使用 papers/common_paper_v2.py 的 OUTPUT_COLUMNS
- 增量：Excel + MySQL 已有「详情页URL」跳过；不在库则入库
- 可选 MySQL：写入表 aiot_spider_paper（website=scientific_american）

采集策略：
- Phase 1：/latest/ 列表翻页（日常增量，约 50 页）
- Phase 2：官方文章 Sitemap（默认关闭；SA_SKIP_SITEMAP=0 时启用，用于历史回补）
- 不因「本页链接均已存在」或单篇过旧而停止全局爬取

环境变量：
- PAPER_START_DATE：起始日期（默认 2024-01-01）
- SA_SKIP_SITEMAP：默认 1 跳过 Sitemap；补历史时设 0
- PAPER_MAX_PAGES：限制 latest 列表最大页数（调试）

详情页：时间与作者多在 JSON-LD（NewsArticle）及 meta。
- 支持文章 /article/ 与播客 /podcast/episode/（含 Science Quickly 等节目文稿）
- 排除填字游戏（URL 含 science-crossword-）：启动时从本次 Excel 合并里拿掉，并加入跳过列表不再采集。不删除 MySQL 里的历史行
"""

import json
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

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


WEBSITE_KEY = "scientific_american"
BASE_URL = "https://www.scientificamerican.com"
LIST_URL = "https://www.scientificamerican.com/latest/"
SITEMAP_INDEX_URL = "https://www.scientificamerican.com/platform/syndication/sitemaps/"
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

OUTPUT_FILE = os.environ.get("PAPER_OUTPUT_FILE", "scientific_american_papers_v2.xlsx")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _sleep():
    com_html.sleep_jitter(0.9, 1.9)


def _get_soup(session, url):
    r = session.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return BeautifulSoup(r.text, "html.parser")


def _pick_text(soup, selectors):
    return com_html.pick_text(soup, selectors)


def _format_ld_author_field(author):
    """JSON-LD author 可能是 Person、字符串或列表。"""
    if not author:
        return ""
    if isinstance(author, str):
        return author.strip()
    if isinstance(author, dict):
        if author.get("name"):
            return str(author.get("name", "")).strip()
        return ""
    if isinstance(author, list):
        parts = []
        for a in author:
            s = _format_ld_author_field(a)
            if s:
                parts.append(s)
        return "; ".join(parts)
    return ""


def _walk_ld_collect_article(obj, acc):
    """递归遍历 JSON-LD，收集 NewsArticle/Article 的日期与作者。"""
    if isinstance(obj, dict):
        t = obj.get("@type")
        types = t if isinstance(t, list) else ([t] if t else [])
        type_str = " ".join(str(x) for x in types)
        if any(x in type_str for x in ("NewsArticle", "Article", "ScholarlyArticle")):
            dp = (obj.get("datePublished") or obj.get("dateCreated") or "").strip()
            dm = (obj.get("dateModified") or "").strip()
            if dp and not acc.get("publish_time"):
                acc["publish_time"] = dp
            elif dm and not acc.get("publish_time"):
                acc["publish_time"] = dm
            auth = _format_ld_author_field(obj.get("author"))
            if auth and not acc.get("authors"):
                acc["authors"] = auth
            if not acc.get("summary"):
                d = (obj.get("description") or "").strip()
                if isinstance(d, str) and len(d) > 20:
                    acc["summary"] = d
        for v in obj.values():
            _walk_ld_collect_article(v, acc)
    elif isinstance(obj, list):
        for it in obj:
            _walk_ld_collect_article(it, acc)


def _parse_json_ld_meta(soup):
    """从页面中所有 application/ld+json 提取发布时间、作者、摘要候选。"""
    acc = {}
    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        _walk_ld_collect_article(data, acc)
    return acc.get("publish_time", ""), acc.get("authors", ""), acc.get("summary", "")


def _meta_content(soup, attrs_list):
    """attrs_list: list of dict 传给 find('meta', attrs)"""
    for attrs in attrs_list:
        m = soup.find("meta", attrs=attrs)
        if m and (m.get("content") or "").strip():
            return m.get("content").strip()
    return ""


def _inside_article_body(node, soup):
    """作者简介、相关阅读都在正文容器里，作者回退不要扫到那里。"""
    body = soup.select_one("[class*='article__body']") or soup.select_one("div[class*='body-']")
    if body is None or node is None:
        return False
    return node is body or body in getattr(node, "parents", ())


def _extract_by_line(soup):
    """匹配正文前常见的「By Name …」一行（改版后常不用 .article-byline）。"""
    for tag in soup.find_all(["p", "div", "span"]):
        if _inside_article_body(tag, soup):
            continue
        t = tag.get_text(" ", strip=True)
        if not t or len(t) > 220:
            continue
        if "about the author" in t.lower():
            continue
        if re.match(r"^By\s+\S", t, re.I):
            return t
    return ""


def _byline_from_class(soup):
    """匹配 class 含 byline 的容器（含 CSS Modules），不含正文里的作者简介。"""
    for node in soup.find_all(class_=re.compile(r"byline", re.I)):
        if _inside_article_body(node, soup):
            continue
        txt = node.get_text(" ", strip=True)
        if txt and len(txt) < 300 and "about the author" not in txt.lower():
            return txt
    return ""


def _is_article_url(url):
    """采集目标：文章 /article/ 与播客单集 /podcast/episode/。"""
    u = (url or "").lower()
    if "scientificamerican.com" not in u:
        return False
    if "/article/" in u:
        return True
    if "/podcast/episode/" in u:
        return True
    return False


def _is_excluded_article_url(url):
    """填字游戏等非目标内容（science-crossword-*）。"""
    return bool(re.search(r"/article/science-crossword-", url or "", re.I))


def _fetch_xml(session, url):
    r = session.get(url, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return ET.fromstring(r.content)


def _skip_sitemap_env():
    # 默认跳过 Sitemap（日常仅 latest 即可）；全量回补：SA_SKIP_SITEMAP=0
    return (os.environ.get("SA_SKIP_SITEMAP") or "1").strip().lower() not in ("0", "false", "no", "off")


def _iter_sitemap_articles(session, start_date_str):
    """从官方 Sitemap 枚举文章 URL（含 lastmod），按 lastmod 倒序。"""
    from dateutil import parser as date_parser

    try:
        start_d = date_parser.parse(start_date_str).date()
    except Exception:
        start_d = date_parser.parse("2024-01-01").date()

    try:
        idx_root = _fetch_xml(session, SITEMAP_INDEX_URL)
    except Exception as e:
        print("  Sitemap 索引失败: %s" % e)
        return []

    sm_urls = []
    for sitemap in idx_root.findall(".//sm:sitemap", SITEMAP_NS):
        loc = sitemap.find("sm:loc", SITEMAP_NS)
        if loc is not None and loc.text and "/sitemaps/articles" in loc.text:
            sm_urls.append(loc.text.strip())

    if not sm_urls:
        print("  未找到 articles Sitemap 分片")
        return []

    print("  articles Sitemap 分片: %d 个" % len(sm_urls))
    items = []
    for sm_url in sm_urls:
        try:
            root = _fetch_xml(session, sm_url)
        except Exception as e:
            print("  分片失败: %s | %s" % (sm_url[:70], e))
            continue
        for u_node in root.findall("sm:url", SITEMAP_NS):
            loc_el = u_node.find("sm:loc", SITEMAP_NS)
            if loc_el is None or not (loc_el.text or "").strip():
                continue
            url = loc_el.text.strip()
            if not _is_article_url(url) or _is_excluded_article_url(url):
                continue
            lastmod = ""
            lm_el = u_node.find("sm:lastmod", SITEMAP_NS)
            if lm_el is not None and (lm_el.text or "").strip():
                lastmod = lm_el.text.strip()
                try:
                    if date_parser.parse(lastmod).date() < start_d:
                        continue
                except Exception:
                    pass
            items.append((url, lastmod))
        time.sleep(random.uniform(0.2, 0.5))

    items.sort(key=lambda x: x[1] or "", reverse=True)
    return items


def _drop_rows_from_existing(existing_df, urls):
    return com_html.drop_rows_from_existing(existing_df, urls, note="排除类型")


def _collect_excluded_urls(existing_df):
    """汇总 Excel / MySQL 中已有的填字游戏 URL。"""
    excluded = set()
    if existing_df is not None and not getattr(existing_df, "empty", True):
        url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
        if url_col in existing_df.columns:
            for _, row in existing_df.iterrows():
                u = str(row.get(url_col) or "").strip()
                if _is_excluded_article_url(u):
                    excluded.add(u)
    try:
        import paper_mysql as paper_db

        excluded |= paper_db.fetch_detail_urls_matching(
            WEBSITE_KEY, url_contains="science-crossword-"
        )
    except Exception as e:
        print("  MySQL 填字游戏 URL 查询失败: %s" % e)
    return excluded


def _purge_excluded_articles(existing_df, existing_urls):
    """填字游戏不再采集：从本次 Excel 合并里拿掉，并加入跳过列表。不删除 MySQL 历史行。"""
    excluded = _collect_excluded_urls(existing_df)
    if not excluded:
        return existing_df, existing_urls

    existing_df = _drop_rows_from_existing(existing_df, excluded)
    existing_urls |= excluded
    print("  已排除填字游戏 %d 条（不再采集，不删除库内历史行）" % len(excluded))
    return existing_df, existing_urls


def _collect_article(session, url, existing_urls, new_rows, mysql_sink, start_date):
    """采集单篇；过旧或已在库则跳过，不中断全局。"""
    if _is_excluded_article_url(url):
        return False
    if url in existing_urls:
        return False
    d = _parse_detail(session, url)
    row = com.build_excel_row(d)
    if not row.get("详情页URL"):
        return False
    if com.is_publish_date_too_old(row.get("发布日期", ""), start_date):
        return False
    new_rows.append(row)
    mysql_sink.push(row)
    existing_urls.add(url)
    print("  + %s" % (row.get("标题", "")[:60],))
    return True


def _crawl_sitemap(session, start_date, existing_urls, new_rows, mysql_sink):
    items = _iter_sitemap_articles(session, start_date)
    if not items:
        return 0

    pending = [(u, lm) for u, lm in items if u not in existing_urls]
    skipped = len(items) - len(pending)
    print(
        "  Sitemap 候选 %d 条（已在库跳过 %d，待抓详情 %d）"
        % (len(items), skipped, len(pending))
    )
    if not pending:
        print("  Sitemap 无待抓 URL，跳过详情阶段")
        return 0

    total_new = 0
    for i, (url, _lastmod) in enumerate(pending, 1):
        try:
            if _collect_article(session, url, existing_urls, new_rows, mysql_sink, start_date):
                total_new += 1
        except Exception as e:
            print("  详情页失败: %s | %s" % (url[:60], e))
        _sleep()
        if i % 200 == 0:
            print("  [Sitemap] %d/%d，本阶段新增 %d" % (i, len(pending), total_new))

    return total_new


def _crawl_latest_list(session, start_date, existing_urls, new_rows, mysql_sink, max_pages):
    page = 1
    prev_page_urls = None
    total_new = 0

    while True:
        if max_pages is not None and page > max_pages:
            break
        url = LIST_URL if page == 1 else (LIST_URL.rstrip("/") + "/?page=%s" % page)
        try:
            soup = _get_soup(session, url)
        except Exception as e:
            if page == 1:
                print("列表页失败: %s | %s" % (url, e))
            break

        links = _parse_list(soup)
        if not links:
            break

        page_urls = {(it.get("url") or "").strip() for it in links}
        page_urls.discard("")
        if prev_page_urls is not None and page_urls == prev_page_urls:
            print("  latest page=%d 与上页重复，停止列表翻页" % page)
            break
        prev_page_urls = page_urls

        page_dates = []
        for it in links:
            u = (it.get("url") or "").strip()
            list_date = (it.get("list_date") or "").strip()
            if list_date:
                page_dates.append(list_date)
            if not u or u in existing_urls:
                continue
            if list_date and com.is_publish_date_too_old(list_date, start_date):
                continue
            try:
                if _collect_article(session, u, existing_urls, new_rows, mysql_sink, start_date):
                    total_new += 1
            except Exception as e:
                print("详情页失败: %s | %s" % (u, e))
            _sleep()

        if page_dates and _list_page_before_start(page_dates, start_date):
            print("  latest page=%d: 本页最早文章已早于 %s，停止翻页" % (page, start_date))
            break

        page += 1

    return total_new


_LIST_DATE_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}",
    re.I,
)


def _list_page_before_start(date_strs, start_date_str):
    """列表倒序时：本页最早一篇已早于起始日，后续页更旧。"""
    from dateutil import parser as date_parser

    dates = []
    for raw in date_strs:
        try:
            dates.append(date_parser.parse(raw, fuzzy=True).date())
        except Exception:
            continue
    if not dates:
        return False
    return com.is_publish_date_too_old(min(dates).strftime("%Y-%m-%d"), start_date_str)


def _parse_list(soup):
    items = []
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        if href.startswith("/"):
            url = urljoin(BASE_URL, href)
        else:
            url = href
        if not _is_article_url(url) or _is_excluded_article_url(url):
            continue
        title = a.get_text(" ", strip=True)
        if not title or len(title) < 8:
            continue
        card = a.find_parent("article") or a
        m = _LIST_DATE_RE.search(card.get_text(" ", strip=True))
        items.append({"url": url, "title": title, "list_date": m.group(0) if m else ""})
    seen = set()
    out = []
    for it in items:
        u = it.get("url")
        if u and u not in seen:
            seen.add(u)
            out.append(it)
    return out


def _extract_article_content(soup):
    """正文只取 article__body。文章和播客文稿都在这个容器里。
    不退到 article/main，避免导航、推荐和页脚进正文。"""
    content_div = (
        soup.select_one("[class*='article__body']")
        or soup.select_one("div.article-body")
        or soup.select_one("div[class*='body-']")
    )
    if content_div is None:
        return ""
    for tag in content_div.select(
        "script, style, figure, figcaption, noscript, form, aside, nav, "
        ".ad, .newsletter, [class*='newsletter'], [class*='related'], "
        "[class*='comment'], [class*='Comment']"
    ):
        tag.decompose()
    return content_div.get_text("\n", strip=True)


def _extract_tags(soup, title):
    """面包屑去掉最后一项（文章标题）和 Home。详情页没有 /tag/、/topic/ 链接。"""
    crumbs = []
    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        def walk(obj):
            if isinstance(obj, dict):
                t = obj.get("@type")
                types = t if isinstance(t, list) else [t]
                if "BreadcrumbList" in types:
                    for el in obj.get("itemListElement") or []:
                        if isinstance(el, dict) and (el.get("name") or "").strip():
                            crumbs.append(el.get("name").strip())
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for it in obj:
                    walk(it)

        walk(data)
        if crumbs:
            break
    title_low = (title or "").strip().lower()
    out = []
    usable = crumbs[:-1] if len(crumbs) > 1 else crumbs
    for name in usable:
        low = name.lower()
        if low in ("home", "scientific american") or low == title_low:
            continue
        if name not in out:
            out.append(name)
    return "; ".join(out)


def _parse_detail(session, url):
    soup = _get_soup(session, url)

    title = _pick_text(
        soup,
        [
            "h1.article-hero__title",
            "h1.article__title",
            "[data-testid='article-headline'] h1",
            "article h1",
            "h1",
        ],
    )
    ld_pub, ld_auth, ld_sum = _parse_json_ld_meta(soup)

    publish_time = ld_pub
    if not publish_time:
        publish_time = _meta_content(
            soup,
            [
                {"property": "article:published_time"},
                {"property": "og:published_time"},
                {"name": "article:published_time"},
                {"name": "parsely-pub-date"},
                {"name": "sailthru.date"},
                {"name": "date"},
                {"name": "dc.date"},
            ],
        )
    if not publish_time:
        tnode = soup.select_one("time[datetime]")
        if tnode and tnode.get("datetime"):
            publish_time = tnode.get("datetime").strip()
    if not publish_time:
        publish_time = _pick_text(soup, ["time", ".article-byline time", ".article-meta time"])

    authors = ld_auth
    if not authors:
        authors = _meta_content(soup, [{"name": "author"}, {"property": "article:author"}])
    if not authors:
        auth_nodes = soup.select("a[rel='author'], [rel='author'], .article-byline a")
        if auth_nodes:
            authors = "; ".join([n.get_text(" ", strip=True) for n in auth_nodes if n.get_text(strip=True)])
    if not authors:
        authors = _byline_from_class(soup)
    if not authors:
        authors = _extract_by_line(soup)
    if not authors:
        authors = _pick_text(soup, [".article-byline"])

    summary = ld_sum
    if not summary:
        meta_desc = soup.select_one("meta[name='description']")
        if meta_desc and meta_desc.get("content"):
            summary = meta_desc.get("content").strip()
    if not summary:
        og = soup.select_one("meta[property='og:description']")
        if og and og.get("content"):
            summary = og.get("content").strip()
    if not summary:
        for sel in ("div[class*='dek-']", ".article-dek", "[data-testid='article-dek']"):
            dek = soup.select_one(sel)
            if dek:
                summary = dek.get_text(" ", strip=True)
                if summary:
                    break
    if summary and len(summary) > 1200:
        summary = summary[:1200]

    content = _extract_article_content(soup)
    tags = _extract_tags(soup, title)

    article_type = "Podcast" if "/podcast/episode/" in (url or "").lower() else "Latest"

    return {
        "url": url,
        "title": title,
        "publish_time": publish_time,
        "authors": authors,
        "summary": summary,
        "content": content,
        "source": "Scientific American",
        "tags": tags,
        "article_type": article_type,
    }


def run():
    session = requests.Session()
    existing_df = com.load_existing_excel(OUTPUT_FILE)
    existing_urls = com.load_existing_urls(WEBSITE_KEY, existing_df)
    new_rows = []
    excel_progress = dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows)
    mysql_sink = com.MysqlBatchSink(WEBSITE_KEY, excel_progress=excel_progress)
    max_pages = com.parse_optional_max_pages_env()
    start_date = com.parse_paper_start_date_env()

    print("Scientific American 采集（起始=%s）" % start_date)

    print("\n--- Phase 0: 清理填字游戏（不采集） ---")
    existing_df, existing_urls = _purge_excluded_articles(existing_df, existing_urls)
    excel_progress["existing_df"] = existing_df

    print("已有 URL: %d" % len(existing_urls))

    print("\n--- Phase 1: /latest/ 列表（日常增量）---")
    n1 = _crawl_latest_list(
        session, start_date, existing_urls, new_rows, mysql_sink, max_pages
    )
    print("latest 新增: %d" % n1)

    n2 = 0
    if _skip_sitemap_env():
        print("\n--- Phase 2: Sitemap 已跳过（默认日常模式；补历史请设 SA_SKIP_SITEMAP=0）---")
    else:
        print("\n--- Phase 2: Sitemap 历史回补 ---")
        n2 = _crawl_sitemap(session, start_date, existing_urls, new_rows, mysql_sink)
        print("Sitemap 新增: %d" % n2)

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print("完成：新增 %s 条，输出 %s" % (n1 + n2, OUTPUT_FILE))


if __name__ == "__main__":
    run()


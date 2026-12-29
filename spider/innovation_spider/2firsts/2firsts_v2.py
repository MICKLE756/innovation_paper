"""两个至上采集。列表走站内接口，正文为空或没有图片时再打开详情页。

写入 aiot_spider_innovation，website=2firsts。
日期用 INNOVATION_START_DATE / FIRSTS_START_DATE。代理优先 FIRSTS_PROXY，否则 HTTPS_PROXY。
"""
from __future__ import annotations

import os
import random
import re
import sys
import time
from datetime import datetime, timedelta

import pandas as pd
import requests
from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_COMMON_ROOT = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))
if _COMMON_ROOT not in sys.path:
    sys.path.insert(0, _COMMON_ROOT)

from common import config as cfg
from common import rows as com

try:
    from common.env import load_env_file
except Exception:
    def load_env_file(*_a, **_k):
        return None

load_env_file()

WEBSITE_KEY = "2firsts"
BASE_URL = "https://cn.2firsts.com"
NEWS_CATEGORIES = {
    "原创": "https://cn.2firsts.com/index.php/api/v2/pages/get?type=9,10&page=1&limit=10",
    "国内合规": "https://cn.2firsts.com/index.php/api/v2/pages/get?type=3,4&page=1&limit=10",
    "国内厂商": "https://cn.2firsts.com/index.php/api/v2/pages/get?type=5,6&page=1&limit=10",
    "国内快讯": "https://cn.2firsts.com/index.php/api/v2/pages/random?type=9,10&page=1&limit=5&day=30",
    "国际新闻": "https://cn.2firsts.com/index.php/api/v2/pages/get?type=11,12,13&area=&page=1&limit=10",
}
OUTPUT_FILE = cfg.get_output_file(WEBSITE_KEY, default_name="2firsts_articles_v2.xlsx")
_FALLBACK_PROXY = "http://10.99.9.137:3128"


def _session() -> requests.Session:
    proxy = cfg.get_proxy(WEBSITE_KEY) or _FALLBACK_PROXY
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        ),
    })
    sess.proxies.update({"http": proxy, "https": proxy})
    print(f"代理: {proxy}")
    return sess


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    return re.sub(r"[\r\n\t\xa0]+", " ", text).strip()


def _abs_url(src: str) -> str:
    src = (src or "").strip()
    if not src or src.startswith("data:"):
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return BASE_URL + src
    return src


def _parse_time(time_description, reference_time=None):
    if not time_description:
        return None
    now = datetime.now()
    if isinstance(time_description, (int, float)):
        seconds = time_description / 1000 if len(str(int(time_description))) > 10 else int(time_description)
        return datetime(1970, 1, 1) + timedelta(seconds=seconds)
    time_str = str(time_description).strip()
    matched = re.search(r"(\d+)小时前", time_str)
    if matched:
        return (now - timedelta(hours=int(matched.group(1)))).replace(hour=0, minute=0, second=0, microsecond=0)
    matched = re.search(r"(\d+)分钟前", time_str)
    if matched:
        return (now - timedelta(minutes=int(matched.group(1)))).replace(hour=0, minute=0, second=0, microsecond=0)
    matched = re.search(r"(\d+)天前", time_str)
    if matched:
        return (now - timedelta(days=int(matched.group(1)))).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        target_year = reference_time.year if reference_time else now.year
        if len(time_str) == 5 and "-" in time_str:
            dt = datetime.strptime(f"{target_year}-{time_str}", "%Y-%m-%d")
            if not reference_time and dt > now:
                dt = dt.replace(year=target_year - 1)
            return dt
        if len(time_str) >= 10 and time_str[4] == "-":
            return datetime.strptime(time_str[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return None


def _detail_from_api(item, reference_time):
    content_html = item.get("content") or ""
    article = _html_to_text(content_html)
    if not article and not (item.get("image") or item.get("banner")):
        return None
    return {
        "title": (item.get("title") or "").strip(),
        "time": reference_time,
        "desc": _html_to_text(item.get("description") or ""),
        "article": article,
    }


def _fetch_detail_page(sess, url, reference_time):
    empty = {"title": "", "time": None, "desc": "", "article": ""}
    for tries in range(3):
        try:
            response = sess.get(url, timeout=15)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            title_el = soup.select_one("title")
            time_elem = soup.select_one(".article-attr .time")
            detail_time_str = time_elem.get_text(strip=True) if time_elem else ""
            desc_elem = soup.select_one("#article-content .description") or soup.select_one(".description")
            article_elem = (
                soup.select_one(".article-box .content")
                or soup.select_one(".article-box main")
                or soup.select_one(".article-box .article")
            )
            return {
                "title": title_el.get_text(strip=True) if title_el else "",
                "time": _parse_time(detail_time_str, reference_time) if detail_time_str else None,
                "desc": _html_to_text(str(desc_elem)) if desc_elem else "",
                "article": _html_to_text(str(article_elem)) if article_elem else "",
            }
        except Exception as exc:
            print(f"    详情失败 {tries + 1}/3: {exc}")
            time.sleep(2 * (tries + 1))
    return empty


def _page_size(api_url: str) -> int:
    matched = re.search(r"limit=(\d+)", api_url)
    if not matched:
        return 10
    size = int(matched.group(1))
    return size if size > 0 else 10


def _crawl_category(sess, category, api_url, start, end, seen) -> list[dict]:
    print(f"\n== {category} ==")
    rows = []
    page = 1
    page_size = _page_size(api_url)
    while page <= 40:
        current = re.sub(r"page=\d+", f"page={page}", api_url) if "page=" in api_url else f"{api_url}&page={page}"
        try:
            response = sess.get(current, timeout=15)
            response.raise_for_status()
            news_list = ((response.json().get("data") or {}).get("list")) or []
        except Exception as exc:
            print(f"  第 {page} 页失败: {exc}")
            break
        if not news_list:
            break
        early = 0
        for item in news_list:
            title = (item.get("title") or "").strip()
            url = (item.get("link") or "").strip()
            if not title or not url or url in seen:
                continue
            list_time = _parse_time(item.get("push_time"))
            if list_time and list_time.date() < start.date():
                early += 1
                continue
            if list_time and list_time.date() > end.date():
                continue
            detail = _detail_from_api(item, list_time)
            content_html = item.get("content") or ""
            if detail is None or not detail["article"] or "<img" not in content_html.lower():
                page_detail = _fetch_detail_page(sess, url, list_time)
                if detail is None:
                    detail = page_detail
                else:
                    if not detail["article"]:
                        detail["article"] = page_detail["article"]
                    if not detail["desc"]:
                        detail["desc"] = page_detail["desc"]
                    detail["time"] = detail["time"] or page_detail["time"]
            final_time = list_time or (detail or {}).get("time")
            if not final_time or final_time.date() < start.date():
                early += 1
                continue
            if final_time.date() > end.date():
                continue
            early = 0
            body = ((detail or {}).get("article") or "").strip()
            if not body:
                print(f"  - 正文为空，跳过待重抓 | {title[:48]}")
                time.sleep(random.uniform(0.6, 1.2))
                continue
            tags = [tag.get("title", "") for tag in item.get("tag_content_list") or [] if tag.get("title")]
            pub = final_time.strftime("%Y-%m-%d %H:%M:%S")
            article = {
                "标题": (detail or {}).get("title") or title,
                "发布时间": pub,
                "发布时间ISO": pub,
                "作者": str(item.get("author") or item.get("author_name") or ""),
                "摘要": (detail or {}).get("desc") or "",
                "详情页URL": url,
                "板块来源": category,
                "标签": ", ".join(tags),
                "文章类型": "",
                "原文内容": body,
            }
            rows.append(com.build_excel_row(article))
            seen.add(url)
            print(f"  + {final_time.strftime('%Y-%m-%d')} {title[:48]}")
            time.sleep(random.uniform(0.6, 1.2))
        print(f"  第 {page} 页本栏累计 {len(rows)}，页末连续早于窗口 {early}")
        if early >= 5:
            break
        if len(news_list) < page_size:
            break
        page += 1
        time.sleep(random.uniform(1.0, 2.0))
    return rows


def run():
    start_s, end_s = cfg.get_date_range(WEBSITE_KEY, default_start="2025-01-01")
    start = datetime.strptime(start_s, "%Y-%m-%d")
    end = datetime.strptime(end_s, "%Y-%m-%d")
    print("两个至上采集")
    print(f"日期范围: {start_s} ~ {end_s}")
    sess = _session()
    seen = set()
    existing_df = pd.DataFrame()
    if os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
            if "详情页URL" in existing_df.columns:
                seen |= set(existing_df["详情页URL"].dropna().astype(str).str.strip())
                seen.discard("")
        except Exception as exc:
            print(f"读取历史 Excel 失败: {exc}")
    try:
        from common import mysql as inno_db
        seen |= inno_db.fetch_detail_urls(WEBSITE_KEY, exclude_placeholder=True)
        print(f"已有 URL {len(seen)}，跳过")
    except Exception as exc:
        print(f"读取已有 URL 失败，仍继续: {exc}")

    new_rows = []
    sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress={"existing_df": existing_df, "output_path": OUTPUT_FILE, "rows": new_rows},
    )
    for category, api_url in NEWS_CATEGORIES.items():
        for row in _crawl_category(sess, category, api_url, start, end, seen):
            new_rows.append(row)
            sink.push(row)
    sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=sink.skip_mysql_on_excel_save,
    )
    print(f"完成，新增候选 {len(new_rows)} 条 -> {OUTPUT_FILE}")


if __name__ == "__main__":
    run()

# -*- coding: utf-8 -*-
"""论文各站共用的解析小工具（此前在各站 *_v2.py 里各抄一份）。

- sleep_jitter：按站点传入间隔的随机 sleep
- pick_text / meta_content：按选择器列表取第一个非空文本 / meta content
- drop_rows_from_existing：从已读 Excel 中按 URL 剔除待重采/排除行
"""
from __future__ import annotations

import os
import random
import time


def sleep_jitter(min_s: float, max_s: float) -> None:
    """各站请求间隔不同，由站点把自己的 min/max 传进来。"""
    time.sleep(random.uniform(min_s, max_s))


def sleep_env(env_min: str, env_max: str, default_min: float, default_max: float) -> None:
    """从环境变量读取间隔（如 PHYORG_SLEEP_MIN/MAX），带容错与 lo/hi 交换。"""
    try:
        lo = float(os.environ.get(env_min, str(default_min)) or str(default_min))
        hi = float(os.environ.get(env_max, str(default_max)) or str(default_max))
    except ValueError:
        lo, hi = default_min, default_max
    if hi < lo:
        lo, hi = hi, lo
    time.sleep(random.uniform(lo, hi))


def pick_text(soup, selectors):
    """按顺序取第一个命中且非空的节点文本。"""
    for sel in selectors:
        node = soup.select_one(sel)
        if node:
            txt = node.get_text(" ", strip=True)
            if txt:
                return txt
    return ""


def meta_content(soup, *selectors):
    """按顺序取第一个命中且 content 非空的 meta。"""
    for sel in selectors:
        node = soup.select_one(sel)
        if node and (node.get("content") or "").strip():
            return node.get("content").strip()
    return ""


def drop_rows_from_existing(existing_df, urls, normalize=None, note="待重采"):
    """从已读 Excel 中剔除给定 URL 的行（重采/排除前调用，merge 时以新数据为准）。

    normalize：可选的 URL 规范化函数（如剥查询串），对 urls 与行内 URL 同时套用。
    """
    if existing_df is None or getattr(existing_df, "empty", True) or not urls:
        return existing_df
    url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
    if url_col not in existing_df.columns:
        return existing_df
    if normalize is not None:
        norm_urls = {normalize(u) for u in urls}
        mask = ~existing_df[url_col].astype(str).map(lambda v: normalize(str(v or ""))).isin(norm_urls)
    else:
        mask = ~existing_df[url_col].astype(str).str.strip().isin(urls)
    dropped = int((~mask).sum())
    if dropped:
        print(f"  从 Excel 移除 {dropped} 条{note}记录")
    return existing_df.loc[mask].copy()

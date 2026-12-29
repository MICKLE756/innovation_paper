"""技术情报过滤核心引擎（L3 去重/付费墙/章节摘取 → L4 GPT 批量判定 → L5 差异化阈值复核 → L6 动态标题翻译）。

核心特性：
1. 严格零硬编码密钥：仅从 .env / 环境变量读取 OPENAI_API_KEY。
2. L3.1 三级去重：URL/标题精确去重 + 站内近重 + 跨站同题语义去重（时间窗 + Embedding/本地语义回退 + 灰区 LLM 事件同一性校验）。
3. L3.2 强付费墙直接拦截（不花 GPT），但正文 <250 字短文保留并标 content_thin=True 交由 GPT 审慎判定。
4. L3.3 站点自动体裁路由 + 论文智能章节摘取（解决长论文硬切前 3000 字漏召回问题）。
5. L4 批量判定强制 article_id 回显对齐 + CoT(reason 前置) + 输出截断/缺条自动二分拆批重试（绝不静默补 0）。
6. L5 按「入口 × 产品线」独立阈值表裁决 relevant，并支持参数交叉验证影子模式。
7. L6 仅对 relevant=True 翻译中文标题（动态 token 预算，修复原 220 token 截断 Bug），不做全文翻译。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import random
import re
import time
from typing import Any, Callable

from prompts_config import (
    INNOVATION_CONFIG,
    PAPER_CONFIG,
    SITE_AUTHORITY_RANK,
    WATCHLIST,
    PolicyConfig,
    match_watchlist_hints,
    resolve_route,
)

# ============================================================
# 0. 环境与 OpenAI 客户端管理（禁止硬编码 API Key）
# ============================================================
_ENV_LOADED = False


def load_env_file(search_dirs: list[str] | None = None) -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _here = os.path.dirname(os.path.abspath(__file__))
    dirs = search_dirs or [
        _here,
        os.path.dirname(_here),
        os.path.dirname(os.path.dirname(_here)),
        os.getcwd(),
    ]
    for d in dirs:
        p = os.path.join(d, ".env")
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if ln and not ln.startswith("#") and "=" in ln:
                        k, v = ln.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break
    _ENV_LOADED = True


class GptApiError(RuntimeError):
    """OpenAI 调用硬失败（网络/Key 失效/配额不足）；上层脚本应记录日志并暂停，不得写假 relevant=0。"""


def _gpt_model(env_key: str, default: str = "gpt-5.4", override: str | None = None) -> str:
    load_env_file()
    return (
        (override or "").strip()
        or (os.environ.get(env_key) or "").strip()
        or (os.environ.get("GPT_MODEL") or "").strip()
        or default
    )


def _is_reasoning_or_nextgen_model(model: str) -> bool:
    """判断是否为 gpt-5 / gpt-6 / o1 / o3 / o4 / terra 等新代/推理模型（不支持自定义 temperature 且需要更大 completion 预算）。"""
    m = (model or "").strip().lower()
    return (
        m.startswith(("gpt-5", "gpt-6", "gpt-7", "o1", "o3", "o4"))
        or ("terra" in m)
        or ("reason" in m)
    )


def token_limit_kwargs(limit: int, *, model: str = "") -> dict[str, int]:
    """现代 OpenAI/网关模型（gpt-4o / gpt-5 / gpt-6 / o1 / o3 / o4 等）统一使用 max_completion_tokens。"""
    n = max(1, int(limit))
    m = (model or "").strip().lower()
    if m.startswith("gpt-3.5") or m in ("gpt-4", "gpt-4-32k"):
        return {"max_tokens": n}
    return {"max_completion_tokens": n}


def temperature_kwargs(temp: float, *, model: str = "") -> dict[str, float]:
    """gpt-5/6/o1/o3/o4/terra 等模型不支持自定义 temperature（传 0.0 会报 400），自动省略。"""
    if _is_reasoning_or_nextgen_model(model):
        return {}
    return {"temperature": float(temp)}


def _is_temperature_error(e: Exception) -> bool:
    s = str(e or "").lower()
    return ("temperature" in s) and ("unsupported" in s or "does not support" in s or "invalid_request_error" in s)


def create_openai_client():
    """延迟创建 OpenAI 客户端，严格从环境变量读取 Key 与 Base URL，并设置 120s 超时防止假死。"""
    load_env_file()
    try:
        from common_openai_env import create_openai_client as _common_client  # type: ignore
        return _common_client()
    except Exception:
        pass

    from openai import OpenAI  # type: ignore

    api_key = (
        os.environ.get("OPENAI_API_KEY")
        or os.environ.get("INNOVATION_OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key or api_key.startswith("请替换") or api_key.startswith("sk-replace"):
        raise RuntimeError(
            "请在项目 .env 中配置有效的 OPENAI_API_KEY（或 INNOVATION_OPENAI_API_KEY）后再运行。"
        )
    base_url = (os.environ.get("OPENAI_BASE_URL") or "").strip()
    timeout_s = float(os.environ.get("OPENAI_TIMEOUT_SECONDS") or "120")
    if base_url:
        return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s)
    return OpenAI(api_key=api_key, timeout=timeout_s)


def _is_content_filter_error(e: Exception) -> bool:
    s = str(e or "")
    return ("content_filter" in s) or ("ResponsibleAIPolicyViolation" in s)


# ============================================================
# 1. L3.2 文本清洗、强付费墙识别、短文标记与长论文章节摘取
# ============================================================
_PAYWALL_MARKERS = (
    "access options",
    "subscribe to this journal",
    "rent or buy this article",
    "get nature+",
    "sign in to access",
    "purchase instant access",
    "access through your institution",
    "already a subscriber? sign in",
    "buy article",
    "subscribe now to read",
    "buy or subscribe",
)

_SUB_PREVIEW_RX = re.compile(
    r"(?:this is a preview of subscription content|access through your institution\s+buy or subscribe\s+this is a preview)",
    re.I,
)
_PAYWALL_CUT_RX = re.compile(
    r"(?:this is a preview of subscription content|access options\s+access through your institution|access options\b|get nature\+|subscribe to this journal|rent or buy this article|purchase instant access)",
    re.I,
)
_FOOTER_CUT_RX = re.compile(
    r"(?:\n?\s*from your site articles\b|\n?\s*related articles around the web\b|\n?\s*share this article\s+anyone you share)",
    re.I,
)
_DISCLAIMER_2F_RX = re.compile(
    r"^\s*特别声明\s+本文仅用于电子烟/烟草行业内部交流与信息分享.*?未成年人严禁访问和阅读本文内容。\s*",
    re.S,
)
_ABSTRACT_HEAD_RX = re.compile(r"(?:^|\n)\s*abstract\b", re.I)
_EDITORIAL_STUB_RX = re.compile(
    r"^\s*(?:news and views|research briefings?|nature briefing|news\s+\d{1,2}\s+[a-z]+|comment\s+\d{1,2}\s+[a-z]+|editorial\b)",
    re.I,
)
_LATEX_HEADER_RX = re.compile(r"^\s*\[\s*UprightFeatures=.*?\]\s*", re.S)
_BOILERPLATE_LINES_RX = re.compile(
    r"(We may receive a commission on purchases made from links\.?|Subscribe to our newsletter\.?|Advertisement\s*$)",
    re.I | re.M,
)


def clean_text_boilerplate(text: str) -> str:
    """清理爬虫正文里的 LaTeX 字体头、站点免责声明、文末推荐广告与多余空白。"""
    if not text:
        return ""
    s = str(text)
    s = _LATEX_HEADER_RX.sub("", s)
    s = _DISCLAIMER_2F_RX.sub("", s)
    s = _BOILERPLATE_LINES_RX.sub("", s)
    m_foot = _FOOTER_CUT_RX.search(s)
    if m_foot and m_foot.start() > 200:
        s = s[: m_foot.start()]
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def strip_academic_paywall_and_refs(content: str) -> tuple[str, bool, bool]:
    """
    识别并清理学术站点付费墙订阅区块、招聘广告与纯参考文献尾注。

    返回：(cleaned_text, is_paywall_stub, is_abstract_only)
    - is_paywall_stub=True ：命中强付费墙且不含完整学术 Abstract（如 News & Views / Research Briefings
      被付费墙截断后仅剩导语+订阅/招聘广告），应由 L3.2 直接拦截不花 GPT。
    - is_abstract_only=True：正刊研究论文抓取到了完整 Abstract，但正文在付费墙后（如 Springer/Nature
      "This is a preview of subscription content"）；截断订阅框和 References 后保留完整 Abstract 送 GPT。
    """
    s = clean_text_boilerplate(content)
    if not s:
        return "", False, False

    low = s.lower()
    pw_hits = sum(1 for m in _PAYWALL_MARKERS if m in low)
    has_abstract = bool(_ABSTRACT_HEAD_RX.search(s[:600]))
    has_sub_preview = bool(_SUB_PREVIEW_RX.search(s))
    m_cut = _PAYWALL_CUT_RX.search(s)

    # 情形 1：正刊论文完整 Abstract + 订阅预览截断（保留 Abstract，剥离后续付费框与参考文献）
    if has_abstract and (has_sub_preview or (m_cut is not None and pw_hits >= 2)):
        cut_pos = m_cut.start() if m_cut is not None else len(s)
        # 若 "Access through your institution" 紧贴在 Abstract 末尾、位于 preview 之前，也一并裁掉
        m_inst = re.search(r"access through your institution", s[:cut_pos], re.I)
        if m_inst and m_inst.start() >= 400:
            cut_pos = m_inst.start()
        body = s[:cut_pos].strip()
        if len(body) >= 400:
            return body, False, True

    # 情形 2：非研究论文摘要（如 News & Views / Research Briefings / 订阅短预览）撞付费墙且后附订阅/招聘广告
    if pw_hits >= 2 and m_cut is not None:
        before_pw = s[: m_cut.start()].strip()
        # 剔除作者机构与社媒分享栏，估算真实可读导语长度
        effective = re.sub(
            r"(?:View author publications|Search author on:.*?Access through your institution|Buy or subscribe)",
            " ",
            before_pw,
            flags=re.I | re.S,
        )
        effective = re.sub(r"\s+", " ", effective).strip()
        is_editorial = bool(_EDITORIAL_STUB_RX.search(s[:200]))
        if (not has_abstract) and (len(effective) < 1600 or (is_editorial and len(before_pw) < 2600)):
            return before_pw, True, False
        # 若付费墙前已有大段正文，则仅剥离付费墙之后的广告区块
        s = before_pw

    # 情形 3：短文强付费墙存根兜底
    if len(s) < 1500 and pw_hits >= 2:
        return s, True, False

    return s, False, False


def is_strong_paywall(content: str) -> bool:
    """强付费墙存根判定（兼容原接口：识别短存根及后附招聘/订阅广告的付费墙残文）。"""
    _, is_stub, _ = strip_academic_paywall_and_refs(content)
    return is_stub


def _trim_paper_references_tail(s: str) -> str:
    """长学术论文若后半段含 References / Acknowledgements / Data availability 等纯尾注区，先裁掉以防污染摘取。"""
    if len(s) < 5000:
        return s
    half = int(len(s) * 0.45)
    m = re.search(
        r"(?:^|\n|\s{2,})(?:references|acknowledgements?|data availability|author information|reporting summary)\s*(?:\n|\d+\s*\.)",
        s[half:],
        re.I,
    )
    if m:
        return s[: half + m.start()].strip()
    return s


def extract_paper_sections(content: str, max_chars: int = 6000) -> tuple[str, bool]:
    """长论文章节摘取：先剥离参考文献尾注，再保留 Abstract/开头 + 核心章节或中后段结果与结论。"""
    s = _trim_paper_references_tail((content or "").strip())
    if len(s) <= max_chars:
        return s, False

    # 1. 保留开头（通常含 Title / Abstract / 核心引言）
    head_budget = int(max_chars * 0.40)
    parts: list[str] = [s[:head_budget].strip()]

    # 2. 尝试匹配常见学术章节标题（Results / Discussion / Conclusion / Methods / Experimental）
    sec_rx = re.compile(
        r"(?i)(?:^|\n|\s{2,})(?:\d+\.?\s*)?(results?(?:\s+and\s+discussion)?|discussion|conclusions?|summary|methods?|experimental|materials?\s+and\s+methods?)\b"
    )
    matches = list(sec_rx.finditer(s[head_budget:]))
    used_chars = len(parts[0])
    tail_budget = max_chars - used_chars - 240

    extracted_secs: list[str] = []
    priority_order = ("conclusion", "discussion", "result", "method", "experimental", "material", "summary")
    picked_spans: list[tuple[int, int]] = []
    for kw in priority_order:
        for m in matches:
            if kw in m.group(1).lower():
                start = head_budget + m.start()
                if any(abs(start - ps) < 800 for ps, _ in picked_spans):
                    continue
                chunk = s[start : start + 1500].strip()
                if chunk and sum(len(x) for x in extracted_secs) + len(chunk) <= tail_budget:
                    extracted_secs.append(chunk)
                    picked_spans.append((start, start + len(chunk)))
                break

    if len(extracted_secs) >= 2:
        parts.append("\n[...已省略中间非核心段落...]\n")
        parts.extend(extracted_secs)
    else:
        # 兜底（常见于 Nature/Science 无标准大标题长文）：中段核心性能区(约50%处) + 正文末尾结论区
        mid_budget = int(tail_budget * 0.50)
        end_budget = max(900, tail_budget - mid_budget)
        mid_start = max(head_budget + 200, int(len(s) * 0.48))
        mid_chunk = s[mid_start : mid_start + mid_budget].strip()
        end_chunk = s[-end_budget:].strip()
        if mid_chunk and mid_start + mid_budget < len(s) - end_budget:
            parts.append("\n[...已省略前中段，保留中段性能表征区...]\n")
            parts.append(mid_chunk)
        parts.append("\n[...已省略后中段，保留正文末尾结论区...]\n")
        parts.append(end_chunk)

    merged = "\n\n".join(parts)
    if len(merged) > max_chars:
        merged = merged[:max_chars] + "\n...(章节摘取截断)"
    return merged, True


# ============================================================
# 2. L3.1 三级去重（精确 + 站内近重 + 跨站语义去重，支持英文同义词）
# ============================================================
def _norm_title(title: str) -> str:
    t = (title or "").strip().lower()
    t = re.sub(r"[\W_]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _parse_date(val: Any) -> _dt.date | None:
    if not val:
        return None
    s = str(val).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return _dt.datetime.strptime(s, fmt).date()
        except Exception:
            continue
    return None


def _within_days(d1: _dt.date | None, d2: _dt.date | None, window_days: int) -> bool:
    if d1 is None or d2 is None:
        return True  # 缺日期时保守允许比对
    return abs((d1 - d2).days) <= max(1, int(window_days))


# 轻量本地英文同义概念归一词表（仅在离线/无 Embedding API 回退时增强语义召回；线上优先用 Embedding API）
_SYNONYM_MAP = {
    "faster": "speed_boost", "speed": "speed_boost", "speeds": "speed_boost",
    "boost": "speed_boost", "throughput": "speed_boost", "hdt": "speed_boost",
    "refreshes": "launch_update", "updated": "launch_update", "unveils": "launch_update",
    "announces": "launch_update", "releases": "launch_update", "launches": "launch_update",
    "arrives": "launch_update", "debuts": "launch_update", "new": "launch_update",
    "burn": "ingestion_burn", "burning": "ingestion_burn", "burns": "ingestion_burn",
    "swallowed": "ingestion_burn", "ingestion": "ingestion_burn",
    "cooling": "thermal_cool", "cool": "thermal_cool", "microfluidics": "thermal_cool",
    "microfluidic": "thermal_cool", "heat": "thermal_cool",
    "chip": "chip_silicon", "chips": "chip_silicon", "microchips": "chip_silicon", "silicon": "chip_silicon",
    "battery": "battery_cell", "batteries": "battery_cell", "cell": "battery_cell", "cells": "battery_cell",
}
_STOPWORDS = {
    "the", "a", "an", "is", "are", "to", "of", "in", "on", "for", "with", "and", "or",
    "its", "it", "that", "this", "by", "from", "at", "as", "be", "will", "can", "into",
    "your", "our", "has", "have", "more", "says", "could", "getting", "going", "lot",
}


def _local_semantic_features(title: str, content: str) -> dict[str, float]:
    """零外部依赖的本地轻量语义特征向量（实体词 + 同义概念归一 + 字符 3-gram）。"""
    text = f"{title} {title} {(content or '')[:500]}".lower()
    raw_tokens = re.findall(r"[a-z0-9][a-z0-9\.\-\+]*|[\u4e00-\u9fff]{2,}", text)
    vec: dict[str, float] = {}
    for tok in raw_tokens:
        if tok in _STOPWORDS or len(tok) <= 1:
            continue
        norm = _SYNONYM_MAP.get(tok, tok)
        w = 2.0 if tok in (title or "").lower() else 1.0
        vec[f"w:{norm}"] = vec.get(f"w:{norm}", 0.0) + w
    # 标题中大写专有名词 / 品牌 / 型号高权重（如 Bluetooth, Energizer, M6, Microsoft, xMEMS）
    for ent in re.findall(r"\b(?:[A-Z][a-zA-Z0-9\+\-]{1,}|[A-Z0-9]{2,}\d*)\b", title or ""):
        el = ent.lower()
        if el not in _STOPWORDS:
            vec[f"e:{el}"] = vec.get(f"e:{el}", 0.0) + 3.0
    return vec


def _cosine_sparse(v1: dict[str, float], v2: dict[str, float]) -> float:
    if not v1 or not v2:
        return 0.0
    dot = sum(val * v2[k] for k, val in v1.items() if k in v2)
    if dot <= 0:
        return 0.0
    n1 = math.sqrt(sum(x * x for x in v1.values()))
    n2 = math.sqrt(sum(x * x for x in v2.values()))
    return dot / (n1 * n2) if n1 and n2 else 0.0


def _cosine_dense(v1: list[float], v2: list[float]) -> float:
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    return dot / (n1 * n2) if n1 and n2 else 0.0


def _fetch_openai_embeddings(texts: list[str], model: str | None = None) -> list[list[float]]:
    c = create_openai_client()
    embed_model = _gpt_model("GPT_MODEL_EMBED", default="text-embedding-3-small", override=model)
    out: list[list[float]] = []
    chunk_size = 64
    for i in range(0, len(texts), chunk_size):
        resp = c.embeddings.create(model=embed_model, input=texts[i : i + chunk_size])
        out.extend([d.embedding for d in resp.data])
    return out


def _verify_same_event_llm(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    model: str | None = None,
) -> list[bool]:
    """对语义灰区候选对（0.78~0.90）调用轻量 LLM 判断是否报道同一具体事件。"""
    if not pairs:
        return []
    c = create_openai_client()
    m = _gpt_model("GPT_MODEL_DEDUP", default="gpt-5.4-mini", override=model)
    payload_pairs = []
    for idx, (a, b) in enumerate(pairs):
        payload_pairs.append({
            "pair_idx": idx,
            "a": {
                "site": a.get("website", ""),
                "date": str(a.get("publish_date") or "")[:10],
                "title": (a.get("title") or "").strip(),
                "lead": clean_text_boilerplate(a.get("content") or "")[:260],
            },
            "b": {
                "site": b.get("website", ""),
                "date": str(b.get("publish_date") or "")[:10],
                "title": (b.get("title") or "").strip(),
                "lead": clean_text_boilerplate(b.get("content") or "")[:260],
            },
        })
    sys_prompt = (
        "你是新闻/论文同题去重审核员。判断每对文章 (a, b) 是否报道【同一个具体事件、同一项产品发布或同一篇学术研究】。\n"
        "- 若只是同义英文/中文表述报道同一件事（如不同媒体写同一标准发布、同一论文报道）→ same_event=true。\n"
        "- 若只是同一大领域但属于不同公司、不同研究论文或不同时间节点的新进展 → same_event=false。\n"
        "严格输出 JSON：{\"results\": [{\"pair_idx\": 0, \"same_event\": true/false}, ...]}"
    )
    dedup_budget = min(6000, max(1200, len(pairs) * 180 + 400)) if _is_reasoning_or_nextgen_model(m) else max(400, len(pairs) * 50 + 150)
    resp = c.chat.completions.create(
        model=m,
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps({"pairs": payload_pairs}, ensure_ascii=False)},
        ],
        **temperature_kwargs(0.0, model=m),
        **token_limit_kwargs(dedup_budget, model=m),
        response_format={"type": "json_object"},
    )
    data = json.loads((resp.choices[0].message.content or "{}").strip() or "{}")
    by_idx = {int(r["pair_idx"]): bool(r.get("same_event", False)) for r in (data.get("results") or []) if isinstance(r, dict) and "pair_idx" in r}
    return [by_idx.get(i, False) for i in range(len(pairs))]


def _article_keep_priority(a: dict[str, Any]) -> tuple[int, int, str]:
    """跨站同题保留优先级：正文更完整 > 站点权威度 > 发布时间更早（日期越小越好，用反序比较）。"""
    clen = len(clean_text_boilerplate(a.get("content") or ""))
    auth = SITE_AUTHORITY_RANK.get((a.get("website") or "").strip().lower(), 50)
    # 日期越早越好；将长度和权威度放前面
    return (clen, auth, str(a.get("publish_date") or "9999-99-99"))


def _pick_better_article(a: dict[str, Any], b: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (winner, loser)。规则：正文明显更全(>15%差距)优先 > 站点权威度 > 发布更早。"""
    la = len(clean_text_boilerplate(a.get("content") or ""))
    lb = len(clean_text_boilerplate(b.get("content") or ""))
    if la >= lb * 1.15:
        return a, b
    if lb >= la * 1.15:
        return b, a
    aa = SITE_AUTHORITY_RANK.get((a.get("website") or "").strip().lower(), 50)
    ab = SITE_AUTHORITY_RANK.get((b.get("website") or "").strip().lower(), 50)
    if aa != ab:
        return (a, b) if aa > ab else (b, a)
    da = str(a.get("publish_date") or "9999-99-99")[:10]
    db = str(b.get("publish_date") or "9999-99-99")[:10]
    return (a, b) if da <= db else (b, a)


def deduplicate_articles(
    articles: list[dict[str, Any]],
    *,
    history_articles: list[dict[str, Any]] | None = None,
    window_days: int = 7,
    high_sim: float = 0.90,
    gray_sim: float = 0.78,
    enable_cross_site: bool = True,
    cross_site_shadow: bool = False,
    embedding_mode: str = "auto",   # "auto" | "openai" | "local"
    llm_verify_gray: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    执行 L3.1 三级去重：精确去重 -> 站内近重 -> 跨站语义去重。

    返回：
      - survivors: 通过去重进入后续 L3.2/L4 的文章列表
      - dup_map:   {article_id: {"gate_stage": ..., "dup_of": ..., "sim": ..., "shadow": bool}}
    """
    dup_map: dict[str, dict[str, Any]] = {}
    history = history_articles or []

    # 索引历史库 URL / 标题
    seen_urls: dict[str, str] = {}
    seen_titles: dict[str, str] = {}
    for h in history:
        hid = str(h.get("article_id") or h.get("id") or "")
        u = (h.get("detail_url") or "").strip().lower()
        t = _norm_title(h.get("title") or "")
        if u:
            seen_urls[u] = hid
        if t:
            seen_titles[t] = hid

    # Level 1: 精确去重
    stage1: list[dict[str, Any]] = []
    for idx, a in enumerate(articles):
        aid = str(a.get("article_id") or a.get("id") or f"row_{idx}")
        a["article_id"] = aid
        u = (a.get("detail_url") or "").strip().lower()
        t = _norm_title(a.get("title") or "")
        if u and u in seen_urls:
            dup_map[aid] = {"gate_stage": "l3_dup_exact", "dup_of": seen_urls[u], "sim": 1.0, "shadow": False}
            continue
        if t and t in seen_titles:
            dup_map[aid] = {"gate_stage": "l3_dup_exact", "dup_of": seen_titles[t], "sim": 1.0, "shadow": False}
            continue
        if u:
            seen_urls[u] = aid
        if t:
            seen_titles[t] = aid
        stage1.append(a)

    if not stage1:
        return [], dup_map

    # 准备向量（用于站内近重 & 跨站语义去重）
    all_items = list(history) + stage1
    use_dense = False
    dense_vecs: list[list[float]] = []
    sparse_vecs: list[dict[str, float]] = []

    if embedding_mode == "openai" or (embedding_mode == "auto" and os.environ.get("OPENAI_API_KEY")):
        try:
            texts = [
                f"{(x.get('title') or '').strip()}\n{clean_text_boilerplate(x.get('content') or '')[:400]}"
                for x in all_items
            ]
            dense_vecs = _fetch_openai_embeddings(texts)
            use_dense = True
        except Exception:
            use_dense = False

    if not use_dense:
        sparse_vecs = [_local_semantic_features(x.get("title") or "", clean_text_boilerplate(x.get("content") or "")) for x in all_items]
        # 本地稀疏语义回退阈值略低于 dense embedding，以兼容英文同义表达
        local_high = min(high_sim, 0.72)
        local_gray = min(gray_sim, 0.36)
    else:
        local_high = high_sim
        local_gray = gray_sim

    def _sim(i: int, j: int) -> float:
        return _cosine_dense(dense_vecs[i], dense_vecs[j]) if use_dense else _cosine_sparse(sparse_vecs[i], sparse_vecs[j])

    n_hist = len(history)
    dates = [_parse_date(x.get("publish_date") or x.get("publish_time")) for x in all_items]
    sites = [(x.get("website") or "").strip().lower() for x in all_items]

    # 收集同站近重与跨站候选对
    gray_pairs_meta: list[tuple[int, int, float]] = []
    confirmed_dups: list[tuple[int, int, float, str]] = []  # (i, j, sim, stage)

    for bi in range(n_hist, len(all_items)):
        for bj in range(0, bi):
            if not _within_days(dates[bi], dates[bj], window_days):
                continue
            same_site = bool(sites[bi] and sites[bi] == sites[bj])
            if not same_site and not enable_cross_site:
                continue
            s_val = _sim(bi, bj)
            if same_site:
                if s_val >= local_high:
                    confirmed_dups.append((bi, bj, s_val, "l3_dup_site"))
            else:
                if s_val >= local_high:
                    confirmed_dups.append((bi, bj, s_val, "l3_dup_cross"))
                elif s_val >= local_gray:
                    gray_pairs_meta.append((bi, bj, s_val))

    # Level 3 灰区复核
    if gray_pairs_meta:
        verdicts: list[bool]
        if llm_verify_gray and os.environ.get("OPENAI_API_KEY"):
            try:
                verdicts = _verify_same_event_llm([(all_items[i], all_items[j]) for i, j, _ in gray_pairs_meta])
            except Exception:
                verdicts = [False] * len(gray_pairs_meta)
        else:
            # 离线回退：要求共享 >=2 个强实体/同义概念且 sim >= 0.42
            verdicts = []
            for i, j, sv in gray_pairs_meta:
                if not use_dense:
                    shared_ent = set(k for k in sparse_vecs[i] if k.startswith("e:")) & set(k for k in sparse_vecs[j] if k.startswith("e:"))
                    verdicts.append(bool(sv >= 0.42 and len(shared_ent) >= 1))
                else:
                    verdicts.append(False)
        for (i, j, sv), is_same in zip(gray_pairs_meta, verdicts):
            if is_same:
                confirmed_dups.append((i, j, sv, "l3_dup_cross"))

    # 仲裁胜负（历史已入库文章恒为 winner，避免删旧库；同批内按正文更全 > 权威度 > 更早）
    dropped_ids: set[str] = set()
    for i, j, sv, stage in confirmed_dups:
        ai, aj = all_items[i], all_items[j]
        idi = str(ai.get("article_id") or ai.get("id") or i)
        idj = str(aj.get("article_id") or aj.get("id") or j)
        if idi in dropped_ids or idj in dropped_ids:
            continue
        if j < n_hist:
            winner, loser = aj, ai
        else:
            winner, loser = _pick_better_article(ai, aj)
        w_id = str(winner.get("article_id") or winner.get("id"))
        l_id = str(loser.get("article_id") or loser.get("id"))
        is_shadow = bool(cross_site_shadow and stage == "l3_dup_cross")
        dup_map[l_id] = {"gate_stage": stage, "dup_of": w_id, "sim": round(sv, 4), "shadow": is_shadow}
        if not is_shadow:
            dropped_ids.add(l_id)

    survivors = [a for a in stage1 if a["article_id"] not in dropped_ids]
    return survivors, dup_map


# ============================================================
# 3. L5 本地数值+单位正则检测 & 复核闸
# ============================================================
_NUM_UNIT_RX = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:"
    r"mm|cm|μm|µm|um|nm|m/s|rpm|ms|μs|µs|us|min|h|hr|hrs|days?|"
    r"mW|kW|MW|W|mAh|Ah|Wh/kg|Wh/L|Wh|V|mV|A|mA|μA|Ω|ohm|kΩ|MΩ|"
    r"°C|℃|K|%|MPa|kPa|GPa|Pa|bar|psi|mL|ml|μL|µL|mg|μg|g|kg|"
    r"GHz|MHz|kHz|Hz|Mbps|Gbps|dB|ppm|ppb|pH|cycles?|times?|x|"
    r"毫米|厘米|微米|纳米|瓦|毫瓦|毫安时|伏|摄氏度|帕|兆帕|毫升|毫克|倍|次|周期|小时|分钟"
    r")\b)|(?:\b(?:pH|TCR|MMAD|GSD)\s*(?:=|of|is|:)?\s*\d+(?:\.\d+)?)",
    re.I,
)


def has_local_num_unit(text: str) -> bool:
    return bool(_NUM_UNIT_RX.search(text or ""))


def _coerce_score(v: Any) -> int:
    m = re.search(r"-?\d+", str(v))
    n = int(m.group()) if m else 0
    return max(0, min(100, n))


def apply_l5_gates(
    raw_item: dict[str, Any] | None,
    *,
    config: PolicyConfig,
    source_text: str,
    parse_error: bool = False,
) -> dict[str, Any]:
    """L5 程序复核：合法性校验 -> 宏观尺度硬闸 -> 参数交叉验证(支持影子) -> 按方向独立阈值裁决。"""
    if parse_error or not isinstance(raw_item, dict):
        return {
            "ecig_hnb_score": 0,
            "beauty_device_score": 0,
            "medical_atomization_score": 0,
            "scale_ok": False,
            "object_level": "unknown",
            "has_verifiable_param": False,
            "hit_direction": "",
            "reason": "parse_error",
            "note": "parse_error",
            "relevant": False,
            "hit_lines": [],
            "gate_stage": "l5_parse_error",
            "param_gate_shadow": False,
            "prompt_version": config.prompt_version,
            "route": config.route,
        }

    e = _coerce_score(raw_item.get("ecig_hnb", raw_item.get("ecig_hnb_score", 0)))
    b = _coerce_score(raw_item.get("beauty_device", raw_item.get("beauty_device_score", 0)))
    m = _coerce_score(raw_item.get("medical_atomization", raw_item.get("medical_atomization_score", 0)))
    scale_ok = bool(raw_item.get("scale_ok", True))
    obj_level = str(raw_item.get("object_level") or "unknown").strip().lower()
    has_param_gpt = bool(raw_item.get("has_verifiable_param", False))
    hit_dir = str(raw_item.get("hit_direction") or "").strip()
    reason = str(raw_item.get("reason") or raw_item.get("note") or "").strip()

    scores = {"ecig_hnb": e, "beauty_device": b, "medical_atomization": m}
    max_score = max(e, b, m)

    # Gate 1: 宏观尺度硬闸（scale_ok=False 且 object_level=='macro'）
    if config.scale_gate_strict_macro and (not scale_ok) and obj_level == "macro":
        return {
            "ecig_hnb_score": e,
            "beauty_device_score": b,
            "medical_atomization_score": m,
            "scale_ok": scale_ok,
            "object_level": obj_level,
            "has_verifiable_param": has_param_gpt,
            "hit_direction": hit_dir,
            "reason": reason,
            "note": reason,
            "relevant": False,
            "hit_lines": [],
            "gate_stage": "l5_scale_gate",
            "param_gate_shadow": False,
            "prompt_version": config.prompt_version,
            "route": config.route,
        }

    # Gate 2: 参数交叉验证（边缘分 60~75 且 GPT 无参数或本地未检出数字+单位）
    local_num = has_local_num_unit(source_text)
    param_suspect = (60 < max_score <= 75) and (not has_param_gpt or not local_num)
    if config.param_gate_mode == "enforce" and param_suspect:
        return {
            "ecig_hnb_score": e,
            "beauty_device_score": b,
            "medical_atomization_score": m,
            "scale_ok": scale_ok,
            "object_level": obj_level,
            "has_verifiable_param": has_param_gpt,
            "hit_direction": hit_dir,
            "reason": reason,
            "note": reason,
            "relevant": False,
            "hit_lines": [],
            "gate_stage": "l5_param_gate",
            "param_gate_shadow": True,
            "prompt_version": config.prompt_version,
            "route": config.route,
        }

    # Gate 3: 按「入口 × 产品线」差异化阈值裁决
    hit_lines = [
        line for line, sc in scores.items()
        if sc > int(config.thresholds.get(line, 60))
    ]
    relevant = len(hit_lines) > 0
    return {
        "ecig_hnb_score": e,
        "beauty_device_score": b,
        "medical_atomization_score": m,
        "scale_ok": scale_ok,
        "object_level": obj_level,
        "has_verifiable_param": has_param_gpt,
        "hit_direction": hit_dir,
        "reason": reason,
        "note": reason,
        "relevant": relevant,
        "hit_lines": hit_lines,
        "gate_stage": "l5_pass" if relevant else "l5_reject",
        "param_gate_shadow": bool(param_suspect),
        "prompt_version": config.prompt_version,
        "route": config.route,
    }


# ============================================================
# 4. L4 GPT 批量判定核心（强制 id 回显 + 截断自动二分拆批 + content_filter 降级）
# ============================================================
def _prepare_gpt_item(
    article: dict[str, Any],
    config: PolicyConfig,
    watchlist: dict[str, Any],
    *,
    precleaned_body: str | None = None,
    is_abstract_only: bool = False,
) -> tuple[dict[str, Any], str]:
    if precleaned_body is None:
        clean_body, _, is_abstract_only = strip_academic_paywall_and_refs(article.get("content") or "")
    else:
        clean_body = precleaned_body
    clean_sum = clean_text_boilerplate(article.get("summary") or "")
    content_thin = len(clean_body) < config.thin_content_chars

    if config.use_section_extract and len(clean_body) > config.max_content_chars:
        body_for_gpt, content_sectioned = extract_paper_sections(clean_body, config.max_content_chars)
    elif len(clean_body) > 8000:
        # 超长深度科技报道/科普特稿（如 Scientific American / IEEE Spectrum）：
        # 开头常为故事引入，技术细节与结论埋在后半段，取首 65% + 尾 35% 避免硬截断漏技术
        head_n = int(config.max_content_chars * 0.65)
        tail_n = max(1000, config.max_content_chars - head_n - 60)
        body_for_gpt = (
            clean_body[:head_n].strip()
            + "\n\n[...已省略中段背景叙述，保留后段技术与结论...]\n\n"
            + clean_body[-tail_n:].strip()
        )
        content_sectioned = True
    else:
        body_for_gpt = clean_body[: config.max_content_chars]
        content_sectioned = False

    item: dict[str, Any] = {
        "id": str(article["article_id"]),
        "website": (article.get("website") or "").strip(),
        "title": (article.get("title") or "").strip(),
        "summary": clean_sum[:800],
        "content": body_for_gpt,
        "content_thin": content_thin,
        "content_sectioned": content_sectioned,
    }
    if is_abstract_only:
        item["content_abstract_only"] = True
    if config.watchlist_inject_mode == "on_keyword_hit":
        hints = match_watchlist_hints(f"{item['title']} {body_for_gpt}", watchlist)
        if hints:
            item["kb_hints"] = hints[:4]
    return item, f"{item['title']} {clean_sum} {body_for_gpt}"


def _call_gpt_score_batch(
    prepared_items: list[dict[str, Any]],
    *,
    config: PolicyConfig,
    model: str | None = None,
    max_retries: int = 3,
) -> tuple[dict[str, dict[str, Any]], bool, dict[str, int]]:
    """
    底层单次批量调用。返回 (by_id_dict, truncated_or_incomplete, token_usage)。
    硬网络/认证失败抛 GptApiError；触发 content_filter 向上抛出让外层降级。
    """
    env_key = "PAPER_GPT_MODEL_FILTER" if config.route == "paper" else "INNOVATION_GPT_MODEL_FILTER"
    model_name = _gpt_model(env_key, default="gpt-5.4", override=model)

    is_reasoning = _is_reasoning_or_nextgen_model(model_name)
    is_single = len(prepared_items) == 1
    if is_single:
        user_payload = {
            "article": prepared_items[0],
            "instructions": (
                "请按 system 规则客观打分，严格按 E 节顺序只输出单个 JSON 对象："
                '{"id":"...","object_level":"...","scale_ok":true/false,"has_verifiable_param":true/false,'
                '"reason":"200字内中文要点","ecig_hnb":0-100,"beauty_device":0-100,"medical_atomization":0-100,"hit_direction":"..."}。'
                "不要输出任何多余文字。"
            ),
        }
        # 推理模型(gpt-5/6/o1/o3/terra)的 max_completion_tokens 包含内部思考 token，必须留足余量
        max_out = 3000 if is_reasoning else 600
    else:
        user_payload = {
            "count": len(prepared_items),
            "articles": prepared_items,
            "instructions": (
                "请对 articles 中每一条独立打分，严格原样回显每条的 id。\n"
                "只输出一个 JSON 对象：{\"results\": [ ...与 articles 等长... ]}，"
                "每项字段顺序严格为：id, object_level, scale_ok, has_verifiable_param, reason, "
                "ecig_hnb, beauty_device, medical_atomization, hit_direction。"
            ),
        }
        max_out = min(16000, max(6000, len(prepared_items) * 900 + 1200)) if is_reasoning else max(1600, len(prepared_items) * 320 + 400)

    messages = [
        {"role": "system", "content": config.system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]

    drop_temp = False
    last_err: Exception | None = None
    for attempt in range(max(1, int(max_retries))):
        try:
            if attempt:
                wait_s = min(10, 1.5 * (2**attempt)) + random.uniform(0, 0.5)
                print(f"      [L4 重试] 第 {attempt + 1}/{max_retries} 次尝试（等待 {wait_s:.1f}s）...", flush=True)
                time.sleep(wait_s)
            c = create_openai_client()
            t_kw = {} if drop_temp else temperature_kwargs(0.0, model=model_name)
            resp = c.chat.completions.create(
                model=model_name,
                messages=messages,
                **t_kw,
                **token_limit_kwargs(max_out, model=model_name),
                response_format={"type": "json_object"},
            )
            usage_obj = getattr(resp, "usage", None)
            usage = {
                "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
            }
            finish_reason = getattr(resp.choices[0], "finish_reason", None) or ""
            raw_text = (resp.choices[0].message.content or "").strip()
            data = json.loads(raw_text) if raw_text else {}

            if is_single:
                expected_id = prepared_items[0]["id"]
                if isinstance(data, dict) and "results" in data and isinstance(data["results"], list) and data["results"]:
                    data = data["results"][0]
                if not isinstance(data, dict):
                    return {}, True, usage
                return {expected_id: data}, (finish_reason == "length"), usage

            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                raise ValueError(f"unexpected batch json: {type(data)}")

            by_id: dict[str, dict[str, Any]] = {}
            expected_ids = [it["id"] for it in prepared_items]
            for r in results:
                if isinstance(r, dict) and r.get("id") is not None:
                    rid = str(r["id"]).strip()
                    if rid in expected_ids:
                        by_id[rid] = r

            # 兜底：若模型全量等长但漏写 id，仅在严格等长且未截断时按顺序映射
            if not by_id and len(results) == len(prepared_items) and finish_reason != "length":
                for it, r in zip(prepared_items, results):
                    if isinstance(r, dict):
                        by_id[it["id"]] = r

            incomplete = (finish_reason == "length") or (len(by_id) < len(prepared_items))
            return by_id, incomplete, usage
        except Exception as e:
            if _is_content_filter_error(e):
                raise
            if _is_temperature_error(e) and not drop_temp:
                drop_temp = True
                print("      [L4 自适应] 该模型不支持自定义 temperature，已自动省略并立即重试...", flush=True)
                continue
            print(f"      [L4 异常] 第 {attempt + 1} 次调用出错：{str(e)[:160]}", flush=True)
            last_err = e
            continue

    raise GptApiError(f"GPT 批量打分失败 | 模型={model_name} | {last_err}") from last_err


def score_batch_resilient(
    prepared_items: list[dict[str, Any]],
    *,
    config: PolicyConfig,
    model: str | None = None,
    max_retries: int = 3,
    mock_scorer: Callable[[dict[str, Any], PolicyConfig], dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
    """
    具备自动二分拆批与策略降级的稳健打分器：
    - 截断或缺失 id -> 自动二分拆批，绝不静默补 0；
    - 命中 content_filter -> 自动降级单条去掉正文仅留 title+summary 重评。
    """
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    if not prepared_items:
        return {}, total_usage

    if mock_scorer is not None:
        return {it["id"]: mock_scorer(it, config) for it in prepared_items}, total_usage

    try:
        by_id, incomplete, usage = _call_gpt_score_batch(
            prepared_items, config=config, model=model, max_retries=max_retries
        )
        total_usage["prompt_tokens"] += usage["prompt_tokens"]
        total_usage["completion_tokens"] += usage["completion_tokens"]
    except Exception as e:
        if _is_content_filter_error(e):
            if len(prepared_items) > 1:
                mid = len(prepared_items) // 2
                left, u1 = score_batch_resilient(prepared_items[:mid], config=config, model=model, max_retries=max_retries)
                right, u2 = score_batch_resilient(prepared_items[mid:], config=config, model=model, max_retries=max_retries)
                total_usage["prompt_tokens"] += u1["prompt_tokens"] + u2["prompt_tokens"]
                total_usage["completion_tokens"] += u1["completion_tokens"] + u2["completion_tokens"]
                return {**left, **right}, total_usage
            # 单条触发策略拦截：去正文仅留 title+summary 重试
            sanitized = dict(prepared_items[0])
            sanitized["content"] = ""
            sanitized["content_thin"] = True
            try:
                by_id, _, usage = _call_gpt_score_batch([sanitized], config=config, model=model, max_retries=2)
                total_usage["prompt_tokens"] += usage["prompt_tokens"]
                total_usage["completion_tokens"] += usage["completion_tokens"]
                return {sanitized["id"]: by_id.get(sanitized["id"])}, total_usage
            except Exception:
                return {sanitized["id"]: None}, total_usage
        raise

    missing = [it for it in prepared_items if it["id"] not in by_id]
    if incomplete and missing:
        if len(missing) < len(prepared_items):
            print(f"      [L4 补跑] 本批缺失 {len(missing)}/{len(prepared_items)} 条，自动补跑缺失项...", flush=True)
            sub_res, u_sub = score_batch_resilient(missing, config=config, model=model, max_retries=max_retries)
            total_usage["prompt_tokens"] += u_sub["prompt_tokens"]
            total_usage["completion_tokens"] += u_sub["completion_tokens"]
            return {**by_id, **sub_res}, total_usage
        if len(prepared_items) > 1:
            print(f"      [L4 拆批] 本批({len(prepared_items)}条)输出截断，自动二分拆批重试...", flush=True)
            mid = len(prepared_items) // 2
            left, u1 = score_batch_resilient(prepared_items[:mid], config=config, model=model, max_retries=max_retries)
            right, u2 = score_batch_resilient(prepared_items[mid:], config=config, model=model, max_retries=max_retries)
            total_usage["prompt_tokens"] += u1["prompt_tokens"] + u2["prompt_tokens"]
            total_usage["completion_tokens"] += u1["completion_tokens"] + u2["completion_tokens"]
            return {**left, **right}, total_usage

    out: dict[str, dict[str, Any] | None] = {}
    for it in prepared_items:
        out[it["id"]] = by_id.get(it["id"])
    return out, total_usage


# ============================================================
# 5. L6 动态预算批量标题翻译（仅翻译 relevant=True，不做全文翻译）
# ============================================================
def _is_already_chinese(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    cn = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    return cn >= max(4, int(len(s) * 0.25))


def translate_titles_batch(
    *,
    titles: list[str],
    model: str | None = None,
    max_retries: int = 3,
    chunk_size: int = 20,
) -> list[str]:
    """
    批量将英文标题翻译为简体中文（动态 max_tokens 预算，修复原 220 token 截断 Bug）。
    已为中文的标题原样跳过；失败或策略拦截时安全回退原文标题，不阻塞入库。
    """
    norm = [(t or "").strip() for t in (titles or [])]
    if not norm:
        return []

    out = list(norm)
    to_translate = [(i, t) for i, t in enumerate(norm) if not _is_already_chinese(t)]
    if not to_translate:
        return out

    model_name = _gpt_model("INNOVATION_GPT_MODEL_TRANSLATE", default="gpt-5.4", override=model)
    sys_prompt = (
        "你是专业科技情报编辑。任务：将英文标题准确、自然地翻译为简体中文。\n"
        "要求：保留品牌/缩写/化学式/单位（如 FDA、PMI、JUUL、HNB、MEMS、SiC-BN）；"
        "按输入 idx 原样返回 JSON：{\"results\": [{\"idx\": 0, \"title_cn\": \"...\"}]}，不输出多余文字。"
    )

    for start in range(0, len(to_translate), max(1, int(chunk_size))):
        chunk = to_translate[start : start + chunk_size]
        payload = {"items": [{"idx": idx, "title": t} for idx, t in chunk]}
        max_out = min(8000, max(1600, len(chunk) * 160 + 500)) if _is_reasoning_or_nextgen_model(model_name) else max(400, len(chunk) * 70 + 200)
        drop_temp = False
        for attempt in range(max(1, int(max_retries))):
            try:
                if attempt:
                    time.sleep(min(8, 1.2 * (2**attempt)) + random.uniform(0, 0.4))
                c = create_openai_client()
                t_kw = {} if drop_temp else temperature_kwargs(0.1, model=model_name)
                resp = c.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ],
                    **t_kw,
                    **token_limit_kwargs(max_out, model=model_name),
                    response_format={"type": "json_object"},
                )
                data = json.loads((resp.choices[0].message.content or "{}").strip() or "{}")
                for item in (data.get("results") or []):
                    if isinstance(item, dict) and "idx" in item and item.get("title_cn"):
                        idx = int(item["idx"])
                        if 0 <= idx < len(out):
                            out[idx] = str(item["title_cn"]).strip()
                break
            except Exception as e:
                if _is_content_filter_error(e):
                    break
                if _is_temperature_error(e) and not drop_temp:
                    drop_temp = True
                    continue
                continue
    return out


# ============================================================
# 6. 统一全链路主入口：L3 -> L4 -> L5 -> L6
# ============================================================
def run_filter_pipeline(
    articles: list[dict[str, Any]],
    *,
    default_config: PolicyConfig,
    auto_route_by_website: bool = True,
    history_articles: list[dict[str, Any]] | None = None,
    enable_cross_site_dedup: bool = True,
    cross_site_shadow: bool = False,
    embedding_mode: str = "auto",
    translate_titles: bool = True,
    model: str | None = None,
    watchlist: dict[str, Any] | None = None,
    mock_scorer: Callable[[dict[str, Any], PolicyConfig], dict[str, Any]] | None = None,
    skip_gpt: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    统一执行全链路过滤，返回与输入 articles 等长、顺序严格一致的结果列表 + 运行统计 summary。

    每个结果 dict 包含：
      article_id, route, relevant, hit_lines, gate_stage,
      ecig_hnb_score, beauty_device_score, medical_atomization_score,
      scale_ok, object_level, has_verifiable_param, hit_direction, reason, note,
      content_thin, content_sectioned, param_gate_shadow, prompt_version, title_cn
    """
    t0 = time.time()
    wl = watchlist if watchlist is not None else WATCHLIST
    n = len(articles)
    if n == 0:
        return [], {"total": 0, "elapsed_ms": 0}

    # 为每条输入分配稳定 article_id 并复制轻量工作副本
    work: list[dict[str, Any]] = []
    for idx, a in enumerate(articles):
        item = dict(a)
        aid = str(item.get("article_id") or item.get("id") or f"idx_{idx}")
        # 防止同批内 id 重复（如多表合并时均从 1 自增）
        item["_orig_idx"] = idx
        item["article_id"] = f"{idx}__{aid}"
        work.append(item)

    results_by_orig: dict[int, dict[str, Any]] = {}

    # --- L3.1 三级去重 ---
    print(f"      [L3.1] 正在执行去重（输入 {n} 条，跨站语义去重={'开启' if enable_cross_site_dedup else '关闭'}）...", flush=True)
    survivors, dup_map = deduplicate_articles(
        work,
        history_articles=history_articles,
        window_days=default_config.dedup_window_days,
        high_sim=default_config.cross_dedup_high_sim,
        gray_sim=default_config.cross_dedup_gray_sim,
        enable_cross_site=enable_cross_site_dedup,
        cross_site_shadow=cross_site_shadow,
        embedding_mode=embedding_mode,
        llm_verify_gray=(not skip_gpt and mock_scorer is None),
    )
    print(f"      [L3.1] 去重完成：保留 {len(survivors)} 条，去重拦截 {n - len(survivors)} 条", flush=True)

    for a in work:
        aid = a["article_id"]
        if aid in dup_map and not dup_map[aid]["shadow"]:
            info = dup_map[aid]
            results_by_orig[a["_orig_idx"]] = {
                "article_id": str(a.get("id") or a["_orig_idx"]),
                "route": resolve_route(a.get("website", ""), default_config.route, auto_route_by_website),
                "relevant": False,
                "hit_lines": [],
                "gate_stage": info["gate_stage"],
                "dup_of": info["dup_of"],
                "dup_sim": info["sim"],
                "ecig_hnb_score": 0,
                "beauty_device_score": 0,
                "medical_atomization_score": 0,
                "scale_ok": True,
                "object_level": "duplicate",
                "has_verifiable_param": False,
                "hit_direction": "",
                "reason": f"L3去重拦截({info['gate_stage']}, sim={info['sim']}, 保留={info['dup_of']})",
                "note": f"{info['gate_stage']}:{info['dup_of']}",
                "content_thin": False,
                "content_sectioned": False,
                "param_gate_shadow": False,
                "prompt_version": default_config.prompt_version,
                "title_cn": "",
            }

    # --- L3.2 空内容 & 强付费墙拦截（保留 <250 字短文） + L3.3 按真实体裁分组 ---
    grouped: dict[str, list[tuple[dict[str, Any], PolicyConfig, dict[str, Any], str]]] = {
        "innovation": [],
        "paper": [],
    }
    for a in survivors:
        route = resolve_route(a.get("website", ""), default_config.route, auto_route_by_website)
        cfg = PAPER_CONFIG if route == "paper" else INNOVATION_CONFIG
        # 若调用方显式传入自定义 default_config 且路由一致，优先用自定义配置（便于调阈值评测）
        if route == default_config.route:
            cfg = default_config

        clean_body, is_pw_stub, is_abs_only = strip_academic_paywall_and_refs(a.get("content") or "")
        if not clean_body:
            results_by_orig[a["_orig_idx"]] = {
                "article_id": str(a.get("id") or a["_orig_idx"]),
                "route": route,
                "relevant": False,
                "hit_lines": [],
                "gate_stage": "l3_empty",
                "ecig_hnb_score": 0,
                "beauty_device_score": 0,
                "medical_atomization_score": 0,
                "scale_ok": False,
                "object_level": "empty",
                "has_verifiable_param": False,
                "hit_direction": "",
                "reason": "L3拦截：正文为空",
                "note": "l3_empty",
                "content_thin": True,
                "content_sectioned": False,
                "param_gate_shadow": False,
                "prompt_version": cfg.prompt_version,
                "title_cn": "",
            }
            continue

        if is_pw_stub:
            results_by_orig[a["_orig_idx"]] = {
                "article_id": str(a.get("id") or a["_orig_idx"]),
                "route": route,
                "relevant": False,
                "hit_lines": [],
                "gate_stage": "l3_paywall",
                "ecig_hnb_score": 0,
                "beauty_device_score": 0,
                "medical_atomization_score": 0,
                "scale_ok": False,
                "object_level": "paywall",
                "has_verifiable_param": False,
                "hit_direction": "",
                "reason": "L3拦截：强付费墙订阅存根/导语残文，无实质正文",
                "note": "l3_paywall",
                "content_thin": True,
                "content_sectioned": False,
                "param_gate_shadow": False,
                "prompt_version": cfg.prompt_version,
                "title_cn": "",
            }
            continue

        prepared, src_text = _prepare_gpt_item(
            a, cfg, wl, precleaned_body=clean_body, is_abstract_only=is_abs_only
        )
        grouped[route].append((a, cfg, prepared, src_text))

    # --- L4 GPT 批量打分 + L5 程序复核 ---
    total_tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    for route, entries in grouped.items():
        if not entries:
            continue
        cfg = entries[0][1]
        if skip_gpt:
            for a, c_i, prep, src_text in entries:
                results_by_orig[a["_orig_idx"]] = {
                    "article_id": str(a.get("id") or a["_orig_idx"]),
                    "route": route,
                    "relevant": None,
                    "hit_lines": [],
                    "gate_stage": "l3_passed_dry_run",
                    "ecig_hnb_score": None,
                    "beauty_device_score": None,
                    "medical_atomization_score": None,
                    "scale_ok": None,
                    "object_level": None,
                    "has_verifiable_param": None,
                    "hit_direction": "",
                    "reason": "dry_run: 通过L3前置闸门，待送L4打分",
                    "note": "l3_passed_dry_run",
                    "content_thin": prep["content_thin"],
                    "content_sectioned": prep["content_sectioned"],
                    "param_gate_shadow": False,
                    "prompt_version": c_i.prompt_version,
                    "title_cn": "",
                }
            continue

        bs = max(1, int(cfg.batch_size))
        total_batches = (len(entries) + bs - 1) // bs
        env_key = "PAPER_GPT_MODEL_FILTER" if route == "paper" else "INNOVATION_GPT_MODEL_FILTER"
        active_model = _gpt_model(env_key, default="gpt-5.4", override=model)
        print(f"      [L4] 开始 {route} 批量打分：共 {len(entries)} 条，分 {total_batches} 批（每批 {bs} 条，模型={active_model}）", flush=True)
        for b_idx, start in enumerate(range(0, len(entries), bs), 1):
            chunk = entries[start : start + bs]
            prep_list = [x[2] for x in chunk]
            bt0 = time.time()
            print(f"      [L4] 批次 {b_idx}/{total_batches}（第 {start + 1}~{start + len(chunk)} 条）请求中...", end=" ", flush=True)
            raw_map, usage = score_batch_resilient(
                prep_list, config=cfg, model=model, mock_scorer=mock_scorer
            )
            total_tokens["prompt_tokens"] += usage["prompt_tokens"]
            total_tokens["completion_tokens"] += usage["completion_tokens"]

            batch_pass = 0
            for a, c_i, prep, src_text in chunk:
                raw_item = raw_map.get(prep["id"])
                res = apply_l5_gates(
                    raw_item, config=c_i, source_text=src_text, parse_error=(raw_item is None)
                )
                if res.get("relevant"):
                    batch_pass += 1
                res["article_id"] = str(a.get("id") or a["_orig_idx"])
                res["content_thin"] = prep["content_thin"]
                res["content_sectioned"] = prep["content_sectioned"]
                res["title_cn"] = ""
                if a["article_id"] in dup_map and dup_map[a["article_id"]]["shadow"]:
                    res["cross_dup_shadow"] = dup_map[a["article_id"]]
                results_by_orig[a["_orig_idx"]] = res
            print(f"完成（{time.time() - bt0:.1f}s | 本批通过 {batch_pass}/{len(chunk)} | tokens={usage['prompt_tokens']}+{usage['completion_tokens']}）", flush=True)

    ordered = [results_by_orig[i] for i in range(n)]

    # --- L6 仅对 relevant=True 翻译中文标题（不做全文翻译） ---
    if translate_titles and not skip_gpt and mock_scorer is None:
        rel_indices = [i for i, r in enumerate(ordered) if r.get("relevant") is True]
        if rel_indices:
            raw_titles = [(articles[i].get("title") or "").strip() for i in rel_indices]
            cn_titles = translate_titles_batch(titles=raw_titles)
            for idx_pos, t_cn in zip(rel_indices, cn_titles):
                ordered[idx_pos]["title_cn"] = t_cn

    stage_counts: dict[str, int] = {}
    for r in ordered:
        st = str(r.get("gate_stage") or "unknown")
        stage_counts[st] = stage_counts.get(st, 0) + 1

    summary = {
        "total": n,
        "relevant_count": sum(1 for r in ordered if r.get("relevant") is True),
        "gate_stage_counts": stage_counts,
        "token_usage": total_tokens,
        "elapsed_ms": int((time.time() - t0) * 1000),
    }
    return ordered, summary

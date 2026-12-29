"""
创新资讯·源表全量去重（在 filter/clean 之前先跑一遍）—— 不调用 GPT，零 token 消耗

用途：
    在打分/翻译之前，先对源表 aiot_spider_innovation 做一次去重。
    每个重复组只保留一条【代表】，其余重复项直接写入 middle 表：
        relevant = 0, is_duplicate = 1, dup_of = 代表url
    —— 不送 GPT。这样 innovation_clean.py 之后只会拉到代表去打分，省 token。

工作流：
    1) python innovation_dedup.py     # 默认 dry-run，只报告分组、不写库
    2) 确认无误后 INNOVATION_DEDUP_DRY_RUN=0 再跑 -> 真正把重复项写入 middle
    3) python innovation_clean.py     # 只处理代表（重复项已在 middle，不再拉取）

去重方式（纯本地，无 GPT）：
    title+summary 做 TF-IDF(1-2gram) 余弦相似度 + 最近邻 + 并查集聚类，>=阈值判为同组。
    代表默认取 content 最长者（信息最全）。

跨天增量：
    设 INNOVATION_DEDUP_ANCHOR_DAYS=N（>0）时，会把最近 N 天 middle 里的代表(is_duplicate=0)
    作为“锚点”一起参与聚类——新数据若与几天前已处理的代表重复，也能被标记为 duplicate。
    锚点本身不会被重复写入。默认 0（只在当批待处理数据内部去重）。

环境变量（可选）：
- INNOVATION_DEDUP_THRESHOLD   相似度阈值，默认 0.85（0.9≈近乎相同，0.8≈同一报道改写）
- INNOVATION_DEDUP_SCOPE       global 跨站点(默认) | site 仅同站内
- INNOVATION_DEDUP_REP         content 正文最长(默认) | earliest publish_time 最早
- INNOVATION_DEDUP_ANCHOR_DAYS 跨天锚点天数，默认 0（关闭）
- INNOVATION_DEDUP_FETCH_LIMIT 每站点单次拉取上限，默认 100000
- INNOVATION_DEDUP_DRY_RUN     1 只报告(默认) | 0 真正写库
- INNOVATION_DEDUP_LOG         日志路径（默认项目根 logs/YYYY-MM-DD.log）
"""

from __future__ import annotations

import logging
import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = _SCRIPT_DIR
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# 让 `spider/innovation_spider/` 在 sys.path，以便 `from common.env import ...`
_INNOVATION_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", "..", "spider", "innovation_spider"))
if os.path.isdir(_INNOVATION_DIR) and _INNOVATION_DIR not in sys.path:
    sys.path.insert(0, _INNOVATION_DIR)

try:
    try:
        from common.env import load_env_file  # 项目内：innovation/common/env.py
    except Exception:
        from env_loader import load_env_file  # 旧服务器顶层 env_loader.py
except Exception:  # 无 env_loader 时的极简回退（测试用；整合进爬虫项目后自动改用项目内的 env_loader，不必删）
    def load_env_file(*_a, **_k):
        import os as _os
        for _d in (_os.path.dirname(_os.path.abspath(__file__)), _os.getcwd()):
            _p = _os.path.join(_d, ".env")
            if _os.path.isfile(_p):
                with open(_p, encoding="utf-8") as _f:
                    for _ln in _f:
                        _ln = _ln.strip()
                        if _ln and not _ln.startswith("#") and "=" in _ln:
                            _key, _val = _ln.split("=", 1)
                            _os.environ.setdefault(_key.strip(), _val.strip().strip('"').strip("'"))
                break

load_env_file()

import innovation_mysql_middle as db

WEBSITE_KEYS = [
    "arstechnica", "engadget", "scienceorg", "techcrunch", "technode", "theverge", "2firsts",
]

_LOG = logging.getLogger("innovation_dedup")

# 日志写到项目根 logs/YYYY-MM-DD.log；可用环境变量 INNOVATION_DEDUP_LOG 覆盖


def _setup_logger() -> str:
    root = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", ".."))
    pipeline_dir = os.path.join(root, "pipeline")
    if pipeline_dir not in sys.path:
        sys.path.insert(0, pipeline_dir)
    import daily_log

    log_path = (os.environ.get("INNOVATION_DEDUP_LOG") or "").strip()
    if not log_path:
        log_path = daily_log.daily_log_path(root)
    return daily_log.attach_file_logger(_LOG, log_path, "innovation_dedup_v1")


def _fingerprint(row: dict) -> str:
    t = str(row.get("title") or "")
    s = str(row.get("summary") or "")
    return (t + " " + s).strip().lower()


def _title_tokens(row: dict) -> set[str]:
    """提取标题中的词 token（小写、去标点、去停用词）。"""
    import re as _re
    raw = _re.sub(r"[^a-z0-9\s]", " ", str(row.get("title") or "").lower())
    stops = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "at", "by", "with", "is", "are", "was", "were", "be", "been", "have", "has", "had", "not", "no", "new", "s", "t", "just", "now", "out", "up", "how", "what", "why", "when", "who", "this", "that", "these", "those", "it", "its", "his", "her", "their", "our", "your", "my", "me", "we", "they", "he", "she", "you", "i"}
    return {w for w in raw.split() if w not in stops and len(w) >= 2}


def _title_similarity(a: set[str], b: set[str]) -> float:
    """Jaccard 相似度。"""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _cluster(rows: list[dict], threshold: float) -> list[list[int]]:
    """按 title+summary 的 TF-IDF 余弦相似度聚类，返回簇列表（每簇是 rows 下标列表）。
    仅非空指纹参与聚类；空指纹各自单独成簇。
    标题词交集太少（<0.35）的邻居不 union，避免跨主题串联。"""
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.neighbors import NearestNeighbors

    n = len(rows)
    parent = list(range(n))
    title_tokens = [_title_tokens(r) for r in rows]

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    docs = [_fingerprint(r) for r in rows]
    valid = [i for i, d in enumerate(docs) if d.strip()]
    if len(valid) >= 2:
        sub_docs = [docs[i] for i in valid]
        vec = TfidfVectorizer(max_features=20000, ngram_range=(1, 2), min_df=1)
        try:
            X = vec.fit_transform(sub_docs)
            k = min(20, len(valid))
            nn = NearestNeighbors(n_neighbors=k, metric="cosine").fit(X)
            dist, idx = nn.kneighbors(X)
            sims = 1 - dist
            for a in range(len(valid)):
                for col in range(1, k):
                    j = int(idx[a, col])
                    if sims[a, col] >= threshold and _title_similarity(title_tokens[valid[a]], title_tokens[valid[j]]) >= 0.35:
                        union(valid[a], valid[j])
        except ValueError:
            pass

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _pick_representative(rows: list[dict], members: list[int], rep_mode: str) -> int:
    """选代表：优先已有锚点(_anchor=True)；否则 content 最长 / publish_time 最早。"""
    anchors = [i for i in members if rows[i].get("_anchor")]
    pool = anchors if anchors else members
    if rep_mode == "earliest":
        return min(pool, key=lambda i: str(rows[i].get("publish_time") or rows[i].get("publish_date") or "~"))
    return max(pool, key=lambda i: len(str(rows[i].get("content") or "")))


def _fetch_all_pending(fetch_limit: int) -> list[dict]:
    all_rows: list[dict] = []
    for website in WEBSITE_KEYS:
        rows = db.fetch_pending_source_rows(website, limit=fetch_limit) or []
        for r in rows:
            r.setdefault("website", website)
            r["_anchor"] = False
        _LOG.info("拉取待处理: website=%s 条数=%d", website, len(rows))
        all_rows.extend(rows)
    return all_rows


def _dedup(rows: list[dict], *, threshold: float, scope: str, rep_mode: str) -> list[tuple[dict, str]]:
    """聚类并返回需标记为重复的 (row, rep_url) 列表。锚点行(_anchor)永不被标记为重复。"""
    if scope == "site":
        buckets: dict[str, list[int]] = {}
        for i, r in enumerate(rows):
            buckets.setdefault(str(r.get("website") or ""), []).append(i)
        clusters: list[list[int]] = []
        for _, idxs in buckets.items():
            sub_rows = [rows[i] for i in idxs]
            for cl in _cluster(sub_rows, threshold):
                clusters.append([idxs[j] for j in cl])
    else:
        clusters = _cluster(rows, threshold)

    dup_pairs: list[tuple[dict, str]] = []
    for members in clusters:
        if len(members) <= 1:
            continue
        rep = _pick_representative(rows, members, rep_mode)
        rep_url = str(rows[rep].get("detail_url") or "")[:512]
        for i in members:
            if i == rep or rows[i].get("_anchor"):
                continue  # 代表、锚点都不标记
            dup_pairs.append((rows[i], rep_url))
            print(f"  重复 -> 代表 | {str(rows[i].get('title') or '')[:38]}  ==>  {str(rows[rep].get('title') or '')[:38]}")
            _LOG.info("重复标记: dup_url=%s rep_url=%s", rows[i].get("detail_url"), rep_url)
    return dup_pairs


def run() -> int:
    log_path = _setup_logger()
    threshold = float(os.environ.get("INNOVATION_DEDUP_THRESHOLD", "0.85"))
    scope = (os.environ.get("INNOVATION_DEDUP_SCOPE", "site") or "site").strip().lower()
    rep_mode = (os.environ.get("INNOVATION_DEDUP_REP", "content") or "content").strip().lower()
    anchor_env = (os.environ.get("INNOVATION_DEDUP_ANCHOR_DAYS", "0") or "0").strip().lower()
    fetch_limit = int(os.environ.get("INNOVATION_DEDUP_FETCH_LIMIT", "100000"))
    dry_run = (os.environ.get("INNOVATION_DEDUP_DRY_RUN", "1").strip().lower()
               not in ("0", "false", "off", "no"))

    print("== 创新资讯·源表全量去重（不调用 GPT）==")
    print(f"阈值={threshold} | 范围={scope} | 代表={rep_mode} | 增量锚点={anchor_env} | fetch_limit={fetch_limit}")
    print(f"模式={'DRY-RUN 只报告不写库' if dry_run else '写库：重复项 relevant=0/is_duplicate=1 写入 middle'}")
    print(f"日志: {log_path}")
    if dry_run:
        print("  提示：确认分组无误后设 INNOVATION_DEDUP_DRY_RUN=0 再跑一次才会真正写库。")
    _LOG.info("去重启动 threshold=%s scope=%s rep=%s anchor=%s dry_run=%s",
              threshold, scope, rep_mode, anchor_env, dry_run)

    try:
        rows = _fetch_all_pending(fetch_limit)
        if anchor_env in ("0", "off", "no", "false", ""):
            anchors = []                        # 关闭：仅当批数据内部去重
        elif anchor_env in ("all", "-1"):
            anchors = db.fetch_middle_reps(0)   # 全部已有代表：增量数据对全量查重
        else:
            anchors = db.fetch_middle_reps(int(anchor_env))  # 仅近 N 天代表
    except Exception as e:
        _LOG.error("拉取数据失败: %s", e, exc_info=True)
        print(f"[错误] 拉取数据失败：{e}")
        return 1

    for a in anchors:
        a["_anchor"] = True
    pool = rows + list(anchors)
    print(f"\n拉取待处理 {len(rows)} 条" + (f" + 锚点 {len(anchors)} 条（已有代表，用于跨批/跨天查重）" if anchors else "") + "，开始聚类...")
    if not rows:
        print("没有待处理数据。")
        return 0

    dup_pairs = _dedup(pool, threshold=threshold, scope=scope, rep_mode=rep_mode)
    dup_count = len(dup_pairs)
    kept = len(rows) - dup_count

    if not dry_run and dup_pairs:
        try:
            written = db.mark_duplicate_rows(dup_pairs)
            _LOG.info("重复项写入 middle: %d 条", written)
        except Exception as e:
            _LOG.error("写入重复标记失败: %s", e, exc_info=True)
            print(f"[错误] 写入重复标记失败：{e}")
            return 1

    print(f"\n去重完成 | 拉取待处理 {len(rows)} 条 | 判定重复 {dup_count} 条 | 保留代表(待 clean/GPT) {kept} 条")
    _LOG.info("去重汇总 | 拉取待处理=%d 锚点=%d 判定重复=%d 保留代表(待GPT)=%d", len(rows), len(anchors), dup_count, kept)
    if dry_run:
        print("（DRY-RUN：未写库。设 INNOVATION_DEDUP_DRY_RUN=0 后重跑以真正标记。）")
    else:
        print("重复项已写入 middle（relevant=0/is_duplicate=1）；接着运行 python innovation_clean.py。")
    _LOG.info("去重结束 pending=%d dup=%d kept=%d dry_run=%s", len(rows), dup_count, kept, dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())

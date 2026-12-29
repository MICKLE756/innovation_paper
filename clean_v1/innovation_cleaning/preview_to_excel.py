"""
preview_to_excel.py —— 试打分预览（不写库，直接导出 Excel）

从源表各站点取尚未进 middle 的前 N 条，走与 innovation_clean 相同的 v2 资讯规则，导出 Excel。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_CLEAN_V1 = os.path.abspath(os.path.join(_ROOT, ".."))
if _CLEAN_V1 not in sys.path:
    sys.path.insert(0, _CLEAN_V1)
_INNOVATION_DIR = os.path.abspath(os.path.join(_ROOT, "..", "..", "spider", "innovation_spider"))
if os.path.isdir(_INNOVATION_DIR) and _INNOVATION_DIR not in sys.path:
    sys.path.insert(0, _INNOVATION_DIR)

try:
    try:
        from common.env import load_env_file
    except Exception:
        from env_loader import load_env_file
except Exception:
    def load_env_file(*_a, **_k):
        for _d in (_ROOT, os.getcwd()):
            _p = os.path.join(_d, ".env")
            if os.path.isfile(_p):
                with open(_p, encoding="utf-8") as _f:
                    for _ln in _f:
                        _ln = _ln.strip()
                        if _ln and not _ln.startswith("#") and "=" in _ln:
                            _k, _v = _ln.split("=", 1)
                            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
                break

load_env_file()

import pandas as pd

import innovation_mysql_middle as db
import v2_score
from innovation_clean import WEBSITE_KEYS


def run(per_site: int = 20) -> int:
    print(f"== 试打分预览（不写库，v2 资讯规则）== 每站点前 {per_site} 条\n")
    rows: list[dict] = []
    for site in WEBSITE_KEYS:
        got = db.fetch_pending_source_rows(site, limit=per_site) or []
        for item in got:
            item.setdefault("website", site)
        rows.extend(got)
        print(f"  取样 {site}: {len(got)} 条")
    if not rows:
        print("没取到数据（可能都已进 middle）。")
        return 0
    print(f"共取样 {len(rows)} 条\n")

    judged = v2_score.score_rows(rows, "innovation")
    out_records = []
    for row, res in zip(rows, judged):
        out_records.append({
            "website": row.get("website"),
            "title": row.get("title"),
            "title_cn": res.get("title_cn") or "",
            "relevant": 1 if res.get("relevant") else 0,
            "ecig_hnb_score": res.get("ecig_hnb_score"),
            "beauty_device_score": res.get("beauty_device_score"),
            "medical_atomization_score": res.get("medical_atomization_score"),
            "gate_stage": res.get("gate_stage") or "",
            "note": res.get("note") or "",
            "detail_url": row.get("detail_url"),
            "summary": row.get("summary"),
        })

    df = pd.DataFrame(out_records)
    df["_max"] = df[["ecig_hnb_score", "beauty_device_score", "medical_atomization_score"]].apply(
        lambda s: max([v for v in s if isinstance(v, (int, float))] or [0]), axis=1)
    df = df.sort_values(["relevant", "_max"], ascending=[False, False]).drop(columns=["_max"])
    out_path = os.path.join(_ROOT, f"preview_score_v1_{datetime.now():%Y%m%d_%H%M}.xlsx")
    df.to_excel(out_path, index=False)
    n_rel = int((df["relevant"] == 1).sum())
    print(f"\n[完成] 共 {len(df)} 条，其中判定相关(relevant=1) {n_rel} 条")
    print(f"已导出：{out_path}")
    return 0


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    raise SystemExit(run(n))

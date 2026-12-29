#!/usr/bin/env bash
# ============================================================
# 创新资讯 innovation 每日一键流程：先全量去重(不花 GPT)，再对新代表打分入库
#   1) innovation_dedup.py   —— 纯本地查重，重复项 relevant=0/is_duplicate=1 写 middle
#   2) innovation_clean.py   —— 只处理新代表：reference过滤→三领域打分→翻译→写 middle
# 任一步失败(含 GPT 失败中止)即停止，不继续。
#
# 用法：
#   ./run_daily.sh
# 首次建表（只需一次）：
#   python -c "import innovation_mysql_middle as m; m.ensure_middle_table()"
# ============================================================

set -euo pipefail

cd "$(dirname "$0")"

# 用系统 python3；如有虚拟环境，改成你的解释器路径
PY="${PYTHON:-python3}"

TS="$(date '+%Y-%m-%d %H:%M:%S')"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
LOG_DIR="${INNOVATION_LOG_DIR:-$ROOT/logs}"
mkdir -p "$LOG_DIR"
RUN_LOG="${LOG_DIR}/$(date '+%Y-%m-%d').log"
export INNOVATION_DEDUP_LOG="$RUN_LOG"
export INNOVATION_CLEAN_LOG="$RUN_LOG"

echo "==================== [$TS] 每日流程开始 ====================" | tee -a "$RUN_LOG"

# ---------- 可调参数（也可在外部 export 覆盖）----------
export INNOVATION_DEDUP_DRY_RUN="${INNOVATION_DEDUP_DRY_RUN:-0}"        # 0=真正写库；首次可先设 1 只看分组
export INNOVATION_DEDUP_ANCHOR_DAYS="${INNOVATION_DEDUP_ANCHOR_DAYS:-all}"  # all=对全量历史代表查重（增量场景）
export INNOVATION_DEDUP_THRESHOLD="${INNOVATION_DEDUP_THRESHOLD:-0.85}"
export INNOVATION_TRANSLATE_CONTENT="${INNOVATION_TRANSLATE_CONTENT:-0}" # 1=同时翻译正文 content_cn
# export INNOVATION_CLEAN_MAX_TOTAL="30"   # 首次小批量验证可打开

echo "[$(date '+%H:%M:%S')] 步骤 1/2：去重 (dedup)" | tee -a "$RUN_LOG"
if ! "$PY" innovation_dedup.py; then
    echo "[错误] 去重步骤失败，已停止，未进行打分。" | tee -a "$RUN_LOG"
    exit 1
fi

echo "[$(date '+%H:%M:%S')] 步骤 2/2：打分入库 (clean)" | tee -a "$RUN_LOG"
if ! "$PY" innovation_clean.py; then
    echo "[错误] 打分步骤失败（可能是 GPT 调用失败被中止），已停止。修复后重跑本脚本即可续跑。" | tee -a "$RUN_LOG"
    exit 1
fi

echo "==================== [$(date '+%Y-%m-%d %H:%M:%S')] 每日流程完成 ====================" | tee -a "$RUN_LOG"

#!/bin/bash
# Science.org 定时任务：先按当天规则准备 Cookie，再后台采集。
# 配了 SCIENCEORG_EMAIL / SCIENCEORG_PASSWORD 时走浏览器登录；否则才用 FlareSolverr。
# crontab 示例（root）:
#   0 22 * * * /home/appusr/smoore/information/scienceorg/scienceorg_cron.sh
#
# 前提：FlareSolverr 容器常开，例如
#   docker start flaresolverr
# 父目录需有 common/（资讯公共包，含 rows.py）

set -u

DIR="/home/appusr/smoore/information/scienceorg"
PY="/root/anaconda3/envs/spider/bin/python3"
LOG="${DIR}/spider_cron.log"
REFRESH_LOG="${DIR}/refresh_cookie.log"

export SCIENCEORG_FLARESOLVERR_URL="${SCIENCEORG_FLARESOLVERR_URL:-http://127.0.0.1:8191}"
export SCIENCEORG_COOKIE_FILE="${SCIENCEORG_COOKIE_FILE:-${DIR}/scienceorg_cookies.txt}"
export SCIENCEORG_LIST_MODE="${SCIENCEORG_LIST_MODE:-html}"
# 不写 MySQL 时取消下一行注释
# export INNOVATION_MYSQL_DISABLE=1

cd "${DIR}" || exit 1

_ts() { date '+%F %T'; }

echo "[$(_ts)] scienceorg cron 开始（详情见日志文件）"
echo "  refresh 日志: ${REFRESH_LOG}"
echo "  采集日志:     ${LOG}"

echo "[$(_ts)] === scienceorg cron start ===" >> "${REFRESH_LOG}"
echo "[$(_ts)] 刷新 Cookie（约 1～3 分钟，请稍候）…"
if "${PY}" refresh_scienceorg_cookie_daily.py 2>&1 | tee -a "${REFRESH_LOG}"; then
  echo "[$(_ts)] refresh OK" | tee -a "${REFRESH_LOG}"
else
  echo "[$(_ts)] refresh FAILED，将尝试用已有 Cookie 采集" | tee -a "${REFRESH_LOG}"
fi

echo "[$(_ts)] START scienceorg_v2.py（后台 nohup）" | tee -a "${LOG}"
nohup "${PY}" scienceorg_v2.py >> "${LOG}" 2>&1 &
_spid=$!
echo "[$(_ts)] scienceorg_v2 已启动 pid=${_spid}" | tee -a "${LOG}"
echo "查看进度: tail -f ${LOG}"

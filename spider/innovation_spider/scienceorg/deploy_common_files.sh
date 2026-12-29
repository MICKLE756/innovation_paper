#!/bin/bash
# 在本机（有完整 innovation 仓库）执行，将公共模块 scp 到 Linux 服务器。
# 用法:
#   export DEPLOY_HOST=root@U-TECH-AIGC-APP206
#   export DEPLOY_DIR=/home/appusr/smoore/information
#   bash deploy_common_files.sh

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PARENT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOST="${DEPLOY_HOST:?请设置 DEPLOY_HOST，如 root@U-TECH-AIGC-APP206}"
REMOTE="${DEPLOY_DIR:-/home/appusr/smoore/information}"

echo "源目录: $PARENT"
echo "目标: $HOST:$REMOTE/"
# 资讯公共包（common/ 整个目录）+ .env 加载器在包内，无其他顶层依赖
if [ -d "$PARENT/common" ]; then
  scp -r "$PARENT/common" "$HOST:$REMOTE/"
  echo "  已上传 common/"
else
  echo "  跳过（不存在）: common/"
fi
echo "完成。请在服务器执行:"
echo "  cd $REMOTE/scienceorg && python verify_scienceorg_deploy.py"

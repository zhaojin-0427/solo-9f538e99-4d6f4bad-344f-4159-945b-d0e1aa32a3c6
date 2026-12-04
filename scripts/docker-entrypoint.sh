#!/bin/sh
# Docker 容器入口：确保数据目录存在、幂等灌入演示戏档，然后执行 CMD（uvicorn）。
set -e

mkdir -p /app/data

# 首次启动或新卷时写入演示数据；脚本按编号 upsert 且保留已有定音。
python -m app.seed

exec "$@"

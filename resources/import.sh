#!/usr/bin/env bash
# 把 resources/ 里的示例曲目导入到 atlas/（运行数据目录）。
# 只覆盖同名文件，不删除任何已有数据。
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p atlas/images atlas/out123 atlas/edits atlas/renders

cp resources/images/*.png atlas/images/
cp resources/123/*.123    atlas/edits/
if ls resources/123/*.inst >/dev/null 2>&1; then
  cp resources/123/*.inst atlas/edits/
fi
# 渲染产物必须最后拷：服务用「musicxml 是否比 123 新」判断能否直接用缓存，
# 顺序反了会导致每首都要重渲染一次（需要 Docker）。
cp resources/renders/* atlas/renders/

n=$(ls resources/images/*.png | wc -l | tr -d ' ')
echo "已导入 ${n} 首曲目到 atlas/，启动服务： python3 app/server.py  →  http://127.0.0.1:5050"

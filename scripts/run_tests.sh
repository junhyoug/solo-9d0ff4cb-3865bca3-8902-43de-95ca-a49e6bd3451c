#!/usr/bin/env bash
# 运行全部单元测试（含与 1ms 参考实现的随机等价性、Flask API 用例）。
# 依赖：pip install -r requirements.txt
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON_BIN="${PYTHON:-python3}"
echo "使用解释器：$($PYTHON_BIN --version 2>&1)"
exec "$PYTHON_BIN" -m unittest discover -s tests -v

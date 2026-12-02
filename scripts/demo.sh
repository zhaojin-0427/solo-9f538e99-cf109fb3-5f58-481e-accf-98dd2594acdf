#!/usr/bin/env bash
# 演示脚本：领针 → 完工 → 再领 → 断线 → 待核 → 核针 → 续绣
# 用法：先启动服务（docker compose up 或 uvicorn app.main:app），再执行 bash scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "1. 建绣框并录入色段（红1000 / 金800 / 蓝500，按缝制顺序）"
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' -d '{
  "name": "牡丹图",
  "segments": [
    {"color": "红", "stitch_count": 1000},
    {"color": "金", "stitch_count": 800},
    {"color": "蓝", "stitch_count": 500}
  ]}'
echo

step "2. 机台 M-01 领针（上限 1500，跨红/金色段）"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0001", "max_stitches": 1500, "machine_id": "M-01"}'
echo

step "3. 同一请求号重发 → 返回原批"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0001", "max_stitches": 1500, "machine_id": "M-01"}'
echo

step "4. 第一批完工回报（针位推进到 1500；重复回报不再推进）"
curl -s -X POST "$BASE/batches/1/complete"; echo
curl -s -X POST "$BASE/batches/1/complete"; echo

step "5. 领第二批（1501-2300），随后报断线 → 批次作废、停发、列出待核范围"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0002", "max_stitches": 1000, "machine_id": "M-01"}'
echo
curl -s -X POST "$BASE/batches/2/break"; echo

step "6. 停发验证：新领针被拒；作废批的完工回报、领针重发均被拒"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0003", "max_stitches": 500, "machine_id": "M-01"}'; echo
curl -s -X POST "$BASE/batches/2/complete"; echo
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0002", "max_stitches": 1000, "machine_id": "M-01"}'; echo

step "7. 工人按故障批号核针：最后绣好的是第 1800 针"
curl -s -X POST "$BASE/batches/2/verify" -H 'Content-Type: application/json' \
  -d '{"confirmed_stitch": 1800}'
echo

step "8. 续绣：从后一针（1801）开始领新批"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0004", "max_stitches": 500, "machine_id": "M-01"}'
echo

step "9. 查询绣框当前状态"
curl -s "$BASE/frames/1"; echo

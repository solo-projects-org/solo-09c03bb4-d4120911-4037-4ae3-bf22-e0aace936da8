#!/usr/bin/env bash
# 联运交接单整批入仓 API —— 可运行样例
#
# 前置：服务已启动（docker compose up -d 或本地 uvicorn），且本机有 curl/jq。
# 用法：BASE_URL=http://127.0.0.1:8000 ./examples/api_demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
API="$BASE_URL/api/v1"

say() { printf '\n==== %s ====\n' "$1"; }
post() { curl -sS -X POST "$@"; }
put()  { curl -sS -X PUT "$@"; }
get()  { curl -sS "$@"; }
show() { jq .; }

say "0. 健康检查"
get "$API/health" | show

say "1. 班次 S1 报送暂存批 B1（发侧 H1/H2）"
put "$API/staging/batches/B1" -H 'Content-Type: application/json' -d '{
  "batch_no": "B1", "shift_no": "S1",
  "documents": [
    {"handover_no": "H1", "direction": "SEND", "piece_count": 10},
    {"handover_no": "H2", "direction": "SEND", "piece_count": 5}
  ]
}' | show

say "2. 报送暂存批 B2（收侧 H1 对上，H2 件数不符）"
put "$API/staging/batches/B2" -H 'Content-Type: application/json' -d '{
  "batch_no": "B2", "shift_no": "S1",
  "documents": [
    {"handover_no": "H1", "direction": "RECV", "piece_count": 10},
    {"handover_no": "H2", "direction": "RECV", "piece_count": 8}
  ]
}' | show

say "3. 数据员查 B1 的最小批次组（H2 件数不符，列出交接号，继续暂存）"
get "$API/staging/batches/B1/group" | show

say "4. 同方向同交接号重复报送 -> 409 拒收"
put "$API/staging/batches/BX" -H 'Content-Type: application/json' -d '{
  "batch_no": "BX", "shift_no": "S1",
  "documents": [{"handover_no": "H1", "direction": "SEND", "piece_count": 10}]
}' | show

say "5. B2 整份换报修正 H2 件数（version 自增为 2）"
put "$API/staging/batches/B2" -H 'Content-Type: application/json' -d '{
  "batch_no": "B2", "shift_no": "S1",
  "documents": [
    {"handover_no": "H1", "direction": "RECV", "piece_count": 10},
    {"handover_no": "H2", "direction": "RECV", "piece_count": 5}
  ]
}' | show

say "6. 重新查询最小批次组 -> 核对通过"
get "$API/staging/batches/B1/group" | show

say "7. 创建核对单（固化批次版本快照）"
CHECK_NO=$(post "$API/checks" -H 'Content-Type: application/json' \
  -d '{"root_batch_no": "B1"}' | jq -r '.check_no')
echo "check_no=$CHECK_NO"
get "$API/checks/$CHECK_NO" | show

say "8. 模拟写入失败 -> 整组回滚仍留暂存（专用测试头）"
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -H 'X-Simulate-Write-Failure: 1' \
  -d "{\"check_no\": \"$CHECK_NO\", \"idempotency_key\": \"demo-key-1\"}" | show
echo "-- 暂存批仍在："
get "$API/staging/batches" | show

say "9. 正式确认整组入仓"
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$CHECK_NO\", \"idempotency_key\": \"demo-key-1\"}" | show

say "10. 重传同一请求 -> 返回原入仓结果，replayed=true"
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$CHECK_NO\", \"idempotency_key\": \"demo-key-1\"}" | show

say "11. 下游按交接号 H1 查已入仓收发单及来源批次"
get "$API/handovers/H1" | show

say "12. 已入仓的同方向同号再次报送 -> 409（WAREHOUSED 冲突）"
put "$API/staging/batches/BY" -H 'Content-Type: application/json' -d '{
  "batch_no": "BY", "shift_no": "S2",
  "documents": [{"handover_no": "H1", "direction": "SEND", "piece_count": 10}]
}' | show

say "13. 批次换报触发重核（新一批演示）"
put "$API/staging/batches/C1" -H 'Content-Type: application/json' -d '{
  "batch_no": "C1", "shift_no": "S2",
  "documents": [{"handover_no": "H5", "direction": "SEND", "piece_count": 3}]
}' | show
put "$API/staging/batches/C2" -H 'Content-Type: application/json' -d '{
  "batch_no": "C2", "shift_no": "S2",
  "documents": [{"handover_no": "H5", "direction": "RECV", "piece_count": 3}]
}' | show
CHK2=$(post "$API/checks" -H 'Content-Type: application/json' \
  -d '{"root_batch_no": "C1"}' | jq -r '.check_no')
put "$API/staging/batches/C2" -H 'Content-Type: application/json' -d '{
  "batch_no": "C2", "shift_no": "S2",
  "documents": [{"handover_no": "H5", "direction": "RECV", "piece_count": 9}]
}' > /dev/null
echo "-- 用旧核对单确认 -> 409 RECHECK_REQUIRED："
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$CHK2\", \"idempotency_key\": \"demo-key-2\"}" | show

say "演示完成。交互文档：$BASE_URL/docs"

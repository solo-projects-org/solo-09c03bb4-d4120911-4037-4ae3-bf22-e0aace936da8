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

# ============================================================
# 撤回：按入仓号把整组原单退回暂存，供承运人换报
# ============================================================
TAG="$(date +%s)-$RANDOM"
WB1="WD-B1-$TAG"; WB2="WD-B2-$TAG"; WH="WD-H-$TAG"
WKEY="wd-confirm-$TAG"

say "14. 撤回场景：报送独立一组 $WB1/$WB2（交接号 $WH）并整组入仓"
put "$API/staging/batches/$WB1" -H 'Content-Type: application/json' -d "{
  \"batch_no\": \"$WB1\", \"shift_no\": \"S1\",
  \"documents\": [{\"handover_no\": \"$WH\", \"direction\": \"SEND\", \"piece_count\": 12}]
}" | jq -c '{batch_no, version, replaced}'
put "$API/staging/batches/$WB2" -H 'Content-Type: application/json' -d "{
  \"batch_no\": \"$WB2\", \"shift_no\": \"S1\",
  \"documents\": [{\"handover_no\": \"$WH\", \"direction\": \"RECV\", \"piece_count\": 12}]
}" | jq -c '{batch_no, version, replaced}'
WCHK=$(post "$API/checks" -H 'Content-Type: application/json' \
  -d "{\"root_batch_no\": \"$WB1\"}" | jq -r '.check_no')
WENTRY=$(post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$WCHK\", \"idempotency_key\": \"$WKEY\"}")
echo "$WENTRY" | show
ENTRY_NO=$(echo "$WENTRY" | jq -r '.entry_no')
echo "入仓号 entry_no=$ENTRY_NO（数字 entry_id=$(echo "$WENTRY" | jq -r '.entry_id')）"

say "15. 撤回前下游按交接号 $WH 查询 -> 两侧有效单据"
get "$API/handovers/$WH" | show

say "16. 映射校验：只给 $WB1 的映射（缺漏 $WB2）-> 422 整组拒绝，原数据照常供数"
post "$API/entries/$ENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [{\"source_batch_no\": \"$WB1\", \"target_batch_no\": \"$WB1\", \"shift_no\": \"S9\"}]
}" | show

say "17. 映射校验：目标批号被暂存批占用 -> 409 TARGET_BATCH_OCCUPIED"
put "$API/staging/batches/OCC-$TAG" -H 'Content-Type: application/json' -d "{
  \"batch_no\": \"OCC-$TAG\", \"shift_no\": \"S2\",
  \"documents\": [{\"handover_no\": \"OCC-H-$TAG\", \"direction\": \"SEND\", \"piece_count\": 1}]
}" > /dev/null
post "$API/entries/$ENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$WB1\", \"target_batch_no\": \"OCC-$TAG\", \"shift_no\": \"S9\"},
    {\"source_batch_no\": \"$WB2\", \"target_batch_no\": \"$WB2\", \"shift_no\": \"S9\"}
  ]
}" | show

say "18. 正式撤回：为每个来源批指定目标批号（沿用空闲原批号）与新班次 S9"
WRESP=$(post "$API/entries/$ENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$WB1\", \"target_batch_no\": \"$WB1\", \"shift_no\": \"S9\"},
    {\"source_batch_no\": \"$WB2\", \"target_batch_no\": \"$WB2\", \"shift_no\": \"S9\"}
  ]
}")
echo "$WRESP" | show
WD_NO=$(echo "$WRESP" | jq -r '.withdraw_no')
echo "撤回单号 withdraw_no=$WD_NO"

say "19. 撤回生效：交接号查询 -> 404（退出现行查询）；原批号暂存批恢复且班次为 S9"
get "$API/handovers/$WH" | show
get "$API/staging/batches/$WB1" | show

say "20. 撤回前的旧核对单 $WCHK 即使沿用原批号也不能确认恢复批 -> 409 CHECK_INVALIDATED"
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$WCHK\", \"idempotency_key\": \"wd-old-check-$TAG\"}" | show

say "21. 恢复批照原流程重新核对并再次入仓（新核对单 + 新幂等键）"
WCHK2=$(post "$API/checks" -H 'Content-Type: application/json' \
  -d "{\"root_batch_no\": \"$WB1\"}" | jq -r '.check_no')
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$WCHK2\", \"idempotency_key\": \"wd-redo-$TAG\"}" | show

say "22. 重传原确认请求（$WKEY）-> 返回原入仓号 $ENTRY_NO 与原单据，并标明 withdrawn=true"
post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$WCHK\", \"idempotency_key\": \"$WKEY\"}" | show

say "23. 按原映射重传撤回请求 -> 返回原退回结果（replayed=true）"
post "$API/entries/$ENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$WB1\", \"target_batch_no\": \"$WB1\", \"shift_no\": \"S9\"},
    {\"source_batch_no\": \"$WB2\", \"target_batch_no\": \"$WB2\", \"shift_no\": \"S9\"}
  ]
}" | jq '{result, withdraw_no, entry_no, replayed, replay_count, restored_batches}'

say "24. 换映射重传撤回 -> 409 WITHDRAW_MAPPING_CONFLICT"
post "$API/entries/$ENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$WB1\", \"target_batch_no\": \"NEW-$WB1\", \"shift_no\": \"S10\"},
    {\"source_batch_no\": \"$WB2\", \"target_batch_no\": \"NEW-$WB2\", \"shift_no\": \"S10\"}
  ]
}" | show

say "25. 撤回写入失败回滚演示（独立一组，专用测试头）：原数据照常供数、暂存不增"
FB1="WF-B1-$TAG"; FB2="WF-B2-$TAG"; FH="WF-H-$TAG"
put "$API/staging/batches/$FB1" -H 'Content-Type: application/json' -d "{
  \"batch_no\": \"$FB1\", \"shift_no\": \"S1\",
  \"documents\": [{\"handover_no\": \"$FH\", \"direction\": \"SEND\", \"piece_count\": 4}]
}" > /dev/null
put "$API/staging/batches/$FB2" -H 'Content-Type: application/json' -d "{
  \"batch_no\": \"$FB2\", \"shift_no\": \"S1\",
  \"documents\": [{\"handover_no\": \"$FH\", \"direction\": \"RECV\", \"piece_count\": 4}]
}" > /dev/null
FCHK=$(post "$API/checks" -H 'Content-Type: application/json' \
  -d "{\"root_batch_no\": \"$FB1\"}" | jq -r '.check_no')
FENTRY=$(post "$API/entries/confirm" -H 'Content-Type: application/json' \
  -d "{\"check_no\": \"$FCHK\", \"idempotency_key\": \"wf-confirm-$TAG\"}")
FENTRY_NO=$(echo "$FENTRY" | jq -r '.entry_no')
post "$API/entries/$FENTRY_NO/withdraw" -H 'Content-Type: application/json' \
  -H 'X-Simulate-Write-Failure: 1' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$FB1\", \"target_batch_no\": \"$FB1\", \"shift_no\": \"S9\"},
    {\"source_batch_no\": \"$FB2\", \"target_batch_no\": \"$FB2\", \"shift_no\": \"S9\"}
  ]
}" | show
echo "-- 失败后原交接号仍可查询："
get "$API/handovers/$FH" | jq '{handover_no, doc_count: (.documents|length)}'
echo "-- 失败后暂存批列表不含 WF-* 恢复批："
get "$API/staging/batches" | jq -r '.batches[].batch_no' | grep "WF-B" && exit 1 || echo "（无 WF-B* 暂存批，符合预期）"
echo "-- 去掉模拟头后撤回成功："
post "$API/entries/$FENTRY_NO/withdraw" -H 'Content-Type: application/json' -d "{
  \"mappings\": [
    {\"source_batch_no\": \"$FB1\", \"target_batch_no\": \"$FB1\", \"shift_no\": \"S9\"},
    {\"source_batch_no\": \"$FB2\", \"target_batch_no\": \"$FB2\", \"shift_no\": \"S9\"}
  ]
}" | jq '{result, withdraw_no, replayed, restored_batches}'

say "演示完成。交互文档：$BASE_URL/docs（撤回接口见“撤回”分组）"

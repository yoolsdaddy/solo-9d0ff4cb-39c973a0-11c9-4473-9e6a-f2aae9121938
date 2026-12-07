#!/usr/bin/env bash
# 双工位 CI 打包值守台 —— 命令行演示剧本（与网页「一键演练」同一条业务路径）。
# 用法：
#   1) docker compose up --build        # 或本地：flask --app app.server run --port 8000
#   2) bash scripts/demo.sh             # 默认 http://127.0.0.1:8000
#   BASE=http://host:8000 bash scripts/demo.sh
#
# 脚本只做接口编排与关键状态打印；请同时打开网页观察工位卡片 / 表格 / 事件流水。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
CURL="curl -fsS --retry 0"
PY="${PYTHON:-python3}"

say() { printf '\n\033[1;36m==== %s ====\033[0m\n' "$*"; }
post() { # path json
  $CURL -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"
}
get() { $CURL "$BASE$1"; }
# 轮询 /api/state，直到 python 表达式为真（表达式中 s 为快照 dict）
wait_state() {
  local expr="$1"
  local timeout_sec="${2:-30}"
  local deadline=$((SECONDS + timeout_sec))
  while (( SECONDS < deadline )); do
    get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); sys.exit(0 if ($expr) else 1)" \
      && return 0
    sleep 0.5
  done
  echo "等待超时: $expr" >&2; return 1
}

say "0. 健康检查与首页"
get /api/health; echo

say "场景一：坏样例 -> 失败结果保留 -> A 同工位自检通过 -> 继续接单"
post /api/stations/A/fault '{"enabled":false}' >/dev/null
post /api/stations/A/mode '{"mode":"fast"}' >/dev/null
# 若 A 正处于隔离/待检，先重置恢复
if get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); sys.exit(0 if next(x for x in s['stations'] if x['id']=='A')['status']=='ready' else 1)"; then
  echo "A 已就绪"
else
  post /api/stations/A/reset '{}' >/dev/null
  wait_state "next(x for x in s['stations'] if x['id']=='A')['status']=='ready'"
fi
T1=$(post /api/tasks '{"sample":"fail","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
echo "提交失败样例任务 $T1"
wait_state "next(t for t in s['tasks'] if t['id']=='$T1')['status']=='failed'"
wait_state "any(c['triggered_task']=='$T1' and c['state']=='finished' and c['result']=='pass' for c in s['checks'])"
echo "坏样例失败已保留，联动自检通过，A 保持接单"
T1B=$(post /api/tasks '{"sample":"ok","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
wait_state "next(t for t in s['tasks'] if t['id']=='$T1B')['status']=='succeeded'"
echo "正常样例 $T1B 在 A 成功"

say "场景二：A 写盘故障 -> 自检失败隔离 -> B 照常接单 -> 修复重置恢复"
post /api/stations/A/fault '{"enabled":true}' >/dev/null
T2=$(post /api/tasks '{"sample":"ok","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
echo "用正常样例 $T2 核实故障工位 A"
wait_state "next(t for t in s['tasks'] if t['id']=='$T2')['status']=='failed'"
wait_state "any(c['triggered_task']=='$T2' and c['result']=='fail' for c in s['checks'])"
wait_state "next(x for x in s['stations'] if x['id']=='A')['status']=='isolated'"
echo "A 已隔离"
TB=$(post /api/tasks '{"sample":"ok","target":"B"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
wait_state "next(t for t in s['tasks'] if t['id']=='$TB')['status']=='succeeded'"
echo "B 任务 $TB 成功，另一工位照常接单"
TP=$(post /api/tasks '{"sample":"ok","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
sleep 1
echo "隔离期间指定 A 的任务 $TP 状态："
get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); t=next(t for t in s['tasks'] if t['id']=='$TP'); print(' ', t['status'], '-', t.get('dispatch_note'))"
post /api/stations/A/fault '{"enabled":false}' >/dev/null
R=$(post /api/stations/A/reset '{}')
echo "关闭故障并重置 A: $R"
wait_state "next(x for x in s['stations'] if x['id']=='A')['status']=='ready'"
wait_state "next(t for t in s['tasks'] if t['id']=='$TP')['status']=='succeeded'"
echo "A 新自检通过并恢复，待派任务 $TP 已在 A 执行成功"

say "场景三：重置前慢自检迟回，结论按代次作废"
post /api/stations/A/mode '{"mode":"slow"}' >/dev/null
post /api/stations/A/fault '{"enabled":true}' >/dev/null
T3=$(post /api/tasks '{"sample":"ok","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
wait_state "next(t for t in s['tasks'] if t['id']=='$T3')['status']=='failed'"
OLD=$(get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); print(next(t for t in s['tasks'] if t['id']=='$T3')['trigger_check_id'])")
wait_state "next(c for c in s['checks'] if c['id']=='$OLD')['state']=='running'"
echo "旧慢自检 $OLD 在途（compose 默认慢自检 8s），2s 后重置……"
sleep 2
post /api/stations/A/reset '{}' >/dev/null
post /api/stations/A/fault '{"enabled":false}' >/dev/null
post /api/stations/A/mode '{"mode":"fast"}' >/dev/null
echo "已重置 A（代次+1）、关故障、切快检；等待旧自检迟回与新自检……"
wait_state "next(c for c in s['checks'] if c['id']=='$OLD')['stale'] is True" 40
wait_state "next(x for x in s['stations'] if x['id']=='A')['status']=='ready'" 40
echo "旧自检 $OLD 被标记 stale 忽略；A 由重置新自检恢复 ready"

say "场景四：双工位留包互备 + 故障留待补备 + 恢复后从原包补备"
post /api/stations/A/fault '{"enabled":false}' >/dev/null
post /api/stations/B/fault '{"enabled":false}' >/dev/null
post /api/stations/A/mode '{"mode":"fast"}' >/dev/null
post /api/stations/B/mode '{"mode":"fast"}' >/dev/null
for SID in A B; do
  if get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); sys.exit(0 if next(x for x in s['stations'] if x['id']=='$SID')['status']=='ready' else 1)"; then
    echo "$SID 已就绪"
  else
    post "/api/stations/$SID/reset" '{}' >/dev/null
    wait_state "next(x for x in s['stations'] if x['id']=='$SID')['status']=='ready'"
    echo "$SID 已重置恢复"
  fi
done

T4A=$(post /api/tasks '{"sample":"ok","target":"A","dual_keep":true}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
echo "留包任务 $T4A：A 出包后自动复制到 B"
wait_state "next(t for t in s['tasks'] if t['id']=='$T4A')['status']=='succeeded'"
wait_state "next(b for b in s['backups'] if b['task_id']=='$T4A')['state']=='verified'"
BK4A=$(get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); b=next(b for b in s['backups'] if b['task_id']=='$T4A'); print(b['id'])")
echo "$BK4A 双备完成："
get /api/state | "$PY" -c "
import sys,json
s=json.load(sys.stdin); b=next(b for b in s['backups'] if b['id']=='$BK4A')
print('  ', b['origin_name'], '->', b['target_name'], b['state_label'], 'sha_match=', b['sha_match'], b['size_bytes'], 'B')
print('   副本路径:', b['replica_path'])"

T4B=$(post /api/tasks '{"sample":"ok","target":"B","dual_keep":true}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
T4C=$(post /api/tasks '{"sample":"ok","target":"A","dual_keep":true}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
echo "并行提交双向互备任务 $T4B(B->A) / $T4C(A->B)"
wait_state "all(next(t for t in s['tasks'] if t['id']==x)['status']=='succeeded' for x in ('$T4B','$T4C'))"
wait_state "all(next(b for b in s['backups'] if b['task_id']==x)['state']=='verified' for x in ('$T4B','$T4C'))"
echo "两工位同时出包双向互备均字节一致"

post /api/stations/B/fault '{"enabled":true}' >/dev/null
T4D=$(post /api/tasks '{"sample":"ok","target":"A","dual_keep":true}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
echo "开启 B 故障后提交留包任务 $T4D（首包在 A，副本目标 B）"
wait_state "next(t for t in s['tasks'] if t['id']=='$T4D')['status']=='succeeded'"
wait_state "next(x for x in s['stations'] if x['id']=='B')['status']=='isolated'"
wait_state "next(b for b in s['backups'] if b['task_id']=='$T4D')['state']=='waiting'"
BK4D=$(get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); print(next(b for b in s['backups'] if b['task_id']=='$T4D')['id'])")
echo "$BK4D 副本失败联动 B 自检并隔离，留包待补原因："
get /api/state | "$PY" -c "import sys,json; s=json.load(sys.stdin); b=next(b for b in s['backups'] if b['id']=='$BK4D'); print('  ', b['pending_reason'])"

T4E=$(post /api/tasks '{"sample":"ok","target":"A"}' | "$PY" -c "import sys,json; print(json.load(sys.stdin)['task']['id'])")
wait_state "next(t for t in s['tasks'] if t['id']=='$T4E')['status']=='succeeded'"
echo "B 不可用期间原工位 A 普通任务 $T4E 照常成功"

CODE409=$(curl -sS -o /tmp/ci-bk4d-409.json -w '%{http_code}' -X POST "$BASE/api/backups/$BK4D/replica" -H 'Content-Type: application/json' -d '{}')
echo "恢复前补备被拒 HTTP $CODE409：$(cat /tmp/ci-bk4d-409.json)"
rm -f /tmp/ci-bk4d-409.json

post /api/stations/B/fault '{"enabled":false}' >/dev/null
post /api/stations/B/reset '{}' >/dev/null
echo "已关闭 B 故障并重置，等待新自检通过……"
wait_state "next(x for x in s['stations'] if x['id']=='B')['status']=='ready'" 40
wait_state "next(b for b in s['backups'] if b['id']=='$BK4D')['can_supplement'] is True" 10
post "/api/backups/$BK4D/replica" '{}' >/dev/null
echo "值班员对 $BK4D 从原包补备（不重跑构建）"
wait_state "next(b for b in s['backups'] if b['id']=='$BK4D')['state']=='verified'" 30
get /api/state | "$PY" -c "
import sys,json
s=json.load(sys.stdin); b=next(b for b in s['backups'] if b['id']=='$BK4D')
print('  补备完成:', b['state_label'], 'attempts=', b['attempts'], 'sha_match=', b['sha_match'], b['size_bytes'], 'B')
print('  副本路径:', b['replica_path'])"

say "完成。当前工位快照："
get /api/state | "$PY" -c "
import sys,json
s=json.load(sys.stdin)
for x in s['stations']:
    print(f\"  {x['name']}: {x['status_label']} epoch=#{x['epoch']} fault={x['disk_fault']} slot_busy={x['slot_busy']} q={x['queue_depth']} stats={x['stats']}\")
print('  留包:', {b['id']: (b['state_label'], b['origin_station_id']+'->'+b['target_station_id'], b['sha_match']) for b in s['backups'][-6:]})
print('  计数:', s['counts'])
"
echo
echo "打开网页查看待派任务 / 自检记录 / 实际派单 / 事件流水：$BASE/"

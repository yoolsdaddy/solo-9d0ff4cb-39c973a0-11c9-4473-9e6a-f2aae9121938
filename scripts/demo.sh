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

say "完成。当前工位快照："
get /api/state | "$PY" -c "
import sys,json
s=json.load(sys.stdin)
for x in s['stations']:
    print(f\"  {x['name']}: {x['status_label']} epoch=#{x['epoch']} fault={x['disk_fault']} slot_busy={x['slot_busy']} q={x['queue_depth']} stats={x['stats']}\")
print('  计数:', s['counts'])
"
echo
echo "打开网页查看待派任务 / 自检记录 / 实际派单 / 事件流水：$BASE/"

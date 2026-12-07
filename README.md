# 双工位 CI 打包值守台（Flask + 本地子进程 + Docker Compose）

CI 打包报错后，值班员需要用**同一工位的正常样例**核实工位是否故障。本项目把这一值班流程做成一个双工位网页：

- 两个工位 **A / B**，各自维护**一个执行名额**；打包、自检与**留包副本复制**都启动**本地子进程**，在该名额内串行执行。
- 可提交**正常打包样例**或**会失败的打包样例**，并可模拟**工位写盘失败**与**慢自检**。
- 提交打包时可勾选**「双工位留包」**：本次服务运行内构建仍按原规则派单，**出包成功后**再把原包复制到另一工位；副本写盘受**目标工位故障开关**控制，并与目标工位的打包、自检**共用执行名额**。引擎独立重读两份实际文件、**逐字节核对一致**才报「双备完成」，网页显示副本路径、哈希与待补原因。
- 目标工位隔离时留包**留待补备**；副本写盘失败则**联动目标工位自检**；首包与构建成功结果始终保留。目标恢复接单且**故障后的有效自检通过**后，值班员可在「双备留包」页签点**「从原包补备」**（或调接口）直接复用原包，**无需重跑构建**。两工位同时出包也能双向互备；目标不可用期间原工位照常接单。
- 普通任务失败 → 自动安排**同工位自检**：
  - 自检通过 → **保留本次构建的失败结果**，工位继续接单；
  - 自检失败 → **隔离该工位**，另一工位照常接单。
- 被隔离工位需**重置**并通过**重置后发起的新自检**才恢复派单。
- 每次重置提升工位**派单代次（epoch）**；**重置前发起、重置后才迟回的自检**即使结论为失败，也按代次作废（标记 `stale`），**不能改变派单资格**。
- 网页可重置工位，并查看**待派任务、构建任务、双备留包、自检记录、实际派单流水、事件流水**与子进程完整日志；页面内置**四个**一键演练剧本（含「双工位留包互备与故障补备」），也可全部手动点击。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在仓库根目录
docker compose up --build
# 浏览器打开
http://localhost:8000
```

- 镜像基于 `python:3.12-slim`，启动命令为单 worker 的 gunicorn（`-w 1 --threads 16`）：引擎的两个工位消费线程、派单器都在该进程内，单 worker 保证内存状态唯一。
- 工位“磁盘”产物与每个子进程的完整日志通过 bind mount 落到宿主机 `./runtime/`（已被 `.gitignore` 忽略），可直接查看：
  - `runtime/stations/A/disk/packages/T-xxxx.pkg.tar.gz`：成功打包产物；
  - `runtime/stations/<A|B>/logs/J-xxxx.log`：每个打包/自检子进程的完整输出。
- 健康检查：`GET /api/health`（容器 HEALTHCHECK 亦使用该接口）。
- 默认演示节奏（可用 compose 环境变量调整）：快自检 ≈ 1.2s，慢自检 ≈ 8s（足够在网页上观察“自检在途 → 重置 → 旧结论迟回”的竞态窗口）。

停止：

```bash
docker compose down
```

## 2. 本地运行（无 Docker 时）

需要 Python 3.11+（仅应用依赖 Flask / gunicorn；子进程脚本只用标准库）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
# 可选：缩短自检时长便于自测
export CI_CHECK_FAST_SECONDS=0.25 CI_CHECK_SLOW_SECONDS=1.2 CI_BUILD_STEP_DELAY=0.02
python -m flask --app app.server run --host 0.0.0.0 --port 8000
# 或与容器一致的 WSGI 入口：
gunicorn -w 1 --threads 16 -b 0.0.0.0:8000 app.server:app
```

> 本仓库的开发自测是在一个无 Docker 守护进程的沙箱中完成的：Flask/gunicorn 安装在 `/tmp` 虚拟环境，服务以 gunicorn 实际启动并完成了全部 HTTP 端到端核验（见第 7 节）。

## 3. 网页演示剧本

打开 `http://localhost:8000`，页面顶部有四张剧本卡片和「一键演练」按钮（前端按同一套 HTTP 接口自动编排，可随时人工接管）。也可以纯手动操作：

### 场景一：坏样例 ≠ 工位故障（验证“失败结果保留、工位继续接单”）

1. 工位 A 卡片确认状态为「接单中」、写盘故障开关关闭、自检档位「快自检」。
2. 全局表单选择「会失败的打包样例」、目标「工位 A」→ 提交（或点 A 卡片上的「提交失败样例」）。
3. 观察：构建任务 `T-…` 状态变为**失败（结果保留）**，退出码 `3`（样例清单缺 `entrypoint`）；系统自动生成同工位自检 `C-…`。
4. 自检写探针通过（退出码 0）→ 事件提示“工位正常；触发它的构建失败结果予以保留，工位继续接单”，A 仍为绿色「接单中」。
5. 再点 A 的「提交正常样例」→ 打包成功，产物落盘。**这就是值班员用同一工位正常样例核实工位无故障的闭环。**

### 场景二：写盘故障 → 自检失败隔离 → B 照常接单 → 修复重置恢复

1. 在 A 卡片打开「写盘故障注入」开关（事件流水记录操作）。
2. 点 A 的「提交正常样例」：打包子进程把最终写入重定向到内核设备 `/dev/full`，收到真实 `OSError [Errno 28]`，退出码 `2`。
3. 联动自检（慢/快均可）的磁盘写探针同样写 `/dev/full` 失败，退出码 `2` → A 状态变红色「已隔离」，排队中的打包任务自动**退回待派**。
4. 提交任务时目标选「自动派单」或「工位 B」：B 正常占用名额、打包成功；派单表可见实际派往 B 的记录。
5. 隔离期间再向 A 提交任务：任务停留在「待派任务」表并注明原因；可用「改派 B」立即转派。此时对 A 点「发起自检」会返回 `409`（必须走重置）。
6. **修复**：关闭 A 的写盘故障开关；点「重置工位」（确认对话框）→ A 变琥珀色「重置待检」，代次 `#n → #n+1`，自动发起重置新自检。
7. 新自检写探针通过 → A 恢复绿色「接单中」；此前滞留、目标为 A 的待派任务会被派单器自动派出并成功。

### 场景三：重置前自检迟回竞态（核心一致性）

1. A 卡片把自检档位切到「慢自检」（默认约 8s），打开「写盘故障注入」。
2. 向 A 提交正常样例 → 构建快速失败 → 旧自检 `C-old`（代次 `#1`）启动，子进程先休眠再做写探针。
3. 在旧自检仍在运行时（约 1–2s 内）点「重置工位」：代次升至 `#2`，状态「重置待检」，重置新自检 `C-new` 因**唯一名额被旧自检占用**而在队列中等待。
4. 随即关闭写盘故障、把档位切回「快自检」（新自检在名额释放后才启动，会读到新配置）。
5. 旧自检迟回：它启动时故障已注入，真实结论是**失败（exit=2）**；但完成时发现 `epoch(旧) ≠ epoch(当前)`，记录被打上紫色「迟回忽略 / stale」标记，事件流水写明“旧结论已作废，不改变派单资格”，**A 不会被它隔离**。
6. 旧自检释放名额后，`C-new` 以无故障 + 快检执行并通过 → A 恢复「接单中」。自检表中可对照两条记录的代次与 stale 列。

### 场景四：双工位留包互备与故障补备（本次新增）

**A. 互备（正常路径，自动完成）**

1. 全局表单勾选「**双工位留包**」（或点场景四一键演练），样例选「正常打包样例」、目标「工位 A」→ 提交。派单规则不变：任务仍派给 A，A 的打包子进程成功写出首包 `runtime/stations/A/disk/packages/T-….pkg.tar.gz`。
2. 出包成功后引擎登记一条留包 `BK-….`，并把一个 `copy` 作业排入**目标工位 B** 的 FIFO 队列——它与 B 的打包/自检共用 B 的唯一执行名额，命令行为 `replica_copy.py --source <A 原包> --dest <B 副本路径>`。
3. 复制子进程先落临时文件再 `os.replace` 原子落盘；**引擎在作业结束后独立重读源/副本两份实际文件计算 SHA-256 与大小**，一致才把留包置为「双备完成」。「双备留包」页签显示 `BK` 号、`A → B`、状态徽章、**副本完整路径与原包路径**、`sha256` 前缀、字节数与「✓ 两份文件字节一致」。
4. 并行提交 `→A` 与 `→B` 两个留包任务可验证**两工位同时出包、双向互备**：A 的副本进 B 队列、B 的副本进 A 队列，各自与本工位作业串行。

**B. 故障补备（目标不可用 / 副本写失败）**

1. 在 B 卡片打开「写盘故障注入」，再向 A 提交勾选留包的正常任务：A 首包照常成功（任务保持「成功」、产物不动）；发往 B 的副本复制在子进程内把写入重定向到 `/dev/full`，真实 `ENOSPC`、退出码 `2`。
2. 引擎把留包置为「待补备」并**联动 B 的自检**（原因 `replica_copy_failed:<BK>`）；该自检写探针同样失败 → B 被隔离。留包行的「待补原因」列展示完整因果（副本失败原因 + 目标已隔离 + 修复/重置/补备指引），目标状态列显示「已隔离」，补备按钮在门槛未满足时**禁用**（直接调接口也返回 `409`）。
3. B 隔离期间向 A 提交普通任务：A 照常派单、打包成功（原工位不受目标故障影响）。
4. **补备闭环**：关闭 B 的故障开关 → 点 B 卡片「重置工位」→ 重置后新自检（当代次、非 stale）通过、B 恢复「接单中」，引擎记录 `last_valid_check_at`；此时留包的 `can_supplement=true`，切到「双备留包」页签，该行「**从原包补备**」按钮变为绿色可点。
5. 点击按钮（或 `POST /api/backups/<BK>/replica`）：引擎**不重跑构建**，直接用 A 的原包再做一次副本复制（`attempts` 从 1 → 2）；成功后引擎再次逐字节核对，行状态变「双备完成」、哈希一致，副本路径不变。已完成的留包再调补备返回 `409`。
6. 另一条阻塞路径：若留包登记时目标**已经隔离**（例如 B 早前因别的故障被隔离），首次复制根本不入队，留包直接「留待补备」（`copy_job_id` 为空）；隔离/重置发生时仍在目标队列里排队的 `copy` 作业会被撤回并标记 `cancelled`，对应留包同样回到待补。

> 页面底部六个标签页：**待派任务**（可改派）、**构建任务**（含结论/退出码/日志/双备标记与留包跳转）、**双备留包**（副本路径、字节核对、待补原因、从原包补备、复制日志）、**自检记录**（代次、结论、stale、PID、日志）、**实际派单**（派单号/方式/依据）、**事件流水**（全部裁决动作）。每张工位卡片还显示名额占用（作业号/PID/已运行时长，留包副本作业显示为「留包副本 J-…」）、队列芯片、含「留包副本成功/失败」的统计计数与最近自检。

## 4. 架构与关键机制

```
浏览器 index.html + app.js（1s 轮询 /api/state，无构建步骤、无外部 CDN）
        │  JSON
Flask app/server.py（路由 + 页面；create_app(manager) 便于测试注入）
        │
app/engine.py  StationManager（单进程内）
  ├─ Dispatcher 线程：0.4s 扫描 pending 任务，按“指定目标可派则派 / 自动选负载最低 ready 工位”
  ├─ Station A / Station B
  │    ├─ JobQueue（FIFO + Condition）+ 唯一消费线程 = 一个执行名额
  │    ├─ status: ready | rechecking | isolated
  │    ├─ epoch（派单代次，重置 +1）
  │    ├─ disk_fault / check_mode 运行时开关
  │    ├─ last_valid_check_at（最近当代次通过自检时刻，补备门槛）
  │    └─ current_job（占用中的作业，含子进程 PID）
  └─ 记录：Task / Check / Backup / Dispatch / Event / Job（内存，线程安全 RLock）
        │  subprocess.Popen([sys.executable, "-I", worker.py, ...])
        ├─ app/workers/package_build.py   打包样例（0 成功 / 3 样例坏 / 2 写盘失败）
        ├─ app/workers/station_check.py   工位自检（0 通过 / 2 失败；--duration 慢自检；--disk-fault 注入）
        └─ app/workers/replica_copy.py    留包副本复制（0 成功且脚本侧哈希一致 / 2 写盘或校验失败；
                                          --disk-fault 写 /dev/full；临时文件 + os.replace 原子落盘）
```

关键规则的落点：

- **共用工位名额**：打包与自检都是 `Job`，进同一个 `JobQueue`，由该工位唯一消费线程串行 `Popen.communicate`；快照中的 `slot_busy/current_job/queue` 即名额视图。测试用两个并发任务断言执行区间不重叠。**留包副本复制同样是 `kind="copy"` 的 `Job`**，排入**目标工位**队列，因此与目标工位的打包/自检严格串行，且 `job.fault` 在子进程启动前按目标工位 `disk_fault` 解析。
- **双工位留包状态机**：勾选 `dual_keep` 的任务仅在构建 `code==0` 出包后登记 `Backup(BK-…)`（`waiting → queued → running → verified`）。调度时目标非 `ready`（隔离/重置待检）则不入队、置 `waiting` 并写 `pending_reason`（留待补备）；复制结束由引擎独立 `sha256_file` 重读源与副本，**哈希与字节数都一致**才 `verified`（前端只认快照里的 `sha_match`）。复制失败/校验不符 → 回到 `waiting`、记录 `last_error/pending_reason`，并在目标工位入队 `reason=replica_copy_failed:<BK>` 的联动自检；隔离/重置撤回队列中的 `copy` 作业并把留包置回待补。
- **补备门槛（服务端强校验）**：`POST /api/backups/<BK>/replica` 要求留包未完成/无在途作业、目标 `status==ready`、且 `Station.last_valid_check_at`（最近一条当代次非 stale 通过自检的完成时刻）不早于 `bk.blocked_at`（最近受阻时刻）——即“目标恢复接单且故障后的有效自检通过”。满足后 `attempts+=1` 重新入队复制，**复用 `source_path` 原包、不重跑构建**；不满足一律 `409` 并返回可操作的中文原因。
- **失败联动**：构建子进程非 0 结束且非超时，任务落定后在**同一工位**入队一条 `check`（原因 `build_failed:<task>`），其 `epoch` 取当前代次。
- **裁决**：自检完成时在锁内比较 `check.epoch == station.epoch`：
  - 不一致 → `stale=True`，只记事件，**不触碰 status**；
  - 一致且通过 → `ready`（若是重置后自检则触发恢复事件；若是联动自检则保留构建失败结论并继续接单）；
  - 一致且失败 → `isolated`，并把该工位队列中**仍排队的打包作业撤回全局待派**（正在运行的作业不在队列中，不受影响）。
- **重置语义**：`epoch += 1`、`status=rechecking`、统计重置次数、撤回排队构建、入队 `reason=reset` 的新自检；**不杀旧子进程、不自动清故障开关**——“修复”由值班员关闭故障注入完成，新自检在子进程启动前解析当前开关/档位，因此竞态窗口内的配置切换对排队新检生效、对已启动旧检无效（其命令行与故障状态在启动时固定）。
- **故障模拟是真实子进程写失败**：`--disk-fault` 时打包的最终落盘与自检写探针都写 `/dev/full`，由内核返回真实 `ENOSPC`（打包脚本也保留暂存 tar 与步骤日志）；坏样例则由脚本自身的清单校验返回退出码 3，二者在引擎中按退出码区分。
- **可观测**：每个子进程完整 stdout/stderr 写入 `runtime/stations/<sid>/logs/<job-id>.log`，页面日志弹窗与 `/api/logs/...` 读取；`/api/state` 一次返回工位、任务、自检、派单、事件全量快照。

## 5. HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 值守台网页 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 全量快照（stations/tasks/checks/**backups**/dispatches/events/counts） |
| POST | `/api/tasks` | 提交任务 `{"sample":"ok"\|"fail","target":"auto\|A\|B","dual_keep":bool}` → 201；`dual_keep=true` 时出包后自动跨工位留包 |
| POST | `/api/stations/<sid>/fault` | 写盘故障开关 `{"enabled":bool}`（同时作用于该工位的打包/自检/副本复制） |
| POST | `/api/stations/<sid>/mode` | 自检档位 `{"mode":"fast\|slow"}` |
| POST | `/api/stations/<sid>/reset` | 重置工位（代次+1、撤回排队打包与留包副本、发起新自检）→ 202 |
| POST | `/api/stations/<sid>/check` | 手动自检；隔离中/重置待检时返回 409 |
| POST | `/api/tasks/<id>/reassign` | 待派任务改派 `{"target":"auto\|A\|B"}` |
| POST | `/api/backups/<bk_id>/replica` | 值班员「从原包补备」；门槛不满足/已完成/在途 → 409，接受后 → 202 |
| GET | `/api/logs/tasks/<id>` | 构建子进程完整日志 |
| GET | `/api/logs/checks/<id>` | 自检子进程完整日志 |
| GET | `/api/logs/backups/<bk_id>` | 留包副本复制子进程完整日志 |

业务错误统一为 `{"ok":false,"error":"..."}` 与 4xx 状态码（400 参数、404 工位/任务、409 状态冲突）。

## 6. 目录结构

```
.
├── Dockerfile                  # python:3.12-slim + gunicorn 单 worker
├── docker-compose.yml          # 8000 端口 + ./runtime 卷 + 节奏环境变量 + healthcheck
├── requirements.txt            # Flask、gunicorn
├── .dockerignore / .gitignore
├── app/
│   ├── __init__.py
│   ├── server.py                # Flask 路由 / create_app / gunicorn 入口 app.server:app
│   ├── engine.py               # 工位状态机、单名额队列、派单器、代次防护、双备留包状态机、快照
│   ├── workers/
│   │   ├── package_build.py     # 打包子进程（ok/fail/--disk-fault）
│   │   ├── station_check.py     # 自检子进程（--duration 慢检 / --disk-fault 写探针）
│   │   └── replica_copy.py      # 留包副本复制子进程（原子落盘 + 脚本侧哈希 / --disk-fault）
│   ├── templates/index.html
│   └── static/styles.css, app.js
├── scripts/
│   ├── demo.sh                 # curl 版四剧本演示（含场景四互备/故障补备，配合 compose 默认节奏）
│   └── e2e_check.py           # 纯标准库 HTTP 端到端断言（38 项，含场景四与宿主机字节比对）
└── tests/
    ├── conftest.py
    ├── test_engine.py          # 引擎语义 13 个用例（含留包互备/待补/补备/名额串行/撤回复制）
    └── test_api.py             # HTTP/Flask 接口 7 个用例（含留包流程与补备 409→202）
```

## 7. 自测与实测结果（本环境真实执行）

> 执行环境：Linux 6.8（容器沙箱）、Python 3.11.2、Flask 3.1.3、gunicorn 27.0.1、Node 22（jsdom 24）；**该沙箱没有 docker / docker compose 可执行文件与守护进程**，因此 Compose 未在本机实际 `up`（见“余项”）。应用本身以与 Dockerfile 相同的 gunicorn 入口真实运行并完成核验。

### 7.1 单元/集成测试（pytest，真实子进程）

命令：`/tmp/venv-ci/bin/python -m pytest tests/ -q`

结果：**12 passed**（两次运行分别 7.20s / 7.09s）。覆盖：

- 正常样例成功且产物文件真实存在；
- 坏样例 exit=3、失败结果保留、联动自检通过、A 保持 ready 且后续正常任务成功；
- 写盘故障下构建 exit=2、自检 fail → A 隔离；自动任务落 B 成功；隔离期指定 A 的任务 pending；改派 B 成功；
- 修复后重置 → `rechecking`、epoch+1、重置自检通过 → ready 且 A 可再接单；
- **迟回竞态**：慢自检（epoch1，故障启动时为开→真实失败）在途时重置（epoch2）并修复/切快；旧检完成标记 `stale=True, result=fail`，工位未被隔离（`isolates==0`），新检 pass 后 ready，事件含“迟回/忽略”；
- 同工位两个打包作业时间区间不重叠（单名额串行）；
- 隔离工位手动自检返回 409；
- Flask test client：健康检查、首页、提交/快照/日志、400/404、完整隔离-重置 HTTP 闭环、HTTP 层迟回竞态。

### 7.2 真实 HTTP 端到端核验（gunicorn + 真实子进程）

以短节奏（`CI_CHECK_FAST_SECONDS=0.25 CI_CHECK_SLOW_SECONDS=1.2`）启动 `gunicorn -w 1 --threads 16 app.server:app`（127.0.0.1:8000），运行：

```bash
python scripts/e2e_check.py http://127.0.0.1:8000
```

结果：**22 项断言全部 PASS / 0 失败**，三个剧本的关键证据包括：

- 场景一：`T-…` 坏样例 `exit=3`；联动 `C-0004 pass`（epoch=1）；失败状态保留、A ready；正常样例成功；日志含 `BUILD_OK`。
- 场景二：故障正常样例 `exit=2`；自检 `C-0012 fail exit=2`；A isolated、B 任务 `T-0014` 成功；隔离中手动自检 `409`；指定 A 任务 pending 且提示“目标工位 A 当前状态为「已隔离」”；改派 B 成功；关故障+重置（`C-0020`，epoch=2）后 A ready，滞留 A 任务随后成功。
- 场景三：重置使代次 `2 → 3`；旧自检迟回 `result=fail exit=2` 且 `stale=True epoch=2 ≠ 当前 3`；新自检 pass、A ready，且 A 的 `isolates` 计数仍为场景二的 1（场景三的旧失败**没有**新增隔离）；事件流水有迟回忽略裁决；快照四类视图齐备。

### 7.3 交付演示脚本实测

- `bash -n scripts/demo.sh` 语法通过；针对另一节奏调参的实例（8001，慢检 4s）完整执行 `BASE=http://127.0.0.1:8001 bash scripts/demo.sh`：三场景 curl 编排全部走通，结尾快照 `A: 接单中 epoch=#3 … checks_stale=1`，旧自检 `C-0025` 被标记 stale 忽略。
- 静态校验：`node --check app/static/app.js` 通过；`python -m py_compile` 四个 Python 文件通过；`docker-compose.yml` 经 PyYAML 解析、端口与 Dockerfile `EXPOSE 8000` 一致；Dockerfile 续行后的 exec-form CMD 经 JSON 解析合法且入口为 `app.server:app`。

### 7.4 网页 DOM 冒烟（jsdom 加载真实首页 + app.js + 真实后端）

`node /tmp/jsdom-smoke/smoke.js`（jsdom 24，注入 fetch 指向 8000）结果：**JS-DOM SMOKE PASS** —— 2 张工位卡片正确渲染（状态徽章/名额行/代次）；构建任务表 7 行、自检表 5 行且存在紫色「迟回忽略」标记；日志弹窗加载真实子进程日志（537 字符）；事件流水 55 条；点击 B 卡片「提交正常样例」形成 POST→渲染闭环、统计计数更新；**无任何前端运行时错误**。
### 7.5 「双工位留包」功能本次改动实测（2026-12-07，同一沙箱）

> 环境：Linux 6.8、Python 3.11.2（用户态 pip 安装 Flask 3.1.3 / gunicorn 27.0.1 / pytest 9.2.0 于 `.tooling/home`，该目录已加入 `.gitignore`/`.dockerignore`）、Node v22.23.4 + jsdom 24.1.3；**仍无 docker 二进制与守护进程、无 root/sudo**，故 Compose 未实际 `up`（见第 8 节）。

1. **单元/集成测试**：`python3 -m pytest tests/ -q` → **20 passed**（原 12 个用例全部保持通过，新增 8 个：引擎 6 个、HTTP 2 个）。新增覆盖：
   - 勾选留包 → A 出包后 B 收到 `copy` 作业、`BK verified`、引擎哈希一致且测试直接读盘 `read_bytes()==`；
   - 两工位双向互备（A→B、B→A）两份文件均一致；
   - 目标 B **已隔离时**登记留包 → `waiting` 且不入队、补备 409；修复+重置+当代次自检通过后 `retry_backup` 成功，`attempts==1`（首次未入队）、字节一致；已完成再补备 409；
   - 副本写盘失败（B 故障开）→ 联动 `replica_copy_failed:<BK>` 自检 fail → B 隔离、待补原因含“隔离”；首包任务仍 `succeeded`、原包在；A 隔离期照常成功；修复重置后补备 `attempts==2`、哈希/字节一致，B 统计 `backup_copies_failed=1/ok=1`；
   - 副本作业与目标工位自有打包作业的执行区间不重叠（唯一名额）；慢自检占名额时排队副本在重置中被撤回为 `cancelled`、留包回 `waiting`；
   - HTTP：`POST /api/tasks {dual_keep:true}` → 快照 `backups`/`sha_match`/`/api/logs/backups/<BK>` 含 `REPLICA_OK`、未知 BK 日志 404；补备 404/409→修复重置→202→verified 全闭环；首页 HTML 含 `f-dual-keep`、`data-tab="backups"`、`data-demo="scenario4"`。
2. **真实 gunicorn + 真实子进程 HTTP 端到端**：以与 Dockerfile 相同的入口 `python3 -m gunicorn -w 1 --threads 16 -b 127.0.0.1:8010 app.server:app`（短节奏 `CI_CHECK_FAST_SECONDS=0.25 CI_CHECK_SLOW_SECONDS=1.2 CI_BUILD_STEP_DELAY=0.02`，`CI_STATION_RUNTIME=/workspace/runtime`）启动，运行扩展后的 `python3 scripts/e2e_check.py http://127.0.0.1:8010` → **38 项断言全部 PASS / 0 失败**（原 22 项 + 场景四 16 项）。场景四关键证据：
   - `BK-0035` A→B verified，`sha_match=True`，宿主机直接比对 `/workspace/runtime/stations/{A,B}/disk/packages/T-0032.pkg.tar.gz` **364B 字节一致**；副本日志含 `REPLICA_OK ... sha256=d1eab0d5…`；
   - 并发双向互备 `BK-0043(B→A)`、`BK-0045(A→B)` 均 verified；
   - B 故障下 `T-0047` 首包仍成功；`BK-0050` 副本失败 → 联动 `C-0052 reason=replica_copy_failed:BK-0050 result=fail` → B isolated，待补原因含“目标工位 工位 B 自检失败已判定隔离…”；
   - 恢复前 `POST /api/backups/BK-0050/replica` → **409**；未知 BK → 404；关故障+重置（epoch 推进）后补备 → **202 attempts=2** → verified，宿主机再次比对 367B 一致，日志含第二次 `REPLICA_OK`；`counts={backups_total:4, backups_verified:4, backups_waiting:0}`。
3. **curl 演示脚本实测**：另起 8011 实例（`CI_CHECK_SLOW_SECONDS=4.0` 以匹配 `demo.sh` 场景三的 2s 重置窗口，独立 runtime），`BASE=http://127.0.0.1:8011 bash scripts/demo.sh` → **退出码 0**，四个场景全部走通；场景四打印 `BK-0032 A->B 双备完成 sha_match=True 373B`、故障留包 `BK-0047` 待补原因、恢复前补备 `HTTP 409`、补备后 `双备完成 attempts=2 sha_match=True 382B`；结尾快照 B 工位 `backup_copies_failed:1, backup_copies_ok:3`、4 条留包全部 `('双备完成', …, True)`、`checks_stale=1`（场景三竞态仍正确）。`bash -n scripts/demo.sh` 通过。
4. **网页真实控件 DOM 试跑（jsdom 24 加载真实首页 + 真实 app.js + 8010 后端，注入 Node fetch 与 confirm 桩）**：`node .tooling/scratch/jsdom_web_trial.js` → **JS-DOM WEB TRIAL: 12 PASS / 0 FAIL，无前端运行时错误**。脚本以页面自身事件完成：① 勾选表单 `#f-dual-keep` 提交 → 「双备留包」表出现 `BK-0004` 行，DOM 含「双备完成」、完整副本路径 `/workspace/runtime/stations/B/disk/packages/T-0001.pkg.tar.gz`、「字节一致」与哈希；任务行出现「双备」标记与 `data-goto-backup` 跳转；② 拨动 B 卡片真实故障开关 → 提交留包任务 → 待补行显示原因且「从原包补备」按钮**禁用**；关闭开关、点 B 卡片真实「重置工位」按钮（页面按设计跳到自检页签）后切回双备页签，按钮启用，**点击真实补备按钮** → 行变「双备完成」、`attempts=2 sha_match=true`；③ 点击页面自带「▶ 一键演练场景四」按钮，剧本 14 步日志全部走完（含 409 拒绝与 `BK-0048` 补备核对 `5d4efefc…`）。试跑后对磁盘 7 对跨工位同名包逐一 `cmp`，全部 **BYTE-IDENTICAL**，哈希与网页/接口展示一致；gunicorn 错误日志无 traceback。
5. **静态校验**：`python -m py_compile` 全部 Python 文件（含新 `replica_copy.py`）通过；`node --check app/static/app.js` 通过；`docker-compose.yml` 与 Dockerfile 未改启动方式（仍 `docker compose up --build` → 8000，单 worker gunicorn 入口不变），新 worker 由 `COPY app ./app` 自动入镜像；`.dockerignore` 已排除 `.tooling/`。

### 7.6 既有三场景回归

本次改动未触碰派单、代次防护、隔离/重置裁决的原有路径；原 12 个测试与 `e2e_check.py` 场景一~三在同一轮运行中全部通过（38 项中的前 22 项），`demo.sh` 场景一~三在 8011 实例同样完整通过，场景三仍观测到 `checks_stale=1` 且 A 未被旧失败隔离。

## 8. 余项与已知边界

1. **Docker Compose 未在本沙箱实际构建/启动**：环境无 docker 二进制与 `/var/run/docker.sock`，当前用户 uid 1001 无 sudo/root，无法运行守护进程。已完成的替代验证：compose YAML/端口/环境变量与 Dockerfile（`COPY app ./app` 会自动带上新 `replica_copy.py`、exec-form CMD）静态校验；在宿主机用**与 Dockerfile 相同的 gunicorn 单 worker 入口** + 同款依赖（Flask 3.1.3 / gunicorn 27.0.1）真实启动并跑通 38 项 HTTP 断言、`demo.sh` 四场景与 jsdom 网页试跑。在有 Docker 的机器上执行 `docker compose up --build` → http://localhost:8000 即可复现；构建拉取 `python:3.12-slim` 与 pip 依赖需要网络。
2. **留包状态同样是进程内内存态**：`Backup` 记录、补备门槛时间戳在容器/进程重启后清空；但首包与副本文件、复制日志都落在 bind mount 的 `./runtime/stations/<A|B>/disk/packages/` 与 `logs/`，重启后文件仍在（如需重启后自动识别/补登留包可再加持久化索引）。当前「补备」按需求由值班员手动触发，未做目标恢复后的自动重试；补备门槛是服务端强校验，前端按钮禁用只是交互提示。
3. **状态为进程内内存态**：重启容器/进程后任务与记录清空（演示系统定位如此）；子进程日志与产物持久化在 bind mount 的 `./runtime/`。如需持久化可再加 SQLite/卷。
4. **单 worker 约束**：引擎依赖进程内线程与锁；compose 固定 `gunicorn -w 1 --threads 16`。若将来横向扩多 worker，需要把队列/状态/留包记录外置（Redis/DB）并改用分布式执行器。
5. 故障模拟是**显式注入**（打包/自检/副本复制均把最终写导向 `/dev/full`，由内核返回真实 `ENOSPC` + 脚本日志标注注入点），不是真实磁盘/内核故障；慢自检用子进程 `sleep` 模拟，时长由环境变量/页面档位控制。副本核对基于 SHA-256 + 字节数（演示包仅数百字节），未做增量/断点复制。
6. 未做真实 Chromium 截图/视觉回归（沙箱无浏览器二进制）；本次网页行为由 jsdom 24 加载真实页面与 `app.js`、点击真实控件完成 12 项断言且无运行时错误，JS 通过 `node --check`，CSS 为无依赖原生样式，建议在目标浏览器中按第 3 节场景四走查一次（含勾选框、页签切换、补备按钮态与路径换行）。
7. 本地自测工具链（用户态 pip 包、jsdom、get-pip 与临时脚本/运行目录）放在 `.tooling/`，已加入 `.gitignore` 与 `.dockerignore`，不属于交付物；`runtime/` 同样被忽略。改动**尚未执行 git commit**（按约定仅在用户要求时提交）。

## 9. 建议的评审演示顺序（约 4 分钟）

`docker compose up --build` → 打开网页 → 先点场景一「一键演练」看坏样例保留与自检通过 → 再点场景二看隔离/B 接单/重置恢复 → 点场景三盯着 A 卡片的代次与自检表的 `stale` 标记看竞态裁决 → 最后点**场景四**：观察「双备留包」页签里 A→B/B→A 副本路径与「字节一致」，以及 B 故障时留包变「待补备」、恢复重置后点绿色「从原包补备」（或直接看一键剧本自动完成）；也可在全局表单手动勾选「双工位留包」提交并打开复制日志。或按第 3 节纯手动操作并打开各条子进程日志。

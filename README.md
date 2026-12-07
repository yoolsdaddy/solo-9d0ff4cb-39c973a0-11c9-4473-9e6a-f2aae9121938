# 双工位 CI 打包值守台（Flask + 本地子进程 + Docker Compose）

CI 打包报错后，值班员需要用**同一工位的正常样例**核实工位是否故障。本项目把这一值班流程做成一个双工位网页：

- 两个工位 **A / B**，各自维护**一个执行名额**；打包与自检都启动**本地子进程**，在该名额内串行执行。
- 可提交**正常打包样例**或**会失败的打包样例**，并可模拟**工位写盘失败**与**慢自检**。
- 普通任务失败 → 自动安排**同工位自检**：
  - 自检通过 → **保留本次构建的失败结果**，工位继续接单；
  - 自检失败 → **隔离该工位**，另一工位照常接单。
- 被隔离工位需**重置**并通过**重置后发起的新自检**才恢复派单。
- 每次重置提升工位**派单代次（epoch）**；**重置前发起、重置后才迟回的自检**即使结论为失败，也按代次作废（标记 `stale`），**不能改变派单资格**。
- 网页可重置工位，并查看**待派任务、自检记录、实际派单流水、事件流水**与子进程完整日志；页面内置三个**一键演练**剧本，也可全部手动点击。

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

打开 `http://localhost:8000`，页面顶部有三张剧本卡片和「一键演练」按钮（前端按同一套 HTTP 接口自动编排，可随时人工接管）。也可以纯手动操作：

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

> 页面底部五个标签页：**待派任务**（可改派）、**构建任务**（含结论/退出码/日志）、**自检记录**（代次、结论、stale、PID、日志）、**实际派单**（派单号/方式/依据）、**事件流水**（全部裁决动作）。每张工位卡片还显示名额占用（作业号/PID/已运行时长）、队列芯片、统计计数与最近自检。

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
  │    └─ current_job（占用中的作业，含子进程 PID）
  └─ 记录：Task / Check / Dispatch / Event / Job（内存，线程安全 RLock）
        │  subprocess.Popen([sys.executable, "-I", worker.py, ...])
        ├─ app/workers/package_build.py   打包样例（0 成功 / 3 样例坏 / 2 写盘失败）
        └─ app/workers/station_check.py   工位自检（0 通过 / 2 失败；--duration 慢自检；--disk-fault 注入）
```

关键规则的落点：

- **共用工位名额**：打包与自检都是 `Job`，进同一个 `JobQueue`，由该工位唯一消费线程串行 `Popen.communicate`；快照中的 `slot_busy/current_job/queue` 即名额视图。测试用两个并发任务断言执行区间不重叠。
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
| GET | `/api/state` | 全量快照（stations/tasks/checks/dispatches/events/counts） |
| POST | `/api/tasks` | 提交任务 `{"sample":"ok"\|"fail","target":"auto\|A\|B"}` → 201 |
| POST | `/api/stations/<sid>/fault` | 写盘故障开关 `{"enabled":bool}` |
| POST | `/api/stations/<sid>/mode` | 自检档位 `{"mode":"fast\|slow"}` |
| POST | `/api/stations/<sid>/reset` | 重置工位（代次+1、撤回排队、发起新自检）→ 202 |
| POST | `/api/stations/<sid>/check` | 手动自检；隔离中/重置待检时返回 409 |
| POST | `/api/tasks/<id>/reassign` | 待派任务改派 `{"target":"auto\|A\|B"}` |
| GET | `/api/logs/tasks/<id>` | 构建子进程完整日志 |
| GET | `/api/logs/checks/<id>` | 自检子进程完整日志 |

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
│   ├── engine.py               # 工位状态机、单名额队列、派单器、代次防护、快照
│   ├── workers/
│   │   ├── package_build.py   # 打包子进程（ok/fail/--disk-fault）
│   │   └── station_check.py    # 自检子进程（--duration 慢检 / --disk-fault 写探针）
│   ├── templates/index.html
│   └── static/styles.css, app.js
├── scripts/
│   ├── demo.sh                 # curl 版三剧本演示（配合 compose 默认节奏）
│   └── e2e_check.py           # 纯标准库 HTTP 端到端断言（22 项）
└── tests/
    ├── conftest.py
    ├── test_engine.py          # 引擎语义 7 个用例
    └── test_api.py             # HTTP/Flask 接口 5 个用例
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
（冒烟过程中发现并修复了一个真实体验问题：切换标签页后表格需等下一次 1s 轮询才渲染；已改为切页立即用快照渲染。）

## 8. 余项与已知边界

1. **Docker Compose 未在本沙箱实际构建/启动**：环境无 docker 二进制与 `/var/run/docker.sock`，且当前用户无 sudo/root。已完成的替代验证：compose YAML 与 Dockerfile CMD/端口静态校验、在宿主机用同一 gunicorn WSGI 入口 + 同款依赖（Flask 3.1.3 / gunicorn 27）真实跑通全部功能。在有 Docker 的机器上执行 `docker compose up --build` 即可复现；若构建时拉取 `python:3.12-slim` 或 pip 依赖需要网络。
2. **状态为进程内内存态**：重启容器/进程后任务与记录清空（演示系统定位如此）；子进程日志与产物持久化在 bind mount 的 `./runtime/`。如需持久化可再加 SQLite/卷。
3. **单 worker 约束**：引擎依赖进程内线程与锁；compose 固定 `gunicorn -w 1`。若将来横向扩多 worker，需要把队列/状态外置（Redis/DB）并改用分布式执行器。
4. 故障模拟是**显式注入**（`/dev/full` 真实写失败 + 脚本日志标注注入点），不是真实磁盘/内核故障；慢自检用子进程 `sleep` 模拟，时长由环境变量/页面档位控制。
5. 未做真实浏览器截图/视觉回归（沙箱无 Chromium）；页面已通过 jsdom 行为冒烟与 JS 语法检查，CSS 为无依赖原生样式，建议在目标浏览器中按第 3 节剧本走查一次。
6. 改动尚未执行 git commit（按约定仅在用户要求时提交）；当前所有新增文件均在工作区，`runtime/` 与缓存目录已被 `.gitignore` 排除。

## 9. 建议的评审演示顺序（约 3 分钟）

`docker compose up --build` → 打开网页 → 先点场景一「一键演练」看坏样例保留与自检通过 → 再点场景二看隔离/B 接单/重置恢复 → 最后点场景三盯着 A 卡片的代次与自检表的 `stale` 标记看竞态裁决；或按第 3 节纯手动操作并打开各条子进程日志。

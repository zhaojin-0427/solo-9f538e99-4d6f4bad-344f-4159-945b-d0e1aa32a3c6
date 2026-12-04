# 交付报告（第二轮）：核对确认/放弃接口的竞争修复

日期：2026-12-04　工作目录：`/workspace`（git 仓库 `main`，基线提交
`ebc8b62 GSB solo-baseline-... initial: platform archive`）

本轮任务：修复“核对已放弃后迟到确认仍写定音、并顺带关闭放弃后新开核对”
以及“确认先落库后迟到放弃覆盖已确认状态”两类竞争缺陷；保证两种入账顺序
下状态一致，并实测“放弃后重新发起”与“补录失败回滚”；用 Docker Compose
挂载原 SQLite 卷启动并在 `/docs` 演示。

---

## 一、修复前：缺陷已确定性复现

基线代码（本轮未改前）的 HTTP 顺序流程其实已有 `status != "open"` 快速
拦截，但 `resolve`/`abandon` 与 `apply_decision` 共用请求级会话，存在
TOCTOU 与陈旧身份映射丢失更新。我用两个多会话交错脚本（复刻“请求已通过
状态检查、正在试算/写库时另一请求落库”的窗口）**100% 复现**了任务书描述
的损坏：

**复现 A —— 放弃先落库，迟到确认错误胜出（脚本 `/tmp/race-repro/interleave_repro.py`）**

交错顺序：S1（resolve 会话）先 `get_review(R1)` 载入 `open` → S2
`abandon(R1)` 提交 `abandoned` → S3 重新发起 `R2=open` → S1 继续执行
`apply_decision(..., review_id=R1)`（内联补录中东新候选
`RD-XING-LATE-NEW`）。修复前最终落库：

```
review #1 YX-XING-01 status=resolved   # 放弃被迟到确认覆盖
review #2 YX-XING-01 status=resolved   # 放弃后新开的 R2 被顺带关闭！
decision YX-XING-01 = RD-XING-LATE-NEW  # 本应失败的补录候选/定音写入
readings = [RD-XING-XING, RD-XING-HANG, RD-XING-LATE-NEW]  # 候选未回滚
CD-01 ledger: OK                         # 新核对把关失效，提前入账
```

根因：

1. `apply_decision` 先试算、后写 Decision，最后用
   `select(Review).where(status=='open')` 把**该词义全部 open 核对**循环
   置 `resolved`，并对 `review_id` 再用身份映射里的陈旧实例赋值——既覆盖
   了已提交的 `abandoned`，又误关了窗口内新开的 R2。
2. `_resolve_target_reading` 对内联新候选立即 `db.flush()`，补录候选与
   定音不在同一“成功才提交”的仲裁点之后；失败路径虽靠请求回滚，但状态
   仲裁缺失使迟到确认根本不该进入写阶段。
3. `abandon_review` 对会话早先载入的 ORM 对象直接改状态并 `commit`，
   无条件 `UPDATE ... WHERE id=?`（无 `status='open'` 守卫），会把并发
   已提交的 `resolved` 覆盖成 `abandoned`。

**复现 B —— 确认先落库，迟到放弃覆盖（脚本 `/tmp/race-repro/interleave_repro2.py`）**

S_ab 先载入 R1=`open` → S_resolve 完整 `resolve` 提交
（R1=`resolved` + 定音 `RD-XING-XING`）→ S_ab 执行旧的
`abandon_review`。修复前结果：

```
late abandon returns: abandoned
FINAL R1 status=abandoned        # 已确认状态被陈旧对象覆盖
FINAL decision=RD-XING-XING     # 定音本身还在，但核对状态与定音矛盾
```

---

## 二、修复方案（改动均在 `/workspace`）

### 1. `app/service.py`：核对状态机改为 SQL 条件更新仲裁

- 新增 `_claim_review_status(db, review_id, new_status, now)`：执行
  `UPDATE reviews SET status=:new, resolved_at=:now WHERE id=:id AND status='open'`
  （Core 表更新，**不经过身份映射**），以 `rowcount == 1` 判断本次转移
  是否胜出。`resolve` 认领 `resolved`，`abandon` 认领 `abandoned`，
  两个方向用同一仲裁原语。
- 新增 `_close_open_reviews_for_sense(...)`：直接 `POST /senses/{code}/decision`
  路径原子关闭该词义当前 open 核对（保留原语义，但不再逐对象脏写）。
- `abandon_review` 重写为幂等 reconcile 契约：
  - 条件更新命中 → `200 {review, outcome:"abandoned", changed:true}`；
  - 0 行且当前 `abandoned` → `200 {outcome:"already_abandoned", changed:false}`
    （重复放弃幂等，与旧行为兼容）；
  - 0 行且当前 `resolved`（确认先落库）→ **不覆盖**，`200` 返回
    `{review: resolved, outcome:"already_resolved", changed:false,
      decision:<当前定音>, message}`，即任务要求的“放弃就返回已确认的
    状态，保留定音”。
- `resolve_review` 保留入口 `status != "open"` 的快速 409
  `review_closed`（顺序性迟到请求），并在成功后 `expire_all()` 重读核对行。

### 2. `apply_decision` 重构为四个阶段（`review_id` 仅认领本条）

1. **只读试算**：解析目标读法；内联补录候选只 `db.add`、**不 flush**，
   新增 `_inject_proposed_reading` 用临时负 id（`-1`）把拟议读法覆盖进
   求解模型（已存在候选则以请求值替换同 id 条目）。此阶段不持写锁，
   “试算结束前另一位编校放弃并重新发起”的窗口真实开放。无解立即
   `409 no_solution`，会话回滚，原定音/候选/核对状态不变。
2. **同事务落库**：试算通过后才 `flush` 新候选取得主键，随后 upsert
   `Decision` 并 `flush`——补录候选与成功定音在同一事务，一起提交或
   一起回滚。
3. **落库时复核**：`db.expire_all()` 后 `build_model` 重建模型（读到本
   事务刚写的定音与并发会话已提交的其他定音），用 `final_model.fixed`
   再跑一次牵连分量求解；此时无解同样抛 `409 no_solution` 并回滚，
   核对尚未被认领、保持 `open`（落实“确认仍须按落库时的其他定音核对”
   与“核对无解时保留原定音和开放状态”）。
4. **状态仲裁**：resolve 路径只对传入的 `review_id` 做条件认领；认领
   失败（说明该核对在试算/落库期间已被 abandon 先落库）→ 显式
   `db.rollback()` 撤销定音与补录候选，重读核对终态，抛
   `409 review_closed`，负载含 `review`（abandoned 终态）与
   `current_decision`。**不再关闭任何其他核对**——放弃后新开的 R2 原样
   保持 `open`。成功才继续把牵连唱段旧入账快照标 `stale` 并 `commit`。

### 3. `app/database.py`：SQLite 写锁等待

`make_engine` 对 SQLite 增加 `timeout=30`（pysqlite busy_timeout），
并发 resolve/abandon 争抢写锁时等待而非立即 `database is locked`；
本轮全部并发实测日志中无 lock 错误。

### 4. `app/main.py`：`/docs` 说明同步

更新 resolve/abandon 两个路由的 `summary`/`description` 与 API 总览描述，
Swagger 中可直接读到两种顺序的状态码与回滚/保留语义（最终服务
`/openapi.json` 已含新摘要，13 个路径不变）。

### 5. 新增测试与演示脚本

- `tests/test_review_race.py`（**新增 8 个用例**）：
  1. `test_abandon_reinitiate_late_resolve_409_new_review_keeps_gate`
     （HTTP 全顺序：放弃 R1→重开 R2→迟到 R1 内联补录确认 409→候选
     回滚/原定音空→R2 挡 CD-01/CD-02→R2 确认 xíng→两段中东入账）；
  2. `test_confirm_first_then_late_abandon_returns_resolved_state`
     （确认先落库，迟到放弃 200 `already_resolved` + 定音回显，状态不
     被覆盖，重复 resolve 仍 409，可入账）；
  3. `test_review_resolve_inline_feasible_candidate_saved_with_decision`
     （核对 resolve 内联可行新候选随定音保存）；
  4. `test_no_solution_on_resolve_keeps_original_decision_and_open_review`
     （已有 xíng 原定音时内联江阳补录无解 → 409 `no_solution`，原定音
     保留、补录候选消失、核对仍 open 并继续挡账，放弃后可入账）；
  5. `test_double_abandon_is_idempotent`；
  6. `test_interleave_abandon_commits_first_stale_resolve_loses`
     （双会话确定性交错，即复现 A 的断言版）；
  7. `test_interleave_confirm_commits_first_stale_abandon_does_not_overwrite`
     （复现 B 的断言版）；
  8. `test_threaded_resolve_abandon_race_has_consistent_winner`
     （12 个独立词义各起屏障对齐的两线程同时 resolve/abandon，半数 resolve
     带内联补录；逐词义断言唯一赢家、响应与库内状态/定音/候选完全一致、
     无非预期异常）。
- `scripts/review_order_demo.py`（**新增**，仅标准库）：对真实 HTTP 服务
  演示两种入账顺序 + 补录无解失败 + 8 对真实线程竞争 + `/docs` 检查，
  自建带时间戳的独立演示折，可重复执行，不污染种子走查数据。

### 6. 文档

`README.md` 更新接口表、新增“4.1 核对确认/放弃的两种入账顺序（并发修复
演示）”（含顺序-响应-终态对照表与复跑命令）、测试清单（28 用例）、
错误码契约（abandon 对 resolved 走 200 reconcile）、目录结构与已知边界。

---

## 三、修复后两种顺序的契约（与任务书逐条对应）

| 任务要求 | 实现与实测对应 |
|---|---|
| 放弃先落库，旧确认返回 409，说明核对已结束，原定音和候选照旧 | 条件认领失败 → `409 review_closed`，负载回显 `status=abandoned`；事务回滚使定音不写、内联候选不留；curl 种子折与 pytest 交错均验证 |
| 确认时即使顺手补录新候选，另一编校也能在试算结束前放弃并重新发起 | 试算阶段只读、新候选不 flush，竞争窗口开放；多线程压测与双会话交错覆盖 |
| 新核对保持开放，牵连唱段仍须等核对结束才能入账 | resolve 只认领指定 review_id，不再批量关闭；R2 open 时 CD-01/CD-02 恒为 `409 review_in_progress`，R2 结束后才入账 |
| 确认先落库，放弃返回已确认状态，保留定音 | abandon 条件更新 0 行 → 200 `outcome=already_resolved` + `decision`；库内 review 仍 `resolved`、Decision 不动 |
| 确认仍须按落库时的其他定音核对 | 写入后 `expire_all` 重建模型并用 `final_model.fixed` 终核；阶段 1 试算 + 阶段 3 落库复核双保险 |
| 补录候选随成功定音一起保存 | 新候选延迟到试算通过后 flush，与 Decision 同事务 commit；测试 3/压测确认赢家候选存在 |
| 核对无解时保留原定音和开放状态 | 无解在认领前抛出并回滚；测试 4 断言 decision 不变、候选回滚、`open_reviews` 仍含该核对 |
| Docker Compose 挂载原 SQLite 卷启动，/docs 演示两种顺序 | 见第四节第 4 条：本沙箱无 Docker runtime，已用 compose 同款命令/挂载源库等价实测，compose 字段静态核对通过；待有 Docker 环境复验 |

---

## 四、实测情况（均在本交付环境真实执行）

环境：Debian 12 容器（`/.dockerenv` 存在但**无 docker/podman/containerd
CLI、无 `/var/run/docker.sock`、无 CAP_SYS_ADMIN、user namespace 被禁**，
用户 `node` 无 sudo）；Python 3.11.2（系统无 pip/ensurepip，已 bootstrap
pip 26.3 并 `pip install --user -r requirements-dev.txt`：
fastapi 0.165.1、sqlalchemy 2.1.9、pydantic 2.14.4、pytest 9.2.0、
httpx 0.29.0、uvicorn 0.55.0）。

1. **静态检查**：`python3 -m compileall app scripts tests` →
   `COMPILE_OK`；`docker-compose.yml` 经 PyYAML 解析，核对
   `ports=["8000:8000"]`、`DATABASE_URL=sqlite:////app/data/shenyin.db`、
   `volumes=["./data:/app/data"]`、healthcheck 与 Dockerfile CMD
   `uvicorn app.main:app --host 0.0.0.0 --port 8000` 一致。
2. **自动化测试**：`python3 -m pytest -q` → **28 passed**
   （`test_solver.py` 8 + `test_api.py` 12 + 新增 `test_review_race.py` 8，
   约 5s）。新增竞争文件单独连跑 4 轮均 `8 passed`，多线程用例无抖动；
   修复前基线为 20 passed（新增文件不存在）。
3. **交错复现脚本回归**：修复后重跑 `/tmp/race-repro/interleave_repro.py`
   与 `interleave_repro2.py`：
   - 场景 A 输出 `LATE RESOLVE REJECTED: 409 review_closed ...`，终态
     R1=`abandoned`、R2=`open`、decision=None、候选仅原始两条、
     `CD-01 ledger blocked: 409 review_in_progress`；
   - 场景 B 输出 `late abandon returns: resolved`，终态
     R1=`resolved`、decision=`RD-XING-XING`、CD-01 入账 OK。
4. **Docker Compose 等价启动（挂载原 SQLite 卷）**：
   - 按 compose 挂载约定，宿主机挂载源即 `/workspace/data`；执行
     `DATABASE_URL="sqlite:////workspace/data/shenyin.db" python3 -m app.seed --reset`
     生成卷库（与容器入口 `python -m app.seed` 首次建库+灌数等价；
     compose 内路径 `/app/data/shenyin.db` 经 `./data:/app/data` 映射到
     同一文件）。
   - 以 compose 同款命令启动：
     `DATABASE_URL=sqlite:////workspace/data/shenyin.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000`
     → `/health` 200，`/docs` 200 含 swagger，`/openapi.json` 13 路径，
     新路由摘要生效。
   - 说明：本沙箱无法运行 `docker compose up`（无 daemon/CLI/权限），
     故未产出容器构建日志；应用层、数据库文件、端口、环境变量与入口
     seed 均按 compose 配置等价执行。Docker 复验命令见第六节。
5. **两种入账顺序演示（最终代码 + 干净卷，真实 HTTP）**：
   `python3 scripts/review_order_demo.py http://127.0.0.1:8000`
   → 退出码 0，**31 项断言全部 ✅（0 失败）**：
   - `/docs`/OpenAPI 2 项；
   - 顺序一 14 项（R1 冲突预览→放弃→R2 新 id open→迟到 R1 内联补录
     409 review_closed→候选无 `LATE` 残留/原定音空→R2 唯一开放→
     P1/P2 均 409 review_in_progress→R2 确认 xíng→两段中东入账→
     折内 2 条记录）；
   - 顺序二 + 补录失败 11 项（R3 确认 resolved→迟到放弃 200
     already_resolved 且回显 xíng→库内定音保留/无开放核对→唱段中东
     入账；R4 内联江阳无解补录→409 no_solution、current_decision=xíng、
     坏候选回滚、R4 仍 open→放弃收尾）；
   - 并发仲裁 4 项（8 对线程全部正常结束、每对唯一赢家且终态/定音/
     候选一致、全程无 5xx；本轮 8 对均为 abandon-win，确认赢家路径由
     pytest 12 对压测与顺序二覆盖）。
6. **原走查无回归**：同一最终服务上
   `python3 scripts/walkthrough.py http://127.0.0.1:8000`
   → **24 通过，0 失败**（含春院完整工作流、3 条入账、错误更正 409
   保留 xíng、错韵折诊断、`/docs`）。
7. **原始种子折 curl 凭证**（`/tmp/race-repro/canonical_curl.sh`，
    transcript `/tmp/canonical-curl-transcript.log`）：对
   `zhe-chunyuan` 的 `YX-XING-01` 实测 `#16` 放弃 200 abandoned →
   重开 `#17` open → 迟到 `#16` 带 `RD-XING-CURL-LATE` 内联确认 →
   `HTTP 409 review_closed` → `GET /api/senses/YX-XING-01` 显示
   候选仍仅 `[RD-XING-XING, RD-XING-HANG]`、decision=RD-XING-XING、
   open_review_ids=[17] → `CD-01/ledger` 409 review_in_progress
   （负载含 open_reviews #17）→ `#17` resolve xíng 200（changed=false）
   → CD-01 入账 200。
8. **服务日志与卷直查**：最终服务日志状态码统计 `68×200 / 14×409`，
   `Traceback/database is locked/500` 计数为 0；用 sqlite3 只读直查
   `data/shenyin.db`：8 张表齐全；17 条核对全部为
   resolved/abandoned 终态、`open` 计数 0；`YX-XING-01` 候选无任何
   `%LATE%/%BADNEW%/%INTERLEAVE%` 残留；竞争折 RC* 词义 decisions=0
   （放弃赢家）；种子折 ledger 为 CD-01 中东 v1 stale=0、CD-02 中东
   v1、CD-03 发花 v1。

复现命令（本机或有 Docker 的环境）：

```bash
pip install -r requirements-dev.txt
python -m pytest -q                                   # 28 passed

# 有 Docker：
docker compose up --build                              # 挂载 ./data，入口自动 seed
python3 scripts/review_order_demo.py http://127.0.0.1:8000   # 31/31
python3 scripts/walkthrough.py http://127.0.0.1:8000          # 24/24

# 无 Docker 的等价本地运行（即本轮实测方式）：
DATABASE_URL="sqlite:///$PWD/data/shenyin.db" python -m app.seed --reset
DATABASE_URL="sqlite:///$PWD/data/shenyin.db" \
  python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
python3 scripts/review_order_demo.py http://127.0.0.1:8000
```

---

## 五、本轮改动文件清单

```
app/database.py                 # SQLite busy_timeout=30s
app/service.py                  # 核心：条件更新状态仲裁、apply_decision 四阶段、
                                #   内联候选延迟落库+内存试算覆盖、resolve 只认领
                                #   本条、abandon 幂等 reconcile 契约
app/main.py                     # /docs 路由说明与 API 描述更新（行为路由不变）
README.md                       # 两种顺序语义、演示脚本、28 测试、错误契约、目录
DELIVERY.md                     # 本报告（重写为第二轮修复报告）
tests/test_review_race.py       # 新增：8 个竞争/顺序回归用例
scripts/review_order_demo.py    # 新增：31 项断言的两种顺序+并发 HTTP 演示
```

未改动：`app/solver.py`、`app/models.py`、`app/schemas.py`、
`app/demo_data.py`、`app/seed.py`、`scripts/walkthrough.py`、
`tests/test_api.py`、`tests/test_solver.py`、`Dockerfile`、
`docker-compose.yml`、`scripts/docker-entrypoint.sh`。

按约定**未创建 git 提交**。注意：本工作区 git 索引在归档解包时处于
“基线文件全部 staged-delete、工作区文件为未跟踪”的状态（`git status`
中 `D ` 与 `?? app/` 并存），实际内容与 HEAD 基线一致后再叠加本轮修改；
如需入库，需由使用者执行 `git add -A && git commit`（提交信息末尾按要求
附 `Co-Authored-By: Claude Code <noreply@anthropic.com>`）。

---

## 六、待补项 / 已知限制

1. **Docker Compose 未在本沙箱实际构建/启动**（环境无 docker/podman、
   无 socket、无 root/能力/用户命名空间）。已完成 compose YAML 静态核对、
   挂载源库 `./data/shenyin.db` 的 seed 与同款 uvicorn 命令的完整等价
   实测（31+24 项 HTTP 断言、零 5xx）。请在装有 Docker Engine + Compose
   v2 的环境执行 `docker compose up --build` 后运行
   `python3 scripts/review_order_demo.py` 做容器内复验；容器内
   `DATABASE_URL=sqlite:////app/data/shenyin.db` 与宿主机
   `./data/shenyin.db` 是同一挂载文件。
2. **并发粒度为“核对状态转移原子 + SQLite 写锁串行化短事务”**：已覆盖
   任务书的确认/放弃竞争；但 `start_review` 的“查 open→插新行”在两个
   check 请求极端并发下仍可能产生两条 open（任务未要求，正常 UI 单编校
   流程复用同一 open）。如需强约束，可加部分唯一索引
   `CREATE UNIQUE INDEX IF NOT EXISTS uq_review_one_open_per_sense
   ON reviews(sense_id) WHERE status='open'`（未默认加入：对已存在多条
   open 的旧卷建索引会失败；条件仲裁逻辑不依赖它）。
3. **无鉴权/身份体系**：`reviewer` 仅记录字段；仍无业务级操作事件流与
   跨请求队列（SQLite 单文件适合小组单机）。
4. **Schema 演进仍靠 `Base.metadata.create_all`**，未引入 Alembic；本轮
   未改表结构（只改事务/SQL 写法与连接参数），旧卷可直接使用。
5. 音韵数据仍为录入驱动（字符串精确同韵、平仄别名归一），无韵书映射与
   自动注音；无独立前端，试用界面为 Swagger `/docs`。
6. 本轮实测后为便于干净交接，已将挂载卷 `data/shenyin.db` 重置为仅含
   种子数据的状态（`data/*.db` 在 `.gitignore` 中）；如需保留本轮演示
   数据可重新运行 `scripts/review_order_demo.py`。

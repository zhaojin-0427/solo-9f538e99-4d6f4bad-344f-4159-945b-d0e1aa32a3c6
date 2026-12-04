# 戏班审音 API（FastAPI + SQLite + Docker Compose）

戏班改完唱词后，编校要为一折戏的句末韵脚定音。本服务把审音规则做成可调用的
API：录入每句唱词、句末词的**词义编号**与所需**平仄**，为每个词义维护若干
**候选读法**（各带**韵部**与**平仄**），自动求解“读法合平仄、段内同韵、
同词义跨段同读法”的约束，并支持编校确认/更正、无解牵连排查与按唱段分批入账。

启动后直接打开 **http://localhost:8000/docs** 即可在 Swagger UI 中试用全部接口。

---

## 1. 领域模型与规则

| 概念 | 字段/资源 | 说明 |
|---|---|---|
| 折戏 Act | `act_code` | 一次审音的范围（一折） |
| 唱段 Passage（“段”） | `passage_code` | 含若干句；**段内各句末须同韵** |
| 句 Line | `line_code`、`text`（唱词）、`sense_code`、`required_tone` | 每句记录句末词词义编号与所需平仄（`平`/`仄`） |
| 词义 WordSense | `code`（词义编号）、`word`、`meaning` | 句末词的一个义项；**同一词义跨唱段只能用同一读法** |
| 候选读法 Reading | `reading`、`rhyme_group`（韵部）、`tone`（平仄） | 一个词义可有多个候选（异读/争议读法） |
| 定音 Decision | `reading_id`、`action=confirm/correct` | 编校确认或更正后的唯一读法，存入 SQLite |
| 核对 Review | `status=open/resolved/abandoned` | 标记“一处在核对”，可带拟议读法并预览 |
| 入账 LedgerEntry | 每唱段一条，含韵部与定音快照 | 唱段确认入账记录 |

**求解原理（连通分量 = 牵连单元）**：把“唱段”和“词义”作为二分图两侧节点、
“某句使用某词义”作为边。段内同韵 + 共享词义同读法的等式约束沿图传递，因此
每个连通分量内所有唱段、所有词义必须共用**同一个韵部**（直接共用或经链条间接
共用都算牵连）。求解时为每个分量取各词义“平仄合格读法”韵部集合的交集，再与
已有定音钉住的韵部求交：

- 交集非空 → 有解，给出一个合法分配，并逐个读法判断它是否仍能出现在某个全折解中
  （即审计接口里的 `compatible_with_act`）；
- 交集为空或平仄矛盾 → 无解，返回 `409 no_solution` 与该分量全部
  `implicated_passages`（牵连唱段）和结构化 `conflicts`，且**不写入任何更改、
  保留原定音**。

查询某词义候选时，以**其他词义的已定音**为锚点（本词义自身当前定音不固定），
所以编校看到的是“与全折其他定音仍能搭配”的真实可选空间。

**分批入账隔离**：入账某唱段时，只检查它所属连通分量——分量内若有 `open`
核对则 `409 review_in_progress`；分量内词义未定音则 `409 unset_senses`；
其他连通分量（与该处无直接/间接共用词义）的唱段不受影响，可先行入账。

---

## 2. 快速开始（Docker Compose，推荐）

环境需要 Docker Engine 与 Compose v2：

```bash
docker compose up --build
```

容器首次启动会自动执行 `python -m app.seed`，幂等灌入两折演示戏档与 4 条
种子定音（已有定音保留）。然后：

-  Swagger 文档：http://localhost:8000/docs
-  健康检查：http://localhost:8000/health
-  数据库文件：宿主机 `./data/shenyin.db`（挂载进容器 `/app/data`）

停止：`docker compose down`；清空演示数据重来：`rm -f data/shenyin.db && docker compose up --build`
（或 `docker compose run --rm api python -m app.seed --reset`）。

---

## 3. 本地开发运行（不用 Docker）

需要 Python 3.11+：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# 初始化演示数据（写入 ./data/shenyin.db；--reset 可清空重建）
python -m app.seed
# 或：python -m app.seed --reset

# 启动 API
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

打开 http://localhost:8000/docs 。数据库位置可用环境变量覆盖：

```bash
DATABASE_URL="sqlite:////tmp/shenyin.db" python -m app.seed --reset
DATABASE_URL="sqlite:////tmp/shenyin.db" uvicorn app.main:app --port 8000
```

---

## 4. /docs 推荐试用路线（随包演示数据）

种子数据包含两折：

- `zhe-chunyuan`《春院》审音演示折（可解，两个互不共用词义的分量）：
  - 分量 C1：`CD-01`、`CD-02` 共用词义 `YX-XING-01`（行：`xíng` 中东·平 /
    `háng` 江阳·平），被已入账的 `风`（中东）、`青`（中东）约束到中东韵；
    `YX-XING-01` 故意未定音。
  - 分量 C2：`CD-03`（花/纱 → 发花），与 C1 无任何共用词义，且四个辅词义
    已有种子定音。
- `zhe-wujie`《错韵》无解示例折：`CD-X1` 被“风”逼到中东、`CD-X2` 被“阳”
  逼到江阳，两段又经共用词义 `YX-XING-02` 链在一起 → 全折无解。

在 Swagger 里按此顺序操作（也可用 `scripts/walkthrough.py` 自动走一遍）：

1. `GET /api/acts/zhe-chunyuan/audit` —— 看每句候选：`RD-XING-XING`
   （xíng·中东）`compatible_with_act=true`，`RD-XING-HANG`（háng·江阳）
   为 `false`。
2. `POST /api/senses/YX-XING-01/check`，body 选 `{"reading_code":"RD-XING-HANG"}`
   —— 发起“核对中”，响应 `preview.feasible=false`，
   `implicated_passages=["CD-01","CD-02"]`。
3. `POST /api/passages/CD-03/ledger` —— 无关分量的唱段**先入账成功**（发花）。
4. `POST /api/passages/CD-01/ledger` —— 返回 `409 review_in_progress`。
5. `POST /api/reviews/{review_id}/resolve`，body
   `{"reading_code":"RD-XING-XING","action":"confirm"}` —— 核对完成、定音落库。
6. `POST /api/passages/CD-01/ledger`、`POST /api/passages/CD-02/ledger` ——
   两段均以中东韵入账；`GET /api/acts/zhe-chunyuan/ledger` 可查 3 条记录。
7. `POST /api/senses/YX-XING-01/decision`，body
   `{"reading_code":"RD-XING-HANG","action":"correct"}` —— 返回
   `409 no_solution`，带牵连唱段与冲突明细，`current_decision` 仍是 xíng；
   再 `GET /api/senses/YX-XING-01` 确认**原定音保留**。
8. `GET /api/acts/zhe-wujie/audit` —— 无解折 `feasible=false`，
   组件 `conflicts` 含 `rhyme_clash` 诊断与牵连唱段。

一键自动化走查（服务已在 8000 端口且库为种子状态时）：

```bash
python3 scripts/walkthrough.py http://127.0.0.1:8000
```

### 4.1 核对确认/放弃的两种入账顺序（并发修复演示）

`resolve` 与 `abandon` 对同一条核对构成竞争。修复后以 SQL 条件更新
（`UPDATE reviews ... WHERE id=? AND status='open'`，按 `rowcount` 仲裁）
保证两种先后顺序都落到一致状态：

| 落库顺序 | 落败方响应 | 最终状态 |
|---|---|---|
| 放弃先落库 | 迟到的 `resolve` → `409 review_closed`（回显 `status=abandoned`） | 旧核对 `abandoned`；本次定音不写、内联补录候选随事务回滚；**放弃后重新发起的新核对保持 `open`**，牵连唱段入账仍返回 `409 review_in_progress`，直到新核对结束 |
| 确认先落库 | 迟到的 `abandon` → `200`，`outcome=already_resolved`，响应附当前 `decision` | 核对保持 `resolved`、定音保留；迟到放弃不会把状态覆盖成 `abandoned`；唱段可按定音入账 |

另外两条不变量：

- **补录候选随成功定音一起保存**：`resolve` 请求体内联 `reading` 时，新候选在
  只读试算阶段不入库（以内存覆盖参与求解），试算通过、状态认领胜出后才与
  `Decision` 同一事务提交；任何失败（核对被放弃、无解、认领失败）都整体回滚。
- **核对无解时保留原定音与开放状态**：`resolve` 在写入前试算、写入后还会用
  落库时刻的全部定音（含并发提交的其他定音）复核一次；无解返回
  `409 no_solution`，原定音不动，核对仍是 `open`，编校可改拟议或放弃。

一键演示脚本（仅标准库，自建带时间戳的独立演示折，可重复执行；含 8 对
真实 HTTP 线程的 resolve/abandon 竞争仲裁）：

```bash
docker compose up --build          # 挂载 ./data:/app/data，入口自动 seed
python3 scripts/review_order_demo.py http://127.0.0.1:8000
# 实测输出：31 项断言全部通过（顺序一 14 项、顺序二+补录失败 11 项、
# /docs 2 项、并发仲裁 4 项），竞争中每个词义都有唯一赢家且终态一致。
```

也可以直接在 http://localhost:8000/docs 按 `POST /api/reviews/{id}/abandon`
与 `POST /api/reviews/{id}/resolve` 的中文说明手工复演。

---

## 5. 主要接口

| 方法 & 路径 | 作用 |
|---|---|
| `POST /api/acts` | 录入/upsert 整折档案（折、词义+候选读法、唱段+句），按编号幂等 |
| `GET /api/acts` / `GET /api/acts/{code}` | 折列表 / 全量档案 |
| `GET /api/acts/{code}/audit` | **核心查询**：各句全部候选读法及 `tone_matches_line`、`tone_eligible`、`compatible_with_act`、`is_current_decision`，附分量解与冲突 |
| `GET /api/passages/{code}/audit` | 单唱段视角的审音结果（含整个牵连分量） |
| `POST /api/senses/{code}/check` | 发起/更新一处核对（可带 `reading_id`/`reading_code` 拟议读法，返回可行性预览）；已有 open 核对时复用并更新 |
| `POST /api/reviews/{id}/resolve` | 核对后确认/更正（请求体同 decision，支持内联补录候选）；试算只读、落库时按最新定音复核，再以条件 UPDATE 原子认领**本条**核对。核对已被放弃先落库 → `409 review_closed`，定音与补录候选整体回滚；无解 → `409 no_solution` 且核对保持 `open` |
| `POST /api/reviews/{id}/abandon` | 放弃核对：`open→abandoned` 条件更新原子落库（`outcome=abandoned`）；重复放弃幂等（`already_abandoned`）；若确认已先落库则**不覆盖** resolved，返回 200 `outcome=already_resolved` 并回显 `decision` |
| `POST /api/senses/{code}/decision` | 直接确认/更正；读法三选一：`reading_id` / `reading_code` / 内联 `reading`（当场补候选） |
| `GET /api/senses/{code}` | 词义详情（候选、当前定音、开放核对） |
| `POST /api/passages/{code}/ledger` | 唱段确认入账（核对状态/定音/可行性三道检查；重复确认幂等；定音变更后旧快照标记 `stale`，再次确认刷新版本） |
| `GET /api/acts/{code}/ledger` | 折内入账记录与快照 |
| `GET /health`、`GET /api` | 健康检查、接口目录 |

### 录入请求示例

```bash
curl -X POST http://localhost:8000/api/acts -H 'Content-Type: application/json' -d '{
  "act_code": "zhe-demo",
  "title": "我的折子",
  "senses": [
    {"code": "S-XING", "word": "行", "meaning": "行走",
     "readings": [
       {"code": "R-XING", "reading": "xíng", "rhyme_group": "中东", "tone": "平"},
       {"code": "R-HANG", "reading": "háng", "rhyme_group": "江阳", "tone": "平"}
     ]}
  ],
  "passages": [
    {"code": "P1", "title": "第一段", "order": 1, "lines": [
      {"code": "L1", "order": 1, "text": "曲径寻芳缓缓行",
       "sense_code": "S-XING", "required_tone": "平"}
    ]}
  ]
}'
```

平仄接受 `平/仄` 及 `ping/ze/平声/仄声` 等别名（见 `app/solver.py` 的
`normalize_tone`）；韵部为自由文本（可填十三辙/曲韵韵部名），按字符串精确同韵
判定。

### 409 无解响应结构（节选）

```json
{
  "error": "no_solution",
  "message": "读法「háng（阳平）」（江阳·平）与全折其他定音及句末平仄搭配无解；已保留原定音，本次更改未入账。",
  "sense_code": "YX-XING-01",
  "proposed_reading": {"reading_code": "RD-XING-HANG", "rhyme_group": "江阳", "tone": "平"},
  "current_decision": {"reading_code": "RD-XING-XING", "rhyme_group": "中东", "tone": "平"},
  "implicated_passages": ["CD-01", "CD-02"],
  "conflicts": [{"type": "fixed_rhyme_clash", "message": "...", "implicated_passages": ["CD-01", "CD-02"]}]
}
```

错误码还有：`review_in_progress`（409，含 `checking_senses`）、
`unset_senses`（409，含 `missing_senses`）、`review_closed`（409：对已结束
核对重复 resolve，或竞争中确认的条件认领失败；负载含当前 `review` 终态）、
`not_found`（404）、`reading_not_found`（404）、`code_conflict`（409）；
请求体校验失败由 FastAPI 返回 422。注意 `abandon` 对已 resolved 的核对
按幂等 reconcile 返回 200（`outcome=already_resolved`）而非 409，以保证
迟到放弃不覆盖已确认状态。

---

## 6. 测试与自测

```bash
pip install -r requirements-dev.txt
python -m pytest -q          # 28 个用例：求解器规则 + API 全流程 + 持久化 + 核对竞争回归
```

`tests/test_solver.py` 覆盖平仄过滤、跨句矛盾、连通分量拆分、同韵链条冲突、
定音钉韵冲突等；`tests/test_api.py` 用临时 SQLite + TestClient 覆盖录入校验、
审计候选、核对/隔离入账/确认/错误更正保留原定音、内联新读法事务回滚、
跨进程重启持久化与 `/docs`；`tests/test_review_race.py`（本轮新增 8 个）覆盖
放弃后重新发起、迟到旧确认 `409 review_closed` 且补录候选回滚、新核对继续挡账、
确认先落库后迟到放弃回显 resolved、内联可行候选随定音保存、无解保留原定音与
开放核对、重复放弃幂等、双会话确定性交错，以及 12 对多线程
resolve/abandon 竞争的唯一赢家不变量（重复运行稳定）。

`scripts/walkthrough.py` 是对**真实 uvicorn 进程**的 24 项 HTTP 断言走查；
`scripts/review_order_demo.py` 是本轮新增的两种入账顺序 + 并发仲裁演示
（31 项断言，标准库实现，可对 Docker Compose 栈直接运行）。

## 7. 目录结构

```
app/
  main.py        # FastAPI 工厂、路由、异常处理
  schemas.py     # Pydantic 录入/决策 schema 与校验
  models.py      # SQLAlchemy ORM（8 张表）
  database.py    # 引擎/会话/SQLite 地址
  solver.py      # 纯约束求解：平仄过滤、连通分量、韵部交集、冲突诊断
  service.py     # 录入 upsert、审计组装、定音/核对/入账工作流与事务
  demo_data.py   # 两折演示戏档（原创拟古唱词）
  seed.py        # 幂等种子脚本（--reset 可重建）
scripts/
  docker-entrypoint.sh
  walkthrough.py        # 真实 HTTP 端到端走查（24 项断言）
  review_order_demo.py  # 确认/放弃两种入账顺序 + 并发仲裁演示（31 项断言）
tests/                  # pytest 单元 + API + 竞争回归（28 个用例）
  conftest.py  test_solver.py  test_api.py  test_review_race.py
Dockerfile  docker-compose.yml  requirements.txt  requirements-dev.txt
```

## 8. 已知边界

- 韵部按录入字符串精确匹配，未内置韵书/十三辙映射与多音字自动注音；
- 平仄为句末单字二分类（平/仄），未建模句内平仄谱；
- 暂无鉴权与编校身份控制（`reviewer` 仅为记录字段）；核对确认/放弃的状态
  转移已用 SQLite 条件 UPDATE 做原子仲裁（写锁等待 30s），可正确处理两个
  编校的确认/放弃竞争，但未做跨请求的业务级排队/审计事件流；
- 定音/入账保留当前状态与快照，未做完整的操作审计历史（入账快照有版本号与
  `stale` 标记）；
- 表结构由 `Base.metadata.create_all` 建立，未引入 Alembic 迁移。

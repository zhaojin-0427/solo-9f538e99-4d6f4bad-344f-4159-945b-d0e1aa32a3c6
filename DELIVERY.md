# 交付报告：戏班审音 API（FastAPI + SQLite + Docker Compose）

交付日期：2026-12-04　工作目录：`/workspace`（git 分支 `main`，基线提交 `2d241b1`）

---

## 一、需求对照与已实现内容

| 任务要求 | 实现位置 | 状态 |
|---|---|---|
| 用 FastAPI 做审音 API，从 `/docs` 试用 | `app/main.py`（应用工厂 + 14 个路由），`GET /` 跳转 `/docs`，Swagger 中文说明 | ✅ |
| 录入每句的唱段、句末词词义编号、所需平仄 | `POST /api/acts`（`schemas.ActImport`：折→唱段 Passage→句 Line；`text` 唱词、`sense_code` 词义编号、`required_tone` 平仄）；按编号 upsert，带引用/重复/平仄校验（422） | ✅ |
| 给各词义填候选读法及各自韵部和平仄 | `models.WordSense/Reading`、`schemas.SenseIn/ReadingIn`；一个词义可挂多个候选读法（`reading`、`rhyme_group`、`tone`） | ✅ |
| 读法得合该句平仄 | `solver.tone_eligible_readings`：读法平仄须满足该词义出现的**每一句**；API 候选带 `tone_matches_line`、`tone_eligible` 标记 | ✅ |
| 每段句末须同韵 | 求解器对每个唱段做韵部等式约束；由“段内同韵 + 同词义跨段同读法”推出**连通分量内共用一个韵部**，以韵部集合交集求解 | ✅ |
| 同一词义跨段只用同一读法 | 词义是 CSP 唯一变量、`Decision` 对 `sense_id` 唯一；求解器每个词义只分配一个 reading；写入定音即全局锚点 | ✅ |
| 查唱段时列出各句仍能和全折搭配的读法 | `GET /api/acts/{code}/audit` 与 `GET /api/passages/{code}/audit`：每句列出全部候选，标注 `compatible_with_act`（以**其他词义已定音**为锚点、本词义可更正时仍存在全折解）、`is_current_decision`，并返回分量解与冲突 | ✅ |
| 编校确认或更正某词义读法，与入账时其他定音一并核对 | `POST /api/senses/{code}/decision` 与 `POST /api/reviews/{id}/resolve`：用“现有全部定音 + 本次拟议”求解牵连分量，通过才原子写入；支持 `reading_id`/`reading_code`/内联新读法三种指定方式与 `confirm/correct` 动作推断 | ✅ |
| 无解就列出这一处牵连的唱段，保留原定音 | 冲突返回 `409 no_solution`，负载含 `implicated_passages`（所在连通分量全部唱段，即直接/间接共用词义的牵连范围）、`conflicts`（结构化诊断）、`current_decision`、`proposed_reading`；判定在写入前，请求会话回滚，**原定音不动**（有专项测试验证内联新读法也随回滚消失） | ✅ |
| 一处在核对，无直接/间接共用词义的唱段仍可先确认入账 | `Review`（open/resolved/abandoned）+ `POST /api/senses/{code}/check`（带拟议读法与可行性预览）；`POST /api/passages/{code}/ledger` 只检查本唱段所在分量：分量内有 open 核对→`409 review_in_progress`，有未定音词义→`409 unset_senses`；其他分量正常入账。演示折 C2（CD-03 花/纱）在 C1 核对期间成功入账 | ✅ |
| 用 SQLite 存唱词和定音 | SQLAlchemy 2.0 + SQLite，8 张表：`acts / passages / lines / word_senses / readings / decisions / reviews / ledger_entries`；默认 `./data/shenyin.db`，`DATABASE_URL` 可覆盖；有跨进程重启持久化测试 | ✅ |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim）、`docker-compose.yml`（8000 端口、`./data` 挂载、健康检查）、`scripts/docker-entrypoint.sh`（启动前幂等 `python -m app.seed` 再启 uvicorn） | ✅ 文件齐备；⚠️ 本沙箱无 Docker 运行时，未实际构建（见第四节） |
| 交付前核对改动并自测关键功能，写明已实现/实测/待补 | 本报告；20 个 pytest 用例 + 24 项真实 HTTP 走查全部通过 | ✅ |

### 关键设计：连通分量即“牵连单元”

把唱段与词义建成二分图（句是边）。段内句末同韵、共享词义只能有一个读法，
两条等式约束沿图传递，因此一个连通分量内所有唱段必须同韵。求解退化为：

```
分量可行韵部 = ∩ 每个词义“平仄合格候选读法”的韵部集合
             ∩ 各已定音读法钉住的韵部
```

交集非空即有解，并可逐读法判断它是否参与某个解；交集为空或平仄矛盾即无解，
诊断会给出“哪个唱段被哪个词义逼到哪个韵部”的链条（`rhyme_clash`）或
定音韵部冲突（`fixed_rhyme_clash`）、平仄冲突（`decision_tone_mismatch` /
`no_tone_eligible_reading`）。这与“直接或间接共用词义”的业务表述严格对应，
也天然支持按分量隔离入账。

---

## 二、已实现的 API（`/docs` 可见全部中文说明）

- 系统：`GET /`（→/docs）、`GET /health`、`GET /api`（目录）
- 录入/档案：`POST /api/acts`、`GET /api/acts`、`GET /api/acts/{act_code}`
- 审音查询：`GET /api/acts/{act_code}/audit`、`GET /api/passages/{passage_code}/audit`
- 核对/定音：`POST /api/senses/{sense_code}/check`、
  `POST /api/reviews/{review_id}/resolve`、`POST /api/reviews/{review_id}/abandon`、
  `POST /api/senses/{sense_code}/decision`、`GET /api/senses/{sense_code}`
- 入账：`POST /api/passages/{passage_code}/ledger`、`GET /api/acts/{act_code}/ledger`

错误约定：业务冲突 409（`no_solution / review_in_progress / unset_senses /
review_closed / code_conflict`），资源不存在 404，读法归属错误 404，
请求体校验 422。

随包演示数据（`app/demo_data.py`，原创拟古唱词）：

1. `zhe-chunyuan`《春院》：C1=`CD-01/CD-02` 共用 `YX-XING-01`（行：xíng 中东平 /
   háng 江阳平），被已种子定音的“风/青”（中东）约束；C2=`CD-03`（花/纱→发花）
   与 C1 无共用词义。种子预置风/青/花/纱 4 条定音，“行”留待编校操作。
2. `zhe-wujie`《错韵》：`CD-X1` 被“风”逼到中东、`CD-X2` 被“阳”逼到江阳，
   经共用“行”链合 → 全折无解，用于查看牵连唱段诊断。

---

## 三、实测记录（均在本交付环境真实执行）

环境：Debian 12 / Python 3.11.2（无系统 pip，已 bootstrap pip 并装用户态依赖：
fastapi 0.165.1、uvicorn、sqlalchemy 2.1.9、pydantic 2.14.4、pytest 9.2.0、httpx）。

1. **静态检查**：`python -m compileall app scripts tests` → `COMPILE_OK`；
   `sh -n scripts/docker-entrypoint.sh` → 语法 OK；
   `docker-compose.yml` 经 PyYAML 解析，服务/端口/`DATABASE_URL=sqlite:////app/data/shenyin.db`/
   `./data:/app/data` 挂载/healthcheck 字段核对无误。
2. **自动化测试**：`python -m pytest -v` → **20 passed**（约 2.7s）。
   - `tests/test_solver.py`（8 个）：平仄别名归一、平仄过滤、同词义跨句平仄矛盾、
     二分图分量拆分、共享词义的跨段同韵链条冲突、韵部对齐有解、其他定音收窄候选、
     定音平仄不符。
   - `tests/test_api.py`（12 个）：health/docs/openapi、空列表、录入引用/平仄校验、
     决策三选一校验、审计候选兼容性、无解折牵连诊断、**完整工作流
     （核对预览冲突→无关唱段先入账→牵连唱段被阻→resolve 正解→三段入账→
     错误更正 409 且保留 xíng 原定音）**、未定音阻止入账、内联新读法可行与
     冲突回滚、放弃核对、跨 app 重启 SQLite 持久化。
3. **真实 HTTP 端到端走查**：用临时库 `sqlite:////tmp/shenyin-verify.db` 执行
   `python -m app.seed --reset` 后，后台启动
   `python -m uvicorn app.main:app --host 127.0.0.1 --port 8123`，运行
   `python3 -I scripts/walkthrough.py http://127.0.0.1:8123` →
   **24 项断言全部 ✅（24 通过，0 失败）**。
4. **文档与接口抽查（curl）**：`GET /docs` → `200 text/html`（含 swagger）；
   `/openapi.json` → 13 个路径全部注册；重复触发错误更正
   `POST /api/senses/YX-XING-01/decision {"reading_code":"RD-XING-HANG"}`
   → `HTTP 409`，`error=no_solution`，`implicated_passages=['CD-01','CD-02']`，
   `current_decision=RD-XING-XING（中东）`，冲突类型 `fixed_rhyme_clash`。
   uvicorn 日志无 Traceback/500（仅有预期的 409 记录）。
5. **SQLite 落库直查**：8 张表齐全；行数 acts=2、passages=5、lines=10、
   word_senses=8、readings=10、decisions=5、reviews=1、ledger_entries=3；
   定音为 4 条种子 + `YX-XING-01→RD-XING-XING(confirm)`；
   入账 `CD-01=中东 v1 stale=0`、`CD-02=中东 v1`、`CD-03=发花 v1`；
   核对记录 #1 为 `resolved`、`preview_feasible=0`、拟议读法
   `RD-XING-HANG（江阳·平）`——与业务叙事完全一致。
6. **按文档默认路径复验**：删除临时产物后执行 `python -m app.seed --reset`
   （生成 `./data/shenyin.db`），以文档中的默认命令
   `uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动，再次运行
   `scripts/walkthrough.py http://127.0.0.1:8000` → **24/24 通过**。
   复验后已停止服务器并删除运行态 `data/shenyin.db` 与 `__pycache__/.pytest_cache`，
   交付目录只保留源码与 `data/.gitkeep`（`*.db`、缓存均在 `.gitignore` 中）。

复现命令：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python -m app.seed --reset
uvicorn app.main:app --host 0.0.0.0 --port 8000
python3 scripts/walkthrough.py http://127.0.0.1:8000
# 或在有 Docker 的机器上：
docker compose up --build   # 然后打开 http://localhost:8000/docs
```

---

## 四、待补事项 / 已知限制

1. **Docker Compose 未在本沙箱实际启动**：该环境没有 `docker`/`podman`/容器
   socket（`docker: command not found`），故只做了 compose YAML 解析与
   Dockerfile/入口脚本的静态核对；应用本身已用同款 uvicorn 命令与默认 SQLite
   路径完整实测。请在装有 Docker Engine + Compose v2 的环境执行
   `docker compose up --build` 做一次容器复验（入口会自动 seed，`/docs` 可直接试用）。
2. **无鉴权与多人并发控制**：`reviewer` 仅为记录字段，未做登录/权限；SQLite
   单文件 + 请求级会话，未加写锁/队列，适合编校小组单机或少量并发。
3. **Schema 演进**：建表用 `Base.metadata.create_all`，未引入 Alembic；后续字段
   变更需要补迁移脚本。
4. **音韵数据为录入驱动**：韵部按字符串精确同韵判定，平仄归一支持
   `平/仄/平声/仄声/ping/ze` 等别名，但未内置十三辙/中原音韵韵表、多音字
   自动注音或句内平仄谱；候选读法的韵部/平仄由录入人（或后续导入器）负责。
5. **审计历史较轻**：定音只保留当前值与 `updated_at`；入账每唱段一条记录，
   含快照、`version` 与 `stale` 标记（定音变更后旧快照标 stale，重新入账刷新
   版本），尚未做不可变的逐次操作事件流。
6. **无独立前端**：试用界面即 FastAPI 自带 Swagger `/docs`（任务指定的试用方式）；
   未开发编校专用页面。
7. 演示唱词为说明规则用的原创拟古短句，不代表真实剧目校勘数据；接入真实戏档时
   用 `POST /api/acts` 批量导入即可，编号体系需在导入前统一。

## 五、交付文件清单

```
Dockerfile / docker-compose.yml / requirements.txt / requirements-dev.txt
README.md / DELIVERY.md / pytest.ini / .gitignore / .dockerignore
app/
  __init__.py  main.py  schemas.py  models.py  database.py
  solver.py    service.py  demo_data.py  seed.py
scripts/
  docker-entrypoint.sh  walkthrough.py
tests/
  conftest.py  test_solver.py  test_api.py
data/.gitkeep
```

改动均在 `/workspace` 工作区（当前为未跟踪的新文件，基线为 `main` 最新提交
`2d241b1`）。按约定未自行创建 git 提交；如需入库可再执行提交。

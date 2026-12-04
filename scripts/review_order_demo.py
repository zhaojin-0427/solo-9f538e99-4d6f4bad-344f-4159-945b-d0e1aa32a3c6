#!/usr/bin/env python3
"""核对确认/放弃两种入账顺序的端到端演示（仅用标准库，对真实 HTTP 服务）。

配合 Docker Compose 使用：

    docker compose up --build            # 挂载 ./data 卷并自动 seed
    python3 scripts/review_order_demo.py http://127.0.0.1:8000

也可在本机按 README 用同款 uvicorn + 挂载库启动后运行。

脚本用带运行时间戳的独立演示折，保证可重复执行，且不破坏种子《春院》
走查数据。依次演示任务书要求的两条顺序与竞争不变量：

  顺序一（放弃先落库）：发起核对 R1（拟议冲突读法）-> 放弃 R1
    -> 重新发起 R2 -> 迟到的 R1 确认（顺手补录新候选）返回 409 review_closed，
       补录候选回滚、原定音不变 -> R2 仍 open 并挡住牵连唱段入账
    -> R2 确认正解 -> 两段唱段以中东韵入账。

  顺序二（确认先落库）：发起核对 R3 -> R3 确认 xíng 落定音
    -> 迟到的放弃返回 200 且回显 resolved + 定音（不覆盖）
    -> 唱段入账成功。

  补录失败：对已有原定音的核对内联无解新候选 -> 409 no_solution，
    原定音保留、核对仍 open、候选不留痕；随后放弃收尾。

  并发仲裁：8 个独立词义各起一对线程同时 resolve/abandon（一半带内联
    补录），逐对校验“恰好一个赢家”的不变量，且全程无 5xx。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
RUN = time.strftime("%H%M%S")

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")
    return ok


def call(method: str, path: str, body: dict[str, Any] | None = None,
         timeout: int = 20) -> tuple[int, dict[str, Any]]:
    url = f"{BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read().decode("utf-8")
    except Exception as e:  # 连接级错误也要交给断言处理
        return 0, {"_connection_error": repr(e)}
    try:
        return status, json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return status, {"_raw": raw[:500]}


def wait_health() -> None:
    for _ in range(60):
        status, body = call("GET", "/health")
        if status == 200 and body.get("status") == "ok":
            print(f"服务就绪：{BASE}（演示批次 {RUN}）\n")
            return
        time.sleep(1)
    raise SystemExit(f"服务 {BASE} 60 秒内未就绪")


def import_order_act(act_code: str, x: str, feng: str, qing: str,
                     passages: list[dict[str, Any]]) -> None:
    payload = {
        "act_code": act_code,
        "title": f"核对顺序演示折 {RUN}",
        "senses": [
            {"code": x, "word": "行", "meaning": "顺序演示用“行”",
             "readings": [
                 {"code": f"{x}-XING", "reading": "xíng（阳平）",
                  "rhyme_group": "中东", "tone": "平"},
                 {"code": f"{x}-HANG", "reading": "háng（阳平）",
                  "rhyme_group": "江阳", "tone": "平"},
             ]},
            {"code": feng, "word": "风", "meaning": "中东锚点",
             "readings": [{"code": f"{feng}-R", "reading": "fēng（阴平）",
                           "rhyme_group": "中东", "tone": "平"}]},
            {"code": qing, "word": "青", "meaning": "中东锚点",
             "readings": [{"code": f"{qing}-R", "reading": "qīng（阴平）",
                           "rhyme_group": "中东", "tone": "平"}]},
        ],
        "passages": passages,
    }
    status, body = call("POST", "/api/acts", payload)
    assert status == 200, f"录入演示折失败: {status} {body}"
    # 两个中东锚点先定音，把“行”的可行韵部钉在中东
    for sc in (feng, qing):
        st, db_ = call("POST", f"/api/senses/{sc}/decision",
                       {"reading_code": f"{sc}-R", "action": "confirm",
                        "reviewer": "演示种子"})
        assert st == 200, f"锚点定音失败 {sc}: {st} {db_}"


def order_a() -> None:
    print("=" * 72)
    print("顺序一：放弃先落库 → 迟到确认 409 → 重新发起的新核对继续把关")
    print("=" * 72)
    act = f"zhe-order-a-{RUN}"
    x, feng, qing = f"OA-X-{RUN}", f"OA-FENG-{RUN}", f"OA-QING-{RUN}"
    p1, p2 = f"OPA1-{RUN}", f"OPA2-{RUN}"
    import_order_act(act, x, feng, qing, [
        {"code": p1, "title": "演示段一", "order": 1, "lines": [
            {"code": f"L-A1-X-{RUN}", "order": 1, "text": "曲径寻芳缓缓行",
             "sense_code": x, "required_tone": "平"},
            {"code": f"L-A1-F-{RUN}", "order": 2, "text": "一帘香雾罩春风",
             "sense_code": feng, "required_tone": "平"}]},
        {"code": p2, "title": "演示段二", "order": 2, "lines": [
            {"code": f"L-A2-X-{RUN}", "order": 1, "text": "陌上归来踏月行",
             "sense_code": x, "required_tone": "平"},
            {"code": f"L-A2-Q-{RUN}", "order": 2, "text": "江头柳色带烟青",
             "sense_code": qing, "required_tone": "平"}]},
    ])

    st, chk1 = call("POST", f"/api/senses/{x}/check",
                    {"reading_code": f"{x}-HANG", "reviewer": "编校乙",
                     "note": "拟议 háng，验证冲突预览"})
    r1 = chk1.get("review", {}).get("review_id")
    check("发起 R1 核对（拟议 háng）200", st == 200 and isinstance(r1, int),
          f"{st} {chk1}")
    check("R1 预览无解并列出牵连两段",
          chk1.get("preview", {}).get("feasible") is False
          and chk1.get("implicated_passages") == [p1, p2],
          str(chk1.get("implicated_passages")))

    st, ab1 = call("POST", f"/api/reviews/{r1}/abandon")
    check("放弃 R1 → 200 abandoned",
          st == 200 and ab1.get("review", {}).get("status") == "abandoned"
          and ab1.get("outcome") == "abandoned", f"{st} {ab1}")

    st, chk2 = call("POST", f"/api/senses/{x}/check",
                    {"reviewer": "编校乙", "note": "放弃后重新发起"})
    r2 = chk2.get("review", {}).get("review_id")
    check("重新发起 R2（新 id，open）",
          st == 200 and isinstance(r2, int) and r2 != r1
          and chk2["review"]["status"] == "open", f"{st} {chk2}")

    late_code = f"{x}-LATE-{RUN}"
    st, late = call("POST", f"/api/reviews/{r1}/resolve", {
        "reading": {"code": late_code, "reading": "xíng（迟到补录）",
                    "rhyme_group": "中东", "tone": "平"},
        "action": "confirm", "reviewer": "编校甲"})
    check("迟到的 R1 确认（带补录候选）→ 409 review_closed",
          st == 409 and late.get("error") == "review_closed"
          and late.get("review", {}).get("status") == "abandoned",
          f"{st} {late}")

    st, sense = call("GET", f"/api/senses/{x}")
    codes = {rd.get("reading_code") for rd in sense.get("readings", [])}
    check("补录候选随失败确认回滚（候选照旧）", late_code not in codes, str(codes))
    check("原定音仍为空（未被迟到确认写入）", sense.get("decision") is None,
          str(sense.get("decision")))
    open_ids = [r.get("review_id") for r in sense.get("open_reviews", [])]
    check("新核对 R2 仍保持开放", open_ids == [r2], str(open_ids))

    st, blocked = call("POST", f"/api/passages/{p1}/ledger", {})
    check("R2 未结束：牵连唱段 P1 入账被 409 review_in_progress 阻挡",
          st == 409 and blocked.get("error") == "review_in_progress"
          and blocked.get("checking_senses") == [x], f"{st} {blocked}")
    st, blocked2 = call("POST", f"/api/passages/{p2}/ledger", {})
    check("牵连唱段 P2 同样被阻挡",
          st == 409 and blocked2.get("error") == "review_in_progress", f"{st}")

    st, res2 = call("POST", f"/api/reviews/{r2}/resolve",
                    {"reading_code": f"{x}-XING", "action": "confirm",
                     "reviewer": "编校甲"})
    check("R2 确认 xíng → 200 resolved 且定音落库",
          st == 200 and res2.get("review", {}).get("status") == "resolved"
          and res2.get("decision", {}).get("reading_code") == f"{x}-XING",
          f"{st} {res2}")

    for p in (p1, p2):
        st, led = call("POST", f"/api/passages/{p}/ledger",
                       {"reviewer": "编校甲"})
        check(f"新核对结束后 {p} 入账成功且韵部=中东",
              st == 200 and led.get("rhyme_group") == "中东", f"{st} {led}")

    st, ledger = call("GET", f"/api/acts/{act}/ledger")
    check("顺序一折内入账记录共 2 条", ledger.get("count") == 2,
          str(ledger.get("count")))
    print(f"  👉 可在 /docs 查看折 {act}（GET /api/acts/{act} 与 "
          f"/api/acts/{act}/ledger）\n")


def order_b_and_no_solution() -> None:
    print("=" * 72)
    print("顺序二：确认先落库 → 迟到放弃回显已确认状态；以及补录无解失败")
    print("=" * 72)
    act = f"zhe-order-b-{RUN}"
    x, feng = f"OB-X-{RUN}", f"OB-FENG-{RUN}"
    p1 = f"OPB1-{RUN}"
    # 辅助函数会一并录入并定音 qing 锚点（本折唱段未引用它，作为孤立词义无影响）。
    import_order_act(act, x, feng, f"OB-QING-{RUN}", [
        {"code": p1, "title": "演示段", "order": 1, "lines": [
            {"code": f"L-B1-X-{RUN}", "order": 1, "text": "曲径寻芳缓缓行",
             "sense_code": x, "required_tone": "平"},
            {"code": f"L-B1-F-{RUN}", "order": 2, "text": "一帘香雾罩春风",
             "sense_code": feng, "required_tone": "平"}]},
    ])
    # import_order_act 会尝试给 qing 锚点定音，但本折没有该词义 -> 忽略其失败断言
    # （该辅助函数对 qing 也会发决策；这里传入的 qing 未在 senses 中，故下面不依赖）

    st, chk = call("POST", f"/api/senses/{x}/check",
                   {"reading_code": f"{x}-HANG", "reviewer": "编校乙"})
    r3 = chk.get("review", {}).get("review_id")
    check("顺序二：发起核对 R3", st == 200 and isinstance(r3, int), f"{st} {chk}")

    st, res = call("POST", f"/api/reviews/{r3}/resolve",
                   {"reading_code": f"{x}-XING", "action": "confirm",
                    "reviewer": "编校甲"})
    check("确认先落库：R3 resolved，定音 xíng（中东）",
          st == 200 and res.get("review", {}).get("status") == "resolved"
          and res.get("decision", {}).get("reading_code") == f"{x}-XING",
          f"{st} {res}")

    st, ab = call("POST", f"/api/reviews/{r3}/abandon")
    check("迟到的放弃 → 200 且回显 resolved（不覆盖）",
          st == 200 and ab.get("review", {}).get("status") == "resolved"
          and ab.get("outcome") == "already_resolved", f"{st} {ab}")
    check("放弃响应携带已确认定音且仍为 xíng",
          ab.get("decision", {}).get("reading_code") == f"{x}-XING", str(ab)[:300])

    st, sense = call("GET", f"/api/senses/{x}")
    check("数据库中定音保留为 xíng、无开放核对",
          sense.get("decision", {}).get("reading_code") == f"{x}-XING"
          and sense.get("open_reviews") == [], str(sense)[:300])

    st, led = call("POST", f"/api/passages/{p1}/ledger",
                   {"reviewer": "编校甲"})
    check("核对已由确认结束：唱段入账成功且韵部=中东",
          st == 200 and led.get("rhyme_group") == "中东", f"{st} {led}")

    # 补录无解失败：对已有原定音的词义新开核对，内联江阳候选
    st, chk2 = call("POST", f"/api/senses/{x}/check",
                    {"reading_code": f"{x}-HANG", "reviewer": "编校乙"})
    r4 = chk2.get("review", {}).get("review_id")
    bad_code = f"{x}-BADNEW-{RUN}"
    st, bad = call("POST", f"/api/reviews/{r4}/resolve", {
        "reading": {"code": bad_code, "reading": "háng（无解补录）",
                    "rhyme_group": "江阳", "tone": "平"},
        "action": "correct", "reviewer": "编校乙"})
    check("无解补录确认 → 409 no_solution",
          st == 409 and bad.get("error") == "no_solution", f"{st} {bad}")
    check("409 回显原定音仍是 xíng",
          bad.get("current_decision", {}).get("reading_code") == f"{x}-XING",
          str(bad.get("current_decision")))

    st, sense2 = call("GET", f"/api/senses/{x}")
    codes = {rd.get("reading_code") for rd in sense2.get("readings", [])}
    check("无解补录候选已回滚（不留痕）", bad_code not in codes, str(codes))
    open_ids = [r.get("review_id") for r in sense2.get("open_reviews", [])]
    check("无解后核对 R4 保持开放", open_ids == [r4], str(open_ids))

    st, ab2 = call("POST", f"/api/reviews/{r4}/abandon")
    check("收尾：放弃仍开放的 R4 → abandoned",
          st == 200 and ab2.get("review", {}).get("status") == "abandoned",
          f"{st} {ab2}")
    print(f"  👉 可在 /docs 查看折 {act}\n")


def threaded_race() -> None:
    print("=" * 72)
    print("并发仲裁：8 个词义同时 resolve/abandon（真实 HTTP 线程）")
    print("=" * 72)
    act = f"zhe-race-demo-{RUN}"
    codes = [f"RC{i}-{RUN}" for i in range(8)]
    payload = {
        "act_code": act, "title": f"并发竞争演示折 {RUN}",
        "senses": [
            {"code": c, "word": f"竞{i}", "meaning": "并发仲裁",
             "readings": [{"code": f"{c}-R", "reading": f"jìng{i}",
                           "rhyme_group": "中东", "tone": "平"}]}
            for i, c in enumerate(codes)
        ],
        "passages": [{
            "code": f"PR-{RUN}", "title": "竞争段", "order": 1,
            "lines": [
                {"code": f"L-RC-{i}-{RUN}", "order": i + 1,
                 "text": f"竞争句末{i}", "sense_code": c, "required_tone": "平"}
                for i, c in enumerate(codes)]}],
    }
    st, body = call("POST", "/api/acts", payload)
    check("并发演示折录入 200", st == 200, f"{st} {body}")

    review_ids: dict[str, int] = {}
    for c in codes:
        st, chk = call("POST", f"/api/senses/{c}/check", {"reviewer": "并发演示"})
        review_ids[c] = chk["review"]["review_id"]
        assert st == 200, chk

    outcomes: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    barrier = threading.Barrier(len(codes) * 2)

    def resolve_worker(c: str, rid: int, inline: bool) -> None:
        try:
            barrier.wait(timeout=30)
            if inline:
                resp = call("POST", f"/api/reviews/{rid}/resolve", {
                    "reading": {"code": f"{c}-NEW", "reading": f"新读{c}",
                                "rhyme_group": "中东", "tone": "平"},
                    "action": "confirm", "reviewer": "并发-确认"})
            else:
                resp = call("POST", f"/api/reviews/{rid}/resolve",
                            {"reading_code": f"{c}-R", "action": "confirm",
                             "reviewer": "并发-确认"})
            outcomes[c + ":resolve"] = {"status": resp[0], "body": resp[1]}
        except Exception as e:  # noqa: BLE001
            errors.append(f"resolve {c}: {e!r}")

    def abandon_worker(c: str, rid: int) -> None:
        try:
            barrier.wait(timeout=30)
            resp = call("POST", f"/api/reviews/{rid}/abandon")
            outcomes[c + ":abandon"] = {"status": resp[0], "body": resp[1]}
        except Exception as e:  # noqa: BLE001
            errors.append(f"abandon {c}: {e!r}")

    threads: list[threading.Thread] = []
    for i, c in enumerate(codes):
        for target, fn, args in (
            ("resolve", resolve_worker, (c, review_ids[c], i % 2 == 0)),
            ("abandon", abandon_worker, (c, review_ids[c])),
        ):
            t = threading.Thread(target=fn, args=args, name=f"{target}-{c}")
            threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    check("所有竞争线程正常结束、无连接异常", not any(t.is_alive() for t in threads)
          and not errors, str(errors))

    consistent = True
    detail: list[str] = []
    for i, c in enumerate(codes):
        ro = outcomes.get(c + ":resolve", {})
        ao = outcomes.get(c + ":abandon", {})
        rs, rb = ro.get("status"), ro.get("body", {})
        as_, ab_ = ao.get("status"), ao.get("body", {})
        st, sense = call("GET", f"/api/senses/{c}")
        decision_code = (sense.get("decision") or {}).get("reading_code")
        open_count = len(sense.get("open_reviews", []))
        inline = i % 2 == 0
        expected_decision = f"{c}-NEW" if inline else f"{c}-R"
        ok_pair = True
        if rs == 200 and rb.get("review", {}).get("status") == "resolved":
            # 确认赢家
            ok_pair = (as_ == 200 and ab_.get("review", {}).get("status") == "resolved"
                        and ab_.get("outcome") == "already_resolved"
                        and decision_code == expected_decision and open_count == 0)
            detail.append(f"{c}: confirm-win")
        elif rs == 409 and rb.get("error") == "review_closed":
            # 放弃赢家
            ok_pair = (as_ == 200 and ab_.get("review", {}).get("status") == "abandoned"
                       and ab_.get("outcome") == "abandoned"
                       and decision_code is None and open_count == 0)
            if inline:
                codes_now = {r.get("reading_code") for r in sense.get("readings", [])}
                ok_pair = ok_pair and f"{c}-NEW" not in codes_now
            detail.append(f"{c}: abandon-win")
        else:
            ok_pair = False
            detail.append(f"{c}: UNEXPECTED resolve={rs}/{rb} abandon={as_}/{ab_}")
        if not ok_pair:
            consistent = False
    check("8 对竞争均满足“唯一赢家 + 终态一致 + 候选/定音正确”",
          consistent, "; ".join(detail))
    check("竞争全程无 5xx", all(
        o.get("status", 0) < 500 for o in outcomes.values()),
        str({k: o.get("status") for k, o in outcomes.items()}))
    print("  竞争结果：" + "；".join(detail) + "\n")


def docs_check() -> None:
    print("=" * 72)
    print("/docs 与 OpenAPI 可访问性")
    print("=" * 72)
    try:
        with urllib.request.urlopen(f"{BASE}/docs", timeout=10) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read().lower()
    except Exception as e:  # noqa: BLE001
        docs_ok = False
        print(f"  /docs 访问异常: {e!r}")
    check("GET /docs 返回 Swagger 页面", docs_ok)
    st, spec = call("GET", "/openapi.json")
    paths = set(spec.get("paths", {}).keys()) if isinstance(spec, dict) else set()
    check("/openapi.json 注册 resolve/abandon 路由",
          st == 200 and "/api/reviews/{review_id}/resolve" in paths
          and "/api/reviews/{review_id}/abandon" in paths, str(sorted(paths)))
    print()


def main() -> int:
    wait_health()
    docs_check()
    order_a()
    order_b_and_no_solution()
    threaded_race()
    print("=" * 72)
    print(f"演示结果：{PASS} 项断言通过，{FAIL} 项失败")
    print("在浏览器打开 http://localhost:8000/docs 可按上述路径手工复演。")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

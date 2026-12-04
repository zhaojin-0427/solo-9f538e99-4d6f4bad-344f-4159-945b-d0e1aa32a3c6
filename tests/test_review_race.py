"""核对确认/放弃接口的顺序与并发竞争修复回归测试。

覆盖任务书要求的两种入账顺序与边界：

1. 放弃先落库 -> 迟到的旧确认 409 review_closed，补录候选随失败回滚、
   原定音不变；放弃后重新发起的新核对保持 open，牵连唱段仍被
   review_in_progress 阻挡；新核对确认后才可入账。
2. 确认先落库 -> 迟到的放弃不覆盖 resolved，回显已确认状态与定音。
3. resolve 内联补录的可行候选随成功定音一起保存。
4. 核对无解 -> 409 no_solution，保留原定音且核对仍 open。
5. 重复放弃幂等。
6. 服务层双会话确定性交错（精确复现陈旧身份映射窗口）。
7. 多线程同时 resolve/abandon 的原子仲裁不变量。
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import import_demo, reading_code_to_id  # type: ignore

from app import service  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Decision, Review  # noqa: E402
from app.schemas import DecisionIn, ReviewIn  # noqa: E402


XING = "YX-XING-01"


# ---- 顺序场景（HTTP + TestClient） -----------------------------------------

def test_abandon_reinitiate_late_resolve_409_new_review_keeps_gate(
    demo_client: TestClient,
):
    c = demo_client

    # 1) 第一张核对 R1（拟议冲突读法 háng）
    chk1 = c.post(f"/api/senses/{XING}/check",
                  json={"reading_code": "RD-XING-HANG", "reviewer": "编校乙"})
    assert chk1.status_code == 200, chk1.text
    r1 = chk1.json()["review"]["review_id"]

    # 2) 放弃先落库
    ab = c.post(f"/api/reviews/{r1}/abandon")
    assert ab.status_code == 200, ab.text
    assert ab.json()["review"]["status"] == "abandoned"
    assert ab.json()["outcome"] == "abandoned"

    # 3) 同词义重新发起核对 R2（保持开放）
    chk2 = c.post(f"/api/senses/{XING}/check", json={"reviewer": "编校乙"})
    assert chk2.status_code == 200, chk2.text
    r2 = chk2.json()["review"]["review_id"]
    assert r2 != r1
    assert chk2.json()["review"]["status"] == "open"

    # 4) 迟到的旧确认 R1（顺手补录一个中东新候选）必须 409
    late = c.post(
        f"/api/reviews/{r1}/resolve",
        json={"reading": {"code": "RD-XING-LATE", "reading": "xíng（迟到补录）",
                          "rhyme_group": "中东", "tone": "平"},
              "action": "confirm", "reviewer": "编校甲"},
    )
    assert late.status_code == 409, late.text
    body = late.json()
    assert body["error"] == "review_closed"
    assert body["review"]["status"] == "abandoned"

    # 5) 原定音仍为空（演示种子故意不给 XING 定音），补录候选已回滚
    sense = c.get(f"/api/senses/{XING}").json()
    assert sense["decision"] is None
    assert {rd["reading_code"] for rd in sense["readings"]} == {
        "RD-XING-XING", "RD-XING-HANG"}
    assert [r["review_id"] for r in sense["open_reviews"]] == [r2]

    # 6) 新核对仍开放 -> 牵连唱段 CD-01/CD-02 继续被挡
    blocked = c.post("/api/passages/CD-01/ledger", json={})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "review_in_progress"
    assert blocked.json()["checking_senses"] == [XING]
    assert c.post("/api/passages/CD-02/ledger", json={}).status_code == 409

    # 7) 新核对 R2 确认正解 xíng -> 成功；两段随后以中东入账
    ok = c.post(f"/api/reviews/{r2}/resolve",
                json={"reading_code": "RD-XING-XING", "action": "confirm",
                      "reviewer": "编校甲"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["review"]["status"] == "resolved"
    assert ok.json()["decision"]["reading_code"] == "RD-XING-XING"

    l1 = c.post("/api/passages/CD-01/ledger", json={"reviewer": "编校甲"})
    l2 = c.post("/api/passages/CD-02/ledger", json={"reviewer": "编校甲"})
    assert l1.status_code == 200 and l1.json()["rhyme_group"] == "中东"
    assert l2.status_code == 200 and l2.json()["rhyme_group"] == "中东"


def test_confirm_first_then_late_abandon_returns_resolved_state(
    demo_client: TestClient,
):
    c = demo_client
    ids = reading_code_to_id(c, "zhe-chunyuan")

    chk = c.post(f"/api/senses/{XING}/check",
                 json={"reading_id": ids["RD-XING-XING"], "reviewer": "编校甲"})
    rid = chk.json()["review"]["review_id"]

    res = c.post(f"/api/reviews/{rid}/resolve",
                 json={"reading_id": ids["RD-XING-XING"], "action": "confirm",
                       "reviewer": "编校甲"})
    assert res.status_code == 200, res.text
    assert res.json()["review"]["status"] == "resolved"

    # 迟到的放弃：不得覆盖已确认状态，回显 resolved + 定音
    ab = c.post(f"/api/reviews/{rid}/abandon")
    assert ab.status_code == 200, ab.text
    abj = ab.json()
    assert abj["review"]["status"] == "resolved"
    assert abj["outcome"] == "already_resolved"
    assert abj["changed"] is False
    assert abj["decision"]["reading_code"] == "RD-XING-XING"

    sense = c.get(f"/api/senses/{XING}").json()
    assert sense["decision"]["reading_code"] == "RD-XING-XING"
    assert sense["open_reviews"] == []

    # 已结束核对再 resolve 仍是 409
    again = c.post(f"/api/reviews/{rid}/resolve",
                   json={"reading_code": "RD-XING-XING"})
    assert again.status_code == 409
    assert again.json()["error"] == "review_closed"

    # 定音保留，唱段可入账
    led = c.post("/api/passages/CD-01/ledger", json={"reviewer": "编校甲"})
    assert led.status_code == 200 and led.json()["rhyme_group"] == "中东"


def test_review_resolve_inline_feasible_candidate_saved_with_decision(
    demo_client: TestClient,
):
    c = demo_client
    rid = c.post(f"/api/senses/{XING}/check", json={}).json()["review"]["review_id"]

    r = c.post(
        f"/api/reviews/{rid}/resolve",
        json={"reading": {"code": "RD-XING-REVIEW-NEW",
                          "reading": "xíng（核对当场补录）",
                          "rhyme_group": "中东", "tone": "平"},
              "reviewer": "编校丙"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["decision"]["reading_code"] == "RD-XING-REVIEW-NEW"
    assert r.json()["review"]["status"] == "resolved"

    sense = c.get(f"/api/senses/{XING}").json()
    codes = {rd["reading_code"] for rd in sense["readings"]}
    assert "RD-XING-REVIEW-NEW" in codes
    assert sense["decision"]["reading_code"] == "RD-XING-REVIEW-NEW"
    assert sense["open_reviews"] == []


def test_no_solution_on_resolve_keeps_original_decision_and_open_review(
    demo_client: TestClient,
):
    c = demo_client
    ids = reading_code_to_id(c, "zhe-chunyuan")

    # 先用 R0 确认 xíng，留下原定音
    r0 = c.post(f"/api/senses/{XING}/check", json={}).json()["review"]["review_id"]
    ok0 = c.post(f"/api/reviews/{r0}/resolve",
                 json={"reading_id": ids["RD-XING-XING"], "action": "confirm"})
    assert ok0.status_code == 200, ok0.text

    # R1 拟议内联江阳新候选 -> 与中东锚点无解
    r1 = c.post(f"/api/senses/{XING}/check",
                json={"reading_code": "RD-XING-HANG"}).json()["review"]["review_id"]
    bad = c.post(
        f"/api/reviews/{r1}/resolve",
        json={"reading": {"code": "RD-XING-BAD-NEW", "reading": "háng（补录）",
                          "rhyme_group": "江阳", "tone": "平"},
              "action": "correct", "reviewer": "编校乙"},
    )
    assert bad.status_code == 409
    b = bad.json()
    assert b["error"] == "no_solution"
    assert b["current_decision"]["reading_code"] == "RD-XING-XING"
    assert b["implicated_passages"] == ["CD-01", "CD-02"]

    sense = c.get(f"/api/senses/{XING}").json()
    # 原定音保留
    assert sense["decision"]["reading_code"] == "RD-XING-XING"
    # 无解的补录候选随回滚消失
    assert "RD-XING-BAD-NEW" not in {rd["reading_code"] for rd in sense["readings"]}
    # 核对仍开放（可调整后重试或放弃）
    assert [r["review_id"] for r in sense["open_reviews"]] == [r1]

    # 开放核对继续挡入账
    blocked = c.post("/api/passages/CD-01/ledger", json={})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "review_in_progress"

    # 放弃后以原定音入账成功
    ab = c.post(f"/api/reviews/{r1}/abandon")
    assert ab.status_code == 200 and ab.json()["review"]["status"] == "abandoned"
    led = c.post("/api/passages/CD-01/ledger", json={})
    assert led.status_code == 200, led.text
    assert led.json()["rhyme_group"] == "中东"


def test_double_abandon_is_idempotent(demo_client: TestClient):
    c = demo_client
    rid = c.post(f"/api/senses/{XING}/check", json={}).json()["review"]["review_id"]

    a1 = c.post(f"/api/reviews/{rid}/abandon")
    assert a1.status_code == 200
    assert a1.json()["outcome"] == "abandoned"

    a2 = c.post(f"/api/reviews/{rid}/abandon")
    assert a2.status_code == 200, a2.text
    assert a2.json()["review"]["status"] == "abandoned"
    assert a2.json()["outcome"] == "already_abandoned"
    assert a2.json()["changed"] is False


# ---- 服务层确定性交错（精确复刻竞争窗口） -----------------------------------

def _seeded_app(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'review_race_interleave.db'}"
    app = create_app(database_url=db_url)
    with TestClient(app) as c:
        import_demo(c)
    return app


def test_interleave_abandon_commits_first_stale_resolve_loses(tmp_path):
    app = _seeded_app(tmp_path)
    SessionLocal = app.state.SessionLocal

    db = SessionLocal()
    r1 = service.start_review(
        db, XING, ReviewIn(reading_code="RD-XING-HANG", reviewer="编校乙")
    )["review"]["review_id"]
    db.close()

    # 迟到的 resolve 会话在放弃前已载入 R1=open（身份映射持有陈旧对象）
    s_resolve = SessionLocal()
    assert service.get_review(s_resolve, r1).status == "open"

    # 放弃请求先落库
    s_abandon = SessionLocal()
    ab = service.abandon_review(s_abandon, r1)
    assert ab["review"]["status"] == "abandoned"
    s_abandon.close()

    # 放弃后另一位编校重新发起 R2
    s_recheck = SessionLocal()
    r2 = service.start_review(s_recheck, XING, ReviewIn(reviewer="编校乙"))[
        "review"]["review_id"]
    s_recheck.close()

    # 旧 resolve 带着内联补录继续提交 -> 必须 409 并整体回滚
    with pytest.raises(service.ApiError) as exc:
        service.apply_decision(
            s_resolve, XING,
            DecisionIn(
                reading={"code": "RD-XING-INTERLEAVE-LATE",
                         "reading": "xíng（交错迟到补录）",
                         "rhyme_group": "中东", "tone": "平"},
                action="confirm", reviewer="编校甲"),
            review_id=r1,
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "review_closed"
    s_resolve.close()

    with SessionLocal() as db:
        assert db.get(Review, r1).status == "abandoned"
        r2_row = db.get(Review, r2)
        assert r2_row.status == "open"  # 新核对未被旧确认顺带关闭
        sense = service.get_sense(db, XING)
        assert sense.decision is None
        assert "RD-XING-INTERLEAVE-LATE" not in {rd.code for rd in sense.readings}
        with pytest.raises(service.ApiError) as ledger_exc:
            service.ledger_passage(db, "CD-01")
        assert ledger_exc.value.code == "review_in_progress"


def test_interleave_confirm_commits_first_stale_abandon_does_not_overwrite(
    tmp_path,
):
    app = _seeded_app(tmp_path)
    SessionLocal = app.state.SessionLocal

    db = SessionLocal()
    r1 = service.start_review(
        db, XING, ReviewIn(reading_code="RD-XING-XING", reviewer="编校甲")
    )["review"]["review_id"]
    db.close()

    # 迟到的 abandon 会话先载入 R1=open（随后确认才提交）
    s_abandon = SessionLocal()
    assert service.get_review(s_abandon, r1).status == "open"

    # 确认请求完整先落库
    s_resolve = SessionLocal()
    resolved = service.resolve_review(
        s_resolve, r1,
        DecisionIn(reading_code="RD-XING-XING", action="confirm",
                    reviewer="编校甲"),
    )
    assert resolved["review"]["status"] == "resolved"
    assert resolved["decision"]["reading_code"] == "RD-XING-XING"
    s_resolve.close()

    # 陈旧会话执行放弃 -> 不得翻转 resolved
    ab = service.abandon_review(s_abandon, r1)
    assert ab["review"]["status"] == "resolved"
    assert ab["outcome"] == "already_resolved"
    assert ab["decision"]["reading_code"] == "RD-XING-XING"
    s_abandon.close()

    with SessionLocal() as db:
        assert db.get(Review, r1).status == "resolved"
        sense = service.get_sense(db, XING)
        assert sense.decision is not None
        assert sense.decision.reading.code == "RD-XING-XING"
        ledger = service.ledger_passage(db, "CD-01")
        assert ledger["rhyme_group"] == "中东"


# ---- 多线程真实竞争仲裁 -----------------------------------------------------

RACE_SENSE_CODES = [f"S{i:02d}" for i in range(12)]


def _race_act_payload() -> dict:
    return {
        "act_code": "zhe-review-race",
        "title": "核对竞争压测折",
        "senses": [
            {
                "code": code, "word": f"字{i}", "meaning": "竞争压测词义",
                "readings": [
                    {"code": f"R{i:02d}", "reading": f"zì{i}（中东）",
                     "rhyme_group": "中东", "tone": "平"},
                ],
            }
            for i, code in enumerate(RACE_SENSE_CODES)
        ],
        "passages": [
            {
                "code": "PR-RACE", "title": "压测段", "order": 1,
                "lines": [
                    {"code": f"L-RACE-{i:02d}", "order": i + 1,
                     "text": f"压测句末字{i}", "sense_code": code,
                     "required_tone": "平"}
                    for i, code in enumerate(RACE_SENSE_CODES)
                ],
            }
        ],
    }


def test_threaded_resolve_abandon_race_has_consistent_winner(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'review_thread_race.db'}"
    app = create_app(database_url=db_url)
    SessionLocal = app.state.SessionLocal

    with TestClient(app) as c:
        resp = c.post("/api/acts", json=_race_act_payload())
        assert resp.status_code == 200, resp.text

    review_ids: dict[str, int] = {}
    with SessionLocal() as db:
        for code in RACE_SENSE_CODES:
            review_ids[code] = service.start_review(
                db, code, ReviewIn(reviewer="race-setup")
            )["review"]["review_id"]

    outcomes: dict[tuple[str, str], tuple] = {}
    errors: list[str] = []

    def resolve_worker(code: str, rid: int, use_inline: bool,
                       barrier: threading.Barrier) -> None:
        try:
            barrier.wait(timeout=15)
            db = SessionLocal()
            try:
                if use_inline:
                    payload = DecisionIn(
                        reading={"code": f"{code}-NEW",
                                 "reading": f"新读{code}",
                                 "rhyme_group": "中东", "tone": "平"},
                        action="confirm", reviewer="race-resolve")
                else:
                    i = RACE_SENSE_CODES.index(code)
                    payload = DecisionIn(
                        reading_code=f"R{i:02d}", action="confirm",
                        reviewer="race-resolve")
                out = service.resolve_review(db, rid, payload)
                outcomes[(code, "resolve")] = ("ok", out["review"]["status"])
            except service.ApiError as exc:
                outcomes[(code, "resolve")] = ("api", exc.status_code, exc.code)
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001 - 压测需要收集所有异常
            errors.append(f"resolve {code}: {type(exc).__name__}: {exc}")

    def abandon_worker(code: str, rid: int, barrier: threading.Barrier) -> None:
        try:
            barrier.wait(timeout=15)
            db = SessionLocal()
            try:
                out = service.abandon_review(db, rid)
                outcomes[(code, "abandon")] = (
                    "ok", out["review"]["status"], out.get("outcome"))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"abandon {code}: {type(exc).__name__}: {exc}")
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"abandon-barrier {code}: {type(exc).__name__}: {exc}")

    for i, code in enumerate(RACE_SENSE_CODES):
        rid = review_ids[code]
        use_inline = (i % 2 == 0)  # 一半走内联补录，覆盖候选回滚/保存
        barrier = threading.Barrier(2)
        t_res = threading.Thread(
            target=resolve_worker, args=(code, rid, use_inline, barrier))
        t_abd = threading.Thread(
            target=abandon_worker, args=(code, rid, barrier))
        t_res.start(); t_abd.start()
        t_res.join(timeout=60); t_abd.join(timeout=60)
        assert not t_res.is_alive() and not t_abd.is_alive()

    assert errors == [], f"竞争过程出现非预期异常: {errors}"

    with SessionLocal() as db:
        for i, code in enumerate(RACE_SENSE_CODES):
            rid = review_ids[code]
            use_inline = (i % 2 == 0)
            rv = db.get(Review, rid)
            assert rv.status in ("resolved", "abandoned")
            decision = db.scalar(
                select(Decision).where(Decision.sense_id == rv.sense_id))
            res_out = outcomes[(code, "resolve")]
            abd_out = outcomes[(code, "abandon")]

            if rv.status == "resolved":
                # 确认胜出：resolve 成功、定音落库、迟到放弃回显 resolved
                assert res_out == ("ok", "resolved"), res_out
                assert abd_out[0] == "ok"
                assert abd_out[1] == "resolved"
                assert abd_out[2] == "already_resolved"
                assert decision is not None
                expected_code = f"{code}-NEW" if use_inline else f"R{i:02d}"
                assert decision.reading.code == expected_code
            else:
                # 放弃胜出：resolve 必须 409 review_closed、无定音、补录候选不留
                assert res_out[0] == "api" and res_out[2] == "review_closed", res_out
                assert abd_out == ("ok", "abandoned", "abandoned"), abd_out
                assert decision is None
                readings = service.get_sense(db, code).readings
                codes = {r.code for r in readings}
                if use_inline:
                    assert f"{code}-NEW" not in codes
                else:
                    assert f"R{i:02d}" in codes

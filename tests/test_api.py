"""API 端到端测试：录入、审音查询、核对/定音、无解保留原定音、
依赖分量隔离入账、持久化与 /docs。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from conftest import import_demo, reading_code_to_id  # type: ignore

from app.demo_data import DEMO_ACT  # noqa: E402
from app.main import create_app  # noqa: E402


# ---- 基础与文档 -----------------------------------------------------------

def test_health_and_docs(client: TestClient):
    assert client.get("/health").json() == {"status": "ok", "service": "shenyin-api"}
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "戏班审音 API"
    assert "/api/acts/{act_code}/audit" in spec["paths"]
    # 根路径跳转 /docs
    assert client.get("/", follow_redirects=False).status_code in (302, 307)


def test_act_list_empty_initially(client: TestClient):
    assert client.get("/api/acts").json() == []


# ---- 录入校验 -------------------------------------------------------------

def test_import_rejects_unknown_sense_reference(client: TestClient):
    bad = json.loads(json.dumps(DEMO_ACT.model_dump()))
    bad["act_code"] = "zhe-bad"
    bad["passages"][0]["lines"][0]["sense_code"] = "NOT-EXIST"
    r = client.post("/api/acts", json=bad)
    assert r.status_code == 422
    assert "未在 senses 中录入" in r.text


def test_import_rejects_bad_tone(client: TestClient):
    bad = json.loads(json.dumps(DEMO_ACT.model_dump()))
    bad["act_code"] = "zhe-bad-tone"
    bad["senses"][0]["readings"][0]["tone"] = "上"
    r = client.post("/api/acts", json=bad)
    assert r.status_code == 422


def test_decision_requires_exactly_one_target(demo_client: TestClient):
    r = demo_client.post("/api/senses/YX-XING-01/decision", json={})
    assert r.status_code == 422
    r2 = demo_client.post(
        "/api/senses/YX-XING-01/decision",
        json={"reading_code": "RD-XING-XING", "reading_id": 1},
    )
    assert r2.status_code == 422


# ---- 审音查询：各句可搭配读法 ---------------------------------------------

def test_audit_lists_compatible_readings_with_whole_act(demo_client: TestClient):
    r = demo_client.get("/api/acts/zhe-chunyuan/audit")
    assert r.status_code == 200, r.text
    audit = r.json()
    assert audit["feasible"] is True
    assert len(audit["components"]) == 2

    by_passage = {p["passage_code"]: p for p in audit["passages"]}
    xing_line = by_passage["CD-01"]["lines"][0]
    assert xing_line["sense_code"] == "YX-XING-01"
    cand = {c["reading_code"]: c for c in xing_line["candidates"]}
    assert cand["RD-XING-XING"]["compatible_with_act"] is True
    assert cand["RD-XING-XING"]["tone_eligible"] is True
    assert cand["RD-XING-HANG"]["compatible_with_act"] is False
    # 该句要求平声，两个候选都是平声，故 tone_matches_line 均为 True
    assert cand["RD-XING-HANG"]["tone_matches_line"] is True

    # CD-03 独立分量：花/纱同在发花
    cd3 = by_passage["CD-03"]
    assert cd3["component_rhyme_group"] == "发花"
    assert all(
        c["compatible_with_act"]
        for line in cd3["lines"] for c in line["candidates"]
    )

    # 单唱段查询
    pr = demo_client.get("/api/passages/CD-02/audit")
    assert pr.status_code == 200
    pj = pr.json()
    assert pj["passage"]["passage_code"] == "CD-02"
    assert set(pj["component"]["passage_codes"]) == {"CD-01", "CD-02"}


def test_conflict_act_audit_reports_implicated_passages(demo_client: TestClient):
    r = demo_client.get("/api/acts/zhe-wujie/audit")
    assert r.status_code == 200
    audit = r.json()
    assert audit["feasible"] is False
    comp = audit["components"][0]
    assert set(comp["passage_codes"]) == {"CD-X1", "CD-X2"}
    assert any(c["type"] == "rhyme_clash" for c in comp["conflicts"])
    # 无解时所有候选都不能与全折搭配
    for p in audit["passages"]:
        for line in p["lines"]:
            assert all(not c["compatible_with_act"] for c in line["candidates"])


# ---- 核心工作流：核对中 -> 隔离入账 -> 定音 -> 冲突保留原定音 --------------

def test_workflow_review_isolation_ledger_and_conflict_keeps_decision(
    demo_client: TestClient,
):
    ids = reading_code_to_id(demo_client, "zhe-chunyuan")
    xing_id = ids["RD-XING-XING"]
    hang_id = ids["RD-XING-HANG"]

    # 1) 对 YX-XING-01 发起核对，拟议 háng（江阳）——与已入账的风/青中东冲突
    chk = demo_client.post(
        "/api/senses/YX-XING-01/check",
        json={"reading_code": "RD-XING-HANG", "reviewer": "编校乙",
              "note": "怀疑行读 háng"},
    )
    assert chk.status_code == 200, chk.text
    chk_body = chk.json()
    review_id = chk_body["review"]["review_id"]
    assert chk_body["review"]["status"] == "open"
    assert chk_body["preview"]["feasible"] is False
    assert chk_body["implicated_passages"] == ["CD-01", "CD-02"]
    assert any(c["type"] == "fixed_rhyme_clash"
               for c in chk_body["preview"]["conflicts"])

    # 2) 无直接/间接共用词义的 CD-03（发花分量）仍可先确认入账
    led3 = demo_client.post(
        "/api/passages/CD-03/ledger", json={"reviewer": "编校甲"})
    assert led3.status_code == 200, led3.text
    l3 = led3.json()
    assert l3["rhyme_group"] == "发花" and l3["created"] is True
    assert {ln["sense_code"] for ln in l3["lines"]} == {"YX-HUA-01", "YX-SHA-01"}

    # 重复入账幂等
    led3_again = demo_client.post(
        "/api/passages/CD-03/ledger", json={"reviewer": "编校甲"})
    assert led3_again.status_code == 200
    assert led3_again.json()["replayed"] is True

    # 3) 牵连分量内的 CD-01 因核对未结被阻止入账
    blocked = demo_client.post("/api/passages/CD-01/ledger", json={})
    assert blocked.status_code == 409
    b = blocked.json()
    assert b["error"] == "review_in_progress"
    assert b["checking_senses"] == ["YX-XING-01"]
    assert b["implicated_passages"] == ["CD-01", "CD-02"]

    # CD-02 同样被阻
    assert demo_client.post("/api/passages/CD-02/ledger", json={}).status_code == 409

    # 4) 核对完成：确认 xíng（中东），与其他定音一并核对通过
    res = demo_client.post(
        f"/api/reviews/{review_id}/resolve",
        json={"reading_id": xing_id, "action": "confirm", "reviewer": "编校乙"},
    )
    assert res.status_code == 200, res.text
    rb = res.json()
    assert rb["review"]["status"] == "resolved"
    assert rb["decision"]["reading_code"] == "RD-XING-XING"
    assert rb["decision"]["action"] == "confirm"

    # 重复处理已结束核对 -> 409
    assert demo_client.post(
        f"/api/reviews/{review_id}/resolve",
        json={"reading_code": "RD-XING-XING"},
    ).status_code == 409

    # 5) 分量内两个唱段依次入账，韵部均为中东
    l1 = demo_client.post("/api/passages/CD-01/ledger", json={"reviewer": "编校甲"})
    assert l1.status_code == 200, l1.text
    assert l1.json()["rhyme_group"] == "中东"
    l2 = demo_client.post("/api/passages/CD-02/ledger", json={"reviewer": "编校甲"})
    assert l2.status_code == 200
    assert l2.json()["rhyme_group"] == "中东"

    ledger = demo_client.get("/api/acts/zhe-chunyuan/ledger").json()
    assert ledger["count"] == 3
    assert {e["passage_code"] for e in ledger["entries"]} == {"CD-01", "CD-02", "CD-03"}
    assert all(e["stale"] is False for e in ledger["entries"])

    # 6) 再尝试把 XING 更正为 háng -> 无解 409，列出牵连唱段，保留原定音
    bad_dec = demo_client.post(
        "/api/senses/YX-XING-01/decision",
        json={"reading_id": hang_id, "action": "correct",
              "reviewer": "编校乙", "note": "误改"},
    )
    assert bad_dec.status_code == 409
    bd = bad_dec.json()
    assert bd["error"] == "no_solution"
    assert bd["implicated_passages"] == ["CD-01", "CD-02"]
    assert bd["current_decision"]["reading_code"] == "RD-XING-XING"
    assert bd["proposed_reading"]["reading_code"] == "RD-XING-HANG"
    assert len(bd["conflicts"]) >= 1

    sense = demo_client.get("/api/senses/YX-XING-01").json()
    assert sense["decision"]["reading_code"] == "RD-XING-XING"
    assert sense["open_reviews"] == []

    # 审计中 háng 仍标记为不兼容
    audit = demo_client.get("/api/acts/zhe-chunyuan/audit").json()
    xing_cands = {c["reading_code"]: c for c in
                  audit["passages"][0]["lines"][0]["candidates"]}
    assert xing_cands["RD-XING-XING"]["is_current_decision"] is True
    assert xing_cands["RD-XING-HANG"]["compatible_with_act"] is False


# ---- 未定音不能入账 --------------------------------------------------------

def test_ledger_blocked_until_all_senses_decided(client: TestClient):
    payload = {
        "act_code": "zhe-mini",
        "title": "小折",
        "senses": [
            {"code": "S1", "word": "风", "readings": [
                {"code": "R1", "reading": "fēng", "rhyme_group": "中东", "tone": "平"}]},
            {"code": "S2", "word": "青", "readings": [
                {"code": "R2", "reading": "qīng", "rhyme_group": "中东", "tone": "平"}]},
        ],
        "passages": [{
            "code": "P1", "title": "段", "order": 1,
            "lines": [
                {"code": "L1", "order": 1, "text": "春风", "sense_code": "S1",
                 "required_tone": "平"},
                {"code": "L2", "order": 2, "text": "柳青", "sense_code": "S2",
                 "required_tone": "平"},
            ],
        }],
    }
    assert client.post("/api/acts", json=payload).status_code == 200
    blocked = client.post("/api/passages/P1/ledger", json={})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "unset_senses"
    assert set(blocked.json()["missing_senses"]) == {"S1", "S2"}

    ids = reading_code_to_id(client, "zhe-mini")
    assert client.post("/api/senses/S1/decision",
                       json={"reading_code": "R1"}).status_code == 200
    # 只定一个仍不行
    assert client.post("/api/passages/P1/ledger", json={}).status_code == 409
    assert client.post("/api/senses/S2/decision",
                       json={"reading_id": ids["R2"]}).status_code == 200
    ok = client.post("/api/passages/P1/ledger", json={"reviewer": "c"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["rhyme_group"] == "中东"


# ---- 内联新读法（更正）与冲突回滚 -----------------------------------------

def test_inline_new_reading_decision_and_rollback_on_conflict(demo_client: TestClient):
    # 对 XING 内联一个江阳新读法试图更正 -> 无解；新读法随事务回滚
    r = demo_client.post(
        "/api/senses/YX-XING-01/decision",
        json={"reading": {"code": "RD-XING-NEW", "reading": "xíng2",
                          "rhyme_group": "江阳", "tone": "平"},
              "action": "correct"},
    )
    assert r.status_code == 409
    assert r.json()["error"] == "no_solution"
    sense = demo_client.get("/api/senses/YX-XING-01").json()
    codes = {rd["reading_code"] for rd in sense["readings"]}
    assert codes == {"RD-XING-XING", "RD-XING-HANG"}
    assert sense["decision"] is None

    # 内联一个中东新读法 -> 可行，写入定音且候选列表增加
    r2 = demo_client.post(
        "/api/senses/YX-XING-01/decision",
        json={"reading": {"code": "RD-XING-ALT", "reading": "xíng（又读）",
                          "rhyme_group": "中东", "tone": "平"},
              "reviewer": "编校丙"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["decision"]["reading_code"] == "RD-XING-ALT"
    sense2 = demo_client.get("/api/senses/YX-XING-01").json()
    assert "RD-XING-ALT" in {rd["reading_code"] for rd in sense2["readings"]}
    assert sense2["decision"]["reading_code"] == "RD-XING-ALT"


# ---- 放弃核对 -------------------------------------------------------------

def test_abandon_review_unblocks_ledger_for_component_after_decisions(
    demo_client: TestClient,
):
    chk = demo_client.post("/api/senses/YX-XING-01/check", json={})
    rid = chk.json()["review"]["review_id"]
    assert demo_client.post(f"/api/reviews/{rid}/abandon").status_code == 200
    # 放弃后无开放核对；但 XING 未定音，入账报 unset_senses 而非 review_in_progress
    r = demo_client.post("/api/passages/CD-01/ledger", json={})
    assert r.status_code == 409
    assert r.json()["error"] == "unset_senses"


# ---- 持久化：重新创建 app（同库文件）数据仍在 ------------------------------

def test_data_persists_across_app_restart(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'persist.db'}"
    app1 = create_app(database_url=db_url)
    with TestClient(app1) as c1:
        import_demo(c1)
        ids = reading_code_to_id(c1, "zhe-chunyuan")
        assert c1.post("/api/senses/YX-XING-01/decision",
                       json={"reading_id": ids["RD-XING-XING"]}).status_code == 200
        assert c1.post("/api/passages/CD-03/ledger", json={}).status_code == 200

    app2 = create_app(database_url=db_url)
    with TestClient(app2) as c2:
        acts = c2.get("/api/acts").json()
        assert {a["act_code"] for a in acts} == {"zhe-chunyuan", "zhe-wujie"}
        sense = c2.get("/api/senses/YX-XING-01").json()
        assert sense["decision"]["reading_code"] == "RD-XING-XING"
        ledger = c2.get("/api/acts/zhe-chunyuan/ledger").json()
        assert ledger["count"] == 1 and ledger["entries"][0]["passage_code"] == "CD-03"

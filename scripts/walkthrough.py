#!/usr/bin/env python3
"""对正在运行的审音 API 做端到端走查（仅用标准库）。

前提：服务已启动且使用全新数据库并已灌入演示数据（容器入口或
`DATABASE_URL=... python -m app.seed --reset` 后启动 uvicorn）。

用法：
    python3 scripts/walkthrough.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

脚本按交付说明的完整叙事逐步断言：
  录入 -> 审音候选 -> 发起核对（拟议冲突读法）-> 无共用词义唱段先入账
  -> 牵连唱段被核对阻止 -> 核对后确认正解 -> 各段入账
  -> 尝试错误更正返回 409 且保留原定音 -> 无解折审计。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

PASS = 0
FAIL = 0


def call(method: str, path: str, body: dict[str, Any] | None = None,
          expect: int | None = None) -> tuple[int, dict[str, Any]]:
    url = f"{BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read().decode("utf-8")
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {"_raw": raw}
    if expect is not None and status != expect:
        check(f"{method} {path} 状态码 {expect}", False,
              f"实际 {status}: {raw[:400]}")
    return status, parsed


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def wait_health() -> None:
    import time
    for _ in range(60):
        try:
            status, body = call("GET", "/health")
            if status == 200 and body.get("status") == "ok":
                print(f"服务就绪：{BASE}\n")
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit(f"服务 {BASE} 60 秒内未就绪")


def main() -> int:
    wait_health()

    # 演示档案由种子脚本/容器入口写入；这里只校验演示折存在。
    status, acts = call("GET", "/api/acts")
    check("GET /api/acts 返回 200", status == 200)
    codes = {a["act_code"] for a in acts} if isinstance(acts, list) else set()
    check("演示折 zhe-chunyuan 已录入", "zhe-chunyuan" in codes, str(codes))
    check("无解折 zhe-wujie 已录入", "zhe-wujie" in codes, str(codes))
    if "zhe-chunyuan" not in codes:
        print("请先运行：python -m app.seed --reset（或使用 docker compose 启动）")
        return 1

    def rid(act: str, code: str) -> int:
        detail = call("GET", f"/api/acts/{act}")[1]
        for sense in detail["senses"]:
            for rd in sense["readings"]:
                if rd.get("reading_code") == code:
                    return rd["reading_id"]
        raise KeyError(code)

    xing = "YX-XING-01"
    xing_ok = rid("zhe-chunyuan", "RD-XING-XING")
    xing_bad = rid("zhe-chunyuan", "RD-XING-HANG")

    # 1) 全折审计：xíng 可搭配，háng 不可搭配
    _, audit = call("GET", "/api/acts/zhe-chunyuan/audit")
    check("审计 feasible=true（当前定音状态）", audit.get("feasible") is True)
    cd01 = next(p for p in audit["passages"] if p["passage_code"] == "CD-01")
    xing_cands = {c["reading_code"]: c for c in cd01["lines"][0]["candidates"]}
    check("xíng 标记为可与全折搭配",
          xing_cands["RD-XING-XING"]["compatible_with_act"] is True)
    check("háng 标记为不能与全折搭配",
          xing_cands["RD-XING-HANG"]["compatible_with_act"] is False)

    # 2) 发起核对，拟议 háng
    st, chk = call("POST", f"/api/senses/{xing}/check",
                   {"reading_id": xing_bad, "reviewer": "走查脚本",
                    "note": "拟议 háng，验证冲突预览"}, expect=200)
    review_id = chk.get("review", {}).get("review_id")
    check("发起核对返回 review_id", isinstance(review_id, int), str(chk)[:300])
    check("冲突预览 feasible=false", chk.get("preview", {}).get("feasible") is False)
    check("预览列出牵连唱段 CD-01/CD-02",
          chk.get("implicated_passages") == ["CD-01", "CD-02"],
          str(chk.get("implicated_passages")))

    # 3) 无共用词义的 CD-03 先入账
    st, led3 = call("POST", "/api/passages/CD-03/ledger",
                    {"reviewer": "走查脚本"}, expect=200)
    check("CD-03（独立分量）核对期间入账成功",
          st == 200 and led3.get("rhyme_group") == "发花", str(led3)[:300])
    st, led3b = call("POST", "/api/passages/CD-03/ledger", {"reviewer": "走查脚本"},
                     expect=200)
    check("CD-03 重复入账幂等", led3b.get("replayed") is True, str(led3b)[:200])

    # 4) 牵连唱段被核对阻止
    st, blocked = call("POST", "/api/passages/CD-01/ledger", {}, expect=409)
    check("CD-01 入账被 409 review_in_progress 阻止",
          blocked.get("error") == "review_in_progress"
          and blocked.get("implicated_passages") == ["CD-01", "CD-02"],
          str(blocked)[:300])

    # 5) 核对后确认 xíng
    st, resolved = call("POST", f"/api/reviews/{review_id}/resolve",
                        {"reading_id": xing_ok, "action": "confirm",
                         "reviewer": "走查脚本"}, expect=200)
    check("核对记录 resolved 且定音为 RD-XING-XING",
          resolved.get("review", {}).get("status") == "resolved"
          and resolved.get("decision", {}).get("reading_code") == "RD-XING-XING",
          str(resolved)[:300])

    # 6) CD-01 / CD-02 入账
    for pc, rhyme in (("CD-01", "中东"), ("CD-02", "中东")):
        st, led = call("POST", f"/api/passages/{pc}/ledger",
                       {"reviewer": "走查脚本"}, expect=200)
        check(f"{pc} 入账成功且韵部={rhyme}",
              led.get("rhyme_group") == rhyme, str(led)[:300])

    _, ledger = call("GET", "/api/acts/zhe-chunyuan/ledger")
    check("折内入账记录共 3 条", ledger.get("count") == 3, str(ledger.get("count")))

    # 7) 错误更正 háng -> 409，保留原定音
    st, bad = call("POST", f"/api/senses/{xing}/decision",
                   {"reading_id": xing_bad, "action": "correct",
                    "reviewer": "走查脚本"}, expect=409)
    check("错误更正返回 no_solution", bad.get("error") == "no_solution", str(bad)[:200])
    check("409 列出牵连唱段 CD-01/CD-02",
          bad.get("implicated_passages") == ["CD-01", "CD-02"])
    check("409 回显原定音仍为 xíng",
          bad.get("current_decision", {}).get("reading_code") == "RD-XING-XING")
    _, sense = call("GET", f"/api/senses/{xing}")
    check("数据库中定音保留为 RD-XING-XING",
          sense.get("decision", {}).get("reading_code") == "RD-XING-XING")

    # 8) 无解折审计
    _, conflict_audit = call("GET", "/api/acts/zhe-wujie/audit")
    check("无解折 feasible=false", conflict_audit.get("feasible") is False)
    comp0 = conflict_audit["components"][0]
    check("无解折牵连 CD-X1/CD-X2",
          set(comp0["passage_codes"]) == {"CD-X1", "CD-X2"})
    check("无解折给出 rhyme_clash 诊断",
          any(c["type"] == "rhyme_clash" for c in comp0["conflicts"]))

    # 9) /docs 与 openapi 可访问（经 HTTP）
    try:
        with urllib.request.urlopen(f"{BASE}/docs", timeout=10) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read().lower()
    except Exception:
        docs_ok = False
    check("/docs Swagger 页面可访问", docs_ok)

    print(f"\n走查结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

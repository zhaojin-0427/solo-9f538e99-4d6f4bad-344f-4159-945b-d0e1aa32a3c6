"""求解器纯逻辑单元测试。"""

from __future__ import annotations

import pytest

from app.solver import (
    ActModel,
    Line,
    Passage,
    Reading,
    Sense,
    analyze_component,
    analyze_act,
    build_components,
    candidate_compatibility,
    component_for_sense,
    normalize_tone,
    tone_eligible_readings,
)


def r(rid: int, label: str, rhyme: str, tone: str, code: str | None = None) -> Reading:
    return Reading(id=rid, label=label, rhyme=rhyme, tone=tone, code=code)


def s(code: str, word: str, readings: list[Reading]) -> Sense:
    return Sense(code=code, word=word, readings=tuple(readings))


def ln(code: str, pc: str, sc: str, tone: str, text: str = "") -> Line:
    return Line(code=code, passage_code=pc, sense_code=sc, required_tone=tone, text=text)


def ps(code: str, line_codes: list[str], title: str = "", order: int = 0) -> Passage:
    return Passage(code=code, title=title, order_index=order, line_codes=tuple(line_codes))


def make_model(
    passages: list[Passage],
    lines: list[Line],
    senses: list[Sense],
    fixed: dict[str, int] | None = None,
    act_code: str = "zhe-test",
) -> ActModel:
    return ActModel(
        act_code,
        {p.code: p for p in passages},
        {l.code: l for l in lines},
        {s.code: s for s in senses},
        fixed=fixed,
    )


# ---- 基础归一化 -----------------------------------------------------------

def test_normalize_tone_aliases():
    assert normalize_tone("平") == "平"
    assert normalize_tone("仄") == "仄"
    assert normalize_tone("PING") == "平"
    assert normalize_tone("ze") == "仄"
    assert normalize_tone(" 平声 ") == "平"
    with pytest.raises(ValueError):
        normalize_tone("去")


# ---- 连通分量 -------------------------------------------------------------

def test_components_split_disjoint_sense_groups():
    model = make_model(
        passages=[ps("P1", ["L1", "L2"]), ps("P2", ["L3"]), ps("P3", ["L4"])],
        lines=[
            ln("L1", "P1", "A", "平"), ln("L2", "P1", "B", "平"),
            ln("L3", "P2", "A", "平"),  # P2 与 P1 共用 A -> 同分量
            ln("L4", "P3", "C", "平"),  # P3 独立
        ],
        senses=[
            s("A", "a", [r(1, "a1", "东", "平")]),
            s("B", "b", [r(2, "b1", "东", "平")]),
            s("C", "c", [r(3, "c1", "发花", "平")]),
        ],
    )
    comps = build_components(model)
    assert len(comps) == 2
    big = next(c for c in comps if "P1" in c.passages)
    assert set(big.passages) == {"P1", "P2"}
    assert set(big.senses) == {"A", "B"}
    small = next(c for c in comps if "P3" in c.passages)
    assert small.passages == ["P3"] and small.senses == ["C"]
    assert component_for_sense(model, "A") == big
    assert component_for_sense(model, "C") == small


# ---- 平仄约束 -------------------------------------------------------------

def test_reading_must_match_line_tone():
    sense = s("X", "长", [
        r(1, "cháng", "江阳", "平"),
        r(2, "zhǎng", "江阳", "仄"),
    ])
    model = make_model(
        passages=[ps("P1", ["L1"])],
        lines=[ln("L1", "P1", "X", "仄")],
        senses=[sense],
    )
    eligible = tone_eligible_readings(model, sense)
    assert [x.id for x in eligible] == [2]
    comp = build_components(model)[0]
    res = analyze_component(model, comp)
    assert res.feasible is True
    assert res.assignment == {"X": 2}
    assert res.compatible["X"] == {2}


def test_same_sense_conflicting_required_tones_is_unsat():
    sense = s("X", "相", [
        r(1, "xiāng", "中东", "平"),
        r(2, "xiàng", "江阳", "仄"),
    ])
    model = make_model(
        passages=[ps("P1", ["L1"]), ps("P2", ["L2"])],
        lines=[
            ln("L1", "P1", "X", "平"),
            ln("L2", "P2", "X", "仄"),
        ],
        senses=[sense],
    )
    comp = build_components(model)[0]
    res = analyze_component(model, comp)
    assert res.feasible is False
    assert any(c["type"] == "no_tone_eligible_reading" for c in res.conflicts)
    assert res.compatible["X"] == set()


# ---- 同韵约束与跨段共用 ----------------------------------------------------

def test_shared_sense_forces_one_component_wide_rhyme():
    # P1 被 F 逼到中东；P2 被 Y 逼到江阳；两段经 X 相连 -> 无解
    model = make_model(
        passages=[ps("P1", ["L1", "L2"]), ps("P2", ["L3", "L4"])],
        lines=[
            ln("L1", "P1", "F", "平"), ln("L2", "P1", "X", "平"),
            ln("L3", "P2", "X", "平"), ln("L4", "P2", "Y", "平"),
        ],
        senses=[
            s("F", "风", [r(1, "fēng", "中东", "平")]),
            s("X", "行", [r(2, "xíng", "中东", "平"), r(3, "háng", "江阳", "平")]),
            s("Y", "阳", [r(4, "yáng", "江阳", "平")]),
        ],
    )
    results = analyze_act(model)
    assert len(results) == 1
    res = results[0]
    assert res.feasible is False
    assert res.passage_codes == ["P1", "P2"]
    clash = next(c for c in res.conflicts if c["type"] == "rhyme_clash")
    assert clash["forced_rhymes"]["P1"] == ["中东"]
    assert clash["forced_rhymes"]["P2"] == ["江阳"]
    assert res.compatible["X"] == set()


def test_feasible_when_all_rhyme_options_align():
    model = make_model(
        passages=[ps("P1", ["L1", "L2"]), ps("P2", ["L3", "L4"])],
        lines=[
            ln("L1", "P1", "X", "平"), ln("L2", "P1", "F", "平"),
            ln("L3", "P2", "X", "平"), ln("L4", "P2", "Q", "平"),
        ],
        senses=[
            s("X", "行", [r(1, "xíng", "中东", "平"), r(2, "háng", "江阳", "平")]),
            s("F", "风", [r(3, "fēng", "中东", "平")]),
            s("Q", "青", [r(4, "qīng", "中东", "平")]),
        ],
    )
    res = analyze_act(model)[0]
    assert res.feasible is True
    assert res.feasible_rhymes == ["中东"]
    assert res.rhyme == "中东"
    assert res.assignment == {"X": 1, "F": 3, "Q": 4}
    assert res.compatible["X"] == {1}
    assert 2 not in res.compatible["X"]


# ---- 定音钉住韵部与更正冲突 -----------------------------------------------

def test_fixed_other_decisions_narrow_compatible_candidates():
    model = make_model(
        passages=[ps("P1", ["L1", "L2"]), ps("P2", ["L3", "L4"])],
        lines=[
            ln("L1", "P1", "X", "平"), ln("L2", "P1", "F", "平"),
            ln("L3", "P2", "X", "平"), ln("L4", "P2", "Q", "平"),
        ],
        senses=[
            s("X", "行", [r(1, "xíng", "中东", "平"), r(2, "háng", "江阳", "平")]),
            s("F", "风", [r(3, "fēng", "中东", "平")]),
            s("Q", "青", [r(4, "qīng", "中东", "平")]),
        ],
        fixed={"F": 3, "Q": 4},
    )
    compat = candidate_compatibility(model, model.fixed)
    # 查 X 的候选时，X 自身未定音；其他定音把全分量钉在中东
    assert compat["X"] == {1}

    # 若把 X 强行拟议为江阳读法，与 F/Q 的中东定音冲突
    comp = build_components(model)[0]
    bad = analyze_component(model, comp, {"F": 3, "Q": 4, "X": 2})
    assert bad.feasible is False
    assert any(c["type"] == "fixed_rhyme_clash" for c in bad.conflicts)
    assert bad.passage_codes == ["P1", "P2"]

    # 拟议为中东读法仍然可行
    good = analyze_component(model, comp, {"F": 3, "Q": 4, "X": 1})
    assert good.feasible is True
    assert good.assignment["X"] == 1


def test_fixed_tone_mismatch_reported():
    sense = s("X", "长", [r(1, "cháng", "江阳", "平"), r(2, "zhǎng", "江阳", "仄")])
    model = make_model(
        passages=[ps("P1", ["L1"])],
        lines=[ln("L1", "P1", "X", "仄")],
        senses=[sense],
        fixed={"X": 1},  # 原定音是平声，不合仄句
    )
    res = analyze_act(model)[0]
    assert res.feasible is False
    assert any(c["type"] == "decision_tone_mismatch" for c in res.conflicts)

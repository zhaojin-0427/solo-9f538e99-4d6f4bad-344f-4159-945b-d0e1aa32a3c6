"""业务服务层：档案录入、审音查询、定音/核对工作流与入账规则。

所有写操作都在请求会话内完成；任何“无解”冲突都在写入定音之前判定，
冲突时请求会话回滚，因此原有定音（Decision）保持不变。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import solver
from .models import Act, Decision, LedgerEntry, Line, Passage, Reading, Review, WordSense
from .schemas import ActImport, DecisionIn, LedgerIn, ReviewIn


class ApiError(Exception):
    """带 HTTP 状态码与结构化负载的业务错误。"""

    def __init__(self, status_code: int, code: str, message: str,
                 extra: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}


def not_found(kind: str, code: str) -> ApiError:
    return ApiError(404, "not_found", f"{kind} {code!r} 不存在")


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def reading_dict(r: Reading) -> dict[str, Any]:
    return {
        "reading_id": r.id,
        "reading_code": r.code,
        "reading": r.label,
        "rhyme_group": r.rhyme_group,
        "tone": r.tone,
        "note": r.note or "",
    }


def solver_reading_dict(r: Optional[solver.Reading]) -> Optional[dict[str, Any]]:
    """序列化求解器内部的 Reading 数据类（韵部字段名为 rhyme）。"""
    if r is None:
        return None
    return {
        "reading_id": r.id,
        "reading_code": r.code,
        "reading": r.label,
        "rhyme_group": r.rhyme,
        "tone": r.tone,
        "note": "",
    }


def decision_dict(d: Optional[Decision]) -> Optional[dict[str, Any]]:
    if d is None:
        return None
    return {
        "sense_code": d.sense.code if d.sense is not None else None,
        "reading_id": d.reading_id,
        **(reading_dict(d.reading) if d.reading is not None else {}),
        "action": d.action,
        "reviewer": d.reviewer,
        "note": d.note or "",
        "created_at": iso(d.created_at),
        "updated_at": iso(d.updated_at),
    }


def review_dict(r: Review) -> dict[str, Any]:
    return {
        "review_id": r.id,
        "sense_id": r.sense_id,
        "sense_code": r.sense.code if r.sense is not None else None,
        "status": r.status,
        "proposed_reading": reading_dict(r.proposed_reading)
        if r.proposed_reading is not None else None,
        "preview_feasible": r.preview_feasible,
        "reviewer": r.reviewer,
        "note": r.note or "",
        "created_at": iso(r.created_at),
        "resolved_at": iso(r.resolved_at),
    }


def ledger_dict(e: LedgerEntry) -> dict[str, Any]:
    return {
        "ledger_id": e.id,
        "passage_id": e.passage_id,
        "passage_code": e.passage.code if e.passage is not None else None,
        "passage_title": e.passage.title if e.passage is not None else None,
        "version": e.version,
        "reviewer": e.reviewer,
        "rhyme_group": e.rhyme_group,
        "snapshot": e.snapshot or {},
        "stale": bool(e.stale),
        "created_at": iso(e.created_at),
        "updated_at": iso(e.updated_at),
    }


# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------

def get_act(db: Session, act_code: str) -> Act:
    act = db.scalar(select(Act).where(Act.code == act_code))
    if act is None:
        raise not_found("折戏", act_code)
    return act


def get_passage(db: Session, passage_code: str) -> Passage:
    p = db.scalar(select(Passage).where(Passage.code == passage_code))
    if p is None:
        raise not_found("唱段", passage_code)
    return p


def get_sense(db: Session, sense_code: str) -> WordSense:
    s = db.scalar(select(WordSense).where(WordSense.code == sense_code))
    if s is None:
        raise not_found("词义", sense_code)
    return s


def get_review(db: Session, review_id: int) -> Review:
    r = db.get(Review, review_id)
    if r is None:
        raise not_found("核对记录", str(review_id))
    return r


def build_model(db: Session, act: Act) -> solver.ActModel:
    """把 ORM 档案转成求解器纯模型；当前定音作为 fixed。"""
    passages: dict[str, solver.Passage] = {}
    for p in act.passages:
        line_codes = tuple(l.code for l in sorted(p.lines, key=lambda x: (x.order_index, x.id)))
        passages[p.code] = solver.Passage(
            code=p.code, title=p.title or "", order_index=p.order_index,
            line_codes=line_codes,
        )

    lines: dict[str, solver.Line] = {}
    for p in act.passages:
        for ln in p.lines:
            lines[ln.code] = solver.Line(
                code=ln.code,
                passage_code=p.code,
                sense_code=ln.sense.code,
                required_tone=solver.normalize_tone(ln.required_tone),
                text=ln.text or "",
            )

    senses: dict[str, solver.Sense] = {}
    fixed: dict[str, int] = {}
    for s in act.senses:
        readings = tuple(
            solver.Reading(
                id=r.id, label=r.label, rhyme=r.rhyme_group,
                tone=solver.normalize_tone(r.tone), code=r.code,
            )
            for r in s.readings
        )
        senses[s.code] = solver.Sense(code=s.code, word=s.word, readings=readings)
        if s.decision is not None:
            fixed[s.code] = s.decision.reading_id

    return solver.ActModel(act.code, passages, lines, senses, fixed)


# ---------------------------------------------------------------------------
# 录入（upsert）
# ---------------------------------------------------------------------------

def import_act(db: Session, payload: ActImport) -> Act:
    act = db.scalar(select(Act).where(Act.code == payload.act_code))
    if act is None:
        act = Act(code=payload.act_code, title=payload.title)
        db.add(act)
        db.flush()
    else:
        if payload.title:
            act.title = payload.title

    sense_map: dict[str, WordSense] = {}
    for sin in payload.senses:
        sense = db.scalar(select(WordSense).where(WordSense.code == sin.code))
        if sense is None:
            sense = WordSense(act_id=act.id, code=sin.code, word=sin.word,
                             meaning=sin.meaning)
            db.add(sense)
            db.flush()
        else:
            if sense.act_id != act.id:
                raise ApiError(
                    409, "code_conflict",
                    f"词义编号 {sin.code} 已属于另一折戏，不能跨折复用",
                )
            sense.word = sin.word
            sense.meaning = sin.meaning
        for rin in sin.readings:
            reading: Optional[Reading] = None
            if rin.code:
                reading = db.scalar(
                    select(Reading).where(Reading.sense_id == sense.id,
                                         Reading.code == rin.code))
            if reading is None:
                reading = db.scalar(
                    select(Reading).where(
                        Reading.sense_id == sense.id,
                        Reading.label == rin.reading,
                        Reading.rhyme_group == rin.rhyme_group,
                        Reading.tone == rin.tone,
                    )
                )
            if reading is None:
                reading = Reading(
                    sense_id=sense.id, code=rin.code, label=rin.reading,
                    rhyme_group=rin.rhyme_group, tone=rin.tone, note=rin.note or "",
                )
                db.add(reading)
            else:
                reading.code = rin.code
                reading.label = rin.reading
                reading.rhyme_group = rin.rhyme_group
                reading.tone = rin.tone
                reading.note = rin.note or ""
        db.flush()
        sense_map[sin.code] = sense

    for pin in payload.passages:
        passage = db.scalar(select(Passage).where(Passage.code == pin.code))
        if passage is None:
            passage = Passage(act_id=act.id, code=pin.code, title=pin.title,
                               order_index=pin.order)
            db.add(passage)
            db.flush()
        else:
            if passage.act_id != act.id:
                raise ApiError(
                    409, "code_conflict",
                    f"唱段编号 {pin.code} 已属于另一折戏",
                )
            passage.title = pin.title
            passage.order_index = pin.order

        for lin in pin.lines:
            line = db.scalar(select(Line).where(Line.code == lin.code))
            if line is None:
                line = Line(passage_id=passage.id, sense_id=sense_map[lin.sense_code].id,
                            code=lin.code, order_index=lin.order, text=lin.text,
                            required_tone=lin.required_tone)
                db.add(line)
            else:
                line.passage_id = passage.id
                line.sense_id = sense_map[lin.sense_code].id
                line.order_index = lin.order
                line.text = lin.text
                line.required_tone = lin.required_tone

    db.commit()
    return act


# ---------------------------------------------------------------------------
# 审音查询
# ---------------------------------------------------------------------------

def _component_view(res: solver.ComponentResult, model: solver.ActModel) -> dict[str, Any]:
    solution: dict[str, Any] = {}
    for sc, rid in res.assignment.items():
        r = model.reading(rid)
        solution[sc] = {
            "reading_id": rid,
            "reading_code": r.code if r else None,
            "reading": r.label if r else None,
            "rhyme_group": r.rhyme if r else None,
            "tone": r.tone if r else None,
        }
    return {
        "passage_codes": res.passage_codes,
        "sense_codes": res.sense_codes,
        "feasible": res.feasible,
        "feasible_rhymes": res.feasible_rhymes,
        "rhyme_group": res.rhyme,
        "solution": solution,
        "conflicts": res.conflicts,
    }


def _audit_payload(db: Session, act: Act,
                   only_passage_code: Optional[str] = None) -> dict[str, Any]:
    model = build_model(db, act)
    comps = solver.build_components(model)
    result_by_passage: dict[str, solver.ComponentResult] = {}
    component_views: list[dict[str, Any]] = []
    for comp in comps:
        res = solver.analyze_component(model, comp, model.fixed)
        component_views.append(_component_view(res, model))
        for pc in comp.passages:
            result_by_passage[pc] = res
    # 查候选时以“其他词义的定音”为锚点，本词义自身可被更正
    compat = solver.candidate_compatibility(model, model.fixed)

    open_review_senses = {
        r.sense.code for r in db.scalars(
            select(Review).join(WordSense, Review.sense_id == WordSense.id)
            .where(WordSense.act_id == act.id, Review.status == "open")
        ).all()
    }

    passages_out: list[dict[str, Any]] = []
    for p in act.passages:
        if only_passage_code is not None and p.code != only_passage_code:
            continue
        res = result_by_passage.get(p.code)
        lines_out: list[dict[str, Any]] = []
        for ln in sorted(p.lines, key=lambda x: (x.order_index, x.id)):
            sense = ln.sense
            solver_sense = model.senses.get(sense.code)
            eligible_ids = {
                r.id for r in solver.tone_eligible_readings(model, solver_sense)
            } if solver_sense else set()
            current_id = sense.decision.reading_id if sense.decision else None
            candidates = []
            for r in sorted(sense.readings, key=lambda x: x.id):
                candidates.append({
                    **reading_dict(r),
                    "tone_matches_line": r.tone == ln.required_tone,
                    "tone_eligible": r.id in eligible_ids,
                    "compatible_with_act": r.id in compat.get(sense.code, set()),
                    "is_current_decision": r.id == current_id,
                })
            lines_out.append({
                "line_code": ln.code,
                "order": ln.order_index,
                "text": ln.text,
                "sense_code": sense.code,
                "word": sense.word,
                "sense_meaning": sense.meaning or "",
                "required_tone": ln.required_tone,
                "checking": sense.code in open_review_senses,
                "current_decision": decision_dict(sense.decision),
                "candidates": candidates,
            })
        passages_out.append({
            "passage_code": p.code,
            "title": p.title or "",
            "order": p.order_index,
            "feasible": res.feasible if res else None,
            "component_passage_codes": res.passage_codes if res else [p.code],
            "component_sense_codes": res.sense_codes if res else [],
            "component_rhyme_group": res.rhyme if res else None,
            "under_review": any(
                ln.sense.code in open_review_senses for ln in p.lines),
            "ledgered": p.ledger_entry is not None,
            "ledger_stale": bool(p.ledger_entry and p.ledger_entry.stale),
            "lines": lines_out,
        })

    overall_feasible = all(v["feasible"] for v in component_views) and bool(component_views)
    payload: dict[str, Any] = {
        "act_code": act.code,
        "title": act.title or "",
        "feasible": overall_feasible,
        "components": component_views,
        "passages": passages_out,
    }
    if only_passage_code is not None:
        p = get_passage(db, only_passage_code)
        res = result_by_passage.get(only_passage_code)
        payload["passage"] = passages_out[0] if passages_out else None
        payload["component"] = _component_view(res, model) if res else None
        payload.pop("passages", None)
    return payload


def audit_act(db: Session, act_code: str) -> dict[str, Any]:
    act = get_act(db, act_code)
    return _audit_payload(db, act)


def audit_passage(db: Session, passage_code: str) -> dict[str, Any]:
    p = get_passage(db, passage_code)
    return _audit_payload(db, p.act, only_passage_code=passage_code)


# ---------------------------------------------------------------------------
# 读法解析与定音写入（核心核对）
# ---------------------------------------------------------------------------

def _resolve_target_reading(db: Session, sense: WordSense,
                            payload: DecisionIn) -> Reading:
    if payload.reading is not None:
        rin = payload.reading
        reading: Optional[Reading] = None
        if rin.code:
            reading = db.scalar(select(Reading).where(
                Reading.sense_id == sense.id, Reading.code == rin.code))
        if reading is None:
            reading = db.scalar(select(Reading).where(
                Reading.sense_id == sense.id, Reading.label == rin.reading,
                Reading.rhyme_group == rin.rhyme_group, Reading.tone == rin.tone))
        if reading is None:
            reading = Reading(
                sense_id=sense.id, code=rin.code, label=rin.reading,
                rhyme_group=rin.rhyme_group, tone=rin.tone, note=rin.note or "",
            )
            db.add(reading)
            db.flush()
            return reading
        reading.code = rin.code
        reading.label = rin.reading
        reading.rhyme_group = rin.rhyme_group
        reading.tone = rin.tone
        reading.note = rin.note or ""
        db.flush()
        return reading

    if payload.reading_id is not None:
        reading = db.get(Reading, payload.reading_id)
        if reading is None or reading.sense_id != sense.id:
            raise ApiError(404, "reading_not_found",
                           f"读法 id={payload.reading_id} 不存在或不属于词义 {sense.code}")
        return reading

    assert payload.reading_code is not None
    reading = db.scalar(select(Reading).where(
        Reading.sense_id == sense.id, Reading.code == payload.reading_code))
    if reading is None:
        raise ApiError(404, "reading_not_found",
                       f"词义 {sense.code} 下没有编号 {payload.reading_code!r} 的候选读法")
    return reading


def _resolve_review_reading(db: Session, sense: WordSense,
                            reading_id: Optional[int],
                            reading_code: Optional[str]) -> Optional[Reading]:
    if reading_id is None and reading_code is None:
        return None
    if reading_id is not None:
        r = db.get(Reading, reading_id)
        if r is None or r.sense_id != sense.id:
            raise ApiError(404, "reading_not_found", f"读法 id={reading_id} 不存在")
        return r
    r = db.scalar(select(Reading).where(
        Reading.sense_id == sense.id, Reading.code == reading_code))
    if r is None:
        raise ApiError(404, "reading_not_found",
                       f"词义 {sense.code} 下没有编号 {reading_code!r} 的候选读法")
    return r


def _no_solution_error(sense: WordSense, target: Reading,
                       current: Optional[Decision],
                       comp: Optional[solver.Component],
                       res: Optional[solver.ComponentResult]) -> ApiError:
    extra = {
        "sense_code": sense.code,
        "word": sense.word,
        "proposed_reading": reading_dict(target),
        "current_decision": decision_dict(current),
        "implicated_passages": list(comp.passages) if comp else [],
        "conflicts": res.conflicts if res else [],
    }
    return ApiError(
        409, "no_solution",
        f"读法「{target.label}」（{target.rhyme_group}·{target.tone}）与全折其他定音"
        f"及句末平仄搭配无解；已保留原定音，本次更改未入账。",
        extra=extra,
    )


def apply_decision(db: Session, sense_code: str, payload: DecisionIn,
                   review_id: Optional[int] = None) -> dict[str, Any]:
    """确认/更正某词义读法。

    先用“当前全部定音 + 本次拟议”求解牵连分量；无解则抛 409 且不写任何
    定音（会话由依赖回滚）。有解才 upsert Decision，并关闭相关核对、
    把受影响唱段的旧入账快照标记为 stale。
    """
    sense = get_sense(db, sense_code)
    act = sense.act
    target = _resolve_target_reading(db, sense, payload)

    model = build_model(db, act)
    comp = solver.component_for_sense(model, sense.code)

    current = db.scalar(select(Decision).where(Decision.sense_id == sense.id))
    proposed_fixed = dict(model.fixed)
    proposed_fixed[sense.code] = target.id

    res: Optional[solver.ComponentResult] = None
    if comp is not None:
        res = solver.analyze_component(model, comp, proposed_fixed)
        if not res.feasible:
            raise _no_solution_error(sense, target, current, comp, res)

    old_reading_id = current.reading_id if current else None
    action = payload.action
    if action is None:
        action = "confirm" if (current is None or old_reading_id == target.id) else "correct"

    if current is None:
        decision = Decision(
            sense_id=sense.id, reading_id=target.id, action=action,
            reviewer=payload.reviewer, note=payload.note or "",
        )
        db.add(decision)
    else:
        current.reading_id = target.id
        current.action = action
        current.reviewer = payload.reviewer if payload.reviewer is not None else current.reviewer
        current.note = payload.note or ""
        decision = current

    # 关闭该词义上仍开放的核对（若由 resolve 端点调用，优先关闭指定记录）。
    open_reviews = list(db.scalars(select(Review).where(
        Review.sense_id == sense.id, Review.status == "open")).all())
    now = datetime.now(timezone.utc)
    for rv in open_reviews:
        rv.status = "resolved"
        rv.resolved_at = now
        if review_id is not None and rv.id != review_id:
            # 同一词义理论上只有一条 open；其余一并关闭
            pass
    if review_id is not None:
        rv = db.get(Review, review_id)
        if rv is not None and rv.sense_id == sense.id and rv.status == "open":
            rv.status = "resolved"
            rv.resolved_at = now

    # 读法确实变更时，把牵连唱段已有的入账快照标记为过期（不删除记录）。
    if old_reading_id != target.id and comp is not None:
        passage_ids = [
            p.id for p in db.scalars(select(Passage).where(
                Passage.code.in_(comp.passages))).all()
        ]
        for entry in db.scalars(select(LedgerEntry).where(
                LedgerEntry.passage_id.in_(passage_ids))).all():
            entry.stale = True

    db.commit()
    db.refresh(decision)
    return {"decision": decision_dict(decision), "changed": old_reading_id != target.id}


# ---------------------------------------------------------------------------
# 核对中（Review）
# ---------------------------------------------------------------------------

def start_review(db: Session, sense_code: str, payload: ReviewIn) -> dict[str, Any]:
    sense = get_sense(db, sense_code)
    proposed = _resolve_review_reading(
        db, sense, payload.reading_id, payload.reading_code)

    review = db.scalar(select(Review).where(
        Review.sense_id == sense.id, Review.status == "open")
        .order_by(Review.id.desc()))
    if review is None:
        review = Review(sense_id=sense.id, status="open")
        db.add(review)
    review.proposed_reading_id = proposed.id if proposed is not None else None
    review.reviewer = payload.reviewer
    review.note = payload.note or ""

    model = build_model(db, sense.act)
    comp = solver.component_for_sense(model, sense.code)
    preview: Optional[dict[str, Any]] = None
    if comp is not None:
        fixed = dict(model.fixed)
        if proposed is not None:
            fixed[sense.code] = proposed.id
        res = solver.analyze_component(model, comp, fixed)
        review.preview_feasible = res.feasible
        preview = _component_view(res, model)
    else:
        review.preview_feasible = True

    db.commit()
    db.refresh(review)
    return {
        "review": review_dict(review),
        "sense_code": sense.code,
        "implicated_passages": list(comp.passages) if comp else [],
        "preview": preview,
    }


def resolve_review(db: Session, review_id: int, payload: DecisionIn) -> dict[str, Any]:
    review = get_review(db, review_id)
    if review.status != "open":
        raise ApiError(409, "review_closed",
                       f"核对记录 #{review_id} 已结束（status={review.status}），"
                       f"不能重复处理")
    sense_code = review.sense.code
    applied = apply_decision(db, sense_code, payload, review_id=review.id)
    review = db.get(Review, review_id)
    return {"review": review_dict(review), **applied}


def abandon_review(db: Session, review_id: int) -> dict[str, Any]:
    review = get_review(db, review_id)
    if review.status == "open":
        review.status = "abandoned"
        review.resolved_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(review)
    return {"review": review_dict(review)}


# ---------------------------------------------------------------------------
# 入账（按唱段；依赖分量隔离）
# ---------------------------------------------------------------------------

def ledger_passage(db: Session, passage_code: str,
                   payload: Optional[LedgerIn] = None) -> dict[str, Any]:
    payload = payload or LedgerIn()
    passage = get_passage(db, passage_code)
    act = passage.act
    model = build_model(db, act)
    comps = solver.build_components(model)
    comp = next((c for c in comps if passage.code in c.passages), None)
    if comp is None:
        raise ApiError(400, "passage_not_in_graph",
                       f"唱段 {passage.code} 没有可求解的句末词义约束")

    # 1) 牵连分量内是否有“一处在核对”
    open_reviews = list(db.scalars(
        select(Review).join(WordSense, Review.sense_id == WordSense.id)
        .where(WordSense.code.in_(comp.senses), Review.status == "open")
        .order_by(Review.id.desc())
    ).all())
    if open_reviews:
        checking = sorted({r.sense.code for r in open_reviews})
        raise ApiError(
            409, "review_in_progress",
            f"唱段 {passage.code} 的牵连分量内有词义正在核对（{', '.join(checking)}）；"
            f"请先完成该处核对。与它无直接/间接共用词义的其他唱段可先行入账。",
            extra={
                "checking_senses": checking,
                "implicated_passages": list(comp.passages),
                "open_reviews": [review_dict(r) for r in open_reviews],
            },
        )

    # 2) 分量内各词义都须已有定音
    missing = [sc for sc in comp.senses if sc not in model.fixed]
    if missing:
        raise ApiError(
            409, "unset_senses",
            f"唱段 {passage.code} 牵连分量内尚有词义未定音：{', '.join(missing)}；"
            f"请先由编校确认/更正读法后再入账。",
            extra={"missing_senses": missing,
                   "implicated_passages": list(comp.passages)},
        )

    # 3) 与全部定音一并核对（写入路径已保证，这里兜底）
    res = solver.analyze_component(model, comp, model.fixed)
    if not res.feasible:
        raise ApiError(
            409, "no_solution",
            "入账核对发现该牵连分量无解，已保留现有定音与入账记录。",
            extra={"implicated_passages": list(comp.passages),
                   "conflicts": res.conflicts},
        )

    entry = db.scalar(select(LedgerEntry).where(LedgerEntry.passage_id == passage.id))
    snapshot = {
        "rhyme_group": res.rhyme,
        "assignments": {
            sc: solver_reading_dict(model.reading(rid))
            for sc, rid in sorted(res.assignment.items())
            if model.reading(rid) is not None
        },
        "passage_codes": list(comp.passages),
        "sense_codes": list(comp.senses),
    }

    def _line_views() -> list[dict[str, Any]]:
        views = []
        for ln in sorted(passage.lines, key=lambda x: (x.order_index, x.id)):
            rid = model.fixed.get(ln.sense.code)
            r = model.reading(rid) if rid is not None else None
            views.append({
                "line_code": ln.code, "text": ln.text,
                "sense_code": ln.sense.code, "required_tone": ln.required_tone,
                "reading": solver_reading_dict(r),
            })
        return views

    if entry is not None and not entry.stale:
        # 已入账且其后定音未变更：重复确认幂等返回，不新增版本。
        return {
            "ok": True,
            "created": False,
            "replayed": True,
            "ledger": ledger_dict(entry),
            "passage_code": passage.code,
            "rhyme_group": entry.rhyme_group or res.rhyme,
            "lines": _line_views(),
        }

    if entry is None:
        entry = LedgerEntry(
            passage_id=passage.id, version=1, reviewer=payload.reviewer,
            rhyme_group=res.rhyme or "", snapshot=snapshot, stale=False,
        )
        db.add(entry)
        created = True
    else:
        # 旧快照因定音更正而过期：重新核对并刷新快照、版本 +1。
        entry.version += 1
        entry.reviewer = payload.reviewer if payload.reviewer is not None else entry.reviewer
        entry.rhyme_group = res.rhyme or ""
        entry.snapshot = snapshot
        entry.stale = False
        created = False
    db.commit()
    db.refresh(entry)

    return {
        "ok": True,
        "created": created,
        "replayed": False,
        "ledger": ledger_dict(entry),
        "passage_code": passage.code,
        "rhyme_group": res.rhyme,
        "lines": _line_views(),
    }


def list_ledger(db: Session, act_code: str) -> dict[str, Any]:
    act = get_act(db, act_code)
    entries = list(db.scalars(
        select(LedgerEntry).join(Passage, LedgerEntry.passage_id == Passage.id)
        .where(Passage.act_id == act.id)
        .order_by(Passage.order_index, Passage.code)
    ).all())
    return {"act_code": act.code, "count": len(entries),
            "entries": [ledger_dict(e) for e in entries]}


# ---------------------------------------------------------------------------
# 档案详情 / 列表
# ---------------------------------------------------------------------------

def act_detail(db: Session, act_code: str) -> dict[str, Any]:
    act = get_act(db, act_code)
    return {
        "act_code": act.code,
        "title": act.title or "",
        "created_at": iso(act.created_at),
        "senses": [sense_detail(s) for s in act.senses],
        "passages": [
            {
                "passage_code": p.code,
                "title": p.title or "",
                "order": p.order_index,
                "ledgered": p.ledger_entry is not None,
                "lines": [
                    {"line_code": ln.code, "order": ln.order_index, "text": ln.text,
                     "sense_code": ln.sense.code, "required_tone": ln.required_tone}
                    for ln in sorted(p.lines, key=lambda x: (x.order_index, x.id))
                ],
            }
            for p in act.passages
        ],
    }


def sense_detail(sense: WordSense) -> dict[str, Any]:
    return {
        "sense_code": sense.code,
        "word": sense.word,
        "meaning": sense.meaning or "",
        "act_code": sense.act.code if sense.act is not None else None,
        "readings": [reading_dict(r) for r in sorted(sense.readings, key=lambda x: x.id)],
        "decision": decision_dict(sense.decision),
        "open_reviews": [review_dict(r) for r in sense.reviews if r.status == "open"],
    }


def list_acts(db: Session) -> list[dict[str, Any]]:
    acts = list(db.scalars(select(Act).order_by(Act.id)).all())
    out = []
    for a in acts:
        ledger_count = len([p for p in a.passages if p.ledger_entry is not None])
        out.append({
            "act_code": a.code,
            "title": a.title or "",
            "passage_count": len(a.passages),
            "sense_count": len(a.senses),
            "line_count": sum(len(p.lines) for p in a.passages),
            "ledgered_passage_count": ledger_count,
            "created_at": iso(a.created_at),
        })
    return out

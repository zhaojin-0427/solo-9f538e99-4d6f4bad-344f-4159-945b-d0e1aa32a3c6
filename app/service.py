"""业务服务层：档案录入、审音查询、定音/核对工作流与入账规则。

所有写操作都在请求会话内完成；任何“无解”冲突都在写入定音之前判定，
冲突时请求会话回滚，因此原有定音（Decision）与候选读法保持不变。

核对（Review）状态机与并发顺序：

- 核对行只能由 ``open`` 原子转移到 ``resolved``（由其自身的 resolve 胜出）
  或 ``abandoned``（由 abandon 胜出）。转移一律使用带
  ``WHERE status='open'`` 的条件 UPDATE，以 ``rowcount`` 仲裁先后，
  不依赖会话身份映射里可能陈旧的 ORM 对象。
- resolve 的“试算”阶段只读：当场补录的新候选只挂在会话中、不 flush，
  求解时以内存覆盖方式纳入模型——因此另一位编校可以在试算期间放弃并
  重新发起核对，放弃先落库时，迟到的 resolve 在提交前的仲裁中失败，
  返回 409 ``review_closed`` 并整体回滚（补录候选与定音都不入库）。
- resolve 只终结它被指定的那一条核对；绝不会顺带关闭放弃后新开的核对。
- 确认先落库时，迟到的 abandon 条件更新命中 0 行，不会把 ``resolved``
  覆盖成 ``abandoned``，而是回显已确认状态与定音（200，幂等语义）。
- 落库前会用“提交时的全部定音”（含并发刚写入的其他定音）再核对一次；
  无解则回滚并保留原定音，核对仍为 ``open``。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select, update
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
    """解析本次确认指向的读法。

    注意：内联 ``reading`` 当场补录的新候选只 ``add`` 到会话、**不 flush**，
    其主键尚为 ``None``。调用方在试算时用内存覆盖把它纳入求解；只有核对
    通过、核对状态仲裁胜出后才统一 flush + commit，保证“补录候选随成功
    定音一起保存”，失败时随事务回滚、候选不留痕。
    """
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
            return reading
        reading.code = rin.code
        reading.label = rin.reading
        reading.rhyme_group = rin.rhyme_group
        reading.tone = rin.tone
        reading.note = rin.note or ""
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


# 试算时给“尚未落库的内联新候选”使用的临时读法 id（真实主键均为正整数）。
_PENDING_READING_TRIAL_ID = -1


def _inject_proposed_reading(model: solver.ActModel, sense_code: str,
                             target: Reading) -> int:
    """把本次拟议读法（含未入库的补录候选）覆盖进求解模型，返回试算用 id。

    已落库候选沿用其真实 id（替换模型中同名旧条目，使当场编辑的韵部/平仄
    也按请求值试算）；未落库的新候选使用临时负 id 并登记到读数索引。
    """
    solver_sense = model.senses.get(sense_code)
    trial_rid = target.id if target.id is not None else _PENDING_READING_TRIAL_ID
    override = solver.Reading(
        id=trial_rid,
        label=target.label,
        rhyme=target.rhyme_group,
        tone=solver.normalize_tone(target.tone),
        code=target.code,
    )
    if solver_sense is not None:
        kept = tuple(r for r in solver_sense.readings if r.id != trial_rid)
        model.senses[sense_code] = solver.Sense(
            code=solver_sense.code, word=solver_sense.word,
            readings=(*kept, override),
        )
    model._reading_index[trial_rid] = override
    return trial_rid


def _claim_review_status(db: Session, review_id: int, new_status: str,
                         now: datetime) -> bool:
    """原子地把指定核对从 open 翻转到 ``new_status``（resolved/abandoned）。

    条件 UPDATE 在 SQL 层仲裁：只有仍为 open 的行能被更新（rowcount=1）。
    使用 Core 表更新，不触碰会话身份映射中的陈旧 ORM 状态，因此迟到的
    resolve/abandon 不可能用内存里的旧 status 覆盖先落库的终态。
    """
    result = db.execute(
        update(Review.__table__)
        .where(Review.__table__.c.id == review_id,
               Review.__table__.c.status == "open")
        .values(status=new_status, resolved_at=now)
    )
    return result.rowcount == 1


def _close_open_reviews_for_sense(db: Session, sense_id: int,
                                  now: datetime) -> int:
    """直接定音路径：原子关闭该词义当前所有 open 核对，返回更新行数。"""
    result = db.execute(
        update(Review.__table__)
        .where(Review.__table__.c.sense_id == sense_id,
               Review.__table__.c.status == "open")
        .values(status="resolved", resolved_at=now)
    )
    return result.rowcount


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
                       current_decision_payload: Optional[dict[str, Any]],
                       comp: Optional[solver.Component],
                       res: Optional[solver.ComponentResult]) -> ApiError:
    extra = {
        "sense_code": sense.code,
        "word": sense.word,
        "proposed_reading": reading_dict(target),
        "current_decision": current_decision_payload,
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
    """确认/更正某词义读法（resolve 与直接 decision 共用）。

    阶段：
    1. 解析目标读法（内联补录候选暂不入库），构建当前档案的求解模型，
       把拟议读法覆盖进模型后做**只读试算**。无解即抛 409，会话回滚，
       原定音/候选/开放核对全部不变。
    2. 试算通过后，在同一事务内写入补录候选与 Decision。
    3. 用落库时刻的全部定音（``expire_all`` 后重建模型，包含本事务刚写的
       定音与并发会话已提交的其他定音）再核对一次；此时无解同样回滚，
       核对保持 ``open``。
    4. 若由 resolve 调用，只对 ``review_id`` 这一条核对做条件认领
       （open→resolved）。认领失败说明它在试算/落库期间已被放弃（或终结）：
       回滚本次定音与补录候选，抛 409 ``review_closed`` 并回显核对终态。
       直接 decision 路径则原子关闭该词义当前所有 open 核对。
    """
    sense = get_sense(db, sense_code)
    act = sense.act
    target = _resolve_target_reading(db, sense, payload)

    current = db.scalar(select(Decision).where(Decision.sense_id == sense.id))
    current_payload = decision_dict(current)

    # ---- 阶段 1：只读试算（不产生任何写锁；竞争窗口在此期间开放）----
    model = build_model(db, act)
    trial_rid = _inject_proposed_reading(model, sense.code, target)
    comp = solver.component_for_sense(model, sense.code)

    proposed_fixed = dict(model.fixed)
    proposed_fixed[sense.code] = trial_rid

    res: Optional[solver.ComponentResult] = None
    if comp is not None:
        res = solver.analyze_component(model, comp, proposed_fixed)
        if not res.feasible:
            raise _no_solution_error(sense, target, current_payload, comp, res)

    # ---- 阶段 2：补录候选与定音在同一事务写入 ----
    if target.id is None:
        # 当场补录的新候选此时才取得主键；随后 Decision 引用它，
        # 二者随本次 commit 一起成功，或随回滚一起消失。
        db.flush()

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
    db.flush()

    # ---- 阶段 3：按“落库时”的其他定音（含并发提交）最终复核 ----
    db.expire_all()
    final_model = build_model(db, act)
    final_res: Optional[solver.ComponentResult] = None
    if comp is not None:
        final_res = solver.analyze_component(final_model, comp, final_model.fixed)
        if not final_res.feasible:
            # 落库瞬间其他定音的变化导致无解：整体回滚，保留原定音与开放核对。
            raise _no_solution_error(sense, target, current_payload, comp, final_res)

    # ---- 阶段 4：核对状态机原子仲裁 ----
    now = datetime.now(timezone.utc)
    if review_id is not None:
        claimed = _claim_review_status(db, review_id, "resolved", now)
        if not claimed:
            # 目标核对已被并发的 abandon 先落库（或已终结）。撤销本次全部写入，
            # 用新事务重读核对终态后返回 409；不触碰其他（可能新开的）核对。
            db.rollback()
            ended_review = db.get(Review, review_id)
            ended_decision = db.scalar(
                select(Decision).where(Decision.sense_id == sense.id))
            status = ended_review.status if ended_review is not None else "missing"
            raise ApiError(
                409, "review_closed",
                f"核对记录 #{review_id} 已结束（status={status}），"
                f"本次确认未生效；原定音与候选保持不变，新开的核对不受影响。",
                extra={
                    "review": review_dict(ended_review) if ended_review is not None else None,
                    "sense_code": sense_code,
                    "current_decision": decision_dict(ended_decision),
                },
            )
    else:
        _close_open_reviews_for_sense(db, sense.id, now)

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
        # 顺序性的“旧核对已结束”快速失败（竞争窗口内的失败由 apply_decision
        # 提交前的条件认领仲裁并抛同样的 review_closed）。
        raise ApiError(409, "review_closed",
                       f"核对记录 #{review_id} 已结束（status={review.status}），"
                       f"不能重复处理",
                       extra={"review": review_dict(review)})
    sense_code = review.sense.code
    applied = apply_decision(db, sense_code, payload, review_id=review.id)
    # 条件更新已在同一事务内提交；作废身份映射缓存，重读落库后的核对行。
    db.expire_all()
    review = db.get(Review, review_id)
    return {"review": review_dict(review), **applied}


def abandon_review(db: Session, review_id: int) -> dict[str, Any]:
    """放弃核对：open→abandoned 原子落库。

    - 仍是 open：本次放弃胜出，返回 200 与 ``outcome="abandoned"``；
    - 已是 abandoned：重复放弃幂等，返回 200 与 ``outcome="already_abandoned"``；
    - 已被确认 resolved（确认先落库）：条件更新 0 行，**绝不覆盖**已确认状态，
      返回 200 并回显 resolved 核对与当前定音（``outcome="already_resolved"``），
      定音保留。
    """
    get_review(db, review_id)  # 不存在时抛 404
    now = datetime.now(timezone.utc)
    won = _claim_review_status(db, review_id, "abandoned", now)
    db.commit()

    db.expire_all()
    current = db.get(Review, review_id)
    if current is None:  # 理论上不会发生（前面已确认存在）
        raise not_found("核对记录", str(review_id))

    if won:
        return {"review": review_dict(current), "outcome": "abandoned",
                "changed": True}

    if current.status == "resolved":
        decision = db.scalar(
            select(Decision).where(Decision.sense_id == current.sense_id))
        return {
            "review": review_dict(current),
            "outcome": "already_resolved",
            "changed": False,
            "decision": decision_dict(decision),
            "message": f"核对记录 #{review_id} 已确认定音（status=resolved）；"
                       f"迟到的放弃未生效，定音与候选保持不变。",
        }

    # current.status == "abandoned"：同一核对被重复放弃，幂等返回。
    return {"review": review_dict(current), "outcome": "already_abandoned",
            "changed": False}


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

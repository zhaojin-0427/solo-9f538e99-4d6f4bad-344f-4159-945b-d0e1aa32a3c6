"""审音约束求解（纯逻辑，不依赖数据库与 Web 框架）。

业务规则（任务书）：

1. 每个句末词义（Sense）有若干候选读法（Reading），每个读法带
   韵部（rhyme_group）与平仄（tone，``平`` / ``仄``）。
2. 读法的平仄必须合该句所需平仄（Line.required_tone）；同一词义跨多句
   时，唯一读法必须同时满足它出现的每一句。
3. 同一唱段（Passage，即“段”）内各句句末须同韵。
4. 同一词义跨唱段只能使用同一读法。

由规则 3、4 可推出一个关键结构：把“唱段”和“词义”作为二分图两侧节点、
把“某句使用某词义”作为边，则每个连通分量内的所有唱段与所有词义必须共用
**同一个韵部**——唱段内同韵，而共享词义（直接共用）或经由词义/唱段
链条（间接共用）会把韵部约束一路传递下去。

因此单个连通分量的求解等价于：为该分量选一个可行韵部 R，使分量内每个
词义都存在至少一个“平仄合格且韵部为 R”的候选读法；已入账的定音
（fixed）会把相关词义钉到具体读法（也就钉住了韵部）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

PING = "平"
ZE = "仄"
TONES = (PING, ZE)

_TONE_ALIASES = {
    "平": PING,
    "平声": PING,
    "ping": PING,
    "p": PING,
    "level": PING,
    "阴平": PING,
    "阳平": PING,
    "仄": ZE,
    "仄声": ZE,
    "ze": ZE,
    "z": ZE,
    "oblique": ZE,
    "上声": ZE,
    "去声": ZE,
    "入声": ZE,
}


def normalize_tone(value: object) -> str:
    """把各种平仄写法归一为 ``平`` / ``仄``；无法识别时抛 ValueError。"""
    if value is None:
        raise ValueError("平仄不能为空，应为 '平' 或 '仄'")
    raw = str(value).strip()
    if not raw:
        raise ValueError("平仄不能为空，应为 '平' 或 '仄'")
    key = raw.lower()
    if key in _TONE_ALIASES:
        return _TONE_ALIASES[key]
    if raw in _TONE_ALIASES:
        return _TONE_ALIASES[raw]
    raise ValueError(f"无法识别的平仄 {raw!r}（应为 '平' 或 '仄'）")


@dataclass(frozen=True)
class Reading:
    """一个候选读法。"""

    id: int
    label: str  # 读法本身，如拼音 / 注音 / 异读说明
    rhyme: str  # 韵部，如 “江阳”
    tone: str  # 平仄，normalize_tone 后的 “平” / “仄”
    code: Optional[str] = None  # 导入时的稳定编号，可空


@dataclass(frozen=True)
class Sense:
    """句末词的一个词义编号。"""

    code: str
    word: str
    readings: tuple[Reading, ...]


@dataclass(frozen=True)
class Line:
    """一句唱词（句）。"""

    code: str
    passage_code: str
    sense_code: str
    required_tone: str  # 该句句末所需平仄
    text: str = ""


@dataclass(frozen=True)
class Passage:
    """一个唱段（段），含若干句。"""

    code: str
    title: str = ""
    order_index: int = 0
    line_codes: tuple[str, ...] = ()


@dataclass
class Component:
    """唱段—词义二分图的一个连通分量（韵脚牵连单元）。"""

    passages: list[str]
    senses: list[str]


@dataclass
class ComponentResult:
    """一个连通分量在某组定音（fixed）下的分析结果。"""

    passage_codes: list[str]
    sense_codes: list[str]
    feasible: bool
    feasible_rhymes: list[str]  # 该分量在 fixed 下仍可统一的全部韵部（有序）
    rhyme: Optional[str]  # 给出的一个可行韵部（有定音钉住时即钉住的韵）
    assignment: dict[str, int]  # sense_code -> reading.id 的一个合法解
    compatible: dict[str, set[int]]  # sense_code -> 能出现在某个解中的读法 id
    conflicts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "passage_codes": list(self.passage_codes),
            "sense_codes": list(self.sense_codes),
            "feasible": self.feasible,
            "feasible_rhymes": list(self.feasible_rhymes),
            "rhyme": self.rhyme,
            "assignment": dict(self.assignment),
            "compatible": {k: sorted(v) for k, v in self.compatible.items()},
            "conflicts": list(self.conflicts),
        }


class ActModel:
    """一折戏的审音模型（求解器输入）。"""

    def __init__(
        self,
        act_code: str,
        passages: dict[str, Passage],
        lines: dict[str, Line],
        senses: dict[str, Sense],
        fixed: Optional[dict[str, int]] = None,
    ) -> None:
        self.act_code = act_code
        self.passages = passages
        self.lines = lines
        self.senses = senses
        # 当前已定音：sense_code -> reading.id
        self.fixed: dict[str, int] = dict(fixed or {})

        self._reading_index: dict[int, Reading] = {}
        for sense in senses.values():
            for reading in sense.readings:
                self._reading_index[reading.id] = reading

        self._sense_lines: dict[str, list[Line]] = {code: [] for code in senses}
        self._passage_senses: dict[str, list[str]] = {
            code: [] for code in passages
        }
        for line in lines.values():
            self._sense_lines.setdefault(line.sense_code, []).append(line)
            ps = self._passage_senses.setdefault(line.passage_code, [])
            if line.sense_code not in ps:
                ps.append(line.sense_code)

    def reading(self, reading_id: int) -> Optional[Reading]:
        return self._reading_index.get(reading_id)

    def lines_of_sense(self, sense_code: str) -> list[Line]:
        return list(self._sense_lines.get(sense_code, ()))

    def senses_of_passage(self, passage_code: str) -> list[str]:
        return list(self._passage_senses.get(passage_code, ()))

    def passages_of_sense(self, sense_code: str) -> list[str]:
        seen: list[str] = []
        for line in self.lines_of_sense(sense_code):
            if line.passage_code not in seen:
                seen.append(line.passage_code)
        return seen


def tone_eligible_readings(model: ActModel, sense: Sense) -> list[Reading]:
    """读法平仄必须合该词义出现的每一句；若各句要求互相矛盾则无一合格。"""
    required_tones = {line.required_tone for line in model.lines_of_sense(sense.code)}
    if not required_tones:
        return list(sense.readings)
    if len(required_tones) > 1:
        # 同一词义跨句要求了互相矛盾的平仄，任何单一读法都无法同时满足。
        return []
    required = next(iter(required_tones))
    return [r for r in sense.readings if r.tone == required]


def build_components(model: ActModel) -> list[Component]:
    """用并查集求唱段—词义二分图的连通分量，按首次出现顺序返回。"""
    parent: dict[str, str] = {}

    def find(node: str) -> str:
        parent.setdefault(node, node)
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != node:
            nxt = parent[node]
            parent[node] = root
            node = nxt
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            # 简单按字典序合并，保证结果稳定
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for pcode in model.passages:
        find(f"p:{pcode}")
    for scode in model.senses:
        find(f"s:{scode}")
    for line in model.lines.values():
        union(f"p:{line.passage_code}", f"s:{line.sense_code}")

    groups: dict[str, Component] = {}
    order: list[str] = []
    for pcode in model.passages:
        root = find(f"p:{pcode}")
        if root not in groups:
            groups[root] = Component(passages=[], senses=[])
            order.append(root)
        groups[root].passages.append(pcode)
    for scode in model.senses:
        root = find(f"s:{scode}")
        if root not in groups:
            groups[root] = Component(passages=[], senses=[])
            order.append(root)
        groups[root].senses.append(scode)

    # 只保留真正含唱段（即被句子引用）的分量；孤立词义不参与审音。
    components = [groups[root] for root in order if groups[root].passages]
    for comp in components:
        comp.passages.sort(key=lambda c: (model.passages[c].order_index, c))
        comp.senses.sort()
    return components


def component_for_sense(model: ActModel, sense_code: str) -> Optional[Component]:
    for comp in build_components(model):
        if sense_code in comp.senses:
            return comp
    return None


def _conflict(
    ctype: str,
    message: str,
    comp: Component,
    **details: object,
) -> dict:
    return {
        "type": ctype,
        "message": message,
        "implicated_passages": list(comp.passages),
        **details,
    }


def analyze_component(
    model: ActModel,
    comp: Component,
    fixed: Optional[dict[str, int]] = None,
) -> ComponentResult:
    """分析一个连通分量在给定定音映射下的可行韵部、解与候选兼容性。"""
    fixed_map = dict(model.fixed if fixed is None else fixed)
    conflicts: list[dict] = []

    eligible_ids: dict[str, list[int]] = {}
    rhyme_sets: dict[str, set[str]] = {}

    for sc in comp.senses:
        sense = model.senses.get(sc)
        if sense is None:
            conflicts.append(
                _conflict("missing_sense", f"词义 {sc} 在模型中不存在", comp,
                          sense_code=sc)
            )
            eligible_ids[sc] = []
            rhyme_sets[sc] = set()
            continue
        eligible = tone_eligible_readings(model, sense)
        eligible_ids[sc] = [r.id for r in eligible]
        rhyme_sets[sc] = {r.rhyme for r in eligible}

        required_tones = sorted({
            line.required_tone for line in model.lines_of_sense(sc)
        })
        if not eligible:
            conflicts.append(_conflict(
                "no_tone_eligible_reading",
                f"词义「{sense.word}」({sc}) 的候选读法没有一个合句末平仄"
                f"（该词义出现的句子要求：{'/'.join(required_tones)}）",
                comp,
                sense_code=sc,
                word=sense.word,
                required_tones=required_tones,
                line_codes=[ln.code for ln in model.lines_of_sense(sc)],
            ))

    # 定音（fixed）校验：读法存在、平仄合格、并钉住韵部。
    pinned_rhymes: dict[str, str] = {}
    hard_error = False
    for sc in comp.senses:
        if sc not in fixed_map:
            continue
        rid = fixed_map[sc]
        reading = model.reading(rid)
        sense = model.senses.get(sc)
        if reading is None or sense is None or reading.id not in [
            r.id for r in sense.readings
        ]:
            hard_error = True
            conflicts.append(_conflict(
                "unknown_reading",
                f"词义 {sc} 的定音读法 id={rid} 不存在或不属于该词义",
                comp, sense_code=sc, reading_id=rid,
            ))
            continue
        if rid not in eligible_ids[sc]:
            hard_error = True
            required_tones = sorted({
                line.required_tone for line in model.lines_of_sense(sc)
            })
            conflicts.append(_conflict(
                "decision_tone_mismatch",
                f"词义「{sense.word}」({sc}) 原定音「{reading.label}」"
                f"（{reading.tone} 声）不合句末所需平仄"
                f"（{'/'.join(required_tones)}）",
                comp,
                sense_code=sc,
                word=sense.word,
                reading_id=rid,
                reading_label=reading.label,
                reading_tone=reading.tone,
                required_tones=required_tones,
                line_codes=[ln.code for ln in model.lines_of_sense(sc)],
            ))
            continue
        pinned_rhymes[sc] = reading.rhyme

    # 分量统一韵部 = 各词义“平仄合格读法韵部”的交集，再与各定音钉住的韵求交。
    feasible_rhymes = set.intersection(*rhyme_sets.values()) if rhyme_sets else set()
    for sc, rhyme in pinned_rhymes.items():
        if rhyme not in feasible_rhymes:
            conflicts.append(_conflict(
                "fixed_rhyme_clash",
                f"词义 {sc} 的定音韵部「{rhyme}」与该分量其他句末约束冲突，"
                f"无法让 {len(comp.passages)} 个唱段同韵",
                comp,
                sense_code=sc,
                pinned_rhyme=rhyme,
                achievable_rhymes=sorted(feasible_rhymes),
            ))
        feasible_rhymes &= {rhyme}

    ordered_rhymes = sorted(feasible_rhymes)
    feasible = (not hard_error) and bool(ordered_rhymes)

    # 选一个韵部构造一个合法解：优先采用定音钉住的韵（它们若一致必在交集中）。
    chosen_rhyme: Optional[str] = None
    assignment: dict[str, int] = {}
    if feasible:
        pin_values = set(pinned_rhymes.values())
        if len(pin_values) == 1:
            chosen_rhyme = next(iter(pin_values))
        else:
            chosen_rhyme = ordered_rhymes[0]
        for sc in comp.senses:
            if sc in fixed_map and fixed_map[sc] in eligible_ids[sc]:
                assignment[sc] = fixed_map[sc]
            else:
                picked = next(
                    (rid for rid in eligible_ids[sc]
                     if model.reading(rid) is not None
                     and model.reading(rid).rhyme == chosen_rhyme),
                    None,
                )
                if picked is None:  # 理论上不会发生
                    feasible = False
                    break
                assignment[sc] = picked

    if not feasible and not hard_error and not any(
        c["type"] == "fixed_rhyme_clash" for c in conflicts
    ):
        # 韵部无法统一且无更精确的定音/平仄冲突时，逐唱段计算“本段内可成立
        # 的韵部”，给出直接/间接共用词义的牵连链条。
        passage_rhymes: dict[str, list[str]] = {}
        for pcode in comp.passages:
            psenses = model.senses_of_passage(pcode)
            sets = [rhyme_sets.get(sc, set()) for sc in psenses if sc in rhyme_sets]
            local = set.intersection(*sets) if sets else set()
            passage_rhymes[pcode] = sorted(local)
        forced = {p: rhymes for p, rhymes in passage_rhymes.items() if len(rhymes) == 1}
        if forced:
            desc = "；".join(f"唱段 {p} 被约束到「{rhymes[0]}」"
                             for p, rhymes in sorted(forced.items()))
            conflicts.append(_conflict(
                "rhyme_clash",
                f"该牵连分量内各唱段无法同韵：{desc}；"
                f"共享词义（直接或间接共用）把不同韵部约束到了同一读法上",
                comp,
                passage_rhymes=passage_rhymes,
                forced_rhymes=forced,
                rhyme_options={sc: sorted(rhyme_sets.get(sc, set())) for sc in comp.senses},
            ))
        elif not conflicts:
            conflicts.append(_conflict(
                "rhyme_unreachable",
                f"唱段 {', '.join(comp.passages)} 的句末词无法统一到同一韵部",
                comp,
                passage_rhymes=passage_rhymes,
                rhyme_options={sc: sorted(rhyme_sets.get(sc, set())) for sc in comp.senses},
            ))

    # 每个读法是否能出现在某个解中：平仄合格且其韵部属于可行韵部。
    compatible: dict[str, set[int]] = {}
    for sc in comp.senses:
        ok: set[int] = set()
        for rid in eligible_ids[sc]:
            reading = model.reading(rid)
            if reading is not None and reading.rhyme in feasible_rhymes:
                ok.add(rid)
        compatible[sc] = ok

    return ComponentResult(
        passage_codes=list(comp.passages),
        sense_codes=list(comp.senses),
        feasible=feasible,
        feasible_rhymes=ordered_rhymes if feasible else [],
        rhyme=chosen_rhyme,
        assignment=assignment if feasible else {},
        compatible=compatible,
        conflicts=conflicts,
    )


def analyze_act(
    model: ActModel,
    fixed: Optional[dict[str, int]] = None,
) -> list[ComponentResult]:
    """分析整折的所有连通分量。"""
    return [analyze_component(model, comp, fixed) for comp in build_components(model)]


def candidate_compatibility(
    model: ActModel,
    fixed: dict[str, int],
) -> dict[str, set[int]]:
    """查询用：对每个词义，按“其他词义的定音”为锚点，计算本词义哪些读法
    仍能与全折搭配（本词义自身的原定音不作为固定约束，以便编辑更正）。"""
    result: dict[str, set[int]] = {}
    for comp in build_components(model):
        for sc in comp.senses:
            other_fixed = {k: v for k, v in fixed.items() if k != sc}
            res = analyze_component(model, comp, other_fixed)
            result[sc] = set(res.compatible.get(sc, set()))
    return result

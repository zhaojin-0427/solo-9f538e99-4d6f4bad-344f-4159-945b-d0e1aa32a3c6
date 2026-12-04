"""Pydantic 请求/响应 schema。字段名用英文，description 用中文以便 /docs 阅读。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .solver import normalize_tone


class ReadingIn(BaseModel):
    """一个候选读法。"""

    code: Optional[str] = Field(default=None, description="读法稳定编号，可选")
    reading: str = Field(..., min_length=1, description="读法，如拼音/注音/异读说明")
    rhyme_group: str = Field(..., min_length=1, description="韵部，如 江阳 / 中东 / 发花")
    tone: str = Field(..., description="该读法平仄：平 或 仄（也接受 ping/ze 等）")
    note: Optional[str] = Field(default=None, description="备注")

    @field_validator("tone")
    @classmethod
    def _normalize_tone(cls, v: str) -> str:
        return normalize_tone(v)

    @field_validator("rhyme_group", "reading")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class SenseIn(BaseModel):
    """句末词的词义编号及其候选读法。"""

    code: str = Field(..., min_length=1, description="词义编号，如 YX-XING-01")
    word: str = Field(..., min_length=1, description="句末词，如 行")
    meaning: str = Field(default="", description="词义说明")
    readings: list[ReadingIn] = Field(
        ..., min_length=1, description="该词义的候选读法（至少一个），各带韵部与平仄")

    @field_validator("code", "word")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class LineIn(BaseModel):
    """一句唱段中的句子。"""

    code: str = Field(..., min_length=1, description="句编号")
    order: int = Field(default=0, description="句序（段内顺序）")
    text: str = Field(default="", description="唱词文本")
    sense_code: str = Field(..., min_length=1, description="句末词的词义编号")
    required_tone: str = Field(..., description="该句末所需平仄：平 或 仄")

    @field_validator("required_tone")
    @classmethod
    def _normalize_tone(cls, v: str) -> str:
        return normalize_tone(v)

    @field_validator("code", "sense_code")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class PassageIn(BaseModel):
    """一个唱段（段）。"""

    code: str = Field(..., min_length=1, description="唱段编号，如 CD-01")
    title: str = Field(default="", description="唱段名称，如 【懒画眉·寻春】")
    order: int = Field(default=0, description="唱段在折内的顺序")
    lines: list[LineIn] = Field(..., min_length=1, description="该唱段的各句")

    @field_validator("code")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class ActImport(BaseModel):
    """整折审音档案录入：折戏 + 各词义候选读法 + 各唱段各句。

    按编号 upsert：已存在的折/词义/唱段/句/读法会更新，已定音（Decision）
    与入账记录保留。
    """

    act_code: str = Field(..., min_length=1, description="折戏编号，如 zhe-chunyuan")
    title: str = Field(default="", description="折戏名称")
    senses: list[SenseIn] = Field(..., min_length=1, description="本折涉及的句末词义")
    passages: list[PassageIn] = Field(..., min_length=1, description="本折各唱段")

    @field_validator("act_code")
    @classmethod
    def _strip_act(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _check_references_and_uniqueness(self) -> "ActImport":
        sense_codes = [s.code for s in self.senses]
        if len(set(sense_codes)) != len(sense_codes):
            dupes = sorted({c for c in sense_codes if sense_codes.count(c) > 1})
            raise ValueError(f"词义编号重复: {dupes}")

        line_codes: list[str] = []
        passage_codes = [p.code for p in self.passages]
        if len(set(passage_codes)) != len(passage_codes):
            dupes = sorted({c for c in passage_codes if passage_codes.count(c) > 1})
            raise ValueError(f"唱段编号重复: {dupes}")

        sense_set = set(sense_codes)
        for p in self.passages:
            for line in p.lines:
                line_codes.append(line.code)
                if line.sense_code not in sense_set:
                    raise ValueError(
                        f"句 {line.code} 的句末词义编号 {line.sense_code!r} "
                        f"未在 senses 中录入")
        if len(set(line_codes)) != len(line_codes):
            dupes = sorted({c for c in line_codes if line_codes.count(c) > 1})
            raise ValueError(f"句编号重复: {dupes}")

        # 同一词义下读法编号/内容不得重复
        for s in self.senses:
            codes = [r.code for r in s.readings if r.code]
            if len(set(codes)) != len(codes):
                raise ValueError(f"词义 {s.code} 的读法编号重复")
            contents = [(r.reading, r.rhyme_group, r.tone) for r in s.readings]
            if len(set(contents)) != len(contents):
                raise ValueError(f"词义 {s.code} 存在完全相同的候选读法")
        return self


class DecisionIn(BaseModel):
    """编校确认/更正某词义读法的请求。

    三选一指定读法：``reading_id``（已录入候选）、``reading_code``（候选编号）、
    或 ``reading``（更正时当场补一个新候选读法）。
    """

    reading_id: Optional[int] = Field(default=None, description="候选读法主键 id")
    reading_code: Optional[str] = Field(default=None, description="候选读法稳定编号")
    reading: Optional[ReadingIn] = Field(default=None, description="更正为新读法时内联录入")
    action: Optional[Literal["confirm", "correct"]] = Field(
        default=None, description="confirm=确认；correct=更正/改选；省略则按是否换读自动推断")
    reviewer: Optional[str] = Field(default=None, description="编校人员")
    note: Optional[str] = Field(default=None, description="核对备注")

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "DecisionIn":
        chosen = sum(v is not None for v in (self.reading_id, self.reading_code, self.reading))
        if chosen != 1:
            raise ValueError(
                "必须且只能指定一种读法：reading_id / reading_code / reading 三选一")
        if self.reading_code is not None:
            self.reading_code = self.reading_code.strip()
        if self.reviewer is not None:
            self.reviewer = self.reviewer.strip() or None
        if self.note is not None:
            self.note = self.note.strip() or None
        return self


class ReviewIn(BaseModel):
    """在某词义上发起/更新“核对中”。"""

    reading_id: Optional[int] = Field(default=None, description="拟议读法 id（可空）")
    reading_code: Optional[str] = Field(default=None, description="拟议读法编号（可空）")
    reviewer: Optional[str] = Field(default=None)
    note: Optional[str] = Field(default=None)

    @model_validator(mode="after")
    def _check_target(self) -> "ReviewIn":
        if self.reading_id is not None and self.reading_code is not None:
            raise ValueError("reading_id 与 reading_code 只能给一个")
        return self


class LedgerIn(BaseModel):
    """唱段确认入账。"""

    reviewer: Optional[str] = Field(default=None, description="入账编校")
    note: Optional[str] = Field(default=None)

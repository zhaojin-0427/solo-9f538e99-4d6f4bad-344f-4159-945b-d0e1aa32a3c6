"""SQLite / SQLAlchemy ORM 模型：折戏、唱段、句、词义、候选读法、
定音（Decision）、核对（Review）与入账记录（LedgerEntry）。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    JSON,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Act(Base):
    """一折戏（审音的范围单位）。"""

    __tablename__ = "acts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True,
                                      comment="折戏编号")
    title: Mapped[str] = mapped_column(String(200), default="", comment="折戏名称")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    passages: Mapped[list["Passage"]] = relationship(
        back_populates="act", cascade="all, delete-orphan",
        order_by="Passage.order_index",
    )
    senses: Mapped[list["WordSense"]] = relationship(
        back_populates="act", cascade="all, delete-orphan",
        order_by="WordSense.code",
    )


class Passage(Base):
    """唱段（段）：包含若干句，段内句末须同韵。"""

    __tablename__ = "passages"
    __table_args__ = (UniqueConstraint("act_id", "code", name="uq_passage_act_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    act_id: Mapped[int] = mapped_column(ForeignKey("acts.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True,
                                      comment="唱段编号（全局唯一）")
    title: Mapped[str] = mapped_column(String(200), default="")
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    act: Mapped[Act] = relationship(back_populates="passages")
    lines: Mapped[list["Line"]] = relationship(
        back_populates="passage", cascade="all, delete-orphan",
        order_by="Line.order_index",
    )
    ledger_entry: Mapped["LedgerEntry | None"] = relationship(
        back_populates="passage", cascade="all, delete-orphan",
        uselist=False,
    )


class Line(Base):
    """一句唱词：文本、句末词义编号、所需平仄。"""

    __tablename__ = "lines"
    __table_args__ = (UniqueConstraint("passage_id", "code", name="uq_line_passage_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    passage_id: Mapped[int] = mapped_column(
        ForeignKey("passages.id", ondelete="CASCADE"), index=True)
    sense_id: Mapped[int] = mapped_column(
        ForeignKey("word_senses.id", ondelete="RESTRICT"), index=True,
        comment="句末词的词义编号",
    )
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="", comment="唱词")
    required_tone: Mapped[str] = mapped_column(String(8), comment="所需平仄：平/仄")

    passage: Mapped[Passage] = relationship(back_populates="lines")
    sense: Mapped["WordSense"] = relationship(back_populates="lines")


class WordSense(Base):
    """句末词的一个词义（词义编号）。同一词义跨唱段只用同一读法。"""

    __tablename__ = "word_senses"
    __table_args__ = (UniqueConstraint("act_id", "code", name="uq_sense_act_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    act_id: Mapped[int] = mapped_column(ForeignKey("acts.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True,
                                      comment="词义编号（全局唯一）")
    word: Mapped[str] = mapped_column(String(64), comment="句末词")
    meaning: Mapped[str] = mapped_column(Text, default="", comment="词义说明")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    act: Mapped[Act] = relationship(back_populates="senses")
    readings: Mapped[list["Reading"]] = relationship(
        back_populates="sense", cascade="all, delete-orphan",
        order_by="Reading.id",
    )
    lines: Mapped[list[Line]] = relationship(back_populates="sense")
    decision: Mapped["Decision | None"] = relationship(
        back_populates="sense", cascade="all, delete-orphan", uselist=False,
    )
    reviews: Mapped[list["Review"]] = relationship(
        back_populates="sense", cascade="all, delete-orphan",
        order_by="Review.id.desc()",
    )


class Reading(Base):
    """词义的候选读法：读法本身、所属韵部、平仄。"""

    __tablename__ = "readings"
    __table_args__ = (
        UniqueConstraint("sense_id", "code", name="uq_reading_sense_code"),
        UniqueConstraint("sense_id", "label", "rhyme_group", "tone",
                         name="uq_reading_content"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sense_id: Mapped[int] = mapped_column(
        ForeignKey("word_senses.id", ondelete="CASCADE"), index=True)
    code: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                             comment="读法稳定编号，可空")
    label: Mapped[str] = mapped_column(String(128), comment="读法，如拼音/注音")
    rhyme_group: Mapped[str] = mapped_column(String(64), index=True, comment="韵部")
    tone: Mapped[str] = mapped_column(String(8), comment="平仄：平/仄")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    sense: Mapped[WordSense] = relationship(back_populates="readings")


class Decision(Base):
    """词义的定音（编校确认/更正后的唯一读法），入账时与其他定音一并核对。"""

    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sense_id: Mapped[int] = mapped_column(
        ForeignKey("word_senses.id", ondelete="CASCADE"), unique=True, index=True)
    reading_id: Mapped[int] = mapped_column(
        ForeignKey("readings.id", ondelete="RESTRICT"), index=True)
    action: Mapped[str] = mapped_column(String(16), default="confirm",
                                       comment="confirm=确认候选；correct=更正/改选")
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    sense: Mapped[WordSense] = relationship(back_populates="decision")
    reading: Mapped[Reading] = relationship()


class Review(Base):
    """一处词义正在核对（核对中）的记录。

    开放（open）的核对会阻止其牵连分量内的唱段入账；与它没有直接/间接
    共用词义的其他分量不受影响，可先确认入账。
    """

    __tablename__ = "reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sense_id: Mapped[int] = mapped_column(
        ForeignKey("word_senses.id", ondelete="CASCADE"), index=True)
    proposed_reading_id: Mapped[int | None] = mapped_column(
        ForeignKey("readings.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True,
                                        comment="open/resolved/abandoned")
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    preview_feasible: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sense: Mapped[WordSense] = relationship(back_populates="reviews")
    proposed_reading: Mapped[Reading | None] = relationship()


class LedgerEntry(Base):
    """唱段确认入账记录（每个唱段一条，重复确认刷新快照与版本）。"""

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    passage_id: Mapped[int] = mapped_column(
        ForeignKey("passages.id", ondelete="CASCADE"), unique=True, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rhyme_group: Mapped[str] = mapped_column(String(64), default="",
                                             comment="入账时该唱段统一韵部")
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict,
                                          comment="入账时分量内词义->定音读法快照")
    stale: Mapped[bool] = mapped_column(Boolean, default=False,
                                        comment="其后分量内定音是否被更改")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    passage: Mapped[Passage] = relationship(back_populates="ledger_entry")

"""初始化/幂等填充演示戏档与种子定音。

用法：
    python -m app.seed            # 按编号 upsert 演示档案；已有定音保留
    python -m app.seed --reset    # 清空重建 SQLite 后再填充

Docker 容器启动时由 docker-entrypoint.sh 自动执行本脚本。
"""

from __future__ import annotations

import argparse

from sqlalchemy import select

from . import service
from .database import Base, make_engine, make_session_factory, database_url
from .demo_data import ALL_DEMO_ACTS, SEED_DECISIONS
from .models import Decision, WordSense
from .schemas import DecisionIn


def seed(reset: bool = False) -> None:
    url = database_url()
    engine = make_engine(url)
    if reset:
        Base.metadata.drop_all(engine)
        print(f"[seed] 已清空数据库表：{url}")
    Base.metadata.create_all(engine)
    SessionLocal = make_session_factory(engine)

    with SessionLocal() as db:
        for payload in ALL_DEMO_ACTS:
            act = service.import_act(db, payload)
            print(f"[seed] 录入折戏 {act.code}《{act.title}》："
                  f"{len(act.passages)} 唱段 / {len(act.senses)} 词义")

        # 仅在词义尚无定音时补种子定音，避免覆盖编校后续的更正。
        for sense_code, reading_code in SEED_DECISIONS.items():
            sense = db.scalar(select(WordSense).where(WordSense.code == sense_code))
            if sense is None:
                print(f"[seed] 跳过缺失词义 {sense_code}")
                continue
            exists = db.scalar(select(Decision).where(Decision.sense_id == sense.id))
            if exists is not None:
                print(f"[seed] {sense_code} 已有定音（reading_id={exists.reading_id}），保留")
                continue
            result = service.apply_decision(
                db, sense_code,
                DecisionIn(reading_code=reading_code, action="confirm",
                           reviewer="seed-demo"),
            )
            print(f"[seed] 预置定音 {sense_code} -> {reading_code} "
                  f"({result['decision']['rhyme_group']}·{result['decision']['tone']})")

    print("[seed] 完成。启动服务：uvicorn app.main:app --host 0.0.0.0 --port 8000")
    print("[seed] 试用文档：http://localhost:8000/docs")


def main() -> None:
    parser = argparse.ArgumentParser(description="填充审音 API 演示数据")
    parser.add_argument("--reset", action="store_true", help="删除并重建所有表")
    args = parser.parse_args()
    seed(reset=args.reset)


if __name__ == "__main__":
    main()

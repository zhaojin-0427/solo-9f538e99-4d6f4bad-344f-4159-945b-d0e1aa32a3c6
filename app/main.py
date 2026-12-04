"""FastAPI 审音 API 入口。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
试用：打开 http://localhost:8000/docs
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from . import service
from .database import Base, make_engine, make_session_factory
from .schemas import ActImport, DecisionIn, LedgerIn, ReviewIn

API_PREFIX = "/api"


def create_app(database_url: str | None = None) -> FastAPI:
    app = FastAPI(
        title="戏班审音 API",
        version="1.0.0",
        description=(
            "为一折戏的句末韵脚定音提供录入、约束求解与编校核对工作流。\n\n"
            "核心规则：\n"
            "- 候选读法须合该句所需平仄；\n"
            "- 同一唱段（段）各句末须同韵；\n"
            "- 同一词义跨唱段只能用同一读法；\n"
            "- 唱段—词义二分图的连通分量即“直接/间接共用词义”的牵连单元；\n"
            "- 无解时返回 409 与牵连唱段，保留原定音；\n"
            "- 一处核对中时，其他连通分量的唱段仍可先确认入账。"
        ),
    )

    engine = make_engine(database_url)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    app.state.engine = engine
    app.state.SessionLocal = session_factory

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def get_db():
        db = session_factory()
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @app.exception_handler(service.ApiError)
    async def _api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["系统"], summary="健康检查")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "shenyin-api"}

    @app.get(API_PREFIX, tags=["系统"], summary="API 目录")
    def api_index() -> dict[str, Any]:
        return {
            "service": "戏班审音 API",
            "endpoints": [
                "POST /api/acts 录入/upsert 整折档案",
                "GET  /api/acts 折戏列表",
                "GET  /api/acts/{act_code} 折戏全量档案",
                "GET  /api/acts/{act_code}/audit 全折审音查询（各句可搭配读法）",
                "GET  /api/passages/{passage_code}/audit 单唱段审音查询",
                "POST /api/senses/{sense_code}/check 发起/更新一处核对",
                "POST /api/reviews/{review_id}/resolve 核对后确认/更正定音",
                "POST /api/reviews/{review_id}/abandon 放弃核对",
                "POST /api/senses/{sense_code}/decision 直接确认/更正词义读法",
                "GET  /api/senses/{sense_code} 词义详情",
                "POST /api/passages/{passage_code}/ledger 唱段确认入账",
                "GET  /api/acts/{act_code}/ledger 折内入账记录",
            ],
        }

    # ---- 折戏档案 -------------------------------------------------------

    @app.post(f"{API_PREFIX}/acts", tags=["录入"],
               summary="录入/更新一折戏的完整审音档案",
               response_description="返回折戏编号与档案摘要")
    def import_act(payload: ActImport, db: Session = Depends(get_db)) -> dict[str, Any]:
        act = service.import_act(db, payload)
        return {
            "ok": True,
            "act_code": act.code,
            "title": act.title or "",
            "passage_count": len(act.passages),
            "sense_count": len(act.senses),
            "line_count": sum(len(p.lines) for p in act.passages),
            "hint": "随后可 GET /api/acts/{act_code}/audit 查看各句仍能与全折搭配的读法",
        }

    @app.get(f"{API_PREFIX}/acts", tags=["档案"], summary="折戏列表")
    def list_acts(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
        return service.list_acts(db)

    @app.get(f"{API_PREFIX}/acts/{{act_code}}", tags=["档案"],
              summary="获取一折戏的全量档案（唱段/句/词义/候选/定音）")
    def get_act(act_code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.act_detail(db, act_code)

    @app.get(f"{API_PREFIX}/acts/{{act_code}}/audit", tags=["审音查询"],
              summary="全折审音：列出各句仍能与全折搭配的读法")
    def audit_act(act_code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.audit_act(db, act_code)

    @app.get(f"{API_PREFIX}/passages/{{passage_code}}/audit", tags=["审音查询"],
              summary="单个唱段审音：各句可搭配读法与牵连分量")
    def audit_passage(passage_code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.audit_passage(db, passage_code)

    @app.get(f"{API_PREFIX}/senses/{{sense_code}}", tags=["词义与定音"],
              summary="词义详情：候选读法、当前定音、开放核对")
    def get_sense(sense_code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.sense_detail(service.get_sense(db, sense_code))

    # ---- 编校核对 / 定音 -----------------------------------------------

    @app.post(f"{API_PREFIX}/senses/{{sense_code}}/check", tags=["编校核对"],
               summary="把某词义标记为“核对中”，可带拟议读法并预览全折可行性")
    def start_check(sense_code: str, payload: ReviewIn,
                    db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.start_review(db, sense_code, payload)

    @app.post(f"{API_PREFIX}/reviews/{{review_id}}/resolve", tags=["编校核对"],
               summary="核对完成：确认或更正该词义读法（与其他定音一并核对）")
    def resolve_review(review_id: int, payload: DecisionIn,
                       db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.resolve_review(db, review_id, payload)

    @app.post(f"{API_PREFIX}/reviews/{{review_id}}/abandon", tags=["编校核对"],
               summary="放弃本次核对（不定音）")
    def abandon_review(review_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.abandon_review(db, review_id)

    @app.post(f"{API_PREFIX}/senses/{{sense_code}}/decision", tags=["词义与定音"],
               summary="直接确认/更正某词义的读法；无解返回 409 并保留原定音")
    def decide_sense(sense_code: str, payload: DecisionIn,
                     db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.apply_decision(db, sense_code, payload)

    # ---- 入账 -----------------------------------------------------------

    @app.post(f"{API_PREFIX}/passages/{{passage_code}}/ledger", tags=["入账"],
               summary="把一个唱段确认入账（核对牵连分量；隔离无共用词义的唱段）")
    def ledger_passage(passage_code: str, payload: LedgerIn,
                       db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.ledger_passage(db, passage_code, payload)

    @app.get(f"{API_PREFIX}/acts/{{act_code}}/ledger", tags=["入账"],
              summary="查看一折戏的入账记录")
    def list_ledger(act_code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        return service.list_ledger(db, act_code)

    return app


# 供 uvicorn 使用的模块级应用（DATABASE_URL 环境变量生效）
app = create_app()

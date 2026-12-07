"""FastAPI 应用入口。"""
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import init_db
from .errors import AppError, app_error_handler
from .routers import router


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="联运交接单整批入仓 API",
        version="1.1.0",
        description=(
            "承运人按班次报送联运交接单，每批只能整批入仓。\n\n"
            "- 同方向同交接号只收一张有效单\n"
            "- 数据员按暂存批求最小批次组，对侧缺单/件数不符继续暂存\n"
            "- 核对后整组入仓，批次换报需重核，支持幂等重传与写入失败回滚\n"
            "- 下游按交接号查询已入仓收发单及来源批次\n"
            "- 按入仓号整组撤回：为每个来源批指定目标批号与班次，原子退回暂存，"
            "旧核对单失效，可换报/重核/再次入仓，撤回请求按映射幂等"
        ),
        lifespan=lifespan,
    )
    app.add_exception_handler(AppError, app_error_handler)
    app.include_router(router)

    @app.exception_handler(sqlite3.Error)
    async def _sqlite_error_handler(_: Request, exc: sqlite3.Error) -> JSONResponse:
        # 事务已在业务层回滚；对外统一结构化 500
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "DATABASE_WRITE_FAILED",
                               "message": f"数据库写入失败，操作已回滚，原数据不受影响: {exc}",
                               "details": []}},
        )

    return app


app = create_app()

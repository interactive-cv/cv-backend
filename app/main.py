import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.errors import AppError, app_error_handler
from app.routers import admin, chat, cv, downloads, health, links, projects

logger = logging.getLogger(__name__)


async def _cleanup_loop() -> None:
    """Раз в сутки: уборка старых откликов, если прошло >= cleanup_auto_days.

    Периодичность хранится в app_setting (cleanup_last_run), поэтому
    перезапуск контейнера не запускает уборку чаще положенного.
    """
    from app.deps import async_session
    from app.services.cleanup import run_scheduled_cleanup

    while True:
        try:
            async with async_session() as session:
                await run_scheduled_cleanup(session, settings.cleanup_auto_days)
        except Exception:
            logger.warning("автоуборка откликов не удалась", exc_info=True)
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    task = asyncio.create_task(_cleanup_loop()) if settings.cleanup_auto_days > 0 else None
    yield
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def create_app() -> FastAPI:
    app = FastAPI(title="CV API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_exception_handler(AppError, app_error_handler)
    app.include_router(health.router)
    app.include_router(cv.router)
    app.include_router(projects.router)
    app.include_router(links.router)
    app.include_router(downloads.router)
    app.include_router(chat.router)
    app.include_router(admin.router)
    return app


app = create_app()

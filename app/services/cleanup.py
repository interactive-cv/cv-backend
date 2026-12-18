"""Уборка старых откликов: архив, артефакты, публикации.

Отклик старше порога (по created_at) в ЛЮБОМ статусе переводится в архив,
его артефакты удаляются с диска и из БД, короткая ссылка (публикация) и
клики по ней удаляются. Сам отклик и его CV-вариант остаются в базе как
история (вариант архивируется).

Функция поддерживает dry-run: отчёт без единой записи в БД/файлы.
"""
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Application,
    ApplicationStatus,
    Artifact,
    CVVariant,
    CVVariantStatus,
    LinkHit,
    ShortLink,
)

logger = logging.getLogger(__name__)

# Порог по умолчанию: отклики старше 60 дней.
CLEANUP_DEFAULT_DAYS = 60
# Минимальный порог: защита от опечатки, стирающей всё подряд.
CLEANUP_MIN_DAYS = 7

# Ключ app_setting: время последней автоуборки (ISO).
CLEANUP_LAST_RUN_KEY = "cleanup_last_run"


@dataclass
class CleanupItem:
    """Один отклик, попадающий под уборку."""

    id: str
    company: str | None
    role: str
    status: str
    created_at: str
    artifacts: int = 0
    artifact_bytes: int = 0
    short_link: str | None = None


@dataclass
class CleanupReport:
    """Итог уборки (dry-run или реальной)."""

    dry_run: bool
    older_than_days: int
    cutoff: str
    items: list[CleanupItem] = field(default_factory=list)
    archived: int = 0
    artifacts_deleted: int = 0
    artifact_bytes: int = 0
    links_deleted: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _file_size(path: str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


async def cleanup_old_applications(
    session: AsyncSession,
    older_than_days: int = CLEANUP_DEFAULT_DAYS,
    dry_run: bool = True,
) -> CleanupReport:
    """Архивирует и чистит старые отклики; см. описание модуля."""
    days = max(CLEANUP_MIN_DAYS, older_than_days)
    cutoff = datetime.now(UTC) - timedelta(days=days)
    report = CleanupReport(dry_run=dry_run, older_than_days=days, cutoff=cutoff.isoformat())

    apps = (
        (
            await session.execute(
                select(Application)
                .where(Application.created_at < cutoff)
                .order_by(Application.created_at)
            )
        )
        .scalars()
        .all()
    )

    for a in apps:
        artifacts = (
            (
                await session.execute(
                    select(Artifact).where(Artifact.application_id == a.id)
                )
            )
            .scalars()
            .all()
        )
        size = sum(_file_size(art.stored_path) for art in artifacts)
        # В отчёт попадают только те, у кого есть что убирать: уже архивный
        # отклик без артефактов и без публикации повторно не обрабатывается.
        if a.status == ApplicationStatus.archived and not artifacts and not a.short_link_code:
            continue
        report.items.append(
            CleanupItem(
                id=str(a.id),
                company=a.company,
                role=a.role,
                status=a.status.value,
                created_at=a.created_at.isoformat(),
                artifacts=len(artifacts),
                artifact_bytes=size,
                short_link=a.short_link_code,
            )
        )
        if dry_run:
            continue

        # 1. Файлы артефактов с диска + записи
        for art in artifacts:
            try:
                Path(art.stored_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("не удалось удалить файл артефакта %s", art.stored_path, exc_info=True)
            await session.delete(art)
        report.artifacts_deleted += len(artifacts)
        report.artifact_bytes += size

        # 2. Публикация: клики, короткая ссылка
        if a.short_link_code:
            code = a.short_link_code
            hits = (
                (await session.execute(select(LinkHit).where(LinkHit.short_link_code == code)))
                .scalars()
                .all()
            )
            for h in hits:
                await session.delete(h)
            a.short_link_code = None
            await session.flush()  # FK обнулён до удаления ссылки
            link = await session.get(ShortLink, code)
            if link:
                await session.delete(link)
            report.links_deleted += 1

        # 3. Архив отклика и его CV-варианта
        if a.status != ApplicationStatus.archived:
            a.status = ApplicationStatus.archived
            report.archived += 1
        if a.cv_variant_id:
            v = await session.get(CVVariant, a.cv_variant_id)
            if v and v.status != CVVariantStatus.archived:
                v.status = CVVariantStatus.archived

    if not dry_run:
        await session.commit()
    return report


async def run_scheduled_cleanup(
    session: AsyncSession, period_days: int, older_than_days: int = CLEANUP_DEFAULT_DAYS
) -> CleanupReport | None:
    """Автоуборка: не чаще раза в period_days (метка в app_setting).

    Возвращает отчёт, если уборка выполнена, None — если ещё рано.
    """
    from app.models import AppSetting
    from app.services.app_setting import set_app_setting

    row = await session.get(AppSetting, CLEANUP_LAST_RUN_KEY)
    now = datetime.now(UTC)
    if row and row.value:
        try:
            last = datetime.fromisoformat(row.value)
        except ValueError:
            last = None
        if last is not None and now - last < timedelta(days=period_days):
            return None
    report = await cleanup_old_applications(session, older_than_days, dry_run=False)
    await set_app_setting(session, CLEANUP_LAST_RUN_KEY, now.isoformat())
    await session.commit()
    logger.info(
        "автоуборка: откликов %s, архив %s, артефактов %s, ссылок %s",
        len(report.items),
        report.archived,
        report.artifacts_deleted,
        report.links_deleted,
    )
    return report

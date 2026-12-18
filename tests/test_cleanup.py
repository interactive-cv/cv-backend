"""Тесты уборки старых откликов (архив, артефакты, публикации)."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    Application,
    ApplicationStatus,
    Artifact,
    CVVariant,
    CVVariantStatus,
    LinkHit,
    MasterCV,
    ShortLink,
)
from app.services.cleanup import cleanup_old_applications, run_scheduled_cleanup


def _ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


@pytest.mark.asyncio
async def test_cleanup_dry_run_then_run(session, tmp_path):
    """Dry-run ничего не меняет; реальный прогон архив+файлы+публикацию,
    но не трогает свежие отклики и отклики в незавершённых статусах."""
    session.add(MasterCV(id=1, summary="s", contacts={}, full_markdown="# CV", version=1))
    await session.flush()

    variant = CVVariant(
        master_cv_id=1,
        slug="v-old",
        title="Old",
        content_markdown="# CV",
        status=CVVariantStatus.active,
    )
    session.add(variant)
    await session.flush()

    session.add(ShortLink(code="AB12", cv_variant_id=variant.id, expires_at=_ago(-30), hit_count=1))
    await session.flush()
    session.add(LinkHit(short_link_code="AB12"))

    artifact_file = tmp_path / "clapgo.apk"
    artifact_file.write_bytes(b"x" * 123)

    old_app = Application(
        role="Flutter",
        vacancy_text="v",
        slug="old-app",
        status=ApplicationStatus.active,
        created_at=_ago(90),
        cv_variant_id=variant.id,
        short_link_code="AB12",
    )
    archived_app = Application(
        role="Java",
        vacancy_text="v",
        slug="archived-app",
        status=ApplicationStatus.archived,
        created_at=_ago(120),
    )
    new_app = Application(
        role="Backend",
        vacancy_text="v",
        slug="new-app",
        status=ApplicationStatus.active,
        created_at=_ago(5),
    )
    session.add_all([old_app, archived_app, new_app])
    await session.flush()
    session.add(
        Artifact(
            application_id=old_app.id,
            code="C1",
            filename="clapgo.apk",
            stored_path=str(artifact_file),
            size_bytes=123,
        )
    )
    await session.commit()

    # --- dry-run: отчёт есть, изменений нет
    report = await cleanup_old_applications(session, 60, dry_run=True)
    # Только old_app: archived_app без артефактов/ссылки уже нечего убирать
    assert len(report.items) == 1
    item = next(i for i in report.items if i.id == str(old_app.id))
    assert item.status == "active"
    assert item.artifacts == 1
    assert item.artifact_bytes == 123
    assert item.short_link == "AB12"
    assert artifact_file.exists()
    assert (await session.get(ShortLink, "AB12")) is not None

    # --- реальный прогон
    report = await cleanup_old_applications(session, 60, dry_run=False)
    assert report.dry_run is False
    assert report.archived == 1  # archived_app уже был в архиве
    assert report.artifacts_deleted == 1
    assert report.artifact_bytes == 123
    assert report.links_deleted == 1

    assert not artifact_file.exists()
    assert (await session.get(ShortLink, "AB12")) is None
    assert (await session.execute(select(LinkHit))).scalars().all() == []
    assert (await session.execute(select(Artifact))).scalars().all() == []

    await session.refresh(old_app)
    assert old_app.status == ApplicationStatus.archived
    assert old_app.short_link_code is None
    v = await session.get(CVVariant, variant.id)
    assert v.status == CVVariantStatus.archived

    # Свежий отклик не задет
    await session.refresh(new_app)
    assert new_app.status == ApplicationStatus.active

    # Повторный прогон уже ничего не находит
    report2 = await cleanup_old_applications(session, 60, dry_run=True)
    assert report2.items == []


@pytest.mark.asyncio
async def test_scheduled_cleanup_respects_period(session):
    """Автоуборка выполняется не чаще раза в период (метка в app_setting)."""
    first = await run_scheduled_cleanup(session, period_days=7)
    assert first is not None
    second = await run_scheduled_cleanup(session, period_days=7)
    assert second is None

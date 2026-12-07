"""Voice detection settings: the environment's defaults with the console's changes on top.

Every scored clip reads them, so the changes are kept in memory: loaded at startup, replaced when
saved. The API runs as one process; a second worker would only see a change after a restart.
"""

import logging
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db import SessionLocal
from app.models import SystemSetting, now

logger = logging.getLogger(__name__)

MIN_THRESHOLD, MAX_THRESHOLD = 0.05, 0.99


@dataclass(frozen=True)
class VoiceSettings:
    audio_analysis_enabled: bool
    audio_scream_threshold: float
    audio_fear_threshold: float
    audio_distress_threshold: float


FIELDS = tuple(VoiceSettings.__dataclass_fields__)
_overrides: dict[str, Any] = {}


def current() -> VoiceSettings:
    """What is in force now. Never touches the database."""
    return VoiceSettings(**{name: _overrides.get(name, getattr(settings, name)) for name in FIELDS})


def _usable(name: str, value: Any) -> bool:
    if name == "audio_analysis_enabled":
        return isinstance(value, bool)
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and MIN_THRESHOLD <= value <= MAX_THRESHOLD
    )


async def load() -> None:
    """Reads the saved changes. Without them the defaults apply; the API still starts."""
    try:
        async with SessionLocal() as db:
            rows = (
                await db.scalars(select(SystemSetting).where(SystemSetting.key.in_(FIELDS)))
            ).all()
    except SQLAlchemyError as exc:
        logger.error("saved voice settings are unreadable (%s); using defaults", type(exc).__name__)
        return
    _overrides.clear()
    _overrides.update({row.key: row.value for row in rows if _usable(row.key, row.value)})


def changes_from(values: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{name: {"old", "new"}} for the values that differ from what is in force."""
    before = asdict(current())
    return {
        name: {"old": before[name], "new": value}
        for name, value in values.items()
        if before[name] != value
    }


async def save(db: AsyncSession, values: dict[str, Any], account_id: int) -> None:
    """Stores the values, commits `db` with anything else on it, and puts them in force."""
    for name, value in values.items():
        await db.merge(
            SystemSetting(key=name, value=value, updated_at=now(), updated_by=account_id)
        )
    await db.commit()
    _overrides.update(values)

"""Push notifications through the FCM HTTP v1 API.

A push is a courtesy on top of the WebSocket events and the app's own polling, so nothing
here raises into a caller: failures are logged and counted in the returned SendResult.
Without a service account every send is a no-op.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from sqlalchemy import Select, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db import SessionLocal
from app.models import Account, AccountStatus, DeviceToken, OfficeMembership, Officer, Report, User
from app.services.mobile_reports import app_report_id

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REFRESH_EARLY_SECONDS = 300
RETRY_STATUSES = {401, 429, 500, 502, 503, 504}
RETRY_DELAY_SECONDS = 0.5
MAX_PARALLEL = 20
# FCM refuses payloads over 4 KB, and Indic text is 3 bytes a letter, sent twice (APNs too).
MAX_BODY_CHARS = 240

# The Android app's notification channels.
REPORT_UPDATES = "report_updates"
RESPONDER_MESSAGES = "responder_messages"
EMERGENCY_ALERTS = "emergency_alerts"
SILENT_UPDATES = "silent_updates"

# service account -> (access token, monotonic expiry)
_access_tokens: dict[str, tuple[str, float]] = {}


@dataclass
class SendResult:
    sent: int = 0
    failed: int = 0
    skipped_unconfigured: bool = False
    deactivated: int = 0


# --- credentials ------------------------------------------------------------


@lru_cache(maxsize=4)
def _parse_credentials(raw: str) -> dict[str, Any] | None:
    """A service account's JSON, raw or base64; None (logged once) when it cannot sign."""
    try:
        text = raw if raw.startswith("{") else base64.b64decode(raw).decode()
        info = json.loads(text)
        key = load_pem_private_key(info["private_key"].encode(), password=None)
        if not isinstance(key, RSAPrivateKey) or not info["client_email"]:
            raise ValueError("not an RSA service account")
        return info
    except Exception as exc:
        # The type only: a parse error's message can quote the credentials.
        logger.error("FCM service account is unusable (%s); push is off", type(exc).__name__)
        return None


def _credentials() -> dict[str, Any] | None:
    raw = settings.fcm_service_account_json.strip()
    if not raw and settings.fcm_service_account_file:
        try:
            raw = Path(settings.fcm_service_account_file).read_text().strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            logger.error("FCM service account file is unreadable (%s)", type(exc).__name__)
            return None
    return _parse_credentials(raw) if raw else None


def _project_id(credentials: dict[str, Any]) -> str:
    return settings.fcm_project_id.strip() or str(credentials.get("project_id") or "")


def is_configured() -> bool:
    if not settings.fcm_enabled:
        return False
    credentials = _credentials()
    return credentials is not None and bool(_project_id(credentials))


def project_id_set() -> bool:
    return bool(_project_id(_credentials() or {}))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10.0)


async def _access_token(client: httpx.AsyncClient, credentials: dict[str, Any]) -> str:
    """Swaps a signed JWT for a Google access token, reused until 5 minutes before expiry."""
    account = credentials["client_email"]
    cached = _access_tokens.get(account)
    if cached and time.monotonic() < cached[1] - REFRESH_EARLY_SECONDS:
        return cached[0]
    token_uri = credentials.get("token_uri") or TOKEN_URI
    issued = int(time.time())
    key_id = credentials.get("private_key_id")
    assertion = jwt.encode(
        {
            "iss": account,
            "scope": SCOPE,
            "aud": token_uri,
            "iat": issued,
            "exp": issued + 3600,
        },
        credentials["private_key"],
        algorithm="RS256",
        headers={"kid": key_id} if key_id else None,
    )
    response = await client.post(
        token_uri,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
    )
    response.raise_for_status()
    body = response.json()
    token = body["access_token"]
    _access_tokens[account] = (token, time.monotonic() + int(body.get("expires_in", 3600)))
    return token


# --- sending ----------------------------------------------------------------


def build_message(
    token: str,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    channel_id: str = REPORT_UPDATES,
    high_priority: bool = True,
    tag: str | None = None,
) -> dict[str, Any]:
    """The FCM v1 request body. Notifications sharing a `tag` replace each other on the phone.
    Without `high_priority` no sound is asked for; Android 8+ still follows the channel's."""
    if len(body) > MAX_BODY_CHARS:
        body = body[: MAX_BODY_CHARS - 1] + "…"
    sound = {"sound": "default"} if (high_priority and channel_id != SILENT_UPDATES) else {}
    android: dict[str, Any] = {"channel_id": channel_id, **sound}
    apns_headers = {"apns-push-type": "alert", "apns-priority": "10" if high_priority else "5"}
    if tag:
        android["tag"] = tag
        apns_headers["apns-collapse-id"] = tag[:64]
    return {
        "message": {
            "token": token,
            "notification": {"title": title, "body": body},
            # FCM refuses data values that are not strings.
            "data": {key: str(value) for key, value in (data or {}).items() if value is not None},
            "android": {
                "priority": "HIGH" if high_priority else "NORMAL",
                "notification": android,
            },
            "apns": {
                "headers": apns_headers,
                "payload": {"aps": {"alert": {"title": title, "body": body}, **sound}},
            },
        }
    }


def _token_is_dead(response: httpx.Response) -> bool:
    """Whether FCM says this token will never work again, rather than that the payload is bad."""
    if response.status_code == 404:
        return True
    try:
        error = response.json()["error"]
        details = [item for item in error.get("details", []) if isinstance(item, dict)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    codes = {item.get("errorCode") for item in details} | {error.get("status")}
    if "UNREGISTERED" in codes:
        return True
    about_token = "registration token" in str(error.get("message", "")).lower() or any(
        violation.get("field") == "message.token"
        for item in details
        for violation in item.get("fieldViolations", [])
    )
    return "INVALID_ARGUMENT" in codes and about_token


async def _send_one(
    client: httpx.AsyncClient, credentials: dict[str, Any], message: dict[str, Any]
) -> str:
    """Returns "sent", "failed" or "dead". One retry, since these are emergencies."""
    url = f"https://fcm.googleapis.com/v1/projects/{_project_id(credentials)}/messages:send"
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
        try:
            access_token = await _access_token(client, credentials)
            response = await client.post(
                url, headers={"Authorization": f"Bearer {access_token}"}, json=message
            )
        except Exception as exc:
            logger.warning("FCM send failed: %s", type(exc).__name__)
            continue
        if response.is_success:
            return "sent"
        if _token_is_dead(response):
            return "dead"
        logger.warning("FCM answered %s: %s", response.status_code, response.text[:300])
        if response.status_code not in RETRY_STATUSES:
            break
        if response.status_code == 401:
            _access_tokens.pop(credentials["client_email"], None)
    return "failed"


async def send_to_tokens(
    db: AsyncSession,
    tokens: list[str],
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    channel_id: str = REPORT_UPDATES,
    high_priority: bool = True,
    tag: str | None = None,
) -> SendResult:
    """Sends one notification to each token. Commits `db` when it retires dead tokens."""
    result = SendResult()
    try:
        credentials = _credentials() if is_configured() else None
        if credentials is None:
            result.skipped_unconfigured = True
            return result
        tokens = list(dict.fromkeys(tokens))
        if not tokens:
            return result
        limit = asyncio.Semaphore(MAX_PARALLEL)

        async def send(token: str) -> str:
            message = build_message(token, title, body, data, channel_id, high_priority, tag)
            async with limit:
                return await _send_one(client, credentials, message)

        async with _client() as client:
            # Fetched once here, so a batch does not ask Google for a token per phone.
            try:
                await _access_token(client, credentials)
            except Exception as exc:
                logger.warning("FCM sign-in failed: %s", type(exc).__name__)
            outcomes = await asyncio.gather(*(send(token) for token in tokens))
        result.sent = outcomes.count("sent")
        result.failed = len(outcomes) - result.sent
        dead = [token for token, outcome in zip(tokens, outcomes, strict=True) if outcome == "dead"]
        if dead:
            await db.execute(
                update(DeviceToken)
                .where(DeviceToken.token.in_(dead))
                .values(active=False, updated_at=datetime.now(UTC))
            )
            await db.commit()
            result.deactivated = len(dead)
    except Exception:
        logger.exception("push notification failed")
    return result


def _active_tokens() -> Select[tuple[str]]:
    return (
        select(DeviceToken.token)
        .join(Account, Account.id == DeviceToken.account_id)
        .where(DeviceToken.active.is_(True), Account.status == AccountStatus.ACTIVE)
    )


async def _notify(
    query: Select[tuple[str]], title: str, body: str, data: dict[str, Any] | None, **options: Any
) -> SendResult:
    # Own session: these run as background tasks, after the request's session has closed.
    if not is_configured():
        return SendResult(skipped_unconfigured=True)
    try:
        async with SessionLocal() as db:
            tokens = list((await db.scalars(query)).all())
            await db.commit()  # no transaction held open while waiting on Google
            return await send_to_tokens(db, tokens, title, body, data, **options)
    except Exception:
        logger.exception("push notification failed")
        return SendResult()


async def notify_account(
    account_id: int, title: str, body: str, data: dict[str, Any] | None = None, **options: Any
) -> SendResult:
    """Every active device of one account. `options` are send_to_tokens' keyword arguments."""
    query = _active_tokens().where(DeviceToken.account_id == account_id)
    return await _notify(query, title, body, data, **options)


async def notify_user(
    user_id: int, title: str, body: str, data: dict[str, Any] | None = None, **options: Any
) -> SendResult:
    query = _active_tokens().join(User, User.account_id == Account.id).where(User.id == user_id)
    return await _notify(query, title, body, data, **options)


async def notify_office_officers(
    office_id: int,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    duty: tuple[str, ...] = ("on_duty",),
    **options: Any,
) -> SendResult:
    """Active officers of one office whose duty status is in `duty`."""
    query = (
        _active_tokens()
        .join(Officer, Officer.account_id == Account.id)
        .join(OfficeMembership, OfficeMembership.officer_id == Officer.id)
        .where(
            OfficeMembership.office_id == office_id,
            OfficeMembership.active.is_(True),
            Officer.active.is_(True),
            Officer.duty_status.in_(duty),
        )
    )
    return await _notify(query, title, body, data, **options)


def caller_data(
    report: Report, kind: str, destination: str = "report", extra: dict[str, Any] | None = None
) -> dict[str, str]:
    """What the app needs to open the right screen. It knows reports as `rpt_<id>`."""
    payload = {
        "type": kind,
        "report_id": app_report_id(report),
        "reference_code": report.reference_code or "",
        "destination": destination,
    }
    if extra:
        payload.update({k: str(v) for k, v in extra.items() if v is not None})
    if report.source == "ambient_audio":
        payload["silent"] = "true"
    return payload


def caller_delivery(
    report: Report, channel_id: str, high_priority: bool = True
) -> tuple[str, bool]:
    """Cases opened from background audio stay silent so a hiding caller's phone makes no noise."""
    if report.source == "ambient_audio":
        return SILENT_UPDATES, False
    return channel_id, high_priority


async def notify_caller(
    report: Report,
    title: str,
    body: str,
    kind: str,
    destination: str = "report",
    *,
    channel_id: str = REPORT_UPDATES,
    high_priority: bool = True,
    extra: dict[str, Any] | None = None,
    tag: str | None = None,
) -> SendResult:
    """Sends a report push to its caller, automatically silencing ambient-audio cases."""
    resolved_channel, resolved_priority = caller_delivery(report, channel_id, high_priority)
    options: dict[str, Any] = {
        "channel_id": resolved_channel,
        "high_priority": resolved_priority,
    }
    if tag is not None:
        options["tag"] = tag
    return await notify_user(
        report.user_id,
        title,
        body,
        caller_data(report, kind, destination, extra),
        **options,
    )


# --- device registration ----------------------------------------------------


async def register_token(
    db: AsyncSession,
    account_id: int,
    token: str,
    platform: str,
    device_name: str | None,
    app_version: str | None,
) -> None:
    """Upserts the token. A phone handed to another account stops notifying the previous one."""
    seen = datetime.now(UTC)
    values = {
        "account_id": account_id,
        "platform": platform,
        "device_name": device_name[:120] if device_name else None,
        "app_version": app_version[:40] if app_version else None,
        "active": True,
        "last_seen_at": seen,
        "updated_at": seen,
    }
    claim = update(DeviceToken).where(DeviceToken.token == token).values(**values)
    if (await db.execute(claim)).rowcount == 0:
        db.add(DeviceToken(token=token, **values))
        try:
            await db.commit()
            return
        except IntegrityError:  # the same phone registered twice at once
            await db.rollback()
            await db.execute(claim)
    await db.commit()


async def remove_token(db: AsyncSession, account_id: int, token: str) -> None:
    await db.execute(
        update(DeviceToken)
        .where(DeviceToken.token == token, DeviceToken.account_id == account_id)
        .values(active=False, updated_at=datetime.now(UTC))
    )
    await db.commit()


async def active_token_count(db: AsyncSession, account_id: int) -> int:
    return (
        await db.scalar(
            select(func.count()).where(
                DeviceToken.account_id == account_id, DeviceToken.active.is_(True)
            )
        )
        or 0
    )

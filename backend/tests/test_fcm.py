"""Push notifications: device registration, the FCM v1 client, and what triggers a push."""

import base64
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import jwt
import pytest
from conftest import auth
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from test_mobile_app import BASE as APP
from test_mobile_app import sign_in
from test_officer_tools import M4A, OFFICER, app_report, public_id
from test_roles import login, roster
from test_workflow import create_report, register_and_login

from app.core.config import settings
from app.db import SessionLocal
from app.models import Account, AccountStatus, DeviceToken
from app.services import audio_analysis, fcm

DEVICE = f"{APP}/devices/fcm-token"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CREDENTIALS = {
    "type": "service_account",
    "project_id": "equal-test",
    "private_key_id": "key-1",
    "private_key": KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode(),
    "client_email": "push@equal-test.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
}


class FakeGoogle:
    """Answers the OAuth and FCM endpoints, keeping what was sent."""

    def __init__(self):
        self.logins: list[dict] = []
        self.messages: list[dict] = []
        self.urls: list[str] = []
        self.answers: dict[str, list[httpx.Response]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = dict(httpx.QueryParams(request.content.decode()))
            self.logins.append(form)
            return httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer ya29.test"
        message = json.loads(request.content)["message"]
        queued = self.answers.get(message["token"])
        if queued:
            return queued.pop(0)
        self.urls.append(str(request.url))
        self.messages.append(message)
        return httpx.Response(200, json={"name": "projects/equal-test/messages/1"})

    def kinds(self) -> list[tuple[str, str]]:
        return [(m["token"], m["data"]["type"]) for m in self.messages]


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(settings, "fcm_service_account_json", json.dumps(CREDENTIALS))
    monkeypatch.setattr(
        fcm, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake))
    )
    monkeypatch.setattr(fcm, "RETRY_DELAY_SECONDS", 0)
    fcm._access_tokens.clear()
    yield fake
    fcm._access_tokens.clear()


def fcm_error(status: int, code: str, message: str = "", details: list | None = None):
    details = details or [
        {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": code}
    ]
    body = {"error": {"code": status, "message": message, "status": code, "details": details}}
    return httpx.Response(status, json=body)


async def register(client, headers, token, url=DEVICE):
    response = await client.post(url, headers=headers, json={"token": token})
    assert response.status_code == 200, response.text
    return response.json()


async def stored(token):
    async with SessionLocal() as db:
        return await db.scalar(select(DeviceToken).where(DeviceToken.token == token))


# --- registration -------------------------------------------------------------


async def test_caller_registers_once_and_unregisters(client):
    caller = auth(await sign_in(client))
    status_url = f"{APP}/devices/notifications/status"
    body = {"token": "t1", "platform": "ios", "device_name": "x" * 300, "app_version": "1.2"}
    for _ in range(2):
        saved = await client.post(DEVICE, headers=caller, json=body)
        assert saved.json() == {"registered": True, "fcm_configured": False}
    assert (await client.get(status_url, headers=caller)).json() == {
        "fcm_configured": False,
        "active_tokens": 1,
    }
    row = await stored("t1")
    assert (row.platform, row.app_version, len(row.device_name)) == ("ios", "1.2", 120)

    removed = await client.request("DELETE", DEVICE, headers=caller, json={"token": "t1"})
    assert removed.json() == {"removed": True}
    assert (await client.get(status_url, headers=caller)).json()["active_tokens"] == 0
    await register(client, caller, "t1")  # signing in again brings it back
    assert (await client.delete(f"{DEVICE}?token=t1", headers=caller)).json() == {"removed": True}
    assert (await stored("t1")).active is False
    assert (await client.delete(DEVICE, headers=caller)).status_code == 422
    assert (await client.post(DEVICE, json=body)).status_code == 401


async def test_a_phone_follows_whoever_signed_in_last(client):
    first = auth(await sign_in(client, identifier="+919876543210"))
    second = auth(await sign_in(client, identifier="+919876543211"))
    await register(client, first, "shared")
    await register(client, second, "shared")
    status_url = f"{APP}/devices/notifications/status"
    assert (await client.get(status_url, headers=first)).json()["active_tokens"] == 0
    assert (await client.get(status_url, headers=second)).json()["active_tokens"] == 1
    # The previous owner signing out late must not silence the new one.
    await client.request("DELETE", DEVICE, headers=first, json={"token": "shared"})
    assert (await stored("shared")).active is True


async def test_officer_devices_and_test_push(client, db, google):
    await roster(db)
    officer = auth(await login(client, "officer"))
    url = f"{OFFICER}/devices/fcm-token"
    assert await register(client, officer, "o1", url) == {
        "registered": True,
        "fcm_configured": True,
    }
    status = await client.get(f"{OFFICER}/notifications/status", headers=officer)
    assert status.json() == {"fcm_configured": True, "active_tokens": 1, "project_id_set": True}
    sent = await client.post(f"{OFFICER}/notifications/test", headers=officer)
    assert sent.json() == {
        "sent": 1,
        "failed": 0,
        "skipped_unconfigured": False,
        "deactivated": 0,
    }
    assert google.kinds() == [("o1", "test")]
    assert (await client.delete(f"{url}?token=o1", headers=officer)).json() == {"removed": True}
    caller = auth(await sign_in(client))
    assert (await client.post(url, headers=caller, json={"token": "x"})).status_code == 403


# --- the FCM client -----------------------------------------------------------


def test_message_shape():
    message = fcm.build_message(
        "t", "Title", "క" * 1000, {"n": 5, "gone": None}, "emergency_alerts", True, "tag-1"
    )["message"]
    assert message["data"] == {"n": "5"}
    assert message["android"] == {
        "priority": "HIGH",
        "notification": {"channel_id": "emergency_alerts", "sound": "default", "tag": "tag-1"},
    }
    assert message["apns"]["headers"]["apns-priority"] == "10"
    assert message["apns"]["payload"]["aps"]["alert"] == message["notification"]
    assert len(json.dumps(message, ensure_ascii=False).encode()) < 4096
    quiet = fcm.build_message("t", "a", "b", high_priority=False)["message"]
    assert quiet["android"]["priority"] == "NORMAL"
    assert quiet["apns"]["headers"]["apns-priority"] == "5"
    assert "sound" not in quiet["android"]["notification"]
    assert "sound" not in quiet["apns"]["payload"]["aps"]


async def test_signs_in_with_a_service_account_jwt_and_reuses_the_token(db, google):
    for _ in range(2):
        result = await fcm.send_to_tokens(db, ["a", "b", "a"], "Hi", "There", {})
        assert (result.sent, result.failed) == (2, 0)
    assert google.urls[0] == "https://fcm.googleapis.com/v1/projects/equal-test/messages:send"
    [form] = google.logins
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert jwt.get_unverified_header(form["assertion"])["kid"] == "key-1"
    claims = jwt.decode(
        form["assertion"], KEY.public_key(), algorithms=["RS256"], audience=fcm.TOKEN_URI
    )
    assert claims["iss"] == CREDENTIALS["client_email"] and claims["scope"] == fcm.SCOPE
    # Inside the last five minutes it signs in again.
    token, expiry = fcm._access_tokens[CREDENTIALS["client_email"]]
    fcm._access_tokens[CREDENTIALS["client_email"]] = (token, expiry - 3400)
    await fcm.send_to_tokens(db, ["a"], "Hi", "There", {})
    assert len(google.logins) == 2


async def test_dead_tokens_are_retired_and_bad_payloads_are_not(client, db, google):
    caller = auth(await sign_in(client))
    bad_field = [{"@type": "x/google.rpc.BadRequest", "fieldViolations": [{"field": "message.x"}]}]
    google.answers = {
        "gone": [fcm_error(404, "UNREGISTERED")],
        "invalid": [
            fcm_error(
                400,
                "INVALID_ARGUMENT",
                "The registration token is not a valid FCM registration token",
            )
        ],
        "payload": [fcm_error(400, "INVALID_ARGUMENT", "Invalid JSON payload", bad_field)],
    }
    tokens = ["gone", "invalid", "payload", "good"]
    for token in tokens:
        await register(client, caller, token)
    result = await fcm.send_to_tokens(db, tokens, "Hi", "There", {})
    assert (result.sent, result.failed, result.deactivated) == (1, 3, 2)
    assert [(await stored(t)).active for t in tokens] == [False, False, True, True]


async def test_retries_once_and_never_raises(db, google, monkeypatch):
    google.answers = {"busy": [httpx.Response(503)], "down": [httpx.Response(500)] * 2}
    result = await fcm.send_to_tokens(db, ["busy", "down"], "Hi", "There", {})
    assert (result.sent, result.failed) == (1, 1)

    def offline(_request):
        raise httpx.ConnectError("no network")

    fcm._access_tokens.clear()
    monkeypatch.setattr(
        fcm, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(offline))
    )
    result = await fcm.send_to_tokens(db, ["a"], "Hi", "There", {})
    assert (result.sent, result.failed) == (0, 1)


async def test_status_tells_a_missing_key_from_a_missing_project(client, db, monkeypatch):
    await roster(db)
    officer = auth(await login(client, "officer"))
    url = f"{OFFICER}/notifications/status"
    off = {"fcm_configured": False, "active_tokens": 0, "project_id_set": False}
    assert (await client.get(url, headers=officer)).json() == off
    monkeypatch.setattr(settings, "fcm_project_id", "named")
    assert (await client.get(url, headers=officer)).json() == {**off, "project_id_set": True}


async def test_credentials_sources(db, monkeypatch, tmp_path):
    raw = json.dumps(CREDENTIALS)
    assert not fcm.is_configured()
    assert (await fcm.send_to_tokens(db, ["a"], "Hi", "There", {})).skipped_unconfigured
    assert (await fcm.notify_account(1, "Hi", "There")).skipped_unconfigured

    path = tmp_path / "firebase.json"
    monkeypatch.setattr(settings, "fcm_service_account_file", str(path))
    assert not fcm.is_configured()  # not there yet
    path.write_text(raw)
    assert fcm.is_configured()
    monkeypatch.setattr(settings, "fcm_enabled", False)
    assert not fcm.is_configured()
    monkeypatch.setattr(settings, "fcm_enabled", True)

    monkeypatch.setattr(
        settings, "fcm_service_account_json", base64.b64encode(raw.encode()).decode()
    )
    assert fcm.is_configured()
    no_project = json.dumps({**CREDENTIALS, "project_id": ""})
    monkeypatch.setattr(settings, "fcm_service_account_json", no_project)
    assert not fcm.is_configured()
    monkeypatch.setattr(settings, "fcm_project_id", "named")
    assert fcm.is_configured()
    for broken in ("not base64!", "{}", json.dumps({**CREDENTIALS, "private_key": "nope"})):
        monkeypatch.setattr(settings, "fcm_service_account_json", broken)
        assert not fcm.is_configured()


# --- what sends a push ----------------------------------------------------------


async def test_app_report_reaches_officers_on_duty_or_on_break(client, db, google):
    _, _, people = await roster(db)
    for key in ("officer", "dispatcher", "office_admin", "north_officer"):
        headers = auth(await login(client, key))
        await register(client, headers, key, f"{OFFICER}/devices/fcm-token")
    people["officer"].duty_status = "break"
    people["dispatcher"].duty_status = "off_duty"
    disabled = await db.get(Account, people["office_admin"].account_id)
    disabled.status = AccountStatus.DISABLED
    await db.commit()
    _, filed = await app_report(client)
    assert google.kinds() == [("officer", "new_report")]
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    assert google.messages[0]["data"]["report_id"] == rid


async def test_web_report_reaches_officers_on_duty_or_on_break(client, db, google):
    _, _, people = await roster(db)
    for key in ("officer", "dispatcher", "office_admin", "north_officer"):
        headers = auth(await login(client, key))
        await register(client, headers, key, f"{OFFICER}/devices/fcm-token")
    people["dispatcher"].duty_status = "break"
    people["office_admin"].duty_status = "off_duty"
    await db.commit()
    filed = await create_report(client, await register_and_login(client))
    assert sorted(google.kinds()) == [("dispatcher", "new_report"), ("officer", "new_report")]
    for message in google.messages:
        assert message["data"]["report_id"] == filed["public_id"]
        assert message["android"]["notification"]["channel_id"] == "emergency_alerts"
        assert message["notification"]["title"].startswith("New ")
        assert filed["category"] in message["notification"]["body"]


async def test_admin_assign_and_override_pushes(client, db, google):
    _, _, people = await roster(db)
    caller, filed = await app_report(client)
    await register(client, auth(caller), "phone")
    officer = auth(await login(client, "officer"))
    await register(client, officer, "officer", f"{OFFICER}/devices/fcm-token")
    rid = await public_id(client, officer, filed["reference_code"])
    admin = auth(await login(client, "admin"))
    url = f"/api/v1/admin/reports/{rid}"

    async def post(path, **body):
        google.messages.clear()
        response = await client.post(f"{url}/{path}", headers=admin, json=body)
        assert response.status_code == 200, response.text
        return {m["token"]: m["data"] for m in google.messages}

    to_caller = {
        "type": "report_status",
        "report_id": filed["id"],
        "reference_code": filed["reference_code"],
        "destination": "report",
    }
    assert await post("assign", officer_id=people["officer"].id, reason="Nearest unit") == {
        "officer": {"type": "report_assigned", "report_id": rid},
        "phone": {**to_caller, "status": "ASSIGNED"},
    }
    assert await post("assign", officer_id=None, reason="Off shift") == {}
    await post("assign", officer_id=people["officer"].id, reason="Nearest unit")
    for status in ("RESPONDING", "ARRIVED", "RESOLVED", "NEW", "ACKNOWLEDGED", "CANCELLED"):
        sent = await post("status", status=status, reason="Correcting the record")
        assert sent == {"phone": {**to_caller, "status": status}}
    # Setting the status it already has is not news.
    assert await post("status", status="CANCELLED", reason="Correcting the record") == {}


async def test_merge_tells_the_duplicates_caller(client, db, google):
    await roster(db)
    first, a = await app_report(client)
    second, b = await app_report(
        client, phone="+919800000001", client_id="01J8ZC4K7M2N3P4Q5R6S7T8U9W"
    )
    await register(client, auth(first), "main")
    await register(client, auth(second), "duplicate")
    officer = auth(await login(client, "officer"))
    main_id = await public_id(client, officer, a["reference_code"])
    dup_id = await public_id(client, officer, b["reference_code"])
    merged = await client.post(
        f"{OFFICER}/reports/{dup_id}/merge", headers=officer, json={"into": main_id}
    )
    assert merged.status_code == 201, merged.text
    [message] = google.messages
    assert message["token"] == "duplicate"
    assert message["data"] == {
        "type": "responder_message",
        "report_id": b["id"],
        "reference_code": b["reference_code"],
        "destination": "report_chat",
    }
    assert message["android"]["notification"]["channel_id"] == "responder_messages"
    assert "same incident" in message["notification"]["body"]


async def test_officer_actions_reach_the_caller(client, db, google):
    await roster(db)
    caller, filed = await app_report(client)
    await register(client, auth(caller), "phone")
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    report = f"{OFFICER}/reports/{rid}"

    await client.post(f"{report}/acknowledge", headers=officer)
    await client.post(f"{report}/messages", headers=officer, json={"text": "Stay inside"})
    await client.post(f"{report}/stream/request", headers=officer)
    await client.post(f"{report}/photo-request", headers=officer)
    await client.post(f"{report}/notes", headers=officer, json={"text": "internal"})
    for step in ("respond", "arrive", "resolve"):
        assert (await client.post(f"{report}/{step}", headers=officer)).status_code == 200

    sent = [
        (
            m["data"]["type"],
            m["data"]["destination"],
            m["android"]["notification"]["channel_id"],
            m["data"].get("status"),
        )
        for m in google.messages
    ]
    assert sent == [
        ("report_status", "report", "report_updates", "ACKNOWLEDGED"),
        ("responder_message", "report_chat", "responder_messages", None),
        ("live_request", "report", "emergency_alerts", None),
        ("photo_request", "report", "emergency_alerts", None),
        ("report_status", "report", "emergency_alerts", "RESPONDING"),
        ("report_status", "report", "emergency_alerts", "ARRIVED"),
        ("report_status", "report", "report_updates", "RESOLVED"),
    ]
    assert google.messages[1]["notification"]["body"] == "Stay inside"
    for message in google.messages:
        # The app's own id, which its report route accepts.
        assert message["data"]["report_id"] == filed["id"]
        assert message["data"]["reference_code"] == filed["reference_code"]


async def test_caller_reply_reaches_the_office_then_the_assigned_officer(client, db, google):
    await roster(db)
    caller, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    for key in ("officer", "dispatcher"):
        headers = auth(await login(client, key))
        await register(client, headers, key, f"{OFFICER}/devices/fcm-token")
    reply = f"{APP}/reports/{filed['id']}/messages"
    await client.post(reply, headers=auth(caller), json={"text": "Hurry"})
    assert sorted(google.kinds()) == [("dispatcher", "caller_reply"), ("officer", "caller_reply")]
    google.messages.clear()
    rid = await public_id(client, officer, filed["reference_code"])
    await client.post(f"{OFFICER}/reports/{rid}/acknowledge", headers=officer)
    await client.post(reply, headers=auth(caller), json={"text": "Hurry"})
    assert google.kinds() == [("officer", "caller_reply")]


async def test_audio_distress_pushes_once_per_clip(client, db, google, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    result = {"scream": 0.01, "fear": 0.1, "transcript": "bachao", "keywords": ["bachao"]}

    async def fake_fetch(_key):
        return result

    monkeypatch.setattr(audio_analysis, "_fetch", fake_fetch)
    await roster(db)
    caller, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    await register(client, officer, "o1", f"{OFFICER}/devices/fcm-token")
    clip = {"audio": ("a.m4a", M4A, "audio/mp4")}
    await client.post(f"{APP}/audio", headers=auth(caller), files=clip)
    rid = await public_id(client, officer, filed["reference_code"])
    [job] = (await client.get(f"{OFFICER}/reports/{rid}/pipelines", headers=officer)).json()
    again = await client.post(
        f"{OFFICER}/reports/{rid}/pipelines/audio/{job['target']}", headers=officer
    )
    assert again.status_code == 202
    [message] = google.messages
    assert message["data"] == {"type": "audio_distress", "report_id": rid}
    assert message["notification"]["body"] == f"{filed['reference_code']}: “bachao”"
    assert message["android"]["priority"] == "HIGH"
    assert message["android"]["notification"]["channel_id"] == "emergency_alerts"


async def test_distress_heard_before_filing_pushes_once(client, db, google, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    scores = [{"distress_score": 0.6, "transcript": "stop"}, {"distress_score": 0.9}]

    async def fake_analyze(*_args):
        return scores.pop(0)

    monkeypatch.setattr(audio_analysis, "analyze_audio_bytes", fake_analyze)
    await roster(db)
    officer = auth(await login(client, "officer"))
    await register(client, officer, "o1", f"{OFFICER}/devices/fcm-token")
    caller = auth(await sign_in(client, identifier="+919876543210"))
    for _ in range(2):
        clip = {"audio": ("a.m4a", M4A, "audio/mp4")}
        assert (await client.post(f"{APP}/audio", headers=caller, files=clip)).json() == {
            "status": "held"
        }
    assert google.messages == []
    _, filed = await app_report(client)
    assert google.kinds() == [("o1", "new_report"), ("o1", "audio_distress")]
    # The worst clip speaks for all of them.
    body = google.messages[1]["notification"]["body"]
    assert body == f"{filed['reference_code']}: Open the report to listen."


async def test_a_failing_push_does_not_fail_the_request(client, db, google, monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(fcm, "_client", broken)
    await roster(db)
    caller, filed = await app_report(client)
    await register(client, auth(caller), "phone")
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    sent = await client.post(
        f"{OFFICER}/reports/{rid}/messages", headers=officer, json={"text": "Hello"}
    )
    assert sent.status_code == 201


# --- migration ------------------------------------------------------------------


def test_migrations_run_on_a_fresh_database(tmp_path):
    path = tmp_path / "fresh.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{path}"}

    def alembic(*args):
        done = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=Path(__file__).parents[1],
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )
        assert done.returncode == 0, done.stderr

    def tables():
        with sqlite3.connect(path) as connection:
            return {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}

    alembic("upgrade", "head")
    assert {"device_tokens", "ix_device_tokens_token"} <= tables()
    # Down and up again runs the migration's own CREATE TABLE, as an existing database will.
    alembic("downgrade", "0009_merge_maps_face")
    assert "device_tokens" not in tables()
    alembic("upgrade", "head")
    alembic("check")  # the migration matches the model

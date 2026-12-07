"""End-to-end tests covering ambient voice distress, silent FCM safety, live thresholds & health."""

from __future__ import annotations

import json

import httpx
from conftest import auth
from test_fcm import CREDENTIALS, FakeGoogle, register
from test_mobile_app import BASE as APP
from test_mobile_app import sign_in
from test_officer_tools import M4A, OFFICER
from test_roles import login, roster

from app.core.config import settings
from app.services import audio_analysis, fcm

AMBIENT = f"{OFFICER}/voice/ambient-alerts"
CRITICAL_CLIP = {
    "scream": 0.64,
    "fear": 0.72,
    "distress_score": 0.89,
    "distress_level": "critical",
    "triggers": ["scream", "fear", "keyword:save me"],
    "keywords": ["save me", "help"],
    "keyword_score": 1.0,
    "language": "hindi",
    "sounds": {"Screaming": 0.64, "Shout": 0.41},
    "emotion": {"fearful": 0.72, "angry": 0.12},
    "transcript": "बचाओ मदद करो",
    "seconds": 9.5,
    "voiced_seconds": 6.2,
    "speech_ratio": 0.653,
    "peak_db": -2.4,
    "avg_rms": 0.14,
    "windows": [
        {"start_s": 0.0, "end_s": 5.0, "rms": 0.15, "db": -16.5, "voiced": True, "scream": 0.64, "fear": 0.72}
    ],
    "models": {"sounds": "ast", "emotion": "wav2vec2", "speech": "whisper-small"},
    "model_errors": {},
}


async def test_full_voice_ambient_to_silent_case_e2e(client, db, tmp_path, monkeypatch):
    """Caller registers FCM -> held ambient audio scores critical -> officer listens & opens case ->
    every subsequent push on that ambient_audio case stays on `silent_updates` with no sound."""
    await roster(db)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    monkeypatch.setattr(settings, "fcm_service_account_json", json.dumps(CREDENTIALS))
    monkeypatch.setattr(fcm, "RETRY_DELAY_SECONDS", 0)
    fcm._access_tokens.clear()

    google = FakeGoogle()
    monkeypatch.setattr(
        fcm, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(google))
    )

    async def fake_analyze(_data: bytes, _filename: str, _content_type: str):
        return dict(CRITICAL_CLIP)

    monkeypatch.setattr(audio_analysis, "analyze_audio_bytes", fake_analyze)

    # 1. Caller signs in, sets safety profile, and registers Android FCM token.
    caller_token = await sign_in(client, identifier="caller-e2e@example.com")
    caller = auth(caller_token)
    assert (
        await client.put(
            f"{APP}/me/profile",
            headers=caller,
            json={"needs": ["deaf"], "preferred_contact": "text"},
        )
    ).status_code == 200
    reg = await register(client, caller, "caller-fcm-1")
    assert reg == {"registered": True, "fcm_configured": True}

    # Officer and admin sign in; officer registers push token.
    officer = auth(await login(client, "officer"))
    admin = auth(await login(client, "admin"))
    await register(client, officer, "officer-fcm-1", url=f"{OFFICER}/devices/fcm-token")

    # 2. Caller uploads ambient clip with no open report -> background screening flags critical.
    up = await client.post(
        f"{APP}/audio",
        headers=caller,
        files={"audio": ("ambient.m4a", M4A + b"voice-bytes", "audio/mp4")},
    )
    assert up.status_code == 201, up.text
    assert up.json() == {"status": "held"}

    # 3. Officer sees the alert with caller context and can stream the audio bytes.
    alerts_resp = await client.get(AMBIENT, headers=officer)
    assert alerts_resp.status_code == 200
    [alert] = alerts_resp.json()
    assert alert["distress_level"] == "critical"
    assert alert["safety_needs"] == ["deaf"]
    assert alert["has_audio"] is True
    assert alert["keywords"] == ["save me", "help"]

    clip_resp = await client.get(f"{AMBIENT}/{alert['key']}/audio", headers=officer)
    assert clip_resp.status_code == 200
    assert clip_resp.content == M4A + b"voice-bytes"

    # 4. Officer opens an emergency case from the ambient alert.
    google.messages.clear()
    opened = await client.post(f"{AMBIENT}/{alert['key']}/open-report", headers=officer)
    assert opened.status_code == 201, opened.text
    public_id = opened.json()["report_id"]

    # Ambient alert is cleared; officer got loud alert, caller got strictly silent push.
    assert (await client.get(AMBIENT, headers=officer)).json() == []
    caller_msgs = [m for m in google.messages if m["token"] == "caller-fcm-1"]
    officer_msgs = [m for m in google.messages if m["token"] == "officer-fcm-1"]
    assert len(officer_msgs) == 1
    assert officer_msgs[0]["android"]["notification"]["channel_id"] == fcm.EMERGENCY_ALERTS
    assert len(caller_msgs) == 1
    assert caller_msgs[0]["android"]["notification"]["channel_id"] == fcm.SILENT_UPDATES
    assert caller_msgs[0]["android"]["priority"] == "NORMAL"
    assert "sound" not in caller_msgs[0]["android"]["notification"]
    assert "sound" not in caller_msgs[0]["apns"]["payload"]["aps"]
    assert caller_msgs[0]["data"]["silent"] == "true"

    # 5. Subsequent actions on the same ambient_audio case MUST stay silent for the caller.
    google.messages.clear()
    assert (await client.post(f"{OFFICER}/reports/{public_id}/acknowledge", headers=officer)).status_code == 200
    assert (
        await client.post(
            f"{OFFICER}/reports/{public_id}/messages",
            headers=officer,
            json={"text": "Officers are nearby. Reply only if safe."},
        )
    ).status_code == 201
    assert (await client.post(f"{OFFICER}/reports/{public_id}/photo-request", headers=officer)).status_code == 201
    assert (await client.post(f"{OFFICER}/reports/{public_id}/stream/request", headers=officer)).status_code == 200
    assert (await client.post(f"{OFFICER}/reports/{public_id}/respond", headers=officer)).status_code == 200

    caller_followups = [m for m in google.messages if m["token"] == "caller-fcm-1"]
    assert [m["data"]["type"] for m in caller_followups] == [
        "report_status",
        "responder_message",
        "photo_request",
        "live_request",
        "report_status",
    ]
    for msg in caller_followups:
        assert msg["android"]["notification"]["channel_id"] == fcm.SILENT_UPDATES
        assert msg["android"]["priority"] == "NORMAL"
        assert "sound" not in msg["android"]["notification"]
        assert "sound" not in msg["apns"]["payload"]["aps"]
        assert msg["data"]["silent"] == "true"

    # 6. Admin tunes thresholds and checks live config + overview + system health.
    updated_cfg = await client.patch(
        f"{OFFICER}/voice/config",
        headers=admin,
        json={"audio_scream_threshold": 0.35, "audio_fear_threshold": 0.65},
    )
    assert updated_cfg.status_code == 200
    assert updated_cfg.json()["audio_scream_threshold"] == 0.35
    assert updated_cfg.json()["audio_fear_threshold"] == 0.65

    cfg_read = await client.get(f"{OFFICER}/voice/config", headers=officer)
    assert cfg_read.status_code == 200
    assert cfg_read.json()["audio_scream_threshold"] == 0.35

    overview = await client.get(f"{OFFICER}/pipelines/overview?days=7", headers=officer)
    assert overview.status_code == 200
    assert overview.json()["totals"]["audio_analyzed"] >= 1
    assert overview.json()["totals"]["distress_alerts"] >= 1

    health = await client.get(f"{OFFICER}/system/health", headers=officer)
    assert health.status_code == 200
    body = health.json()
    assert body["database"]["ok"] is True
    assert body["push"]["configured"] is True
    assert body["push"]["active_tokens_total"] >= 2

    # 7. Caller shares live GPS points -> officer sees chronological track & map tracks.
    ref = opened.json()["reference_code"]
    for lat, lon in ((16.510, 80.620), (16.512, 80.623), (16.515, 80.627)):
        loc_resp = await client.post(
            f"{APP}/reports/{ref}/location",
            headers=caller,
            json={"latitude": lat, "longitude": lon, "accuracy": 8.0},
        )
        assert loc_resp.status_code == 201, loc_resp.text

    track_resp = await client.get(f"{OFFICER}/reports/{public_id}/locations", headers=officer)
    assert track_resp.status_code == 200
    pts = track_resp.json()
    assert len(pts) == 3
    assert [round(p["latitude"], 3) for p in pts] == [16.51, 16.512, 16.515]

    map_tracks_resp = await client.get(f"{OFFICER}/map/tracks", headers=officer)
    assert map_tracks_resp.status_code == 200
    assert len(map_tracks_resp.json()[public_id]) == 3
    fcm._access_tokens.clear()

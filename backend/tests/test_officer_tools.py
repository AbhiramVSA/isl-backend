"""Officer tools: duty, position, handover, escalation, merge, photos, closing note."""

from conftest import auth
from test_mobile_app import BASE as APP
from test_mobile_app import SUBMISSION, sign_in
from test_roles import login, roster
from test_workflow import create_report, register_and_login

from app.core.config import settings

OFFICER = "/api/v1/officer"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 2000


async def app_report(client, phone="+919876543210", client_id="01J8ZC4K7M2N3P4Q5R6S7T8U9V"):
    caller = await sign_in(client, identifier=phone)
    body = {**SUBMISSION, "client_id": client_id, "latitude": 16.5062, "longitude": 80.648}
    filed = await client.post(f"{APP}/reports", headers=auth(caller), json=body)
    assert filed.status_code in (200, 201), filed.text
    return caller, filed.json()


async def public_id(client, officer, ref):
    items = (await client.get(f"{OFFICER}/reports", headers=officer)).json()["items"]
    return next(i["public_id"] for i in items if i.get("reference_code") == ref)


async def test_browsers_may_send_put_from_the_console(client):
    preflight = await client.options(
        f"{OFFICER}/me/duty",
        headers={
            "Origin": settings.cors_origin_list[0],
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert preflight.status_code == 200, preflight.text
    assert "PUT" in preflight.headers["access-control-allow-methods"].split(", ")


async def test_duty_and_assignable_order(client, db):
    await roster(db)
    officer = auth(await login(client, "officer"))
    assert (await client.get(f"{OFFICER}/me/duty", headers=officer)).json()["status"] == "on_duty"
    saved = await client.put(f"{OFFICER}/me/duty", headers=officer, json={"status": "break"})
    assert saved.status_code == 200
    bad = await client.put(f"{OFFICER}/me/duty", headers=officer, json={"status": "nap"})
    assert bad.status_code == 422
    report = await create_report(client, await register_and_login(client))
    dispatcher = auth(await login(client, "dispatcher"))
    options = (
        await client.get(
            f"/api/v1/admin/reports/{report['public_id']}/assignable", headers=dispatcher
        )
    ).json()
    mine = next(o for o in options if o["name"] == "officer")
    assert mine["duty_status"] == "break"
    assert options[-1]["duty_status"] != "on_duty" or len(options) == 1


async def test_handover_returns_held_reports_with_note(client, db):
    await roster(db)
    report = await create_report(client, await register_and_login(client))
    rid = report["public_id"]
    officer = auth(await login(client, "officer"))
    await client.post(f"{OFFICER}/reports/{rid}/acknowledge", headers=officer)
    result = await client.post(
        f"{OFFICER}/me/handover", headers=officer, json={"note": "Check on caller"}
    )
    assert result.json() == {"handed_over": 1, "kept_on_scene": 0}
    fresh = (await client.get(f"{OFFICER}/reports/{rid}", headers=officer)).json()
    assert fresh["status"] == "NEW" and fresh["assigned_officer"] is None
    events = [
        h["event"]
        for h in (await client.get(f"{OFFICER}/reports/{rid}/history", headers=officer)).json()
    ]
    assert "HANDOVER" in events
    assert (await client.get(f"{OFFICER}/me/duty", headers=officer)).json()["status"] == "off_duty"


async def test_escalate_and_resolution_note(client, db):
    await roster(db)
    report = await create_report(client, await register_and_login(client))
    rid = report["public_id"]
    officer = auth(await login(client, "officer"))
    up = await client.post(
        f"{OFFICER}/reports/{rid}/escalate", headers=officer, json={"kind": "ambulance"}
    )
    assert up.status_code == 201
    for step in ("acknowledge", "respond", "arrive"):
        assert (
            await client.post(f"{OFFICER}/reports/{rid}/{step}", headers=officer)
        ).status_code == 200
    done = await client.post(
        f"{OFFICER}/reports/{rid}/resolve", headers=officer, json={"note": "FIR 12/2026"}
    )
    assert done.status_code == 200 and done.json()["status"] == "RESOLVED"
    history = (await client.get(f"{OFFICER}/reports/{rid}/history", headers=officer)).json()
    notes = [h for h in history if h["event"] == "RESOLUTION_NOTE"]
    assert notes and notes[0]["event_metadata"]["text"] == "FIR 12/2026"
    assert any(h["event"] == "ESCALATED" for h in history)


async def test_resolve_without_body_still_works(client, db):
    await roster(db)
    report = await create_report(client, await register_and_login(client))
    rid = report["public_id"]
    officer = auth(await login(client, "officer"))
    for step in ("acknowledge", "respond", "arrive", "resolve"):
        assert (
            await client.post(f"{OFFICER}/reports/{rid}/{step}", headers=officer)
        ).status_code == 200


async def test_merge_sends_main_messages_to_both_callers(client, db):
    await roster(db)
    _, a = await app_report(client)
    second, b = await app_report(
        client, phone="+919800000001", client_id="01J8ZC4K7M2N3P4Q5R6S7T8U9W"
    )
    officer = auth(await login(client, "officer"))
    main_id = await public_id(client, officer, a["reference_code"])
    dup_id = await public_id(client, officer, b["reference_code"])
    merged = await client.post(
        f"{OFFICER}/reports/{dup_id}/merge", headers=officer, json={"into": main_id}
    )
    assert merged.status_code == 201, merged.text
    assert (
        await client.post(
            f"{OFFICER}/reports/{dup_id}/merge", headers=officer, json={"into": main_id}
        )
    ).status_code == 409
    await client.post(
        f"{OFFICER}/reports/{main_id}/messages", headers=officer, json={"text": "On the way"}
    )
    seen = (await client.get(f"{APP}/reports/{b['id']}", headers=auth(second))).json()
    texts = [m["text"] for m in seen["messages"]]
    assert "On the way" in texts and any("same incident" in t for t in texts)


async def test_photo_request_upload_and_view(client, db):
    await roster(db)
    caller, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    assert (
        await client.post(f"{OFFICER}/reports/{rid}/photo-request", headers=officer)
    ).status_code == 201
    view = (await client.get(f"{APP}/reports/{filed['id']}", headers=auth(caller))).json()
    assert view["photo_requested"] is True
    fake = await client.post(
        f"{APP}/reports/{filed['id']}/photos",
        headers=auth(caller),
        files={"photo": ("x.jpg", b"not an image" * 10, "image/jpeg")},
    )
    assert fake.status_code == 400
    sent = await client.post(
        f"{APP}/reports/{filed['id']}/photos",
        headers=auth(caller),
        files={"photo": ("x.jpg", JPEG, "image/jpeg")},
    )
    assert sent.status_code == 201
    assert (await client.get(f"{APP}/reports/{filed['id']}", headers=auth(caller))).json()[
        "photo_requested"
    ] is False
    photos = (await client.get(f"{OFFICER}/reports/{rid}/photos", headers=officer)).json()
    got = await client.get(f"{OFFICER}/reports/{rid}/photos/{photos[0]['id']}", headers=officer)
    assert got.status_code == 200 and got.content == JPEG


async def test_caller_sees_officer_distance_while_responding(client, db):
    await roster(db)
    caller, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    for step in ("acknowledge", "respond"):
        await client.post(f"{OFFICER}/reports/{rid}/{step}", headers=officer)
    shared = await client.post(
        f"{OFFICER}/me/location", headers=officer, json={"latitude": 16.52, "longitude": 80.648}
    )
    assert shared.status_code == 204
    view = (await client.get(f"{APP}/reports/{filed['id']}", headers=auth(caller))).json()
    assert 1.0 < view["responder_distance_km"] < 2.0


M4A = b"\x00\x00\x00\x20ftypM4A " + b"0" * 2000


async def test_background_audio_held_then_attached(client, db, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await roster(db)
    caller = await sign_in(client, identifier="+919876543210")
    clip = {"audio": ("a.m4a", M4A, "audio/mp4")}
    bad = await client.post(f"{APP}/audio", headers=auth(caller), files={"audio": ("a", b"x" * 50)})
    assert bad.status_code == 400
    held = await client.post(f"{APP}/audio", headers=auth(caller), files=clip)
    assert held.json() == {"status": "held"}
    body = {**SUBMISSION, "latitude": 16.5062, "longitude": 80.648}
    filed = (await client.post(f"{APP}/reports", headers=auth(caller), json=body)).json()
    live = await client.post(f"{APP}/audio", headers=auth(caller), files=clip)
    assert live.json() == {"status": "attached"}
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    clips = (await client.get(f"{OFFICER}/reports/{rid}/audio", headers=officer)).json()
    assert len(clips) == 2
    got = await client.get(f"{OFFICER}/reports/{rid}/audio/{clips[0]['id']}", headers=officer)
    assert got.status_code == 200 and got.content == M4A


async def test_audio_distress_raises_priority_once(client, db, tmp_path, monkeypatch):
    from sqlalchemy import select

    from app.core.config import settings
    from app.db import SessionLocal
    from app.models import Report, ReportHistory
    from app.services import audio_analysis
    from app.services.audio_analysis import RAISED

    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    scores = iter([{"scream": 0.01, "fear": 0.1}, {"scream": 0.95, "fear": 0.8}])

    async def fake_fetch(key):
        return {**next(scores), "transcript": "help"}

    monkeypatch.setattr(audio_analysis, "_fetch", fake_fetch)
    await roster(db)
    caller, _ = await app_report(client)
    async with SessionLocal() as s:
        before = (await s.scalar(select(Report))).priority
    for _ in range(2):
        sent = await client.post(
            f"{APP}/audio", headers=auth(caller), files={"audio": ("a.m4a", M4A, "audio/mp4")}
        )
        assert sent.json() == {"status": "attached"}

    async with SessionLocal() as s:
        report = await s.scalar(select(Report))
        rows = (
            await s.scalars(select(ReportHistory).where(ReportHistory.report_id == report.id))
        ).all()
    assert report.priority == RAISED.get(before, before)
    assert [r.event for r in rows].count("AUDIO_DISTRESS") == 1
    clips = [r for r in rows if r.event == "AUDIO_ADDED"]
    assert [c.event_metadata["analysis"]["distress"] for c in clips] == [
        {"scream": False, "fear": False, "keywords": False, "composite": False},
        {"scream": True, "fear": True, "keywords": False, "composite": False},
    ]

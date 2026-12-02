"""Officer case work: notes, messages to the caller, hand-back, shift summary."""

from conftest import auth
from test_roles import login, roster
from test_workflow import create_report, register_and_login

OFFICER = "/api/v1/officer/reports"


async def test_notes_messages_release_and_summary(client, db):
    await roster(db)
    report = await create_report(client, await register_and_login(client))
    rid = report["public_id"]
    officer = auth(await login(client, "officer"))
    other = auth(await login(client, "north_officer"))

    assert (await client.post(f"{OFFICER}/{rid}/acknowledge", headers=officer)).status_code == 200
    note = await client.post(
        f"{OFFICER}/{rid}/notes", headers=officer, json={"text": "Caller deaf"}
    )
    assert note.status_code == 201
    sent = await client.post(
        f"{OFFICER}/{rid}/messages", headers=officer, json={"text": "On our way"}
    )
    assert sent.status_code == 201
    assert (
        await client.post(f"{OFFICER}/{rid}/notes", headers=officer, json={"text": ""})
    ).status_code == 422
    # Another office's officer cannot write on it.
    assert (
        await client.post(f"{OFFICER}/{rid}/notes", headers=other, json={"text": "x"})
    ).status_code == 403

    events = [
        h["event"] for h in (await client.get(f"{OFFICER}/{rid}/history", headers=officer)).json()
    ]
    assert "NOTE" in events and "MESSAGE_TO_CALLER" in events

    summary = (await client.get("/api/v1/officer/me/summary", headers=officer)).json()
    assert summary["active"] == 1 and summary["avg_pickup_minutes"] is not None

    released = await client.post(f"{OFFICER}/{rid}/release", headers=officer)
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "NEW" and released.json()["assigned_officer"] is None
    # Not theirs any more.
    assert (await client.post(f"{OFFICER}/{rid}/release", headers=officer)).status_code == 403


async def test_caller_reply_and_queue_stats(client, db):
    from test_face_login import BASE as APP
    from test_face_login import sign_in
    from test_mobile_app import SUBMISSION, make_office

    await make_office(db)
    caller = await sign_in(client)
    filed = (await client.post(f"{APP}/reports", headers=auth(caller), json=SUBMISSION)).json()
    reply = await client.post(
        f"{APP}/reports/{filed['id']}/messages",
        headers=auth(caller),
        json={"text": "I am at the gate"},
    )
    assert reply.status_code == 201, reply.text
    messages = (await client.get(f"{APP}/reports/{filed['id']}", headers=auth(caller))).json()[
        "messages"
    ]
    assert messages[-1]["from_caller"] is True and messages[-1]["text"] == "I am at the gate"


async def test_queue_stats_count_open_reports(client, db):
    await roster(db)
    await create_report(client, await register_and_login(client))
    officer = auth(await login(client, "officer"))
    stats = (await client.get("/api/v1/officer/reports-stats", headers=officer)).json()
    assert stats["open"] == 1 and stats["unclaimed"] == 1 and stats["resolved_today"] == 0
    listed = (await client.get(f"{OFFICER}?open_only=true", headers=officer)).json()
    assert listed["total"] == 1


async def test_safety_profile_reaches_the_officer(client, db):
    await roster(db)
    caller = await register_and_login(client)
    profile = {
        "needs": ["deaf", "blind"],
        "preferred_contact": "text",
        "blood_group": "O+",
        "medical_notes": "Diabetic",
        "emergency_contact_name": "Ravi",
        "emergency_contact_phone": "+919000000000",
    }
    # Console-registered users read the profile through the app routes too.
    saved = await client.put("/app/api/v1/me/profile", headers=auth(caller), json=profile)
    assert saved.status_code == 200, saved.text
    bad = await client.put("/app/api/v1/me/profile", headers=auth(caller), json={"needs": ["x"]})
    assert bad.status_code == 422
    report = await create_report(client, caller)
    officer = auth(await login(client, "officer"))
    details = (
        await client.get(f"{OFFICER}/{report['public_id']}/reporter", headers=officer)
    ).json()
    assert details["profile"]["needs"] == ["blind", "deaf"]
    assert details["profile"]["blood_group"] == "O+"


async def test_caller_can_say_they_are_safe(client, db):
    from test_face_login import BASE as APP
    from test_face_login import sign_in
    from test_mobile_app import SUBMISSION, make_office

    await make_office(db)
    caller = await sign_in(client)
    filed = (await client.post(f"{APP}/reports", headers=auth(caller), json=SUBMISSION)).json()
    marked = await client.post(f"{APP}/reports/{filed['id']}/safe", headers=auth(caller))
    assert marked.status_code == 201, marked.text
    # Still open: an officer decides.
    again = (await client.get(f"{APP}/reports/{filed['id']}", headers=auth(caller))).json()
    assert again["status_detail"] == "NEW"
    assert again["caller_safe"] is True


async def test_queue_flags_caller_waiting_for_reply(client, db):
    await roster(db)
    caller = await register_and_login(client)
    report = await create_report(client, caller)
    officer = auth(await login(client, "officer"))
    rid = report["public_id"]
    await client.post(f"{OFFICER}/{rid}/messages", headers=officer, json={"text": "Are you safe?"})
    # The console reporter's report goes through the same history table as the app's.
    from sqlalchemy import select

    from app.models import Report, ReportHistory

    row = await db.scalar(select(Report).where(Report.public_id == rid))
    db.add(
        ReportHistory(
            report_id=row.id,
            actor_type="USER",
            event="MESSAGE_FROM_CALLER",
            new_status="NEW",
            event_metadata={"text": "yes"},
        )
    )
    await db.commit()
    item = (await client.get(OFFICER, headers=officer)).json()["items"][0]
    assert item["awaiting_reply"] is True and item["caller_safe"] is False
    await client.post(f"{OFFICER}/{rid}/messages", headers=officer, json={"text": "Good"})
    item = (await client.get(OFFICER, headers=officer)).json()["items"][0]
    assert item["awaiting_reply"] is False

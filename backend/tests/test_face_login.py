"""Face sign-in with the mock matcher: enroll after a passcode sign-in, then sign in by face."""

from conftest import auth
from test_mobile_app import BASE, sign_in

PHOTO = ("face.jpg", b"\xff\xd8" + b"0" * 4096, "image/jpeg")
SCAN = [("photos", PHOTO)] * 3


async def test_face_enroll_then_login(client):
    token = await sign_in(client)
    ident = {"identifier": "+919876543210"}

    # Not enrolled yet: face sign-in is refused like a bad passcode.
    refused = await client.post(f"{BASE}/auth/face/login", data=ident, files={"photo": PHOTO})
    assert refused.status_code == 401

    assert (await client.get(f"{BASE}/auth/face", headers=auth(token))).json() == {
        "enrolled": False
    }
    enrolled = await client.post(f"{BASE}/auth/face", headers=auth(token), files=SCAN)
    assert enrolled.status_code == 200, enrolled.text

    ok = await client.post(f"{BASE}/auth/face/login", data=ident, files={"photo": PHOTO})
    assert ok.status_code == 200, ok.text
    assert ok.json()["access_token"]

    assert (await client.delete(f"{BASE}/auth/face", headers=auth(token))).status_code == 204
    again = await client.post(f"{BASE}/auth/face/login", data=ident, files={"photo": PHOTO})
    assert again.status_code == 401


async def test_face_rejects_non_image(client):
    token = await sign_in(client)
    bad = ("x.txt", b"0" * 4096, "text/plain")
    response = await client.post(
        f"{BASE}/auth/face", headers=auth(token), files=[("photos", bad)] * 3
    )
    assert response.status_code == 400


async def test_enroll_needs_three_photos(client):
    token = await sign_in(client)
    one = await client.post(f"{BASE}/auth/face", headers=auth(token), files=SCAN[:1])
    assert one.status_code == 400
    assert "3 photos" in one.json()["detail"]


async def test_face_failures_do_not_lock_the_passcode(client):
    await sign_in(client)
    ident = {"identifier": "+919876543210"}
    for _ in range(5):
        await client.post(f"{BASE}/auth/face/login", data=ident, files={"photo": PHOTO})
    locked = await client.post(f"{BASE}/auth/face/login", data=ident, files={"photo": PHOTO})
    assert locked.status_code == 429
    good = {"identifier": "+919876543210", "passcode": "secret"}
    assert (await client.post(f"{BASE}/auth/login", json=good)).status_code == 200


async def test_sign_in_locks_after_repeated_failures(client):
    await sign_in(client)
    bad = {"identifier": "+919876543210", "passcode": "wrong"}
    for _ in range(5):
        assert (await client.post(f"{BASE}/auth/login", json=bad)).status_code == 401
    # Even the right passcode waits out the lock.
    good = {"identifier": "+919876543210", "passcode": "secret"}
    assert (await client.post(f"{BASE}/auth/login", json=good)).status_code == 429


async def test_mock_refused_outside_development(client, monkeypatch):
    from app.core.config import settings
    from app.services import face_auth

    monkeypatch.setattr(face_auth, "_matcher", None)
    monkeypatch.setattr(settings, "environment", "production")
    token = await sign_in(client)
    response = await client.post(f"{BASE}/auth/face", headers=auth(token), files=SCAN)
    assert response.status_code == 503
    monkeypatch.setattr(face_auth, "_matcher", None)


async def test_quick_sos_report_is_accepted(client, db):
    from test_mobile_app import SUBMISSION, make_office

    await make_office(db)
    token = await sign_in(client)
    body = {
        **SUBMISSION,
        "source": "quick_sos",
        "category": "Unknown",
        "transcript": "",
        "labels": [],
    }
    response = await client.post(f"{BASE}/reports", headers=auth(token), json=body)
    assert response.status_code in (200, 201), response.text
    assert response.json()["source"] == "quick_sos"

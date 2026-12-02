"""Processing runs: failures are recorded with a reason, and officers can run them again."""

from datetime import UTC, datetime, timedelta

import httpx
from conftest import auth
from sqlalchemy import select
from test_mobile_app import BASE as APP
from test_officer_tools import M4A, OFFICER, app_report, public_id
from test_roles import login, roster

from app.core.config import settings
from app.models import Report, ReportHistory, ReportMedia
from app.services import audio_analysis
from app.services.pipelines import run_status


async def jobs(client, officer, rid):
    response = await client.get(f"{OFFICER}/reports/{rid}/pipelines", headers=officer)
    assert response.status_code == 200, response.text
    return response.json()


async def test_failed_audio_run_is_shown_and_can_run_again(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    answers = [httpx.ConnectError("down"), {"scream": 0.6, "fear": 0.1, "transcript": "help"}]

    async def fake_fetch(key):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(audio_analysis, "_fetch", fake_fetch)
    await roster(db)
    caller, filed = await app_report(client)
    await client.post(
        f"{APP}/audio", headers=auth(caller), files={"audio": ("a.m4a", M4A, "audio/mp4")}
    )
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])

    [job] = await jobs(client, officer, rid)
    assert job["pipeline"] == "audio" and job["status"] == "failed"
    assert job["error"] == "Could not reach the recognition service." and job["attempts"] == 1
    failed = (await client.get(f"{OFFICER}/pipelines/failed", headers=officer)).json()
    assert [f["report_id"] for f in failed] == [rid]

    again = await client.post(
        f"{OFFICER}/reports/{rid}/pipelines/audio/{job['target']}", headers=officer
    )
    assert again.status_code == 202
    [job] = await jobs(client, officer, rid)
    assert job["status"] == "done" and job["attempts"] == 2 and job["error"] is None
    assert job["summary"] == "Scream 60% · fear 10% · “help”"
    assert (await client.get(f"{OFFICER}/pipelines/failed", headers=officer)).json() == []


async def test_rerun_refuses_unknown_targets_and_disabled_scoring(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await roster(db)
    caller, filed = await app_report(client)
    await client.post(
        f"{APP}/audio", headers=auth(caller), files={"audio": ("a.m4a", M4A, "audio/mp4")}
    )
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    [job] = await jobs(client, officer, rid)
    assert job["status"] == "not_run"  # scoring is off in tests
    url = f"{OFFICER}/reports/{rid}/pipelines/audio"
    assert (await client.post(f"{url}/nope.m4a", headers=officer)).status_code == 404
    off = await client.post(f"{url}/{job['target']}", headers=officer)
    assert off.status_code == 409 and "turned off" in off.json()["detail"]


async def test_officer_can_transcribe_an_uploaded_sign_video(client, db, tmp_path, monkeypatch):
    from app.api import transcription

    monkeypatch.setattr(settings, "upload_dir", tmp_path)

    async def fake_transcribe(path):
        assert path.read_bytes() == b"video"
        return {"transcript": "HELP THIEF", "words": [], "model": "fake"}

    monkeypatch.setattr(transcription, "transcribe_video", fake_transcribe)
    await roster(db)
    _, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    report = await db.scalar(select(Report).where(Report.public_id == rid))
    (tmp_path / "v.mp4").write_bytes(b"video")
    media = ReportMedia(
        report_id=report.id,
        uploaded_by="caller",
        media_type="video",
        storage_key="v.mp4",
        mime_type="video/mp4",
        size=5,
    )
    db.add(media)
    await db.commit()

    [job] = await jobs(client, officer, rid)
    assert job == {**job, "pipeline": "sign", "target": f"upload-{media.id}", "status": "not_run"}
    ran = await client.post(
        f"{OFFICER}/reports/{rid}/pipelines/sign/{job['target']}", headers=officer
    )
    assert ran.status_code == 202
    [job] = await jobs(client, officer, rid)
    assert job["status"] == "done" and job["summary"] == "HELP THIEF"


def test_a_run_left_running_too_long_counts_as_failed():
    started = datetime.now(UTC) - timedelta(hours=1)
    row = ReportHistory(
        event_metadata={"pipeline": "audio", "status": "running", "started_at": started.isoformat()}
    )
    assert run_status(row)["status"] == "failed"
    assert run_status(row, now=started + timedelta(minutes=1))["status"] == "running"

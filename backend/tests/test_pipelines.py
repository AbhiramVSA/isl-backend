"""Processing runs: failures are recorded with a reason, and officers can run them again."""

import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from conftest import auth
from sqlalchemy import event as sa_event
from sqlalchemy import select
from test_mobile_app import BASE as APP
from test_mobile_app import sign_in
from test_officer_tools import M4A, OFFICER, app_report, public_id
from test_roles import login, roster

from app.core.config import settings
from app.db import engine
from app.models import (
    AuditLog,
    DeviceToken,
    Priority,
    Report,
    ReportHistory,
    ReportLocation,
    ReportMedia,
    SystemSetting,
    User,
)
from app.services import audio_analysis, fcm, voice_settings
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


# --- dashboard ----------------------------------------------------------------

CALM = {"scream": 0.01, "fear": 0.1, "transcript": "all fine"}  # what an older service sends
DISTRESSED = {
    "scream": 0.7,
    "fear": 0.3,
    "distress_score": 0.82,
    "distress_level": "critical",
    "triggers": ["scream", "keyword:help"],
    "keywords": ["help"],
    "keyword_score": 0.6,
    "language": "en",
    "sounds": {"Screaming": 0.7, "Gasp": 0.2},
    "emotion": {"fearful": 0.3, "angry": 0.1},
    "transcript": "Help me",
    "seconds": 10.0,
    "voiced_seconds": 8.0,
    "speech_ratio": 0.8,
    "peak_db": -3.0,
    "avg_rms": 0.1,
    "windows": [{"start_s": 0, "end_s": 5, "scream": 0.7}],
    "models": {},
    "model_errors": {},
}


@pytest.fixture
async def scored(client, db, tmp_path, monkeypatch):
    """A report with three clips: calm, distressed, and one that failed. Returns its public id."""
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    monkeypatch.setattr(settings, "isl_recognition_url", "http://127.0.0.1:9")
    answers = [CALM, DISTRESSED, httpx.ConnectError("down")]

    async def fake_fetch(_key):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(audio_analysis, "_fetch", fake_fetch)
    await roster(db)
    caller, filed = await app_report(client)
    for _ in range(3):
        await client.post(
            f"{APP}/audio", headers=auth(caller), files={"audio": ("a.m4a", M4A, "audio/mp4")}
        )
    officer = auth(await login(client, "officer"))
    return await public_id(client, officer, filed["reference_code"])


def test_distress_flags_old_and_new_payloads():
    quiet = {"scream": False, "fear": False, "keywords": False, "composite": False}
    assert audio_analysis.distress({}) == quiet
    assert audio_analysis.distress({**CALM, "scream": None, "distress_level": "low"}) == quiet
    assert audio_analysis.distress({"keywords": ["help"]}) == {**quiet, "keywords": True}
    for composite in ({"distress_score": 0.55}, {"distress_level": "elevated"}):
        assert audio_analysis.distress(composite) == {**quiet, "composite": True}


async def test_distress_event_and_history_carry_the_details(client, db, scored, monkeypatch):
    row = await db.scalar(select(ReportHistory).where(ReportHistory.event == "AUDIO_DISTRESS"))
    expected = {
        "distress_level": "critical",
        "keywords": ["help"],
        "transcript": "Help me",
        "scream": 0.7,
        "fear": 0.3,
    }
    meta = row.event_metadata
    assert meta == {**meta, **expected, "distress_score": 0.82, "triggers": DISTRESSED["triggers"]}

    events = []

    async def office_event(_office, event):
        events.append(event)

    async def fake_fetch(_key):
        return DISTRESSED

    monkeypatch.setattr(audio_analysis, "_fetch", fake_fetch)
    monkeypatch.setattr(audio_analysis.realtime_hub, "office_event", office_event)
    await audio_analysis.analyze_audio(scored, meta["key"])
    assert [e for e in events if e["type"].startswith("report.")] == [
        {"type": "report.audio", "report_id": scored},
        {"type": "report.audio_distress", "report_id": scored, **expected},
    ]


async def test_overview(client, db, scored):
    report = await db.scalar(select(Report).where(Report.public_id == scored))
    old = datetime.now(UTC) - timedelta(hours=30)
    db.add_all(
        [
            # Cut off by a restart: still "running" in the database, but it will never finish.
            ReportHistory(
                report_id=report.id,
                actor_type="SYSTEM",
                event="PIPELINE_RUN",
                created_at=old,
                event_metadata={
                    "pipeline": "sign",
                    "target": "live-recording",
                    "status": "running",
                    "started_at": old.isoformat(),
                },
            ),
            ReportHistory(
                report_id=report.id,
                actor_type="SYSTEM",
                event="SIGN_TRANSCRIBED",
                event_metadata={"transcript": "HELP", "video": "upload-1"},
            ),
        ]
    )
    await db.commit()
    officer = auth(await login(client, "officer"))
    url = f"{OFFICER}/pipelines/overview"
    body = (await client.get(url, headers=officer)).json()
    totals = body["totals"]
    assert totals == {
        **totals,
        "total_runs": 4,
        "done": 2,
        "failed": 2,
        "running": 0,
        "success_rate": 50.0,
        "audio_clips": 3,
        "audio_analyzed": 2,
        "distress_alerts": 1,
        "sign_transcriptions": 1,
        "runs_24h": 3,
        "distress_24h": 1,
    }
    assert isinstance(totals["avg_ms"], int)
    audio, sign = body["by_pipeline"]["audio"], body["by_pipeline"]["sign"]
    assert (audio["total"], audio["done"], audio["failed"]) == (3, 2, 1)
    assert sign == {"total": 1, "done": 0, "failed": 1, "running": 0, "avg_ms": None}
    assert len(body["timeline"]) == 7
    for field, count in (("audio_runs", 3), ("sign_runs", 1), ("failed", 2)):
        assert sum(b[field] for b in body["timeline"]) == count
    assert sum(b["distress_alerts"] for b in body["timeline"]) == 1
    assert body["top_sounds"] == [{"label": "Screaming", "count": 1, "max_score": 0.7}]
    assert body["top_emotions"] == [{"label": "fearful", "count": 1, "max_score": 0.3}]
    assert body["top_keywords"] == [{"keyword": "help", "count": 1}]
    assert body["config"]["audio_distress_threshold"] == 0.55
    health = body["service_health"]
    assert health["reachable"] is False and health["audio_status"] == "unavailable"
    assert health["error"] == "Could not reach the recognition service."

    hourly = (await client.get(url, headers=officer, params={"days": 1})).json()["timeline"]
    assert len(hourly) == 24 and sum(b["sign_runs"] for b in hourly) == 0
    assert sum(b["audio_runs"] for b in hourly) == 3

    north = auth(await login(client, "north_officer"))
    other = (await client.get(url, headers=north)).json()
    assert other["totals"]["total_runs"] == other["totals"]["audio_clips"] == 0
    assert other["totals"]["success_rate"] == 100 and other["top_sounds"] == []


async def test_overview_reads_service_health(monkeypatch):
    from app.api import pipelines as api

    sounds = {"name": "ast", "loaded": True, "error": None}
    answers = {
        "/api/health": httpx.Response(200, json={"models": {"hwgat": {"loaded": True}}}),
        "/api/audio/health": httpx.Response(
            200,
            json={
                "status": "ready",
                "device": "cuda",
                "models": {"sounds": sounds},
                "last_inference_ms": 420,
            },
        ),
    }
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: answers[request.url.path])
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    assert (await api.service_health()).model_dump() == {
        "reachable": True,
        "audio_status": "ready",
        "device": "cuda",
        "models": {"sounds": sounds},
        "last_inference_ms": 420,
        "sign_model_loaded": True,
        "error": None,
    }
    # A service without the audio route answers it with its web page.
    answers["/api/audio/health"] = httpx.Response(200, text="<html></html>")
    health = await api.service_health()
    assert health.reachable and health.sign_model_loaded and health.audio_status == "unavailable"


async def test_jobs_filter_search_and_page(client, db, scored):
    officer = auth(await login(client, "officer"))

    async def find(headers=officer, **params):
        response = await client.get(f"{OFFICER}/pipelines/jobs", headers=headers, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    everything = await find()
    assert everything["total"] == 3
    assert [j["status"] for j in everything["items"]] == ["failed", "done", "done"]
    assert {j["report_id"] for j in everything["items"]} == {scored}
    assert [j["distress_level"] for j in everything["items"]] == [None, "critical", "none"]

    [failed] = (await find(status="failed"))["items"]
    assert failed["error"] == "Could not reach the recognition service."
    [loud] = (await find(distress_only=True))["items"]
    assert loud["distress_score"] == 0.82 and "Help me" in loud["summary"]
    assert (await find(q="help ME"))["total"] == 1
    assert (await find(q="could not reach"))["total"] == 1
    assert (await find(q=loud["reference_code"].lower()))["total"] == 3
    assert (await find(q="%"))["total"] == 0  # a literal, not a wildcard
    assert (await find(pipeline="sign"))["total"] == 0
    page = await find(limit=1, offset=1)
    assert page["total"] == 3 and page["items"] == [loud]
    assert (await find(auth(await login(client, "north_officer"))))["total"] == 0

    # Another attempt updates the job instead of adding one.
    await client.post(
        f"{OFFICER}/reports/{scored}/pipelines/audio/{failed['target']}", headers=officer
    )
    jobs_now = await find()
    assert jobs_now["total"] == 3 and jobs_now["items"][0]["attempts"] == 2


async def test_sign_job_shows_its_newest_transcript(client, db, scored):
    report = await db.scalar(select(Report).where(Report.public_id == scored))
    started = datetime.now(UTC).isoformat()
    run = {"pipeline": "sign", "target": "upload-1", "status": "done", "started_at": started}
    for event, meta in (
        ("PIPELINE_RUN", run),
        ("SIGN_TRANSCRIBED", {"transcript": "OLD", "video": "upload-1"}),
        ("SIGN_TRANSCRIBED", {"transcript": "THIEF", "video": "upload-1"}),
    ):
        db.add(
            ReportHistory(
                report_id=report.id, actor_type="SYSTEM", event=event, event_metadata=meta
            )
        )
        await db.commit()
    officer = auth(await login(client, "officer"))
    body = (
        await client.get(f"{OFFICER}/pipelines/jobs", headers=officer, params={"q": "thief"})
    ).json()
    assert body["total"] == 1
    assert (body["items"][0]["summary"], body["items"][0]["distress_level"]) == ("THIEF", None)


async def test_voice_alerts(client, scored):
    officer = auth(await login(client, "officer"))

    async def alerts(headers=officer, **params):
        response = await client.get(f"{OFFICER}/voice/alerts", headers=headers, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    [alert] = await alerts()
    for field in ("scream", "fear", "distress_score", "distress_level", "triggers", "keywords"):
        assert alert[field] == DISTRESSED[field]
    for field in ("language", "sounds", "emotion", "seconds", "speech_ratio", "peak_db", "windows"):
        assert alert[field] == DISTRESSED[field]
    assert alert["report_id"] == scored and alert["office_name"] == "Central"
    assert alert["transcript"] == "Help me" and alert["report_status"] == "NEW"
    played = await client.get(
        f"{OFFICER}/reports/{scored}/audio/{alert['history_id']}", headers=officer
    )
    assert played.status_code == 200 and played.content == M4A

    # The failed clip has no scores, so it is not in the feed.
    newest, calm = await alerts(distress_only=False)
    assert newest == alert and calm["distress_level"] == "none"
    assert calm["distress_score"] is None and calm["priority_escalated"] is False
    assert await alerts(level="critical") == [alert]
    assert await alerts(level="elevated") == []
    assert await alerts(distress_only=False, level="none") == [calm]
    assert await alerts(auth(await login(client, "north_officer"))) == []


async def test_voice_alert_says_which_clip_raised_the_priority(client, db, scored):
    officer = auth(await login(client, "officer"))
    row = await db.scalar(select(ReportHistory).where(ReportHistory.event == "AUDIO_DISTRESS"))
    for old, new, escalated in (("NORMAL", "HIGH", True), ("CRITICAL", "CRITICAL", False)):
        row.event_metadata = {**row.event_metadata, "old": old, "new": new}
        await db.commit()
        [alert] = (await client.get(f"{OFFICER}/voice/alerts", headers=officer)).json()
        assert alert["priority_escalated"] is escalated


async def test_voice_test_scores_without_saving(client, db, monkeypatch):
    sent = []
    answers = [DISTRESSED]

    async def fake_analyze(data, filename, content_type):
        sent.append((data, filename, content_type))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(audio_analysis, "analyze_audio_bytes", fake_analyze)
    await roster(db)
    officer = auth(await login(client, "officer"))

    async def test_clip(name="clip.wav", data=b"RIFF", headers=officer):
        return await client.post(
            f"{OFFICER}/voice/test", headers=headers, files={"file": (name, data)}
        )

    ok = await test_clip()
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["analysis"] == DISTRESSED and body["latency_ms"] >= 0
    assert body["distress"] == {"scream": True, "fear": False, "keywords": True, "composite": True}
    assert sent == [(b"RIFF", "test.wav", "audio/wav")]
    assert await db.scalar(select(ReportHistory)) is None

    assert (await test_clip("clip.exe")).status_code == 415
    assert (await test_clip(data=b"")).status_code == 422
    assert (await test_clip(data=b"0" * (10 * 1024 * 1024 + 1))).status_code == 413
    assert (await test_clip(headers={})).status_code == 401
    request = httpx.Request("POST", "http://isl")
    for error, code in (
        (httpx.ConnectError("down"), 503),
        (httpx.HTTPStatusError("", request=request, response=httpx.Response(400)), 422),
        (httpx.HTTPStatusError("", request=request, response=httpx.Response(503)), 502),
    ):
        answers.append(error)
        assert (await test_clip()).status_code == code


async def test_analyze_audio_bytes_posts_the_clip(monkeypatch):
    def answer(request):
        assert request.url.path == "/api/audio/analyze"
        assert b'filename="a.ogg"' in request.content and b"audio/ogg" in request.content
        return httpx.Response(200, json=CALM)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        audio_analysis.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    assert await audio_analysis.analyze_audio_bytes(b"x", "a.ogg", "audio/ogg") == CALM


# --- held clips ---------------------------------------------------------------


class Held:
    """A signed-in caller with no open report, and a fake service that answers `answers`."""

    def __init__(self, client, headers, folder):
        self.client, self.headers, self.folder = client, headers, folder
        self.answers: list = []
        self.events: list[tuple[int | None, dict]] = []
        self.during = None

    async def analyze(self, data, _filename, content_type):
        assert (data, content_type) == (M4A, "audio/mp4")
        assert engine.pool.checkedout() == self.idle  # waiting on the models pins no connection
        if self.during:
            self.during()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def upload(self, answer):
        self.answers.append(answer)
        self.idle = engine.pool.checkedout()
        sent = await self.client.post(
            f"{APP}/audio", headers=self.headers, files={"audio": ("a.m4a", M4A, "audio/mp4")}
        )
        assert sent.json() == {"status": "held"}

    def files(self):
        return sorted(path.name for path in self.folder.glob("*/*"))

    def heard(self, kind):
        return [(office, event) for office, event in self.events if event["type"] == kind]


@pytest.fixture
async def held(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "audio_analysis_enabled", True)
    await roster(db)
    caller = auth(await sign_in(client, identifier="+919876543210"))
    held = Held(client, caller, tmp_path / "audio" / "held")

    async def office_event(office_id, event):
        held.events.append((office_id, event))

    async def staff_event(event):
        held.events.append((None, event))

    monkeypatch.setattr(audio_analysis, "analyze_audio_bytes", held.analyze)
    monkeypatch.setattr(audio_analysis.realtime_hub, "office_event", office_event)
    monkeypatch.setattr(audio_analysis.realtime_hub, "staff_event", staff_event)
    return held


async def ambient(client, key="officer"):
    response = await client.get(
        f"{OFFICER}/voice/ambient-alerts", headers=auth(await login(client, key))
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_filing_reuses_the_scores_of_screened_clips(client, db, held):
    await held.upload(CALM)
    await held.upload(httpx.ConnectError("down"))
    await held.upload(DISTRESSED)
    names = held.files()
    assert len(names) == 5 and sum(n.endswith(".m4a.analysis.json") for n in names) == 2

    held.events.clear()
    held.idle = engine.pool.checkedout()
    held.answers.append(CALM)  # only the clip whose screening failed is scored again
    await app_report(client)
    assert held.answers == [] and held.files() == []

    report = await db.scalar(select(Report))
    rows = (await db.scalars(select(ReportHistory).order_by(ReportHistory.id))).all()
    clips = [r.event_metadata for r in rows if r.event == "AUDIO_ADDED"]
    assert len(clips) == 3 and all("run" not in clip["analysis"] for clip in clips)
    [loud] = [clip for clip in clips if any(clip["analysis"]["distress"].values())]
    assert loud["analysis"] == {
        **DISTRESSED,
        "distress": {"scream": True, "fear": False, "keywords": True, "composite": True},
    }
    [raised] = [r.event_metadata for r in rows if r.event == "AUDIO_DISTRESS"]
    assert raised["key"] == loud["key"] and raised["new"] == report.priority.value
    assert [event["type"] for _, event in held.events][:2] == [
        "report.created",
        "report.audio_distress",
    ]
    [(office, event)] = held.heard("report.audio_distress")
    assert office == report.office_id and event["report_id"] == report.public_id
    assert event["distress_level"] == "critical" and event["transcript"] == "Help me"

    # Every clip shows as one finished job, wherever it was scored.
    officer = auth(await login(client, "officer"))
    assert [j["status"] for j in await jobs(client, officer, report.public_id)] == ["done"] * 3
    page = (await client.get(f"{OFFICER}/pipelines/jobs", headers=officer)).json()
    assert page["total"] == 3 and all(j["ms"] is not None for j in page["items"])


async def test_an_unreadable_sidecar_does_not_stop_a_report(client, db, held):
    await held.upload(CALM)
    [path] = held.folder.glob("*/*.json")
    path.write_text("{")
    held.answers.append(DISTRESSED)
    await app_report(client)
    assert held.answers == []
    row = await db.scalar(select(ReportHistory).where(ReportHistory.event == "AUDIO_ADDED"))
    assert row.event_metadata["analysis"]["distress_level"] == "critical"


async def test_expired_held_clips_are_deleted(client, held):
    """Everyone's, on any upload or new report: a caller who never returns leaves nothing."""

    def age(minutes):
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).timestamp()
        for path in held.folder.glob("*/*"):
            os.utime(path, (at, at))

    gone = held.folder / "999"
    gone.mkdir(parents=True)
    for name in ("999-a.m4a", "999-a.m4a.analysis.json"):
        (gone / name).write_bytes(b"{}")
    age(11)
    await held.upload(CALM)
    names = held.files()
    assert len(names) == 2 and not any(name.startswith("999") for name in names)
    age(9)
    await held.upload(CALM)
    assert len(held.files()) == 4
    age(11)
    _, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    assert held.files() == [] and await jobs(client, officer, rid) == []


async def test_only_critical_clips_raise_an_ambient_alert(client, held):
    for answer in (
        CALM,
        {**DISTRESSED, "distress_level": "elevated"},
        {"scream": 0.9},  # an older service sends no level
        {**DISTRESSED, "model_errors": {"sounds": "x", "emotion": "x", "speech": "x"}},
    ):
        await held.upload(answer)
    assert await ambient(client) == [] and held.events == []

    await held.upload(DISTRESSED)
    [(office, event)] = held.heard("voice.ambient_distress")
    json.dumps(event)
    assert office is None  # no report yet, so every console
    [alert] = await ambient(client)
    details = {"distress_level": "critical", "scream": 0.7, "fear": 0.3, "keywords": ["help"]}
    expected = {**details, "transcript": "Help me", "last_report_id": None}
    assert alert == {**alert, **expected} and event == {**event, **expected}
    assert alert["key"] == event["key"] and alert["user_id"] == event["user_id"]
    assert await ambient(client, "north_officer") == [alert]
    assert (
        await client.get(f"{OFFICER}/voice/ambient-alerts", headers=held.headers)
    ).status_code == 403

    # Once a report claims the clip it is no longer unfiled.
    await app_report(client)
    assert await ambient(client) == []


async def test_ambient_alert_goes_to_the_callers_last_office(client, db, held):
    _, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    for step in ("acknowledge", "respond", "arrive", "resolve"):
        await client.post(f"{OFFICER}/reports/{rid}/{step}", headers=officer)
    await held.upload(DISTRESSED)
    report = await db.scalar(select(Report))
    [(office, _)] = held.heard("voice.ambient_distress")
    assert office == report.office_id
    [alert] = await ambient(client)
    assert alert["last_report_id"] == rid
    assert alert["last_reference_code"] == filed["reference_code"]
    assert await ambient(client, "admin") == [alert]
    assert await ambient(client, "north_officer") == []


async def test_ambient_alerts_are_bounded_and_expire(client, held):
    for _ in range(22):
        await held.upload(DISTRESSED)
    alerts = await ambient(client)
    assert len(alerts) == 20
    assert alerts == sorted(alerts, key=lambda a: a["detected_at"], reverse=True)
    for alert in list(audio_analysis._ambient_alerts)[:19]:
        alert["detected_at"] -= timedelta(minutes=61)
    assert await ambient(client) == alerts[:1]


async def test_a_clip_claimed_during_screening_is_left_to_the_report(client, held):
    held.during = lambda: [path.unlink() for path in held.folder.glob("*/*.m4a")]
    await held.upload(DISTRESSED)
    assert held.files() == [] and held.events == [] and await ambient(client) == []


async def test_held_clips_are_not_screened_when_scoring_is_off(client, held, monkeypatch):
    monkeypatch.setattr(settings, "audio_analysis_enabled", False)
    await held.upload(DISTRESSED)
    assert held.answers == [DISTRESSED] and len(held.files()) == 1


# --- acting on ambient alerts -------------------------------------------------

AMBIENT = f"{OFFICER}/voice/ambient-alerts"


@pytest.fixture
def pushes(monkeypatch):
    sent = []

    async def notify_user(user_id, title, body, data=None, **options):
        sent.append(("caller", user_id, data, options, f"{title} {body}"))

    async def notify_office_officers(office_id, title, body, data=None, **options):
        sent.append(("office", office_id, data, options))

    monkeypatch.setattr(fcm, "notify_user", notify_user)
    monkeypatch.setattr(fcm, "notify_office_officers", notify_office_officers)
    return sent


async def audits(db, action):
    return (await db.scalars(select(AuditLog).where(AuditLog.action == action))).all()


async def resolved_report(client):
    """The caller's earlier, closed report at the Central office. Returns its public id."""
    _, filed = await app_report(client)
    officer = auth(await login(client, "officer"))
    rid = await public_id(client, officer, filed["reference_code"])
    for step in ("acknowledge", "respond", "arrive", "resolve"):
        done = await client.post(f"{OFFICER}/reports/{rid}/{step}", headers=officer)
        assert done.status_code == 200, done.text
    return rid


async def test_ambient_alert_says_who_the_caller_is(client, db, held):
    await held.upload(DISTRESSED)
    [alert] = await ambient(client)
    caller = await db.scalar(select(User))
    assert alert["reporter_name"] == caller.name and alert["reporter_phone"] == "+919876543210"
    assert alert["safety_needs"] == [] and alert["has_audio"] is True

    caller.safety_profile = {"needs": ["blind", "deaf"]}
    await db.commit()
    for path in held.folder.glob("*/*.m4a"):
        path.unlink()
    [alert] = await ambient(client)
    assert alert["safety_needs"] == ["blind", "deaf"] and alert["has_audio"] is False


async def test_ambient_audio_plays_only_active_alerts_in_scope(client, db, held):
    await resolved_report(client)
    await held.upload(DISTRESSED)
    await held.upload(CALM)
    [alert] = await ambient(client)
    officer = auth(await login(client, "officer"))

    async def play(key, headers=officer):
        return await client.get(f"{AMBIENT}/{key}/audio", headers=headers)

    played = await play(alert["key"])
    assert played.status_code == 200 and played.content == M4A
    assert played.headers["content-type"] == "audio/mp4"
    [row] = await audits(db, "AUDIO_PLAYED")
    assert (row.target_type, row.target_id) == ("AMBIENT_ALERT", alert["key"])
    assert (await play(alert["key"], auth(await login(client, "auditor")))).status_code == 200

    assert (await play(alert["key"], auth(await login(client, "north_officer")))).status_code == 404
    assert (await play(alert["key"], held.headers)).status_code == 403
    assert (await play(alert["key"], {})).status_code == 401
    [calm] = [p.name for p in held.folder.glob("*/*.m4a") if p.name != alert["key"]]
    secret = held.folder.parent / "secret.m4a"
    secret.write_bytes(b"secret")
    for key in (
        calm,  # a real clip, but nobody was alerted about it
        f"{alert['key']}.analysis.json",
        f"{alert['key']}%0A",
        "..%2F..%2Fsecret.m4a",
        "%2E%2E%2F%2E%2E%2Fsecret.m4a",
        "..%5C..%5Csecret.m4a",
        f"..%2F{alert['user_id']}%2F{alert['key']}",
    ):
        assert (await play(key)).status_code == 404, key
    # Even an alert that somehow carried a path is refused by the name check.
    audio_analysis._ambient_alerts[-1]["key"] = "..\\secret.m4a"
    assert (await play("..%5Csecret.m4a")).status_code == 404

    audio_analysis._ambient_alerts[-1]["key"] = alert["key"]
    (held.folder / str(alert["user_id"]) / alert["key"]).unlink()
    assert (await play(alert["key"])).status_code == 404


async def test_dismissing_an_ambient_alert(client, db, held):
    await held.upload(DISTRESSED)
    [alert] = await ambient(client)
    url = f"{AMBIENT}/{alert['key']}/dismiss"
    assert (await client.post(url, headers=auth(await login(client, "auditor")))).status_code == 403
    held.events.clear()
    officer = auth(await login(client, "officer"))
    assert (await client.post(url, headers=officer)).status_code == 200
    assert held.events == [(None, {"type": "voice.ambient_updated"})]
    assert await ambient(client) == []
    [row] = await audits(db, "AMBIENT_ALERT_DISMISSED")
    assert row.target_id == alert["key"] and row.audit_metadata["user"] == alert["user_id"]
    assert await db.scalar(select(Report)) is None
    assert (await client.post(url, headers=officer)).status_code == 404
    assert len(await audits(db, "AMBIENT_ALERT_DISMISSED")) == 1

    # The clip is still there for a report filed soon, and its marker stays out of the scores.
    await app_report(client)
    clip = await db.scalar(select(ReportHistory).where(ReportHistory.event == "AUDIO_ADDED"))
    assert "dismissed" not in clip.event_metadata["analysis"]


async def test_opening_a_case_from_an_ambient_alert(client, db, held, pushes):
    last_id = await resolved_report(client)
    last = await db.scalar(select(Report).where(Report.public_id == last_id))
    db.add(ReportLocation(report_id=last.id, latitude=16.6, longitude=80.7))
    await db.commit()
    await held.upload(CALM)
    await held.upload({**DISTRESSED, "distress_score": 0.7})
    await held.upload(DISTRESSED)
    newest, older = await ambient(client)
    url = f"{AMBIENT}/{newest['key']}/open-report"
    for key, code in (("auditor", 403), ("north_officer", 404)):
        assert (await client.post(url, headers=auth(await login(client, key)))).status_code == code

    held.events.clear()
    pushes.clear()
    officer = auth(await login(client, "officer"))
    opened = await client.post(url, headers=officer)
    assert opened.status_code == 201, opened.text
    report = await db.scalar(select(Report).where(Report.public_id == opened.json()["report_id"]))
    assert opened.json() == {
        "report_id": report.public_id,
        "reference_code": report.reference_code,
    }
    assert report.priority == Priority.CRITICAL and report.status.value == "NEW"
    assert (report.user_id, report.office_id) == (last.user_id, last.office_id)
    assert (report.initial_latitude, report.initial_longitude) == (16.6, 80.7)
    assert (
        last.reference_code in report.location_label and "May have moved" in report.location_label
    )
    assert "Help me" in report.description

    # Both alerted clips moved with their scores; the calm one was never anyone's business.
    rows = (
        await db.scalars(
            select(ReportHistory)
            .where(ReportHistory.report_id == report.id)
            .order_by(ReportHistory.id)
        )
    ).all()
    assert rows[0].event == "REPORT_CREATED" and rows[0].event_metadata["opened_by"] == "officer"
    clips = {r.event_metadata["key"]: r.event_metadata for r in rows if r.event == "AUDIO_ADDED"}
    assert set(clips) == {newest["key"], older["key"]}
    assert clips[newest["key"]]["analysis"] == {
        **DISTRESSED,
        "distress": {"scream": True, "fear": False, "keywords": True, "composite": True},
    }
    [raised] = [r.event_metadata for r in rows if r.event == "AUDIO_DISTRESS"]
    assert raised["key"] == newest["key"] and raised["new"] == "CRITICAL"
    assert held.answers == []  # nothing was scored twice
    assert all((settings.upload_dir / "audio" / key).read_bytes() == M4A for key in clips)
    assert len(held.files()) == 2
    played = [r.id for r in rows if r.event == "AUDIO_ADDED"]
    clip = await client.get(
        f"{OFFICER}/reports/{report.public_id}/audio/{played[0]}", headers=officer
    )
    assert clip.content == M4A

    assert held.events == [
        (report.office_id, {"type": "report.created", "report_id": report.public_id}),
        (None, {"type": "voice.ambient_updated"}),
    ]
    [caller_push, office_push] = pushes
    assert caller_push[:2] == ("caller", report.user_id)
    assert caller_push[2]["report_id"] == f"rpt_{report.id}"
    # The caller may be hiding: silent channel, no sound, nothing on the lock screen about distress.
    assert caller_push[2]["type"] == "report_status"
    assert caller_push[2]["silent"] == "true"
    assert caller_push[3] == {"channel_id": fcm.SILENT_UPDATES, "high_priority": False}
    assert caller_push[4] == (
        "Equal update Help is being arranged. Open Equal when it is safe to check updates."
    )
    assert office_push[:2] == ("office", report.office_id)
    assert office_push[3]["duty"] == ("on_duty", "break")
    [row] = await audits(db, "AMBIENT_ALERT_OPENED_REPORT")
    assert row.target_id == report.public_id and row.audit_metadata["alert"] == newest["key"]

    # One case per caller, whichever alert is clicked next.
    assert await ambient(client) == []
    for alert in (newest, older):
        again = await client.post(f"{AMBIENT}/{alert['key']}/open-report", headers=officer)
        assert again.status_code == 404
    # The caller sees the case in the app.
    mine = (await client.get(f"{APP}/reports", headers=held.headers)).json()["reports"]
    assert report.reference_code in [item["reference_code"] for item in mine]


async def test_a_first_time_callers_case_goes_to_the_officers_office(client, db, held, pushes):
    """Also when the clip is gone: the case still says what was heard."""
    await held.upload(DISTRESSED)
    [alert] = await ambient(client)
    for path in held.folder.glob("*/*"):
        path.unlink()
    north = auth(await login(client, "north_officer"))
    opened = await client.post(f"{AMBIENT}/{alert['key']}/open-report", headers=north)
    assert opened.status_code == 201, opened.text
    report = await db.scalar(select(Report))
    assert (report.initial_latitude, report.initial_longitude) == (17.5, 80.0)
    assert report.location_label.startswith("Location unknown") and "North" in report.location_label
    rows = (await db.scalars(select(ReportHistory).order_by(ReportHistory.id))).all()
    assert [r.event for r in rows] == ["REPORT_CREATED", "AUDIO_DISTRESS"]
    assert rows[1].event_metadata["transcript"] == "Help me"


async def test_no_second_case_for_a_caller_with_an_open_report(client, db, held, pushes):
    await held.upload(DISTRESSED)
    [alert] = await ambient(client)
    stored = audio_analysis._ambient_alerts[-1]
    _, filed = await app_report(client)
    audio_analysis.restore_ambient([stored])
    refused = await client.post(
        f"{AMBIENT}/{alert['key']}/open-report", headers=auth(await login(client, "officer"))
    )
    assert refused.status_code == 409 and filed["reference_code"] in refused.json()["detail"]
    assert len(await ambient(client)) == 1  # not lost
    assert len((await db.scalars(select(Report))).all()) == 1


async def test_critical_held_clips_are_kept_for_an_hour(client, db, held):
    def age(minutes):
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).timestamp()
        for path in held.folder.glob("*/*"):
            os.utime(path, (at, at))

    await held.upload(DISTRESSED)
    await held.upload({**DISTRESSED, "distress_level": "elevated"})
    await held.upload(CALM)
    [alert] = await ambient(client)
    age(11)
    await held.upload(CALM)
    names = held.files()
    assert {alert["key"], f"{alert['key']}.analysis.json"} < set(names) and len(names) == 4
    age(59)
    await held.upload(CALM)
    assert alert["key"] in held.files() and len(held.files()) == 4
    age(61)
    await held.upload(CALM)
    assert alert["key"] not in held.files() and len(held.files()) == 2

    # A dismissed clip is no longer special.
    await held.upload(DISTRESSED)
    alert = (await ambient(client))[0]
    officer = auth(await login(client, "officer"))
    await client.post(f"{AMBIENT}/{alert['key']}/dismiss", headers=officer)
    assert alert["key"] in held.files()
    age(11)
    await held.upload(CALM)
    assert alert["key"] not in held.files()


# --- detection settings -------------------------------------------------------

CONFIG = f"{OFFICER}/voice/config"


async def test_voice_config_is_saved_and_applies_at_once(client, db, held):
    admin = auth(await login(client, "admin"))
    clip = {"scream": 0.3, "fear": 0.3, "distress_score": 0.3}
    assert audio_analysis.distress(clip)["scream"] is True

    saved = await client.patch(
        CONFIG, headers=admin, json={"audio_scream_threshold": 0.4, "audio_fear_threshold": 0.25}
    )
    assert saved.status_code == 200, saved.text
    expected = {
        "audio_analysis_enabled": True,
        "audio_scream_threshold": 0.4,
        "audio_fear_threshold": 0.25,
        "audio_distress_threshold": 0.55,
    }
    assert saved.json() == expected
    # Any officer can read what is in force.
    assert (await client.get(CONFIG)).status_code == 401
    read = await client.get(CONFIG, headers=auth(await login(client, "officer")))
    assert (read.status_code, read.json()) == (200, expected)
    flags = audio_analysis.distress(clip)
    assert flags == {"scream": False, "fear": True, "keywords": False, "composite": False}
    assert held.events == [(None, {"type": "pipeline.updated"})]
    [row] = await audits(db, "VOICE_CONFIG_UPDATED")
    assert row.audit_metadata == {
        "audio_scream_threshold": {"old": 0.2, "new": 0.4},
        "audio_fear_threshold": {"old": 0.5, "new": 0.25},
    }
    rows = (await db.scalars(select(SystemSetting))).all()
    assert {r.key: r.value for r in rows} == {
        "audio_scream_threshold": 0.4,
        "audio_fear_threshold": 0.25,
    }
    assert all(r.updated_by == row.actor_id and r.updated_at for r in rows)

    # Saving the same values again changes nothing.
    assert (await client.patch(CONFIG, headers=admin, json=expected)).json() == expected
    assert len(await audits(db, "VOICE_CONFIG_UPDATED")) == 1

    # A restart reads them back, and skips a value that makes no sense.
    db.add(SystemSetting(key="audio_distress_threshold", value="high"))
    await db.commit()
    voice_settings._overrides.clear()
    assert voice_settings.current().audio_scream_threshold == 0.2
    await voice_settings.load()
    assert voice_settings.current() == voice_settings.VoiceSettings(**expected)


async def test_turning_voice_analysis_off_stops_scoring(client, held):
    admin = auth(await login(client, "admin"))
    off = await client.patch(CONFIG, headers=admin, json={"audio_analysis_enabled": False})
    assert off.json()["audio_analysis_enabled"] is False
    await held.upload(DISTRESSED)
    assert held.answers == [DISTRESSED] and await ambient(client) == []
    held.answers.clear()
    await client.patch(CONFIG, headers=admin, json={"audio_analysis_enabled": True})
    await held.upload(DISTRESSED)
    assert len(await ambient(client)) == 1


async def test_voice_config_permissions_and_validation(client, db):
    await roster(db)
    for key in ("officer", "dispatcher", "office_admin", "auditor"):
        refused = await client.patch(
            CONFIG, headers=auth(await login(client, key)), json={"audio_fear_threshold": 0.3}
        )
        assert refused.status_code == 403, key
    admin = auth(await login(client, "admin"))
    for field in ("audio_scream_threshold", "audio_fear_threshold", "audio_distress_threshold"):
        for value in (0.04, 1, -1, "loud"):
            bad = await client.patch(CONFIG, headers=admin, json={field: value})
            assert bad.status_code == 422, (field, value)
        for value in (0.05, 0.99):
            good = await client.patch(CONFIG, headers=admin, json={field: value})
            assert good.json()[field] == value
    assert (await client.patch(CONFIG, headers=admin, json={"secret_key": "x"})).status_code == 422


def test_reading_thresholds_runs_no_query():
    queries = []

    def count(*args):
        queries.append(args[2])

    sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        audio_analysis.distress(DISTRESSED)
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert queries == []


async def test_voice_settings_fall_back_when_the_table_is_missing():
    async with engine.begin() as connection:
        await connection.run_sync(SystemSetting.__table__.drop)
    await voice_settings.load()
    assert voice_settings.current().audio_scream_threshold == 0.2


# --- system health ------------------------------------------------------------


async def test_system_health(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "recording_dir", tmp_path / "missing")
    monkeypatch.setattr(settings, "isl_recognition_url", "http://127.0.0.1:9")
    _, _, people = await roster(db)
    for token, active in (("a", True), ("b", True), ("c", False)):
        db.add(DeviceToken(account_id=people["officer"].account_id, token=token, active=active))
    await db.commit()
    url = f"{OFFICER}/system/health"
    assert (await client.get(url)).status_code == 401
    response = await client.get(url, headers=auth(await login(client, "officer")))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["database"]["ok"] is True and body["database"]["latency_ms"] >= 0
    assert body["recognition"]["reachable"] is False
    assert body["recognition"]["audio_status"] == "unavailable"
    assert body["push"] == {"configured": False, "project_id_set": False, "active_tokens_total": 2}
    uploads, recordings = body["storage"]["uploads"], body["storage"]["recordings"]
    assert uploads["writable"] is True and uploads["free_gb"] > 0
    assert recordings == {"writable": False, "free_gb": None}
    assert body["livekit"] == {"configured": True}
    assert list(tmp_path.iterdir()) == []  # the write check leaves nothing behind

    monkeypatch.setattr(settings, "environment", "production")  # still on the development keys
    body = (await client.get(url, headers=auth(await login(client, "officer")))).json()
    assert body["livekit"] == {"configured": False}


# --- migration ----------------------------------------------------------------


def test_system_settings_migration(tmp_path):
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
        return done.stdout

    def has_table():
        with sqlite3.connect(path) as connection:
            return bool(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'system_settings'"
                ).fetchone()
            )

    alembic("upgrade", "head")
    assert "0011_system_settings (head)" in alembic("current") and has_table()
    # What a database already in production does: create the table itself.
    alembic("downgrade", "0010_device_tokens")
    assert not has_table()
    alembic("upgrade", "head")
    assert has_table()
    alembic("check")

"""A saved audio or video file sent over the session routes becomes a lesson; from a video only the sound is kept."""
import subprocess
from datetime import datetime

import pytest

import audio
from conftest import new_session, wait_job

VIDEO = ["-f", "lavfi", "-i", "testsrc=duration=3:size=160x120:rate=5"]
TONE = ["-f", "lavfi", "-i", "sine=frequency=440:duration=3"]
STARTED_AT = 1700000000000  # what new_session sends


def make(path, *args):
    subprocess.run([audio.ffmpeg_exe(), "-nostdin", "-y", "-v", "error", *args, str(path)], check=True)
    return path


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("filemedia")
    return {
        "mov": make(d / "class.mov", *VIDEO, *TONE, "-c:v", "mpeg4", "-c:a", "aac", "-shortest"),
        "silent": make(d / "silent.mov", *VIDEO, "-c:v", "mpeg4"),
        "wav": make(d / "tone.wav", *TONE, "-c:a", "pcm_s16le"),
        "mkv_pcm": make(d / "pcm.mkv", *TONE, "-c:a", "pcm_s16le"),
        "text": (d / "notes.txt"),
    }


def put(client, sid, offset, data, seq=0):
    return client.put(f"/sessions/{sid}/chunks/{seq}", content=data, headers={"X-Offset": str(offset)})


def send_in_pieces(client, sid, data, pieces=3):
    step = len(data) // pieces + 1
    for n, offset in enumerate(range(0, len(data), step)):
        assert put(client, sid, offset, data[offset:offset + step], seq=n).status_code == 200


def files_in_recordings(client):
    return sorted(p.name for p in (client.env["data"] / "recordings").rglob("*") if p.is_file())


def part_name(client, sid):
    return client.app.state.store.get_session(sid)["part_path"]


def open_file_session(client, name, client_id="file-one"):
    return new_session(client, client_id, filename=name)["sid"]


@pytest.mark.parametrize("filename, expected", [
    ("talk.MOV", ".mov.part"), (None, ".webm.part"), ("noext", ".webm.part"), ("x.verylongext", ".webm.part"),
    ("../../etc/passwd", ".webm.part"), ("a.b$", ".webm.part"), (12, ".webm.part"), (["a.mov"], ".webm.part"),
])
def test_filename_sets_the_part_extension(client, filename, expected):
    fields = {} if filename is None else {"filename": filename}
    sid = new_session(client, "ext-case", **fields)["sid"]
    assert part_name(client, sid).endswith(expected)


def test_video_file_session_keeps_only_the_sound(client, media):
    data = media["mov"].read_bytes()
    sid = open_file_session(client, "class.mov")
    send_in_pieces(client, sid, data, pieces=4)
    out = client.post(f"/sessions/{sid}/finish", json={"total_bytes": len(data), "reason": "file"}).json()
    assert out["empty"] is False and out["job_id"]
    job = wait_job(client, out["job_id"])
    lesson = client.app.state.store.get_lesson(job["lesson_id"])
    assert lesson["audio_path"].endswith(".m4a")
    stored = client.env["data"] / lesson["audio_path"]
    assert stored.exists() and audio.duration_seconds(stored) > 1
    names = files_in_recordings(client)
    assert len(names) == 1 and names[0].endswith(".m4a")  # no .mov and no .part left behind
    head = (client.env["data"] / job["output"]).read_text(encoding="utf-8").split("\n---", 1)[0]
    assert "recorded: " + datetime.fromtimestamp(STARTED_AT / 1000).strftime("%Y-%m-%d %H:%M") in head


def test_video_without_sound_is_discarded(client, media):
    data = media["silent"].read_bytes()
    sid = open_file_session(client, "silent.mov")
    send_in_pieces(client, sid, data)
    r = client.post(f"/sessions/{sid}/finish", json={"total_bytes": len(data), "reason": "file"})
    out = r.json()
    assert r.status_code == 200 and out["empty"] is True and out["no_audio"] is True and out["job_id"] is None
    assert client.get("/jobs").json() == []
    assert files_in_recordings(client) == []
    assert client.app.state.store.get_session(sid)["finish_reason"] == "file"


def test_audio_file_keeps_its_own_extension(client, media):
    data = media["wav"].read_bytes()
    sid = open_file_session(client, "tone.wav")
    send_in_pieces(client, sid, data)
    out = client.post(f"/sessions/{sid}/finish", json={"total_bytes": len(data)}).json()
    job = wait_job(client, out["job_id"])
    names = files_in_recordings(client)
    assert len(names) == 1 and names[0].endswith(".wav")
    assert job["output"] and (client.env["data"] / job["output"]).exists()


def test_wrong_total_gives_409_and_the_rest_can_follow(client, media):
    data = media["wav"].read_bytes()
    sid = open_file_session(client, "tone.wav")
    half = len(data) // 2
    put(client, sid, 0, data[:half])
    r = client.post(f"/sessions/{sid}/finish", json={"total_bytes": len(data)})
    assert r.status_code == 409
    assert r.json() == {"job_id": None, "lesson_id": r.json()["lesson_id"], "empty": False, "incomplete": True,
                        "received_bytes": half}
    assert client.get(f"/sessions/{sid}").json()["state"] == "recording"
    put(client, sid, half, data[half:], seq=1)
    ok = client.post(f"/sessions/{sid}/finish", json={"total_bytes": len(data)})
    assert ok.status_code == 200 and ok.json()["job_id"]
    wait_job(client, ok.json()["job_id"])


def test_live_session_with_wrong_total_still_finishes(client, webm20):
    sid = new_session(client, "live-one")["sid"]
    put(client, sid, 0, webm20.read_bytes())
    r = client.post(f"/sessions/{sid}/finish", json={"total_bytes": 5})
    assert r.status_code == 200 and r.json()["job_id"]


def test_file_session_without_total_is_discarded(client, media):
    data = media["wav"].read_bytes()
    sid = open_file_session(client, "tone.wav")
    put(client, sid, 0, data)
    out = client.post(f"/sessions/{sid}/finish", json={}).json()
    assert out["empty"] is True and out["job_id"] is None and "incomplete" not in out
    assert client.get("/jobs").json() == []
    assert files_in_recordings(client) == []
    row = client.app.state.store.get_session(sid)
    assert row["state"] == "finished" and row["finish_reason"] == "incomplete file"


def test_sweeper_drops_a_stale_file_session_but_finishes_a_live_one(client, media, webm20):
    data = media["wav"].read_bytes()
    file_sid = open_file_session(client, "tone.wav")
    put(client, file_sid, 0, data)
    live_sid = new_session(client, "live-two")["sid"]
    put(client, live_sid, 0, webm20.read_bytes())
    pipe = client.app.state.pipe
    far = max(client.app.state.store.get_session(s)["stale_after"] for s in (file_sid, live_sid)) + 1
    assert pipe.sweep_stale(now=far) == 2
    assert client.app.state.store.get_session(file_sid)["state"] == "finished"
    jobs = client.get("/jobs").json()
    assert len(jobs) == 1 and jobs[0]["sid"] == live_sid
    wait_job(client, jobs[0]["id"])
    assert not any(n.endswith(".wav") for n in files_in_recordings(client))


def test_a_file_being_received_is_marked_and_never_stalled(client, media, webm20):
    import time
    file_sid = open_file_session(client, "tone.wav")
    put(client, file_sid, 0, media["wav"].read_bytes()[:100])
    live_sid = new_session(client, "live-three")["sid"]
    put(client, live_sid, 0, webm20.read_bytes()[:100])
    for sid in (file_sid, live_sid):  # no piece for two minutes
        client.app.state.store.update_session(sid, last_chunk_at=time.time() - 120)
    views = {j["sid"]: j for j in client.get("/jobs").json()}
    assert views[file_sid]["status"] == "recording" and views[file_sid]["file"] is True
    assert views[file_sid]["stalled"] is False  # no "Finish now" for half a file
    assert views[live_sid]["file"] is False and views[live_sid]["stalled"] is True


def test_a_given_up_file_session_answers_closed_to_the_same_client(client, media):
    data = media["wav"].read_bytes()
    sid = open_file_session(client, "tone.wav")
    put(client, sid, 0, data[:100])
    client.post(f"/sessions/{sid}/finish", json={})  # given up: discarded
    again = new_session(client, "file-one", filename="tone.wav")  # the same client id comes back
    assert again["sid"] == sid and again["state"] == "finished" and again["received_bytes"] == 0
    assert put(client, sid, 0, data).status_code == 409  # so the page must start a new upload, which file-upload.js does


def test_old_transcribe_route_with_a_video_and_a_webm(client, media, webm20):
    with open(media["mov"], "rb") as f:
        r = client.post("/transcribe", files={"audio": ("lesson.mov", f, "video/quicktime")},
                        data={"course": "Old Course", "lesson": "Video lesson"})
    assert r.status_code == 200
    wait_job(client, r.json()["job_id"])
    with open(webm20, "rb") as f:
        r = client.post("/transcribe", files={"audio": ("lesson.webm", f, "audio/webm")},
                        data={"course": "Old Course", "lesson": "Webm lesson"})
    wait_job(client, r.json()["job_id"])
    names = files_in_recordings(client)
    assert len(names) == 2 and sorted(n.rsplit(".", 1)[1] for n in names) == ["m4a", "webm"]


def test_extract_audio_copies_an_aac_track(media, tmp_path):
    dst = tmp_path / "out.m4a"
    assert audio.extract_audio(media["mov"], dst) is True
    assert abs(audio.duration_seconds(dst) - audio.duration_seconds(media["mov"])) < 0.5
    assert [p.name for p in tmp_path.iterdir()] == ["out.m4a"]


def test_extract_audio_re_encodes_a_track_it_cannot_copy(media, tmp_path):
    dst = tmp_path / "out.m4a"
    assert audio.extract_audio(media["mkv_pcm"], dst) is True
    assert audio.duration_seconds(dst) > 2
    assert audio.has_audio(dst) is True
    assert [p.name for p in tmp_path.iterdir()] == ["out.m4a"]


def test_extract_audio_without_a_sound_track_fails_cleanly(media, tmp_path):
    dst = tmp_path / "out.m4a"
    assert audio.extract_audio(media["silent"], dst) is False
    assert list(tmp_path.iterdir()) == []


def test_has_audio(media):
    media["text"].write_text("just some words, not media\n", encoding="utf-8")
    assert audio.has_audio(media["mov"]) is True
    assert audio.has_audio(media["silent"]) is False
    assert audio.has_audio(media["text"]) is None
    assert audio.has_audio(media["text"].with_name("missing.mov")) is None


def test_piece_over_the_limit_is_still_refused(client):
    sid = open_file_session(client, "big.mp4")
    r = put(client, sid, 0, b"x" * (8 * 1024 * 1024 + 1))
    assert r.status_code == 413
    assert client.get(f"/sessions/{sid}").json()["received_bytes"] == 0

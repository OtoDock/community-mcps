"""``listen``: a window of a file's sound, handed to the chat's model as sound.

The tool knows no engine, model or account. These tests run the server's own
dispatch against a stand-in for the platform's hooks over httpx (resolve-path
for one agent, and the listen hook answering as each test sets it), on clips
made here with ffmpeg. The rules: every refusal is one sentence and asks the
platform nothing; sound goes only on the hook's 200 with ``hear`` True itself
and 0 or more seconds left after its charge, audio block first; any other
answer sends no audio
block and no base64 anywhere, text and logs alike; the clip's 0 is the
window's start; the answer stays under its cap or is not made.
"""

import asyncio
import base64
import io
import json
import math
import os
import re
import subprocess
import tempfile
import time
import types
from pathlib import Path

import httpx
import numpy as np
import pytest
from mcp import types as mcp_types

from conftest import HAVE_FFMPEG

import analysis
import fftools
import server
import shared

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")

AGENT = "ag"
SESSION = "s1"
FORWARD = ("In your script hand it on with audio(r.content[0]) and read this text with "
           "text(r.content[r.content.length - 1].text); never print r itself.")
PERSON_CLIP = os.environ.get("VIDEO_TOOLS_TEST_PERSON_CLIP", "")
# A run of base64 this long anywhere but the audio block is a leak.
BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{1024,}")


def _ff(*args: str) -> None:
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, timeout=300)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """The clips, made once: they sit in the agent's workspace of each
    test's platform (a link would be refused, so each test copies by hard
    link)."""
    d = tmp_path_factory.mktemp("listen-media")
    # 90 s of a tone, a click at 5.000 s.
    _ff("-f", "lavfi", "-i",
        "aevalsrc='if(between(t\\,5\\,5.01)\\,0.9*sin(2*PI*1000*t)\\,0.2*sin(2*PI*330*t))':s=48000:d=90",
        "-ac", "2", str(d / "tone.wav"))
    # A video and its soundtrack, 8 s.
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=8", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=8", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt",
        "yuv420p", "-c:a", "aac", "-shortest", str(d / "talk.mp4"))
    # A picture with no sound.
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=3", "-c:v", "libx264",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(d / "silent.mp4"))
    # Sound that starts 2 s after the picture: a click at 1.000 s of the sound, 3.000 s of the file.
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=6", "-itsoffset", "2",
        "-f", "lavfi", "-i", "aevalsrc='if(between(t\\,1\\,1.01)\\,0.9*sin(2*PI*1000*t)\\,0)':s=48000:d=4",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(d / "late.mp4"))
    # Two sound streams, neither marked default: stereo 440 Hz first, then 6
    # channels of 880 Hz, which ffmpeg picks by itself (the most channels).
    _ff("-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-f", "lavfi", "-i",
        "sine=frequency=880:duration=5", "-map", "0:a", "-map", "1:a", "-ac:a:0", "2", "-ac:a:1", "6",
        "-disposition:a:0", "0", "-disposition:a:1", "0", "-default_mode", "passthrough", "-c:a", "aac",
        str(d / "two.mka"))
    # A picture and two sound streams, the second marked default: a dub.
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=5", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=5", "-f", "lavfi", "-i", "sine=frequency=880:duration=5",
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-disposition:a:0", "0", "-disposition:a:1", "default",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "dub.mp4"))
    # A recording with no stated length whose picture (6 s) stops before its sound (10 s).
    webm = subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                           "testsrc2=size=640x360:rate=25:duration=6", "-f", "lavfi", "-i",
                           "sine=frequency=500:duration=10", "-c:v", "libvpx", "-deadline", "realtime",
                           "-b:v", "300k", "-c:a", "libopus", "-f", "webm", "pipe:1"],
                          check=True, capture_output=True, timeout=300).stdout
    (d / "stopped.webm").write_bytes(webm)
    # Ten minutes of a tone: windows that start anywhere.
    _ff("-f", "lavfi", "-i", "sine=frequency=300:duration=600:sample_rate=8000", "-c:a", "flac",
        str(d / "long.flac"))
    # A click at 3.000 s of the sound, its timestamps 50 ms on from 2.000 s: a
    # gap shorter than ffmpeg's own 0.1 s, and a twin with no gap.
    click = "aevalsrc='if(between(t\\,3\\,3.01)\\,0.9*sin(2*PI*1000*t)\\,0)':s=48000:d=5"
    _ff("-f", "lavfi", "-i", click, "-af", "asetpts='if(gte(T\\,2)\\,PTS+0.05/TB\\,PTS)'",
        "-c:a", "flac", str(d / "gap.mka"))
    _ff("-f", "lavfi", "-i", click, "-c:a", "flac", str(d / "nogap.mka"))
    # A WebM written to a pipe: no length in its container, no index.
    webm = subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                           "sine=frequency=500:duration=7", "-c:a", "libopus", "-f", "webm", "pipe:1"],
                          check=True, capture_output=True, timeout=120).stdout
    (d / "streamed.webm").write_bytes(webm)
    # 120 s whose size per second changes (noise, then near silence), a click
    # at 100.000 s: a VBR MP3 with no seek table, and an ADTS AAC. Each states
    # a length its bitrate estimates.
    changing = ("aevalsrc='if(lt(t\\,60)\\,0.6*(random(0)-0.5)\\,if(between(t\\,100\\,100.01)"
                "\\,0.9*sin(2*PI*1000*t)\\,0.001*sin(2*PI*200*t)))':s=24000:d=120")
    _ff("-f", "lavfi", "-i", changing, "-c:a", "libmp3lame", "-q:a", "6", "-write_xing", "0", str(d / "vbr.mp3"))
    _ff("-f", "lavfi", "-i", changing, "-c:a", "aac", "-q:a", "1", "-f", "adts", str(d / "vbr.aac"))
    return d


@pytest.fixture(scope="module")
def big_video(tmp_path_factory):
    """60 s of a 4K picture (the person clip when one is named, else a test
    pattern) with sound, at 2 frames a second: frames of a 4K source cost
    the same at any rate."""
    d = tmp_path_factory.mktemp("listen-4k")
    source = (["-stream_loop", "-1", "-i", PERSON_CLIP] if PERSON_CLIP else
              ["-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=2"])
    _ff(*source, "-f", "lavfi", "-i", "anoisesrc=d=60:c=pink:a=0.3", "-t", "60", "-map", "0:v",
        "-map", "1:a", "-vf", "scale=3840:2160,fps=2", "-c:v", "libx264", "-preset", "ultrafast", "-g", "4",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "big.mp4"))
    return d / "big.mp4"


@pytest.fixture(scope="module")
def portrait_video(tmp_path_factory):
    """60 s of a 9:16 picture at 1080x1920 (the person clip cut to it when one
    is named, else a test pattern with grain) with sound, 2 frames a second."""
    d = tmp_path_factory.mktemp("listen-9x16")
    source, vf = ((["-stream_loop", "-1", "-i", PERSON_CLIP], "crop=608:1080,scale=1080:1920,fps=2")
                  if PERSON_CLIP else
                  (["-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=2"], "noise=alls=24:allf=t,fps=2"))
    _ff(*source, "-f", "lavfi", "-i", "anoisesrc=d=60:c=pink:a=0.3", "-t", "60", "-map", "0:v",
        "-map", "1:a", "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-g", "4",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "tall.mp4"))
    return d / "tall.mp4"


class _Platform:
    """The platform's hooks for one session of agent ``ag`` over httpx:
    ``/workspace/<x>`` resolves into its folder, and the listen hook answers
    with ``listen`` (a ``Response`` maker). ``asked`` holds each listen
    body and ``headers`` its Authorization."""

    def __init__(self, root: Path):
        self.root = root
        self.asked: list[dict] = []
        self.headers: list[str] = []
        self.listen = lambda body: httpx.Response(200, json={"hear": True, "seconds_left": 840,
                                                             "forward": FORWARD})

    def handle(self, request: httpx.Request) -> httpx.Response:
        hook = request.url.path.rsplit("/v1/hooks/", 1)[-1]
        body = json.loads(request.content or b"{}")
        if hook == "resolve-path":
            path = body["path"]
            if path.startswith("/workspace/"):
                return httpx.Response(200, json={"agents_relative": f"{AGENT}/workspace/{path[11:]}",
                                                 "agent": AGENT})
            return httpx.Response(403, json={"detail": "denied"})
        if hook == "listen":
            self.asked.append(body)
            self.headers.append(request.headers.get("authorization", ""))
            return self.listen(body)
        if hook == "listen-elsewhere":
            return httpx.Response(200, json={"hear": True, "seconds_left": 840, "forward": FORWARD})
        return httpx.Response(200, json={"ok": True})

    def client(self, *args, **kwargs):
        return httpx.AsyncClient(*args, transport=httpx.MockTransport(self.handle), **kwargs)


@pytest.fixture
def platform(monkeypatch, tmp_path, media):
    root = tmp_path / "agents"
    work = root / AGENT / "workspace"
    work.mkdir(parents=True)
    for f in media.iterdir():
        os.link(f, work / f.name)
    fake = _Platform(root)
    monkeypatch.setattr(shared, "MOUNT_AGENTS_DIR", str(root))
    monkeypatch.setenv("VIDEOTOOLS_WRITE_ROOT", str(root))
    monkeypatch.setattr(shared, "PROXY_URL", "http://platform.test")
    monkeypatch.setattr(shared, "httpx", types.SimpleNamespace(
        AsyncClient=fake.client, Timeout=httpx.Timeout, HTTPError=httpx.HTTPError))
    return fake


def _call(args: dict) -> list:
    """The server's dispatch of one listen call in the session."""
    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        return await server.call_tool("listen", args)
    answer = asyncio.run(main())
    return answer.content if isinstance(answer, mcp_types.CallToolResult) else answer


def _texts(answer: list) -> str:
    return "\n".join(b.text for b in answer if isinstance(b, mcp_types.TextContent))


def _no_sound_anywhere(answer: list, caplog) -> None:
    assert not [b for b in answer if isinstance(b, mcp_types.AudioContent)]
    assert not BASE64_RUN.search(_texts(answer))
    assert not BASE64_RUN.search(caplog.text)


def _decoded(mp3_b64: str, tmp_path: Path) -> tuple[np.ndarray, dict]:
    """The clip's samples at its own rate, mono, and what ffprobe says of it."""
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(base64.b64decode(mp3_b64))
    info = json.loads(subprocess.run(
        [fftools.FFPROBE, "-v", "error", "-show_streams", "-print_format", "json", str(clip)],
        check=True, capture_output=True, timeout=60).stdout)["streams"][0]
    raw = subprocess.run([fftools.FFMPEG, "-v", "error", "-i", str(clip), "-f", "f32le", "-"],
                         check=True, capture_output=True, timeout=60).stdout
    return np.frombuffer(raw, dtype=np.float32), info


def _onset(samples: np.ndarray, rate: int = analysis.LISTEN_RATE) -> float:
    return int(np.argmax(np.abs(samples) > 0.5)) / rate


# ── Refusals: one sentence, nothing asked ────────────────────────────────


@pytest.mark.parametrize(("args", "words"), [
    ({"path": "/elsewhere/tone.wav"}, "Cannot open"),
    ({"path": "/workspace/silent.mp4"}, "has no sound"),
    ({"path": "/workspace/tone.wav", "start": math.nan}, "start must be a number"),
    ({"path": "/workspace/tone.wav", "end": math.inf}, "end must be a number"),
    ({"path": "/workspace/tone.wav", "start": "1e999"}, "start must be a number"),
    ({"path": "/workspace/tone.wav", "end": 10 ** 400}, "end must be a number"),
    ({"path": "/workspace/tone.wav", "start": True}, "start must be a number"),
    ({"path": "/workspace/tone.wav", "start": -1}, "start must be a number"),
    ({"path": "/workspace/tone.wav", "start": 20, "end": 10}, "end must come after start"),
    ({"path": "/workspace/tone.wav", "start": 10, "end": 10}, "end must come after start"),
    ({"path": "/workspace/tone.wav", "start": 95}, "at or past the end of the sound"),
    ({"path": "/workspace/tone.wav", "start": 90}, "at or past the end of the sound"),
    ({"path": "/workspace/tone.wav", "start": 10, "end": 10.5}, "at least 1 s"),
    ({"path": "/workspace/tone.wav", "start": 89.5}, "at least 1 s"),
    ({"path": "/workspace/tone.wav", "start": 0, "end": 61}, "at most 60 s a call"),
    ({"path": "/workspace/tone.wav", "frames": 2}, "frames are pictures of a video"),
    ({"path": "/workspace/talk.mp4", "frames": 9}, "frames must be a whole number"),
    ({"path": "/workspace/talk.mp4", "frames": -1}, "frames must be a whole number"),
    ({"path": "/workspace/talk.mp4", "frames": True}, "frames must be a whole number"),
    ({"path": "/workspace/talk.mp4", "frames": 2.5}, "frames must be a whole number"),
])
def test_each_refusal_is_one_sentence_and_asks_nothing(platform, caplog, args, words):
    answer = _call(args)
    assert len(answer) == 1 and isinstance(answer[0], mcp_types.TextContent)
    text = answer[0].text
    assert text.startswith("Error:") and words in text and "\n" not in text
    assert text.rstrip(".").count(". ") == 0, text
    assert platform.asked == []
    _no_sound_anywhere(answer, caplog)


# ── The hook's answer: sound only on a clear yes ─────────────────────────


def _redirect(body):
    return httpx.Response(307, headers={"location": "http://platform.test/v1/hooks/listen-elsewhere"})


@pytest.mark.parametrize(("answer", "said"), [
    (lambda b: httpx.Response(200, json={"hear": False, "sentence": "This chat's model does not hear sound."}),
     "Nothing was sent: This chat's model does not hear sound. For the words"),
    (lambda b: httpx.Response(404, json={"detail": "Not Found"}), analysis.CANNOT_TELL),
    (lambda b: httpx.Response(405, json={"detail": "Method Not Allowed"}), analysis.CANNOT_TELL),
    (lambda b: httpx.Response(500, text="boom"), analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, text="<!doctype html><html>OtoDock</html>"), analysis.CANNOT_TELL),
    (_redirect, analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": "false", "seconds_left": 840, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": 1, "seconds_left": 840, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": True, "forward": FORWARD}), analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": True, "seconds_left": "840", "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": True, "seconds_left": -0.5, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": True, "seconds_left": True, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, content=b'{"hear": true, "seconds_left": NaN}'), analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, json={"hear": False, "sentence": "The request to hear the file was not read."}),
     "Nothing was sent: The request to hear the file was not read. For the words"),
    (lambda b: httpx.Response(200, json=[True]), analysis.CANNOT_TELL),
    (lambda b: (_ for _ in ()).throw(httpx.ReadTimeout("no answer")), analysis.CANNOT_TELL),
    # A yes body under any status but 200 is no yes.
    (lambda b: httpx.Response(503, json={"hear": True, "seconds_left": 840, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(401, json={"hear": True, "seconds_left": 840, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    # A whole number past a float's range, and a body nested past Python's depth.
    (lambda b: httpx.Response(200, json={"hear": True, "seconds_left": 10 ** 400, "forward": FORWARD}),
     analysis.CANNOT_TELL),
    (lambda b: httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000), analysis.CANNOT_TELL),
])
def test_only_a_clear_yes_sends_sound(platform, caplog, answer, said):
    platform.listen = answer
    got = _call({"path": "/workspace/tone.wav", "start": 2, "end": 12})
    assert len(platform.asked) == 1
    assert [type(b) for b in got] == [mcp_types.TextContent]
    assert said in got[0].text and not got[0].text.startswith("Error:"), got[0].text
    assert "Traceback" not in caplog.text and "Tool listen failed" not in caplog.text
    # No tool is named that the chat may lack, and no recogniser of its own is built.
    assert "a transcription tool if this chat has one" in got[0].text and "analyze_audio" in got[0].text
    assert "transcribe_audio_file" not in got[0].text
    assert "tell the person what could not be checked, and do not install or build" in got[0].text
    _no_sound_anywhere(got, caplog)


def _files(platform) -> set[str]:
    """Every name under the mount and the tool's state folder, and every
    name at the top of the temp folder, where the tool makes its own."""
    names = {f"mount/{p.relative_to(platform.root)}" for p in platform.root.rglob("*")}
    names |= {f"state/{p.relative_to(shared.STATE_DIR)}" for p in Path(shared.STATE_DIR).rglob("*")}
    return names | {f"temp/{n}" for n in os.listdir(tempfile.gettempdir())}


@pytest.mark.parametrize("hears", [True, False])
def test_a_call_with_frames_leaves_no_file(platform, hears):
    if not hears:
        platform.listen = lambda b: httpx.Response(200, json={"hear": False, "sentence": "No."})
    before = _files(platform)
    got = _call({"path": "/workspace/talk.mp4", "start": 1, "end": 7, "frames": 4})
    assert isinstance(got[0], mcp_types.AudioContent) is hears
    assert _files(platform) == before


def test_the_hook_is_asked_with_the_resolved_name_and_the_clips_seconds(platform):
    _call({"path": "/workspace/tone.wav", "start": 30.25, "end": 41})
    assert platform.asked == [{"session_id": SESSION, "path": f"{AGENT}/workspace/tone.wav",
                               "seconds": 10.75}]
    assert platform.headers == ["Bearer t"]


def test_a_yes_sends_the_audio_block_first(platform, caplog, tmp_path):
    got = _call({"path": "/workspace/tone.wav", "start": 3, "end": 13})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.TextContent]
    assert got[0].mimeType == "audio/mpeg"
    samples, info = _decoded(got[0].data, tmp_path)
    assert info["channels"] == 1 and int(info["sample_rate"]) == analysis.LISTEN_RATE
    assert abs(len(samples) / analysis.LISTEN_RATE - 10) <= 0.1
    # The click at 5.000 s of the file is 2.000 s into the clip.
    assert abs(_onset(samples) - 2.0) <= 0.05
    text = got[1].text
    assert text.startswith(f"Sent 0:03.0 to 0:13.0 of {AGENT}/workspace/tone.wav (10 s, mono) to this "
                           "chat's model as sound.")
    assert "until the chat is compacted" in text and "14 min of sound left in this chat." in text
    assert text.endswith("\n" + FORWARD)
    assert not BASE64_RUN.search(text) and not BASE64_RUN.search(caplog.text)


def test_the_last_seconds_the_chat_has_are_heard(platform):
    platform.listen = lambda b: httpx.Response(200, json={"hear": True, "seconds_left": 0, "forward": FORWARD})
    got = _call({"path": "/workspace/tone.wav", "start": 2, "end": 12})
    assert isinstance(got[0], mcp_types.AudioContent)
    assert "until the chat is compacted. 0 s of sound left in this chat." in got[-1].text


def test_a_full_minute_asks_for_60_seconds_at_most(platform, tmp_path):
    got = _call({"path": "/workspace/tone.wav", "start": 10})
    assert platform.asked[0]["seconds"] == 60
    samples, _ = _decoded(got[0].data, tmp_path)
    # The MP3 holds its codec's delay more than the window it is charged for.
    assert 60 < len(samples) / analysis.LISTEN_RATE <= 60.1


def test_the_window_defaults_to_a_minute_and_stops_at_the_sounds_end(platform):
    _call({"path": "/workspace/tone.wav", "start": 5})
    _call({"path": "/workspace/tone.wav", "start": 70})
    _call({"path": "/workspace/tone.wav", "start": 70, "end": 120})
    assert [a["seconds"] for a in platform.asked] == [60, 20, 20]


@pytest.mark.parametrize("start", [75.3, 121.11, 466.94])
def test_a_minute_from_any_start_is_heard(platform, start):
    for args in ({}, {"end": start + 60}):
        got = _call({"path": "/workspace/long.flac", "start": start, **args})
        assert got[-1].text.startswith("Sent "), got[-1].text
    assert [a["seconds"] for a in platform.asked] == [60, 60]


@pytest.mark.parametrize(("start", "end"), [(3.64, 4.64), (127.17, 128.17)])
def test_a_second_from_any_start_is_heard(platform, start, end):
    got = _call({"path": "/workspace/long.flac", "start": start, "end": end})
    assert got[-1].text.startswith("Sent ") and platform.asked[0]["seconds"] == 1


def test_frames_come_second_as_one_jpeg(platform, tmp_path):
    got = _call({"path": "/workspace/talk.mp4", "start": 1, "end": 7, "frames": 4})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.ImageContent,
                                      mcp_types.TextContent]
    assert got[1].mimeType == "image/jpeg"
    from PIL import Image
    picture = Image.open(io.BytesIO(base64.b64decode(got[1].data)))
    assert picture.format == "JPEG" and picture.width == 4 * 320
    assert "The picture holds 4 frames of the same window." in got[2].text


def test_one_frame_is_taken_too(platform):
    got = _call({"path": "/workspace/talk.mp4", "frames": 1})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.ImageContent,
                                      mcp_types.TextContent]


def test_frames_stay_inside_a_picture_that_states_no_length(platform):
    got = _call({"path": "/workspace/stopped.webm", "frames": 8})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.ImageContent,
                                      mcp_types.TextContent]
    assert platform.asked[0]["seconds"] == pytest.approx(10, abs=0.1)


def test_a_window_with_no_frame_is_one_sentence(platform, monkeypatch):
    real = analysis.run_ffmpeg

    async def no_frame(args, **kwargs):
        if "-filter_complex" in args:
            return b"", ""
        return await real(args, **kwargs)
    monkeypatch.setattr(analysis, "run_ffmpeg", no_frame)
    got = _call({"path": "/workspace/talk.mp4", "frames": 2})
    assert [b.text for b in got] == ["Error: the video gives no frame in this window"]
    assert platform.asked == []


def test_a_no_keeps_the_frames_and_drops_the_sound(platform, caplog):
    platform.listen = lambda b: httpx.Response(405)
    got = _call({"path": "/workspace/talk.mp4", "frames": 2})
    assert [type(b) for b in got] == [mcp_types.ImageContent, mcp_types.TextContent]
    assert got[1].text.startswith(f"2 frames of 0:00.0 to 0:08.0 of {AGENT}/workspace/talk.mp4.\n"
                                  "Nothing was sent: this OtoDock cannot tell")
    _no_sound_anywhere(got, caplog)


def test_the_hooks_lines_are_printed_as_given_plain_and_capped(platform, caplog):
    platform.listen = lambda b: httpx.Response(200, json={
        "hear": True, "seconds_left": 100, "forward": "line one\nline\x00two " + "y" * 900})
    text = _texts(_call({"path": "/workspace/tone.wav", "end": 5}))
    last = text.rsplit("\n", 1)[1]
    assert last.startswith("line one line two yyy") and len(last) == shared.LISTEN_WORDS_MAX
    platform.listen = lambda b: httpx.Response(200, json={"hear": False, "sentence": {"html": "<b>"}})
    got = _call({"path": "/workspace/tone.wav", "end": 5})
    assert analysis.CANNOT_TELL in got[0].text
    _no_sound_anywhere(got, caplog)


# ── The clip: which sound, where its 0 is ────────────────────────────────


def test_sound_that_starts_late_keeps_the_windows_zero(platform, tmp_path):
    got = _call({"path": "/workspace/late.mp4", "start": 0, "end": 6})
    samples, _ = _decoded(got[0].data, tmp_path)
    assert abs(len(samples) / analysis.LISTEN_RATE - 6) <= 0.1
    assert abs(_onset(samples) - 3.0) <= 0.05


def test_a_gap_shorter_than_a_tenth_is_filled(platform, tmp_path):
    onsets = []
    for name in ("nogap.mka", "gap.mka"):
        samples, _ = _decoded(_call({"path": f"/workspace/{name}", "start": 1, "end": 5})[0].data, tmp_path)
        onsets.append(_onset(samples))
    # The click after the gap plays 50 ms later than its twin's.
    assert abs(onsets[1] - onsets[0] - 0.05) <= 0.01, onsets


def test_the_probed_stream_is_the_one_heard_and_named(platform, tmp_path):
    got = _call({"path": "/workspace/two.mka", "end": 4})
    samples, _ = _decoded(got[0].data, tmp_path)
    spectrum = np.abs(np.fft.rfft(samples[: analysis.LISTEN_RATE]))
    assert abs(int(np.argmax(spectrum)) - 440) <= 3          # one second: a bin a hertz
    assert "sound stream 1 of 2, 2 channels" in got[-1].text


def test_the_stream_marked_default_is_the_one_heard(platform, tmp_path):
    got = _call({"path": "/workspace/dub.mp4", "end": 4})
    samples, _ = _decoded(got[0].data, tmp_path)
    spectrum = np.abs(np.fft.rfft(samples[: analysis.LISTEN_RATE]))
    assert abs(int(np.argmax(spectrum)) - 880) <= 3
    assert "sound stream 2 of 2, 1 channel)" in got[-1].text


def test_a_webm_with_no_length_is_heard(platform, tmp_path):
    info = asyncio.run(fftools.probe(str(platform.root / AGENT / "workspace" / "streamed.webm")))
    assert fftools.media_duration(info) == 0 and fftools.finite(info["streams"][0].get("duration")) is None
    got = _call({"path": "/workspace/streamed.webm"})
    samples, _ = _decoded(got[0].data, tmp_path)
    assert abs(len(samples) / analysis.LISTEN_RATE - 7) <= 0.1
    assert platform.asked[0]["seconds"] == pytest.approx(7, abs=0.05)


@pytest.mark.parametrize("name", ["vbr.mp3", "vbr.aac"])
def test_a_file_whose_length_is_estimated_is_heard_to_its_end(platform, tmp_path, name):
    source = platform.root / AGENT / "workspace" / name
    info = asyncio.run(fftools.probe(str(source)))
    assert fftools.media_duration(info) < 100       # the stated length falls short
    # Where the click sits in the file read whole: these kinds cannot carry
    # their encoder's own delay, so it is a few hundredths past 100 s.
    whole = subprocess.run([fftools.FFMPEG, "-v", "error", "-i", str(source), "-ac", "1", "-ar",
                            str(analysis.LISTEN_RATE), "-f", "f32le", "-"],
                           check=True, capture_output=True, timeout=60).stdout
    click = 90 + _onset(np.frombuffer(whole, dtype=np.float32)[90 * analysis.LISTEN_RATE:])
    got = _call({"path": f"/workspace/{name}", "start": 95, "end": 105})
    samples, _ = _decoded(got[0].data, tmp_path)
    assert abs(_onset(samples) - (click - 95)) <= 0.05
    _call({"path": f"/workspace/{name}", "start": 110})
    assert [a["seconds"] for a in platform.asked] == [10, pytest.approx(10, abs=0.1)]


def test_a_seek_past_the_end_that_answers_no_packet_reads_the_whole_stream(monkeypatch):
    calls = []

    async def probe_stub(path, *show):
        calls.append(show)
        if "-read_intervals" in show:
            return {"packets": []}
        return {"packets": [{"pts_time": "6.0", "duration_time": "0.02"},
                            {"pts_time": "6.98", "duration_time": "0.02"}]}
    monkeypatch.setattr(fftools, "_ffprobe", probe_stub)
    info = {"format": {"format_name": "matroska,webm"}, "streams": [{"index": 0}]}
    end = asyncio.run(fftools.stream_end("/agents/ag/workspace/a.webm", info, info["streams"][0]))
    assert end == pytest.approx(7.0)
    assert len(calls) == 2 and "-read_intervals" not in calls[1]


def test_a_videos_soundtrack_and_a_sound_file_each_go(platform):
    for name in ("talk.mp4", "tone.wav"):
        got = _call({"path": f"/workspace/{name}", "end": 5})
        assert isinstance(got[0], mcp_types.AudioContent), name
    assert [a["path"] for a in platform.asked] == [f"{AGENT}/workspace/talk.mp4", f"{AGENT}/workspace/tone.wav"]


# ── The answer's cap ─────────────────────────────────────────────────────


def _size(answer: list) -> int:
    return sum(len(b.data) if hasattr(b, "data") else len(b.text) for b in answer)


def test_a_minute_with_eight_frames_of_4k_stays_under_the_cap(platform, big_video):
    os.link(big_video, platform.root / AGENT / "workspace" / "big.mp4")
    got = _call({"path": "/workspace/big.mp4", "end": 60, "frames": 8})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.ImageContent,
                                      mcp_types.TextContent]
    assert _size(got) <= analysis.LISTEN_ANSWER_MAX_CHARS - 150_000, _size(got)


def test_a_failed_encode_asks_nothing(platform, monkeypatch):
    async def broken(*args, **kwargs):
        raise fftools.FFmpegError("ffmpeg failed (exit 1)")
    monkeypatch.setattr(analysis, "run_ffmpeg", broken)
    got = _call({"path": "/workspace/tone.wav", "end": 5})
    assert got[0].text.startswith("Error:") and platform.asked == []


def test_the_cap_counts_the_frames(platform, monkeypatch):
    got = _call({"path": "/workspace/talk.mp4", "frames": 8})
    audio, picture = len(got[0].data), len(got[1].data)
    # Room for the clip and its text, not for the picture too.
    monkeypatch.setattr(analysis, "LISTEN_ANSWER_MAX_CHARS", audio + picture // 2 + 4_000)
    assert isinstance(_call({"path": "/workspace/talk.mp4"})[0], mcp_types.AudioContent)
    assert _call({"path": "/workspace/talk.mp4", "frames": 8})[0].text == analysis.TOO_LARGE
    assert len(platform.asked) == 2


def _runs(monkeypatch) -> list[tuple[bool, bool]]:
    """``(frames, heavy)`` of each ffmpeg run the call starts."""
    seen: list[tuple[bool, bool]] = []
    real = analysis.run_ffmpeg

    async def recording(args, **kwargs):
        seen.append(("-filter_complex" in args, kwargs.get("heavy", True)))
        return await real(args, **kwargs)
    monkeypatch.setattr(analysis, "run_ffmpeg", recording)
    return seen


def test_only_frames_above_1080p_wait_at_the_gate(platform, monkeypatch, big_video):
    os.link(big_video, platform.root / AGENT / "workspace" / "big.mp4")
    seen = _runs(monkeypatch)
    _call({"path": "/workspace/talk.mp4", "end": 4, "frames": 2})
    _call({"path": "/workspace/big.mp4", "end": 4, "frames": 2})
    assert seen == [(False, False), (True, False), (False, False), (True, True)]


def test_a_portrait_minute_with_eight_frames_stays_under_the_cap(platform, portrait_video):
    from PIL import Image
    os.link(portrait_video, platform.root / AGENT / "workspace" / "tall.mp4")
    got = _call({"path": "/workspace/tall.mp4", "end": 60, "frames": 8})
    assert [type(b) for b in got] == [mcp_types.AudioContent, mcp_types.ImageContent,
                                      mcp_types.TextContent]
    # A 9:16 frame holds the area of a 320x180 one: 180 wide.
    assert Image.open(io.BytesIO(base64.b64decode(got[1].data))).width == 4 * 180
    assert _size(got) <= analysis.LISTEN_ANSWER_MAX_CHARS - 150_000, _size(got)


def test_the_cap_counts_the_widest_text(platform, monkeypatch):
    got = _call({"path": "/workspace/talk.mp4", "frames": 2})
    blocks = len(got[0].data) + len(got[1].data)
    # Room for the clip, the picture and this answer's own text, not the widest the hook may send.
    monkeypatch.setattr(analysis, "LISTEN_ANSWER_MAX_CHARS", blocks + len(got[2].text) + 100)
    assert _call({"path": "/workspace/talk.mp4", "frames": 2})[0].text == analysis.TOO_LARGE
    assert len(platform.asked) == 1


def test_an_answer_past_the_cap_is_never_made(platform, monkeypatch, caplog):
    monkeypatch.setattr(analysis, "LISTEN_BITRATE", "128k")   # 60 s is then 1.28 M characters
    got = _call({"path": "/workspace/tone.wav", "end": 60})
    assert [type(b) for b in got] == [mcp_types.TextContent]
    assert got[0].text == analysis.TOO_LARGE and platform.asked == []
    _no_sound_anywhere(got, caplog)


# ── Calls at once, and the hook's time ───────────────────────────────────


def test_parallel_calls_each_ask_with_their_own_seconds(platform):
    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        return await asyncio.gather(*(server.call_tool("listen", {"path": "/workspace/tone.wav",
                                                                  "start": 0, "end": end})
                                      for end in (2, 3, 4, 5)))
    answers = asyncio.run(main())
    assert all(isinstance(a[0], mcp_types.AudioContent) for a in answers)
    assert sorted(a["seconds"] for a in platform.asked) == [2, 3, 4, 5]


def test_the_hook_waits_ten_seconds_at_most(monkeypatch):
    assert shared.LISTEN_TIMEOUT_S == 10

    async def main():
        async def silent(reader, writer):
            await asyncio.sleep(5)
            writer.close()
        srv = await asyncio.start_server(silent, "127.0.0.1", 0)
        monkeypatch.setattr(shared, "PROXY_URL", f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
        monkeypatch.setattr(shared, "LISTEN_TIMEOUT_S", 0.3)
        shared.set_request_context(SESSION, "Bearer t")
        began = time.monotonic()
        try:
            return await shared._ask_listen(f"{AGENT}/workspace/tone.wav", 5), time.monotonic() - began
        finally:
            srv.close()
    hearing, took = asyncio.run(main())
    assert hearing == shared.Hearing(False) and took < 2


def test_an_unbound_call_asks_nothing(platform):
    async def main(session, auth):
        shared.set_request_context(session, auth)
        return await shared._ask_listen(f"{AGENT}/workspace/tone.wav", 5)
    assert asyncio.run(main("", "")) == shared.Hearing(False)
    assert asyncio.run(main(SESSION, "")) == shared.Hearing(False)
    assert platform.asked == []


def test_the_guide_hands_the_answer_on_in_no_engines_words():
    guide = (Path(server.__file__).parent / "skills" / "video-editing.md").read_text()
    listening = guide.split("## Listening", 1)[1].split("\n## ", 1)[0]
    assert "- **In a script**: hand the sound and the picture on as the answer's last\n  line says" in listening
    for word in ("Codex", "audio()", "image()", "text()"):
        assert word not in listening, word


def test_the_tool_is_listed_with_its_handler():
    tool = next(t for t in server.TOOLS if t.name == "listen")
    assert server.HANDLERS["listen"] == "analysis:handle_listen"
    assert tool.inputSchema["properties"]["frames"]["maximum"] == analysis.LISTEN_MAX_FRAMES
    assert "only when OtoDock says the model hears it" in tool.description
    assert "nothing is sent" in tool.description
    assert "a transcription tool, when this chat has one" in tool.description
    assert "transcribe_audio_file" not in tool.description
    rules = json.loads((Path(server.__file__).parent / "manifest.json").read_text())["permissions"]["rules"]
    assert "listen" not in {r["tool"] for r in rules}
    assert "listen" not in server.JOB_TOOLS

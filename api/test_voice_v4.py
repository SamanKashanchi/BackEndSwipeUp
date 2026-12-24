"""Expressive style (Eleven v4): emotion tag in front, no speed/previous/next text sent,
tag stripped from timings, speed applied by us with timings scaled."""
import base64
import shutil
import subprocess

import httpx
import pytest

import voice


def _fake_post(seen, audio=b"mp3"):
    def post(url, params=None, headers=None, json=None, timeout=None):
        seen.append(json)
        chars = list(json["text"])
        return httpx.Response(200, json={
            "audio_base64": base64.b64encode(audio).decode(),
            "alignment": {"characters": chars,
                          "character_start_times_seconds": [i * 0.1 for i in range(len(chars))],
                          "character_end_times_seconds": [i * 0.1 + 0.1 for i in range(len(chars))]},
        })
    return post


def test_expressive_tags_line_and_strips_tag(monkeypatch):
    seen = []
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr(voice.httpx, "post", _fake_post(seen))
    out = voice._elevenlabs_tts("v", "Hi there.", 1.0, previous_text="a", next_text="b",
                                model="eleven_v4", emotion="amused")
    assert seen[0]["text"] == "[playful] Hi there." and seen[0]["model_id"] == "eleven_v4"
    assert "speed" not in seen[0]["voice_settings"]
    assert "previous_text" not in seen[0] and "next_text" not in seen[0]
    assert "".join(out["alignment"]["characters"]) == "Hi there."
    assert out["duration"] == pytest.approx(1.9)


def test_standard_unchanged(monkeypatch):
    seen = []
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr(voice.httpx, "post", _fake_post(seen))
    out = voice._elevenlabs_tts("v", "Hi.", 1.1, previous_text="a", emotion="amused")
    assert seen[0]["text"] == "Hi." and seen[0]["voice_settings"]["speed"] == 1.1 and seen[0]["previous_text"] == "a"
    assert seen[0]["model_id"] == voice.MODEL and "".join(out["alignment"]["characters"]) == "Hi."


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_expressive_speed_done_by_us(monkeypatch, tmp_path):
    mp3 = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=2", "-f", "mp3", "pipe:1"],
                         capture_output=True, check=True).stdout
    seen = []
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr(voice.httpx, "post", _fake_post(seen, mp3))
    out = voice._elevenlabs_tts("v", "Hi there.", 1.2, model="eleven_v4", emotion="")
    assert seen[0]["text"] == "Hi there."
    assert out["duration"] == pytest.approx(0.9 / 1.2, abs=0.01)
    f = tmp_path / "out.mp3"
    f.write_bytes(out["audio"])
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                           capture_output=True).stdout
    assert float(probe) == pytest.approx(2 / 1.2, abs=0.1)

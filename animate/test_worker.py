"""animate job end to end with a scripted fake Claude, the REAL swipeup-api sandbox
routes (api/sandbox.py, in-process) with a fake bucket behind signed URLs, real
Postgres (LIBRARY_TEST_DSN, migrations 0038-0047) and real ffmpeg."""
import io
import json
import os
import shutil
import subprocess
import types
import zipfile
from pathlib import Path

import sys

import pytest

import worker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

DSN = os.getenv("LIBRARY_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN or not shutil.which("ffmpeg"), reason="needs LIBRARY_TEST_DSN and ffmpeg")


def test_words_from_alignment():
    text = "Hi there, you."
    al = {"characters": list(text), "character_start_times_seconds": [i * 0.1 for i in range(len(text))],
          "character_end_times_seconds": [i * 0.1 + 0.1 for i in range(len(text))]}
    w = worker.words_from_alignment(al, 2.0)
    assert [x[2] for x in w] == ["Hi", "there,", "you."] and w[0][0] == 2.0 and w[1][0] == 2.3


def sandbox_api(root: Path, monkeypatch):
    """swipeup-api's /sandbox routes + a fake bucket at /store/{path} (what signed URLs point to)."""
    import psycopg_pool
    from fastapi import FastAPI, Request, Response
    from starlette.testclient import TestClient
    import sandbox
    pool = psycopg_pool.ConnectionPool(conninfo=DSN, min_size=1, max_size=2, kwargs={"autocommit": False})
    monkeypatch.setattr(sandbox, "get_pool", lambda: pool)
    monkeypatch.setattr(sandbox, "SIGN", lambda p, m="GET", ct=None, mb=None: f"http://testserver/store/{p}")
    monkeypatch.setattr(sandbox, "PUT", lambda p, d, ct: ((root / p).parent.mkdir(parents=True, exist_ok=True), (root / p).write_bytes(d)))
    monkeypatch.setattr(sandbox, "EXISTS", lambda p: (root / p).exists())
    app = FastAPI()
    app.include_router(sandbox.router)

    @app.get("/store/{path:path}")
    def get_file(path: str):
        return Response((root / path).read_bytes())

    @app.put("/store/{path:path}")
    async def put_file(path: str, request: Request):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(await request.body())
        return {}
    tc = TestClient(app)
    monkeypatch.setattr(worker, "API_URL", "http://testserver")
    orig = worker.Api.__init__
    monkeypatch.setattr(worker.Api, "__init__", lambda self, token, base="http://testserver", transport=None:
                        (orig(self, token, base), setattr(self, "http", tc))[0])
    return pool


def new_ticket(conn, monkeypatch, uid="uid1"):
    import secrets
    import sandbox
    tok = secrets.token_urlsafe(8)
    conn.execute("INSERT INTO sandbox_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '5 minutes')",
                 (sandbox.token_hash(tok), uid))
    monkeypatch.setenv("SANDBOX_TOKEN", tok)
    return tok


def _block(**kw):
    o = types.SimpleNamespace(**kw)
    o.model_dump = lambda exclude_none=True: {k: v for k, v in kw.items()}
    return o


SCRIPT = [
    [("read_file", {"path": "/work/skill/SKILL.md"})],
    [("progress", {"note": "Rendering"}),
     ("bash", {"command": "env | grep -c DATABASE_URL; cat /proc/[0-9]*/environ 2>/dev/null | grep -ac DATABASE_URL; ffmpeg -v error -y -f lavfi -i color=c=orange:s=1080x1920:d=2 -i input/voice.wav "
                          "-c:v libx264 -pix_fmt yuv420p -c:a aac -shortest output/final.mp4 && ffmpeg -v error -y -ss 0.5 -i output/final.mp4 -frames:v 1 output/still.jpg; "
                          "python3 -c \"import json;print(len(json.load(open('input/words.json'))))\""})],
    [("view_image", {"path": "output/still.jpg"}), ("write_file", {"path": "r001.py", "content": "print('shots')"}),
     ("write_file", {"path": "skill/mystyle/r002.py", "content": "print('in skill')"})],
    [("done", {"summary": "made it"})],
]


def test_real_claude_client_builds():
    """The real SDK must accept our settings (an httpx.Timeout broke it in prod, 12-24)."""
    c = worker.claude_client(worker.Api("tok", "http://api.test"))
    assert str(c.base_url).startswith(worker.API_URL + "/sandbox") and c.api_key == "tok"


class FakeClient:
    def __init__(self, script=None):
        self.script = script or SCRIPT
        self.turn = 0; self.seen = []; self.system = []
        self.messages = types.SimpleNamespace(stream=self._stream)

    def _stream(self, **kw):
        self.seen.append(kw["messages"][-1]["content"]); self.system.append(kw["system"][0]["text"])
        calls = self.script[self.turn]; self.turn += 1
        content = [_block(type="tool_use", id=f"t{self.turn}_{i}", name=n, input=a) for i, (n, a) in enumerate(calls)]
        msg = types.SimpleNamespace(content=content, usage=types.SimpleNamespace(input_tokens=1000, output_tokens=500,
                                                                                 cache_creation_input_tokens=0, cache_read_input_tokens=0))
        class S:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def get_final_message(s): return msg
        return S()


def test_render_end_to_end(tmp_path, monkeypatch):
    root = tmp_path / "bucket"; work = tmp_path / "work"
    if os.geteuid() == 0:   # the agent's shell runs as uid 10001: let it reach /work under pytest's private tmp
        for d in [tmp_path, *tmp_path.parents][:4]:
            os.chmod(d, os.stat(d).st_mode | 0o711)
    monkeypatch.setattr(worker, "WORK", work)
    monkeypatch.setattr(worker, "LINGER_SECONDS", 0.5)
    root.mkdir()
    sandbox_api(root, monkeypatch)
    fake = FakeClient()
    monkeypatch.setattr(worker.anthropic, "Anthropic", lambda **kw: fake)
    # the skill zip + two voice lines with ElevenLabs-style alignment
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mystyle/SKILL.md", "---\nname: test\n---\nMake a video.")
        zf.writestr("mystyle/setup.sh", "echo setup-ran > $HOME/setup.txt")
    (root / "styles/acc1").mkdir(parents=True); (root / "styles/acc1/s.zip").write_bytes(buf.getvalue())
    texts = ["In 1916, a tree.", "It watched them."]
    (root / "voice").mkdir()
    for i, t in enumerate(texts):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:d=1.5", "-ar", "44100", str(root / f"voice/{i}.mp3")], check=True)
    import psycopg
    conn = psycopg.connect(DSN, autocommit=True)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sandbox_sessions")
        cur.execute("DELETE FROM projects")
        cur.execute("INSERT INTO projects (account_id, user_id, video_id, status) VALUES ('acc1','uid1','v1','visuals') RETURNING project_id")
        pid = cur.fetchone()[0]
        cur.execute("INSERT INTO scripts (project_id, beats, emotion, structure, length_sec) VALUES (%s, %s, 'x', 'x', 45)", (pid, json.dumps([{"label": "a", "text": t} for t in texts])))
        for i, t in enumerate(texts):
            al = {"characters": list(t), "character_start_times_seconds": [k * 0.05 for k in range(len(t))],
                  "character_end_times_seconds": [k * 0.05 + 0.05 for k in range(len(t))]}
            cur.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path, alignment)"
                        " VALUES (%s, %s, %s, 'calm_narrator', 1, 'm', %s, %s)", (pid, i, t, f"voice/{i}.mp3", json.dumps(al)))
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path) VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip') RETURNING render_id", (pid,))
        rid = cur.fetchone()[0]

    new_ticket(conn, monkeypatch)
    assert worker.main() == 0

    with conn.cursor() as cur:
        cur.execute("SELECT status, step, video_path, error, input_tokens, cost_usd FROM renders WHERE render_id = %s", (rid,))
        st, step, path, err, tin, cost = cur.fetchone()
        cur.execute("SELECT status FROM projects WHERE project_id = %s", (pid,))
        assert cur.fetchone()[0] == "exported"
    assert (st, step, err) == ("done", "Done", None)          # tokens/cost are counted by the Claude proxy (test_sandbox.py)
    assert (root / path).stat().st_size > 10000 and path == f"remixes/uid1/animate/{rid}.mp4"
    work_zip = zipfile.ZipFile(root / f"renders/{rid}/work.zip").namelist()
    assert "r001.py" in work_zip and "input/words.json" in work_zip
    words = json.loads((work / "input/words.json").read_text())
    assert words[0][2] == "in" and words[3][2] == "tree" and words[4][0] >= 1.5   # 2nd line shifted by the 1st line's length
    bash_out = fake.seen[2][-1]["content"]
    assert bash_out.startswith("0\n0") and "[exit 0]" in bash_out          # no DATABASE_URL in the shell env or via /proc
    assert fake.seen[3][0]["content"][0]["type"] == "image"                 # view_image sends the picture back

    # nothing queued → clean exit
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0


    # ── chat edit: restores r001.py, re-renders, keeps the parent's cuts ──
    with conn.cursor() as cur:
        cur.execute("UPDATE renders SET edit_segments = '[[0, 1], [2, 3]]' WHERE render_id = %s", (rid,))
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction, at_sec)"
                    " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', %s, 'make it blue', 1.6) RETURNING render_id", (pid, rid))
        eid = cur.fetchone()[0]
    edit = FakeClient([
        [("read_file", {"path": "r001.py"}), ("read_file", {"path": "skill/mystyle/r002.py"}),
         ("bash", {"command": "cat home/setup.txt; ffprobe -v error -show_entries format=duration -of csv=p=0 prev/final.mp4"})],
        [("done", {"summary": "too early"})],
        [("bash", {"command": "ffmpeg -v error -y -f lavfi -i color=c=blue:s=1080x1920:d=3 -i input/voice.wav "
                              "-c:v libx264 -pix_fmt yuv420p -c:a aac -shortest output/final.mp4"})],
        [("done", {"summary": "Made the background blue."})],
    ])
    monkeypatch.setattr(worker.anthropic, "Anthropic", lambda **kw: edit)
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0
    assert "print('shots')" in edit.seen[1][0]["content"]                         # parent's code is back in /work
    assert "in skill" in edit.seen[1][1]["content"]                               # ... also what it wrote inside the skill folder
    assert "setup-ran" in edit.seen[1][2]["content"] and "[exit 0]" in edit.seen[1][2]["content"]   # setup ran, previous video there
    assert "make it blue" in edit.system[0] and "It watched them" in edit.system[0]   # request + words at the playhead
    assert "does not exist yet" in edit.seen[2][0]["content"]                       # done refused before final.mp4
    with conn.cursor() as cur:
        cur.execute("SELECT status, reply, video_path, edited_path, edit_segments FROM renders WHERE render_id = %s", (eid,))
        st, reply, vpath, epath, segs = cur.fetchone()
    assert (st, reply, segs) == ("done", "Made the background blue.", [[0, 1], [2, 3]])
    assert vpath == f"remixes/uid1/animate/{eid}.mp4" and epath == f"remixes/uid1/animate/{eid}-edit.mp4"
    d = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(root / epath)],
                             capture_output=True, text=True).stdout)
    assert 1.8 < d < 2.3
    assert "r001.py" in zipfile.ZipFile(root / f"renders/{eid}/work.zip").namelist()

    # ── a request it can't do: failed with the reason, nothing uploaded ──
    with conn.cursor() as cur:
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction)"
                    " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', %s, 'change the second line to say hello') RETURNING render_id", (pid, eid))
        nid = cur.fetchone()[0]
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction)"
                    " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', %s, 'and another') RETURNING render_id", (pid, eid))
        nid2 = cur.fetchone()[0]
    runs = []
    def make(**kw):
        runs.append(FakeClient([[("cannot", {"reason": "That needs a new voiceover."})]])); return runs[-1]
    monkeypatch.setattr(worker.anthropic, "Anthropic", make)
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0
    no = runs[0]
    assert len(runs) == 2                                                           # the warm execution took the 2nd edit too
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM renders WHERE render_id = %s", (nid2,))
        assert cur.fetchone()[0] == "failed"
    assert '"make it blue" -> Made the background blue.' in no.system[0]            # earlier change in the history
    with conn.cursor() as cur:
        cur.execute("SELECT status, error, video_path FROM renders WHERE render_id = %s", (nid,))
        assert cur.fetchone() == ("failed", "That needs a new voiceover.", None)

    # ── script/voice redo: new voice in, old timings given, no cuts carried; a failed one puts the old script back ──
    snap = {"beats": [{"label": "a", "text": t} for t in texts], "hook_line": texts[0],
            "lines": [{"beat_index": i, "text": t, "voice_id": "calm_narrator", "speed": 1.0, "model": "m", "storage_path": f"voice/{i}.mp3",
                       "duration_sec": 1.5, "alignment": {"characters": list(t), "character_start_times_seconds": [k * 0.05 for k in range(len(t))],
                                                          "character_end_times_seconds": [k * 0.05 + 0.05 for k in range(len(t))]}}
                      for i, t in enumerate(texts)]}
    with conn.cursor() as cur:
        cur.execute("UPDATE renders SET inputs = %s WHERE render_id = %s", (json.dumps(snap), eid))
        cur.execute("UPDATE voiceover_lines SET text = 'It saw everything.' WHERE project_id = %s AND beat_index = 1", (pid,))
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction, kind, changes)"
                    " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', %s, 'Changed line 2', 'redo', %s) RETURNING render_id",
                    (pid, eid, json.dumps({"lines": [1], "voice": False, "old": {"1": "It watched them."}})))
        did = cur.fetchone()[0]
    redo = FakeClient([
        [("bash", {"command": "ls input_prev; cat skill/mystyle/r002.py; cat input/script.txt"})],
        [("bash", {"command": "ffmpeg -v error -y -f lavfi -i color=c=green:s=1080x1920:d=3 -i input/voice.wav "
                              "-c:v libx264 -pix_fmt yuv420p -c:a aac -shortest output/final.mp4"})],
        [("done", {"summary": "Re-timed the video and redrew line 2."})],
    ])
    monkeypatch.setattr(worker.anthropic, "Anthropic", lambda **kw: redo)
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0
    assert 'Line 2 was: "It watched them."' in redo.system[0] and "It saw everything." in redo.system[0]
    out = redo.seen[1][0]["content"]
    assert "words_display.json" in out and "in skill" in out
    with conn.cursor() as cur:
        cur.execute("SELECT status, reply, edited_path, edit_segments FROM renders WHERE render_id = %s", (did,))
        assert cur.fetchone() == ("done", "Re-timed the video and redrew line 2.", None, None)
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction, kind, changes)"
                    " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', %s, 'Changed line 2', 'redo', '{}') RETURNING render_id", (pid, eid))
    monkeypatch.setattr(worker.anthropic, "Anthropic", lambda **kw: FakeClient([[("cannot", {"reason": "No code."})]]))
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0
    with conn.cursor() as cur:
        cur.execute("SELECT text FROM voiceover_lines WHERE project_id = %s AND beat_index = 1", (pid,))
        assert cur.fetchone()[0] == "It watched them."                         # parent's voiceover is back


SHOT_CODE = """import sys
def s_a(ctx, t):
    return 1
def s_b(ctx, t):
    # the cake shot
    return 2
SHOTS = [(0.0, s_a), (1.0, s_b),
         (1.5, s_a)]
if __name__ == "__main__":
    print(sys.argv)
"""


def test_find_shot_and_splice(tmp_path, monkeypatch):
    work = tmp_path / "work"
    monkeypatch.setattr(worker, "WORK", work)
    (work / "skill/st").mkdir(parents=True)
    (work / "skill/st/r121.py").write_text(SHOT_CODE)            # an example that ships with the skill
    fresh = worker.skill_snapshot(work / "skill")
    assert worker.find_shot(fresh, 1.2) is None                  # no video code yet
    (work / "skill/st/r200.py").write_text(SHOT_CODE)            # the video's own code
    shot = worker.find_shot(fresh, 1.2)
    assert (shot["name"], shot["start"], shot["end"], shot["lines"]) == ("s_b", 1.0, 1.5, (4, 6))
    assert "the cake shot" in shot["source"] and "sys.argv" in shot["main"]
    assert worker.find_shot(fresh, 9)["end"] is None
    block = worker.shot_block(shot, 30)
    assert "frames 30 to 44" in block and "splice.sh THAT_FOLDER 30 44" in block
    # splice: 2 s red video, frames 30-44 replaced by blue
    (work / "prev").mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=108x192:r=30:d=2", "-f", "lavfi", "-i", "sine=d=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(work / "prev/final.mp4")], check=True)
    fr = work / "fr"; fr.mkdir()
    for i in range(30, 45):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=108x192", "-frames:v", "1", str(fr / f"{i:05d}.jpg")], check=True)
    script = (work / "splice.sh"); script.write_text(worker.SPLICE_SH.replace("/work/", f"{work}/"))
    out = subprocess.run(["sh", str(script), str(fr), "30", "44"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(work / "output/final.mp4")],
                               capture_output=True, text=True).stdout)
    assert 1.9 < dur < 2.15
    from PIL import Image
    for t, blue in ((0.5, False), (1.2, True), (1.8, False)):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(work / "output/final.mp4"), "-frames:v", "1", str(tmp_path / "s.png")], check=True)
        r, g, b = Image.open(tmp_path / "s.png").convert("RGB").getpixel((50, 90))
        assert (b > r) == blue, (t, r, g, b)
    assert worker.video_fps(work / "prev/final.mp4") == 30


def test_progress_storyboard(tmp_path, monkeypatch):
    """Shots appear once the code has a shot list; each shot gets a still when its frames exist."""
    import time as _t
    monkeypatch.setattr(worker, "WORK", tmp_path)
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "words_display.json").write_text(json.dumps(
        [[0.0, 0.4, "You're"], [0.4, 0.8, "the"], [0.8, 1.2, "friend."], [1.3, 1.7, "Four"], [1.7, 2.2, "chats."]]))
    (tmp_path / "input" / "beats.json").write_text(json.dumps([{"label": "Hook", "text": "You're the friend."},
                                                                {"label": "Setup", "text": "Four chats."}]))
    sent = {}
    p = worker.Progress("rid1", "uid1", {"duration": 2.5}, every=999, fps=10, upload=lambda path, data, ct: sent.__setitem__(path, data))
    p.t0 = _t.time() - 1
    p.tick()
    assert json.loads(sent["remixes/uid1/animate/live/rid1/progress.json"])["phase"] == "setup"
    p.phase = "planning"
    skill = tmp_path / "skill" / "mystyle"
    skill.mkdir(parents=True)
    (skill / "r124.py").write_text("SHOTS = [\n    (0.0, s_friend),\n    (1.3, s_group_chats),\n]\n")
    p.tick()
    st = json.loads(sent["remixes/uid1/animate/live/rid1/progress.json"])
    assert st["phase"] == "drawing" and [x["name"] for x in st["shots"]] == ["friend", "group chats"]
    assert st["shots"][0]["said"] == "You're the friend." and st["shots"][1]["line"] == 1
    frames = tmp_path / "frames"
    frames.mkdir()
    for k in range(0, 6):   # first shot's frames only
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=108x192:d=0.1", "-frames:v", "1",
                        str(frames / f"{k:05d}.jpg")], check=True)
    p.tick()
    st = json.loads(sent["remixes/uid1/animate/live/rid1/progress.json"])
    assert st["shots"][0]["still"] and not st["shots"][1]["still"] and st["frames"]["done"] == 6
    assert "remixes/uid1/animate/live/rid1/000.jpg" in sent


def test_new_pieces_go_back_into_style(tmp_path, monkeypatch):
    """A piece the agent adds to the style's library is saved into the style (every channel of this
    user on that zip), without this video's own film files; edits and other users don't change."""
    import animate
    root = tmp_path / "bucket"; work = tmp_path / "work"
    if os.geteuid() == 0:
        for d in [tmp_path, *tmp_path.parents][:4]:
            os.chmod(d, os.stat(d).st_mode | 0o711)
    monkeypatch.setattr(worker, "WORK", work)
    monkeypatch.setattr(worker, "LINGER_SECONDS", 0.5)
    root.mkdir()
    sandbox_api(root, monkeypatch)
    monkeypatch.setattr(animate, "GET", lambda p: (root / p).read_bytes())
    monkeypatch.setattr(animate, "PUT", lambda p, d: ((root / p).parent.mkdir(parents=True, exist_ok=True), (root / p).write_bytes(d)))
    monkeypatch.setattr(animate, "DELETE", lambda p: (root / p).unlink(missing_ok=True))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mystyle/SKILL.md", "---\nname: test\n---\nMake a video.")
        zf.writestr("mystyle/kit/things.js", "export const THINGS = {cat: 1};\n")
    (root / "styles/acc1").mkdir(parents=True); (root / "styles/acc1/s.zip").write_bytes(buf.getvalue())
    (root / "voice").mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:d=1.5", "-ar", "44100", str(root / "voice/0.mp3")], check=True)
    import psycopg
    conn = psycopg.connect(DSN, autocommit=True)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sandbox_sessions"); cur.execute("DELETE FROM projects"); cur.execute("DELETE FROM animation_styles")
        for acc, uid in (("acc1", "uid1"), ("acc3", "uid1"), ("acc2", "uid2")):
            cur.execute("INSERT INTO animation_styles (account_id, user_id, name, storage_path, file_count, size_bytes)"
                        " VALUES (%s, %s, 'test', 'styles/acc1/s.zip', 2, 10)", (acc, uid))
        cur.execute("INSERT INTO projects (account_id, user_id, video_id, status) VALUES ('acc1','uid1','v1','visuals') RETURNING project_id")
        pid = cur.fetchone()[0]
        cur.execute("INSERT INTO scripts (project_id, beats, emotion, structure, length_sec) VALUES (%s, %s, 'x', 'x', 45)",
                    (pid, json.dumps([{"label": "a", "text": "A goat."}])))
        cur.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path)"
                    " VALUES (%s, 0, 'A goat.', 'calm_narrator', 1, 'm', 'voice/0.mp3')", (pid,))
        cur.execute("INSERT INTO renders (project_id, account_id, user_id, style_path) VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip') RETURNING render_id", (pid,))
        rid = cur.fetchone()[0]
    lib = {"added": [{"name": "goat", "what": "a goat; things.goat"}], "files": ["kit/things.js", "films/x/film.js", "../../etc/passwd"]}
    fake = FakeClient([
        [("write_file", {"path": "skill/mystyle/kit/things.js", "content": "export const THINGS = {cat: 1, goat: 2};\n"}),
         ("write_file", {"path": "skill/mystyle/films/x/film.js", "content": "goat()"}),
         ("write_file", {"path": "output/library.json", "content": json.dumps(lib)}),
         ("bash", {"command": "ffmpeg -v error -y -f lavfi -i color=c=orange:s=1080x1920:d=2 -i input/voice.wav "
                              "-c:v libx264 -pix_fmt yuv420p -c:a aac -shortest output/final.mp4"})],
        [("done", {"summary": "made it"})],
    ])
    monkeypatch.setattr(worker.anthropic, "Anthropic", lambda **kw: fake)
    new_ticket(conn, monkeypatch)
    assert worker.main() == 0
    assert "NEW THINGS FOR THE STYLE" in fake.system[0] and "Make a video." in fake.system[0]   # SKILL.md preloaded
    with conn.cursor() as cur:
        cur.execute("SELECT status, steps FROM renders WHERE render_id = %s", (rid,))
        st, steps = cur.fetchone()
        assert st == "done"
    assert len(steps) == 2 and steps[0]["tools"][0].startswith("write_file skill/mystyle/kit/things.js") and steps[0]["cost"] > 0
    with conn.cursor() as cur:
        cur.execute("SELECT account_id, storage_path FROM animation_styles ORDER BY account_id")
        paths = dict(cur.fetchall())
    assert paths["acc2"] == "styles/acc1/s.zip"                                  # someone else's row: untouched
    assert paths["acc1"] == paths["acc3"] != "styles/acc1/s.zip"                 # both of uid1's channels moved on
    z = zipfile.ZipFile(root / paths["acc1"])
    assert z.read("mystyle/kit/things.js").decode().count("goat") == 1
    assert "mystyle/SKILL.md" in z.namelist() and not any("films" in n for n in z.namelist())
    assert (root / "styles/acc1/s.zip").exists()                                  # old zip kept for past renders


def test_prune_history_cuts_old_outputs_only():
    big = "x" * 30_000
    msgs = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
    for i in range(4):
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"a{i}", "name": "write_file",
                                                        "input": {"path": f"f{i}", "content": big}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"a{i}", "content": big}]})
    assert worker.prune_history(msgs[:5]) == 0                       # too little old text: leave the cache alone
    cut = worker.prune_history(msgs)
    assert cut > 100_000
    assert len(msgs[1]["content"][0]["input"]["content"]) < 400 and "removed to save space" in msgs[2]["content"][0]["content"]
    assert msgs[-1]["content"][0]["content"] == big and msgs[-2]["content"][0]["input"]["content"] == big   # recent stays whole
    assert worker.prune_history(msgs) == 0                           # already pruned
    assert "pruned" not in json.dumps(worker._api_messages(msgs))

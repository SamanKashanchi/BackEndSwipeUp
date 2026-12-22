"""animate — Cloud Run Job that turns a Studio project into an MP4 with the channel's own animation skill.

One execution = one render. swipeup-api (api/animate.py) inserts a queued row in
`renders` and starts this job; the job claims the oldest queued row
(FOR UPDATE SKIP LOCKED), so parallel executions never take the same render.

Steps:
 1. Download the channel's skill zip (renders.style_path) → /work/skill
 2. Build the inputs from Studio: script.txt, voice.wav (all voiceover lines
    joined) and words.json ([start, end, word] from ElevenLabs timings) → /work/input
 3. Run Claude as an agent with bash / file / image tools inside this container.
    It reads SKILL.md and follows it, exactly like the creator does on their own
    computer, and writes /work/output/final.mp4.
 4. Upload the MP4 (remixes/{uid}/animate/{render_id}.mp4, same public-read
    rule as Remixer exports), keep the work files (renders/{render_id}/work.zip,
    private), mark the render done and the project exported.

The agent's shell runs WITHOUT this job's env and as an unprivileged user (uid 10001),
so it can't read DATABASE_URL / the API key from /proc either. NOT a full sandbox:
it still has network (incl. the metadata server). Who may run skills is limited by
animate_access (migration 0041) until the job gets its own locked-down sandbox.

Env: DATABASE_URL, ANTHROPIC_API_KEY (required); ANIMATE_MODEL (default claude-opus-5-5),
VOICE_BUCKET, ANIMATE_MAX_MINUTES (default 50), ANIMATE_MAX_TURNS (default 160),
ANIMATE_PRICE_IN / ANIMATE_PRICE_OUT ($ per million tokens, for the cost estimate only).
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path

import anthropic
import psycopg

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("animate")

BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")
MODEL = os.getenv("ANIMATE_MODEL", "claude-opus-5-5")
MAX_MINUTES = float(os.getenv("ANIMATE_MAX_MINUTES", "50"))
MAX_TURNS = int(os.getenv("ANIMATE_MAX_TURNS", "160"))
PRICE_IN = float(os.getenv("ANIMATE_PRICE_IN", "5"))
PRICE_OUT = float(os.getenv("ANIMATE_PRICE_OUT", "25"))
WORK = Path(os.getenv("ANIMATE_WORK", "/work"))


# ── storage ──────────────────────────────────────────────────────────────────

def _bucket():
    from google.cloud import storage
    return storage.Client().bucket(BUCKET)


# ── db ───────────────────────────────────────────────────────────────────────

def db():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None)


def claim(conn):
    with conn.cursor() as cur:
        # a render left 'running' by a crashed execution is failed after 75 min
        cur.execute("UPDATE renders SET status = 'failed', error = 'timed out', finished_at = NOW()"
                    " WHERE status = 'running' AND started_at < NOW() - INTERVAL '75 minutes'")
        cur.execute(
            "UPDATE renders SET status = 'running', started_at = NOW(), step = 'Starting', model = %s"
            " WHERE render_id = (SELECT render_id FROM renders WHERE status = 'queued' ORDER BY created_at"
            "                    FOR UPDATE SKIP LOCKED LIMIT 1)"
            " RETURNING render_id, project_id, account_id, user_id, style_path",
            (MODEL,),
        )
        return cur.fetchone()


def set_step(conn, rid, step: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET step = %s WHERE render_id = %s", (step[:200], rid))
    except Exception as exc:  # progress is best effort
        log.warning("step update failed: %s", exc)


def set_usage(conn, rid, usage: dict) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE renders SET input_tokens = %s, output_tokens = %s, cost_usd = %s WHERE render_id = %s",
                    (usage["in"], usage["out"], round(usage["cost"], 3), rid))


# ── inputs ───────────────────────────────────────────────────────────────────

def safe_extract(data: bytes, dest: Path) -> Path:
    """Unzip the skill; returns the folder that holds SKILL.md."""
    zf = zipfile.ZipFile(io.BytesIO(data))
    for i in zf.infolist():
        n = i.filename
        if n.startswith("__MACOSX/") or n.startswith("/") or ".." in n.split("/"):
            continue
        target = dest / n
        if i.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(i) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
    found = sorted(dest.rglob("SKILL.md"), key=lambda p: len(p.parts))
    if not found:
        raise RuntimeError("no SKILL.md in the skill zip")
    return found[0].parent


def _duration(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def words_from_alignment(align: dict, offset: float) -> list[list]:
    chars = align.get("characters") or []
    st = align.get("character_start_times_seconds") or []
    en = align.get("character_end_times_seconds") or []
    out, cur, s0, e0 = [], "", None, None
    for c, s, e in zip(chars, st, en):
        if c.isspace():
            if cur.strip():
                out.append([round(s0 + offset, 3), round(e0 + offset, 3), cur])
            cur, s0 = "", None
            continue
        if s0 is None:
            s0 = s
        cur += c; e0 = e
    if cur.strip():
        out.append([round(s0 + offset, 3), round(e0 + offset, 3), cur])
    return out


def build_inputs(conn, project_id, inp: Path) -> dict:
    inp.mkdir(parents=True, exist_ok=True)
    with conn.cursor() as cur:
        cur.execute("SELECT beats FROM scripts WHERE project_id = %s", (project_id,))
        beats = (cur.fetchone() or [None])[0] or []
        cur.execute("SELECT beat_index, text, storage_path, alignment FROM voiceover_lines WHERE project_id = %s ORDER BY beat_index",
                    (project_id,))
        lines = cur.fetchall()
    if not lines:
        raise RuntimeError("no voiceover lines")
    b = _bucket()
    parts, words_disp, offset = [], [], 0.0
    for idx, text, path, align in lines:
        mp3 = inp / f"line{idx:02d}.mp3"
        b.blob(path).download_to_filename(str(mp3))
        wav = inp / f"line{idx:02d}.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp3), "-ac", "1", "-ar", "44100", str(wav)], check=True)
        if isinstance(align, str):
            align = json.loads(align)
        words_disp += words_from_alignment(align or {}, offset)
        offset += _duration(wav)
        parts.append(wav)
        mp3.unlink()
    lst = inp / "concat.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(inp / "voice.wav")],
                   check=True, cwd=inp)
    for p in parts:
        p.unlink()
    lst.unlink()
    words = [[s, e, re.sub(r"[^\w']+", "", w.lower())] for s, e, w in words_disp]
    (inp / "words.json").write_text(json.dumps(words))
    (inp / "words_display.json").write_text(json.dumps(words_disp))
    script = " ".join((t or "").strip() for _, t, _, _ in lines)
    (inp / "script.txt").write_text(script + "\n")
    (inp / "beats.json").write_text(json.dumps(beats, ensure_ascii=False, indent=1))
    return {"duration": round(offset, 2), "words": len(words)}


# ── agent ────────────────────────────────────────────────────────────────────

TOOLS = [
    {"name": "bash", "description": "Run a bash command in /work (Linux, 4 vCPU, python3, pip, ffmpeg). Returns stdout+stderr (long output is cut). "
     "Default timeout 600 s, max 1800 s. Run long renders in the foreground with a timeout big enough.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["command"]}},
    {"name": "write_file", "description": "Create or overwrite a text file (absolute path or relative to /work).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace one exact occurrence of old with new in a text file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
                      "required": ["path", "old", "new"]}},
    {"name": "read_file", "description": "Read a text file, optionally from line `offset` (1-based) for `limit` lines.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
                      "required": ["path"]}},
    {"name": "view_image", "description": "Look at a JPG/PNG image (stills, contact sheets). Large images are scaled down.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "progress", "description": "Tell the user in a few words what you are doing now (e.g. 'Planning 18 shots', 'Rendering frames').",
     "input_schema": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}},
    {"name": "done", "description": "Call once /work/output/final.mp4 exists and you checked it. Ends the job.",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


def system_prompt(skill_dir: Path, info: dict) -> str:
    return f"""You are the animation renderer inside SwipeUp Animation. A creator uploaded their own animation skill; your job is to make ONE finished video with it, exactly the way they would on their own computer with Claude Code.

The skill folder is {skill_dir} . Read {skill_dir}/SKILL.md first and follow it. Its workflow, style rules, file names and tools win over anything you would do by default. Copy the closest worked example in the skill rather than starting from scratch.

Inputs (already prepared from the creator's Studio project, in /work/input):
- script.txt: the script as spoken.
- beats.json: the script split into beats.
- voice.wav: the final voiceover (44.1 kHz mono), already recorded and levelled. Do NOT re-record, cut or tighten it unless the skill says the take must be edited.
- words.json: word timings [start_s, end_s, word] (lowercase, no punctuation) from the voice engine. words_display.json: same with the original spelling and punctuation.
  These timings are exact, so if the skill's workflow aligns or transcribes audio to get word times, you can use words.json instead (convert it to whatever format the skill's files expect).
Voice length {info['duration']} s, {info['words']} words.

Deliver /work/output/final.mp4 (the format the skill asks for; if it does not say: 1080x1920, H.264, AAC, voice on top). Work inside /work (scratch space is yours). Run the skill's setup once if it has one. Check stills before the full render, fix what looks wrong, then render once and check the result with ffprobe and a few frames. Use every CPU core for the render (several processes) when the skill shows how.

You have about {int(MAX_MINUTES)} minutes in total, so do not loop on polish: one round of stills, fixes, then the full render. Call progress with a short note at each stage (the creator sees it). Call done when final.mp4 is ready. There is no human to ask: decide yourself."""


def _clip(s: str, n: int = 20000) -> str:
    return s if len(s) <= n else s[: n // 2] + f"\n…[{len(s) - n} chars cut]…\n" + s[-n // 2:]


def _abs(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else WORK / q


SKILL_UID = int(os.getenv("ANIMATE_SKILL_UID", "10001"))   # unprivileged user for the agent's shell


def _as_skill_user() -> dict:
    """subprocess kwargs that drop to the skill user when we are root (in the job).
    Then the shell can't read this process's env via /proc (DATABASE_URL, API key)."""
    if os.geteuid() != 0:
        return {}
    return {"user": SKILL_UID, "group": SKILL_UID, "extra_groups": []}


def _give(path: Path) -> None:
    """Hand files we created to the skill user so its shell can change them."""
    if os.geteuid() != 0:
        return
    for p in [path, *path.rglob("*")] if path.is_dir() else [path]:
        try:
            os.chown(p, SKILL_UID, SKILL_UID)
        except OSError:
            pass


def _clean_env() -> dict:
    home = WORK / "home"
    home.mkdir(parents=True, exist_ok=True)
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
            "OMP_NUM_THREADS": "1", "TMPDIR": str(WORK / "tmp")}


def run_tool(name: str, args: dict, ctx: dict):
    if name == "bash":
        to = max(5, min(int(args.get("timeout") or 600), 1800))
        (WORK / "tmp").mkdir(exist_ok=True)
        try:
            r = subprocess.run(["bash", "-c", args["command"]], cwd=WORK, env=_clean_env(), capture_output=True, text=True, timeout=to,
                               **_as_skill_user())
            out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
            return _clip(out.strip() or "(no output)") + f"\n[exit {r.returncode}]"
        except subprocess.TimeoutExpired as e:
            return _clip(str(e.stdout or "")) + f"\n[timed out after {to}s]"
    if name == "write_file":
        p = _abs(args["path"]); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(args["content"]); _give(p.parent)
        return f"wrote {p} ({len(args['content'])} chars)"
    if name == "edit_file":
        p = _abs(args["path"]); s = p.read_text()
        n = s.count(args["old"])
        if n != 1:
            return f"error: old text found {n} times (must be exactly once)"
        p.write_text(s.replace(args["old"], args["new"], 1)); return f"edited {p}"
    if name == "read_file":
        p = _abs(args["path"]); lines = p.read_text(errors="replace").splitlines()
        a = max(1, int(args.get("offset") or 1)); b = a - 1 + int(args.get("limit") or 2000)
        return _clip("\n".join(f"{i}\t{l}" for i, l in enumerate(lines[a - 1:b], a)), 60000)
    if name == "view_image":
        from PIL import Image
        im = Image.open(_abs(args["path"])).convert("RGB")
        im.thumbnail((1568, 1568))
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=85)
        return [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}}]
    if name == "progress":
        set_step(ctx["conn"], ctx["rid"], args.get("note", "")); return "ok"
    if name == "done":
        ctx["done"] = args.get("summary", ""); return "ok"
    return f"unknown tool {name}"


def _move_cache_mark(messages: list) -> None:
    for m in messages:
        if isinstance(m["content"], list):
            for blk in m["content"]:
                if isinstance(blk, dict):
                    blk.pop("cache_control", None)
    last = messages[-1]["content"]
    if isinstance(last, list) and last:
        last[-1]["cache_control"] = {"type": "ephemeral"}


def run_agent(conn, rid, skill_dir: Path, info: dict) -> str:
    client = anthropic.Anthropic()
    ctx = {"conn": conn, "rid": rid, "done": None}
    messages = [{"role": "user", "content": [{"type": "text", "text": "Make the video now. Start by reading the SKILL.md."}]}]
    usage = {"in": 0, "out": 0, "cost": 0.0}
    t0 = time.monotonic()
    system = [{"type": "text", "text": system_prompt(skill_dir, info), "cache_control": {"type": "ephemeral"}}]
    for turn in range(MAX_TURNS):
        left = MAX_MINUTES - (time.monotonic() - t0) / 60
        if left <= 0:
            raise RuntimeError("ran out of time")
        if left < 8 and turn % 5 == 0:
            messages[-1]["content"].append({"type": "text", "text": f"[{left:.0f} minutes left: finish the render and call done now.]"})
        _move_cache_mark(messages)
        with client.messages.stream(model=MODEL, max_tokens=32000, system=system, tools=TOOLS, messages=messages) as stream:
            msg = stream.get_final_message()
        u = msg.usage
        cin = (u.input_tokens or 0); cw = getattr(u, "cache_creation_input_tokens", 0) or 0; cr = getattr(u, "cache_read_input_tokens", 0) or 0
        usage["in"] += cin + cw + cr; usage["out"] += u.output_tokens or 0
        usage["cost"] += (cin * PRICE_IN + cw * PRICE_IN * 1.25 + cr * PRICE_IN * 0.1 + (u.output_tokens or 0) * PRICE_OUT) / 1e6
        set_usage(conn, rid, usage)
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in msg.content]})
        calls = [b for b in msg.content if b.type == "tool_use"]
        if not calls:
            if (WORK / "output" / "final.mp4").exists():
                return "finished"
            messages.append({"role": "user", "content": [{"type": "text", "text": "Keep going until /work/output/final.mp4 exists, then call done."}]})
            continue
        results = []
        for c in calls:
            log.info("turn %d tool %s %s", turn, c.name, json.dumps(c.input)[:300])
            try:
                out = run_tool(c.name, c.input, ctx)
            except Exception as exc:
                out = f"error: {type(exc).__name__}: {exc}"
            results.append({"type": "tool_result", "tool_use_id": c.id, "content": out})
        messages.append({"role": "user", "content": results})
        if ctx["done"] is not None:
            return ctx["done"]
    raise RuntimeError("too many steps")


# ── main ─────────────────────────────────────────────────────────────────────

def finish_upload(conn, rid, uid, project_id) -> str:
    out = WORK / "output" / "final.mp4"
    if not out.exists() or out.stat().st_size < 10000:
        raise RuntimeError("no final.mp4 was made")
    if out.stat().st_size > 80 * 1024 * 1024:  # keep downloads sane
        small = WORK / "output" / "final_small.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(small)], check=True)
        out = small
    path = f"remixes/{uid}/animate/{rid}.mp4"
    b = _bucket()
    b.blob(path).upload_from_filename(str(out), content_type="video/mp4")
    # keep the work files (code, plan, mix) for debugging; skip frames, audio and the skill itself
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in WORK.rglob("*"):
            rel = p.relative_to(WORK)
            if p.is_file() and p.suffix in (".py", ".json", ".txt", ".md", ".sh", ".js", ".html") and rel.parts[0] not in ("home", "tmp") \
                    and p.stat().st_size < 2_000_000:
                zf.write(p, str(rel))
    b.blob(f"renders/{rid}/work.zip").upload_from_string(buf.getvalue(), content_type="application/zip")
    return path


def main() -> int:
    conn = db()
    job = claim(conn)
    if job is None:
        log.info("nothing queued")
        return 0
    rid, project_id, account_id, uid, style_path = job
    log.info("render %s project %s account %s", rid, project_id, account_id)
    try:
        if WORK.exists():
            shutil.rmtree(WORK)
        (WORK / "output").mkdir(parents=True)
        set_step(conn, rid, "Loading your style")
        skill_dir = safe_extract(_bucket().blob(style_path).download_as_bytes(), WORK / "skill")
        set_step(conn, rid, "Preparing the voiceover")
        info = build_inputs(conn, project_id, WORK / "input")
        _clean_env(); (WORK / "tmp").mkdir(exist_ok=True); _give(WORK)
        set_step(conn, rid, "Reading your skill")
        summary = run_agent(conn, rid, skill_dir, info)
        set_step(conn, rid, "Uploading the video")
        path = finish_upload(conn, rid, uid, project_id)
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'done', step = 'Done', video_path = %s, finished_at = NOW() WHERE render_id = %s",
                        (path, rid))
            cur.execute("UPDATE projects SET status = 'exported', updated_at = NOW() WHERE project_id = %s", (project_id,))
        log.info("render %s done: %s", rid, summary[:300])
        return 0
    except Exception as exc:
        log.error("render %s failed: %s\n%s", rid, exc, traceback.format_exc())
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'failed', error = %s, finished_at = NOW() WHERE render_id = %s",
                        (f"{type(exc).__name__}: {exc}"[:500], rid))
        return 1


if __name__ == "__main__":
    sys.exit(main())

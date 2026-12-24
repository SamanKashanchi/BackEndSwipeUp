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

Chat edits (migration 0043, api/studio.py): a render with parent_id is an edit.
It restores the parent's work files, rebuilds the inputs, and Claude changes
only the visuals / sound effects the user asked for, re-renders, and answers in
one line (renders.reply). The parent's timeline cuts are applied on top.

Env: DATABASE_URL, ANTHROPIC_API_KEY (required); ANIMATE_MODEL (default claude-opus-5-5),
VOICE_BUCKET, ANIMATE_MAX_MINUTES (default 50), ANIMATE_MAX_TURNS (default 160),
ANIMATE_EDIT_MODEL (chat edits, default claude-sonnet-5-6). Cost estimate uses PRICES below.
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
import threading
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
EDIT_MAX_MINUTES = float(os.getenv("ANIMATE_EDIT_MAX_MINUTES", "20"))
EDIT_MAX_TURNS = int(os.getenv("ANIMATE_EDIT_MAX_TURNS", "60"))
# After its work, ONE execution stays up this long to take chat edits at once
# (a new execution needs ~1.5 min to start). Others exit. Studio opening starts one.
LINGER_SECONDS = float(os.getenv("ANIMATE_LINGER_SECONDS", "600"))
TASK_TIMEOUT = float(os.getenv("ANIMATE_TASK_TIMEOUT", "3600"))
LINGER_LOCK = 774201
EDIT_MODEL = os.getenv("ANIMATE_EDIT_MODEL", "claude-sonnet-5-6")
# $ per million tokens (input, output); cache writes 1.25x input, cache reads 0.05x input.
PRICES = {"claude-opus-5-6": (4, 20), "claude-opus-5-5": (4, 20), "claude-sonnet-5-6": (2, 10), "claude-sonnet-5-5": (2, 10)}
WORK = Path(os.getenv("ANIMATE_WORK", "/work"))


# ── storage ──────────────────────────────────────────────────────────────────

def _bucket():
    from google.cloud import storage
    return storage.Client().bucket(BUCKET)


# ── db ───────────────────────────────────────────────────────────────────────

def db():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None)


def claim(conn, edits_only: bool = False):
    with conn.cursor() as cur:
        # a render left 'running' by a crashed execution is failed after 75 min
        cur.execute("UPDATE renders SET status = 'failed', error = 'timed out', finished_at = NOW()"
                    " WHERE status = 'running' AND started_at < NOW() - INTERVAL '75 minutes'")
        cur.execute(
            "UPDATE renders SET status = 'running', started_at = NOW(), step = 'Starting',"
            " model = CASE WHEN parent_id IS NULL THEN %s ELSE %s END"
            " WHERE render_id = (SELECT render_id FROM renders WHERE status = 'queued'" + (" AND parent_id IS NOT NULL" if edits_only else "") + " ORDER BY created_at"
            "                    FOR UPDATE SKIP LOCKED LIMIT 1)"
            " RETURNING render_id, project_id, account_id, user_id, style_path, parent_id, instruction, at_sec, kind, changes",
            (MODEL, EDIT_MODEL),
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

EDIT_TOOLS = TOOLS[:-1] + [
    {"name": "done", "description": "Call once the new /work/output/final.mp4 exists and you checked the changed part. "
     "`summary` is shown to the creator in the chat: one short sentence on what you changed, in plain words.",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
    {"name": "cannot", "description": "Call instead of changing anything when the request can't be done here: it needs new words or a new "
     "voiceover, it is unclear, or it is not about this video. `reason` is shown to the creator: one short sentence.",
     "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
]

NOTES_RULE = ("Before you call done, write /work/NOTES.md for whoever edits this video later: which files make the video, "
              "the exact commands to render and to mix the sound, and one line per shot with its time range and what it shows.")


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

You have about {int(MAX_MINUTES)} minutes in total, so do not loop on polish: one round of stills, fixes, then the full render. Call progress with a short note at each stage (the creator sees it). {NOTES_RULE} Call done when final.mp4 is ready. There is no human to ask: decide yourself."""


def shot_block(shot, fps: float) -> str:
    if not shot:
        return ""
    end = f"{shot['end']:.2f}" if shot["end"] is not None else "the end"
    a = int(round(shot["start"] * fps))
    b = int(round(shot["end"] * fps)) - 1 if shot["end"] is not None else None
    frames = f"frames {a} to {b}" if b is not None else f"frames {a} to the last frame"
    return f"""
THE SHOT AT THE PLAYHEAD (found for you, so you don't need to read the rest of the file):
{shot['file']}, function {shot['name']} (lines {shot['lines'][0]}-{shot['lines'][1]}), on screen {shot['start']:.2f} s to {end} = {frames} at {fps:g} fps.
{shot['source']}

How this file renders (its __main__ block):
{shot['main']}

Fastest path: 1) edit_file this function (the request is probably about it; read other code only if the change needs a helper you can't see). 2) In ONE bash call, render just those frames into a new folder with the command above, then `sh /work/splice.sh THAT_FOLDER {a} {b if b is not None else 'LAST'}` (it swaps them into /work/prev/final.mp4, keeps the audio, writes /work/output/final.mp4), then grab one still from the middle of the shot with ffmpeg. 3) view_image the still. 4) done.
"""


def edit_prompt(skill_dir: Path, info: dict, instruction: str, at_sec, history: list, near: str, shot_text: str = "") -> str:
    where = f"The creator's playhead was at {at_sec:.1f} s of this video" + (f", where the voice says: \"{near}\"" if near else "") + \
        ". They are probably talking about the shot on screen there." if at_sec is not None else "They did not point at a moment."
    past = "".join(f"\n- \"{t}\" -> {r}" for t, r in history) or " none"
    return f"""You are the animation editor inside SwipeUp Animation. A finished video was made from a creator's own animation skill; now the creator asks for ONE change in a chat. Make exactly that change and render the video again.

/work holds everything that made the current video: the code, plans and sound cue files (start with /work/NOTES.md if it exists, else list /work and find the main files). The skill is in {skill_dir} (SKILL.md and its tools); read only the parts you need to re-render the way it says. /work/input has the voiceover (voice.wav), words.json / words_display.json (word timings) and script.txt, all the same as last time. Voice length {info['duration']} s.

The creator asks: "{instruction}"
{where}
Earlier changes in this chat (already in the code):{past}
{shot_text}
Rules:
- Change only visuals and sound effects. Never change the words, the voiceover, the timing of the voice or the video length. If the request needs that, or is unclear, call cannot with a short reason.
- Change as little as possible: edit the shot(s) or sound cues the request is about and keep everything else exactly as it is, in the skill's style.
- BE FAST and cheap: the creator is waiting. Aim for 4 or 5 tool calls. Don't read files you don't need, the skill's setup already ran (fonts and packages are in place), don't re-check things that worked before.
- The current video is /work/prev/final.mp4. Re-render ONLY what changed and splice it in:
  * visual change: render just the frames of the changed shot(s) (most skills can render a frame range), encode that piece with the same settings (fps, size, codec), and replace that time range of /work/prev/final.mp4's video with ffmpeg, keeping the audio as is.
  * sound-effect change: re-mix the audio the way the skill does and put it on /work/prev/final.mp4's video with -c:v copy.
  Only render the whole video if splicing is impossible. Write the result to /work/output/final.mp4.
- Check ONE still of the changed shot (from the final file) and the duration with ffprobe. Same length as before, or fix it.
- Update /work/NOTES.md (add a line for this change; create it with the render commands if it is missing).
- Call progress with a short note at each stage. Call done with one plain sentence for the creator on what you changed.
You have at most {int(EDIT_MAX_MINUTES)} minutes, but a small change should take 1 to 2. There is no human to ask: decide yourself."""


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
        if ctx.get("edit") and not (WORK / "output" / "final.mp4").exists():
            return "error: /work/output/final.mp4 does not exist yet. Render it first."
        ctx["done"] = args.get("summary", ""); return "ok"
    if name == "cannot":
        ctx["cannot"] = args.get("reason", "") or "That change can't be made here."; return "ok"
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


class CannotDo(Exception):
    """The edit agent said the request can't be done (shown to the creator)."""


def run_agent(conn, rid, system_text: str, first: str, tools=None, max_minutes: float = MAX_MINUTES, max_turns: int = MAX_TURNS,
              model: str = MODEL) -> str:
    client = anthropic.Anthropic()
    ctx = {"conn": conn, "rid": rid, "done": None, "cannot": None, "edit": tools is not None and tools is not TOOLS}
    messages = [{"role": "user", "content": [{"type": "text", "text": first}]}]
    usage = {"in": 0, "out": 0, "cost": 0.0}
    t0 = time.monotonic()
    system = [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]
    tools = tools or TOOLS
    for turn in range(max_turns):
        left = max_minutes - (time.monotonic() - t0) / 60
        if left <= 0:
            raise RuntimeError("ran out of time")
        if left < 8 and turn % 5 == 0:
            messages[-1]["content"].append({"type": "text", "text": f"[{left:.0f} minutes left: finish the render and call done now.]"})
        _move_cache_mark(messages)
        with client.messages.stream(model=model, max_tokens=32000, system=system, tools=tools, messages=messages) as stream:
            msg = stream.get_final_message()
        u = msg.usage
        cin = (u.input_tokens or 0); cw = getattr(u, "cache_creation_input_tokens", 0) or 0; cr = getattr(u, "cache_read_input_tokens", 0) or 0
        usage["in"] += cin + cw + cr; usage["out"] += u.output_tokens or 0
        p_in, p_out = PRICES.get(model, (4, 20))
        usage["cost"] += (cin * p_in + cw * p_in * 1.25 + cr * p_in * 0.05 + (u.output_tokens or 0) * p_out) / 1e6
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
        if ctx["cannot"] is not None:
            raise CannotDo(ctx["cannot"])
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
            if p.is_file() and p.suffix in (".py", ".json", ".txt", ".md", ".sh", ".js", ".html") and rel.parts[0] not in ("home", "tmp", "output") \
                    and p.stat().st_size < 2_000_000:
                zf.write(p, str(rel))
    b.blob(f"renders/{rid}/work.zip").upload_from_string(buf.getvalue(), content_type="application/zip")
    return path


def restore_work(parent_id) -> None:
    """Unpack the parent render's work files into /work, over the fresh skill
    (skills like Anmol's keep the per-video code, rNNN.py, inside the skill
    folder). Input/output are rebuilt, not restored."""
    data = _bucket().blob(f"renders/{parent_id}/work.zip").download_as_bytes()
    zf = zipfile.ZipFile(io.BytesIO(data))
    for i in zf.infolist():
        n = i.filename
        parts = n.split("/")
        if i.is_dir() or n.startswith("/") or ".." in parts or parts[0] in ("input", "output", "home", "tmp"):
            continue
        target = WORK / n
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(i) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)


def fetch_previous(conn, parent_id) -> Path:
    """The parent's uncut video, so an edit can re-render one shot and splice it in."""
    with conn.cursor() as cur:
        cur.execute("SELECT video_path FROM renders WHERE render_id = %s", (parent_id,))
        path = cur.fetchone()[0]
    dest = WORK / "prev" / "final.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    _bucket().blob(path).download_to_filename(str(dest))
    return dest


def video_fps(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True).stdout.strip()
    try:
        a, b = r.split("/")
        return float(a) / float(b)
    except Exception:
        return 30.0


def run_setup(skill_dir: Path) -> None:
    """Run the skill's setup.sh (fonts into $HOME, packages) so the edit agent doesn't spend a turn on it."""
    setup = skill_dir / "setup.sh"
    if not setup.exists():
        return
    (WORK / "tmp").mkdir(exist_ok=True)
    r = subprocess.run(["sh", str(setup)], cwd=skill_dir, env=_clean_env(), capture_output=True, text=True, timeout=600,
                       **_as_skill_user())   # skill code: never as root
    log.info("setup.sh exit %s: %s", r.returncode, (r.stdout + r.stderr)[-500:])


def skill_snapshot(skill_dir: Path) -> dict:
    return {str(p.relative_to(WORK)): p.read_bytes() for p in (WORK / "skill").rglob("*.py")}


SHOTS_RE = re.compile(r"^SHOTS\s*=\s*\[(.*?)\]\s*$", re.S | re.M)
SHOT_RE = re.compile(r"\(\s*([0-9.]+)\s*,\s*([A-Za-z_]\w*)\s*\)")


def find_shot(fresh: dict, at_sec):
    """In the video's own code (a .py the render wrote or changed, with a
    `SHOTS = [(start, fn), ...]` list), the shot on screen at at_sec.
    Returns {file, name, start, end, source, lines, main} or None."""
    import ast
    if at_sec is None:
        return None
    cands = []
    for p in list(WORK.glob("*.py")) + list((WORK / "skill").rglob("*.py")):
        rel = str(p.relative_to(WORK))
        data = p.read_bytes()
        if fresh.get(rel) == data:
            continue                       # untouched skill example
        text = data.decode(errors="replace")
        m = SHOTS_RE.search(text)
        if m:
            cands.append((p, text, m))
    if len(cands) != 1:
        return None
    p, text, m = cands[0]
    shots = [(float(a), n) for a, n in SHOT_RE.findall(m.group(1))]
    if not shots:
        return None
    i = max([k for k, (a, _) in enumerate(shots) if a <= at_sec + 1e-6] or [0])
    start, name = shots[i]
    end = shots[i + 1][0] if i + 1 < len(shots) else None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    lines = text.splitlines()
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
    if fn is None:
        return None
    main = next((n for n in tree.body if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)), None)
    num = lambda a, b: "\n".join(f"{k}\t{lines[k - 1]}" for k in range(a, b + 1))
    return {"file": str(p), "name": name, "start": start, "end": end,
            "lines": (fn.lineno, fn.end_lineno), "source": num(fn.lineno, fn.end_lineno),
            "main": num(main.lineno, main.end_lineno) if main else ""}


SPLICE_SH = r"""#!/bin/sh
# Replace frames FIRST..LAST of /work/prev/final.mp4 with new frames, keep its audio.
# usage: sh /work/splice.sh FRAMES_DIR FIRST LAST [PATTERN]   (PATTERN default %05d.jpg, files numbered FIRST..LAST)
set -e
DIR="$1"; A="$2"; B="$3"; PAT="${4:-%05d.jpg}"
FPS=$(ffprobe -v error -select_streams v:0 -show_entries stream=r_frame_rate -of csv=p=0 /work/prev/final.mp4)
mkdir -p /work/output
ffmpeg -v error -y -i /work/prev/final.mp4 -framerate "$FPS" -start_number "$A" -i "$DIR/$PAT" -filter_complex \
 "[0:v]trim=end_frame=$A,setpts=PTS-STARTPTS[a];[1:v]setpts=PTS-STARTPTS,format=yuv420p[b];[0:v]trim=start_frame=$((B+1)),setpts=PTS-STARTPTS[c];[a][b][c]concat=n=3:v=1:a=0[v]" \
 -map "[v]" -map 0:a? -c:v libx264 -preset veryfast -crf 19 -pix_fmt yuv420p -r "$FPS" -c:a copy -movflags +faststart /work/output/final.mp4
echo "wrote /work/output/final.mp4 ($(ffprobe -v error -show_entries format=duration -of csv=p=0 /work/output/final.mp4) s, was $(ffprobe -v error -show_entries format=duration -of csv=p=0 /work/prev/final.mp4) s)"
"""


# ── live progress (the Animate screen's storyboard) ──────────────────────────
# A light thread watches /work while the agent works: once the video's code has
# its shot list it publishes the shots (time, words said, script line); as the
# frames render it uploads each shot's first frame as a small still. Written to
# remixes/{uid}/animate/live/{rid}/ (public read, like the video). Best effort:
# it never touches the render and errors are only logged.

FRAME_RE = re.compile(r"^(\d{4,6})\.(jpg|png)$")


class Progress:
    def __init__(self, rid, uid, info: dict, every: float = 4.0, fps: float = 60.0, upload=None):
        self.rid, self.base = str(rid), f"remixes/{uid}/animate/live/{rid}"
        self.duration, self.every, self.fps = float(info.get("duration") or 0), every, fps
        self.t0 = time.time()
        self.phase = "setup"
        self.shots: list[dict] = []
        self.sent: set = set()
        self.last = ""
        self.stop_ev = threading.Event()
        self.upload = upload or self._upload
        self.thread = threading.Thread(target=self._loop, daemon=True)
        try:
            self.words = json.loads((WORK / "input" / "words_display.json").read_text())
            beats = json.loads((WORK / "input" / "beats.json").read_text())
        except Exception:
            self.words, beats = [], []
        self.lines = [b.get("text", "") for b in beats if isinstance(b, dict)]

    @staticmethod
    def _upload(path: str, data: bytes, ctype: str) -> None:
        blob = _bucket().blob(path)
        blob.cache_control = "no-store"
        blob.upload_from_string(data, content_type=ctype)

    def url(self, name: str) -> str:
        from urllib.parse import quote
        return f"https://firebasestorage.googleapis.com/v0/b/{BUCKET}/o/{quote(self.base + '/' + name, safe='')}?alt=media"

    def start(self, phase: str = "planning"):
        self.phase = phase
        self.thread.start()
        return self

    def set(self, phase: str) -> None:
        self.phase = phase
        self.tick()

    def stop(self, phase: str | None = None) -> None:
        if phase:
            self.phase = phase
        self.stop_ev.set()
        self.tick()

    def _loop(self) -> None:
        while not self.stop_ev.wait(self.every):
            self.tick()

    # which script line (0..n) is being said at time t
    def _line_at(self, t: float) -> int | None:
        if not self.words or not self.lines:
            return None
        counts = [len(re.findall(r"[\w']+", l)) for l in self.lines]
        i = next((k for k, w in enumerate(self.words) if w[0] >= t - 0.05), len(self.words) - 1)
        n = 0
        for li, c in enumerate(counts):
            n += c
            if i < n:
                return li
        return len(counts) - 1

    def _said(self, a: float, b: float) -> str:
        return " ".join(w[2] for w in self.words if a - 0.05 <= w[0] < b)[:120]

    def _find_shots(self) -> None:
        for p in sorted(WORK.rglob("r*.py"), key=lambda q: q.stat().st_mtime, reverse=True):
            try:
                if p.stat().st_mtime < self.t0:
                    continue
                m = SHOTS_RE.search(p.read_text(errors="ignore"))
            except Exception:
                continue
            if not m:
                continue
            found = [(float(a), fn) for a, fn in SHOT_RE.findall(m.group(1))]
            if len(found) < 2:
                continue
            found.sort()
            out = []
            for k, (a, fn) in enumerate(found):
                b = found[k + 1][0] if k + 1 < len(found) else max(self.duration, a + 1)
                name = re.sub(r"^s_?", "", fn).replace("_", " ").strip() or fn
                out.append({"i": k, "start": round(a, 2), "end": round(b, 2), "name": name,
                            "said": self._said(a, b), "line": self._line_at(a), "still": None})
            # keep stills already sent when the plan changes a little
            old = {(x["start"], x["name"]): x["still"] for x in self.shots}
            for x in out:
                x["still"] = old.get((x["start"], x["name"]))
            self.shots = out
            if self.phase in ("setup", "planning"):
                self.phase = "drawing"
            return

    def _frames(self) -> dict:
        best: dict = {}
        for d in [WORK] + [p for p in WORK.rglob("*") if p.is_dir() and p.name not in ("input", "output", "__pycache__")]:
            try:
                if d.stat().st_mtime < self.t0:
                    continue
                got = {}
                for f in os.scandir(d):
                    m = FRAME_RE.match(f.name)
                    if m:
                        got[int(m.group(1))] = f.path
            except Exception:
                continue
            if len(got) > len(best):
                best = got
        return best

    def tick(self) -> None:
        try:
            self._find_shots()
            frames = self._frames() if self.shots else {}
            total = int(self.duration * self.fps) or 1
            for x in self.shots:
                if x["still"]:
                    continue
                f = frames.get(int(round((x["start"] + min(0.4, (x["end"] - x["start"]) / 2)) * self.fps)))
                if not f:
                    continue
                try:
                    small = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", f, "-vf", "scale=270:-2", "-q:v", "6",
                                            "-f", "image2", "-vcodec", "mjpeg", "pipe:1"], capture_output=True, timeout=20).stdout
                    if small:
                        name = f"{x['i']:03d}.jpg"
                        self.upload(f"{self.base}/{name}", small, "image/jpeg")
                        x["still"] = self.url(name)
                except Exception as exc:
                    log.warning("still upload failed: %s", exc)
            done = len(frames)
            if self.phase == "drawing" and self.shots and done >= total * 0.97:
                self.phase = "sound"
            if (WORK / "output" / "final.mp4").exists() and self.phase in ("drawing", "sound"):
                self.phase = "finishing"
            state = {"phase": self.phase, "elapsed": round(time.time() - self.t0), "duration": self.duration,
                     "frames": {"done": min(done, total), "total": total}, "shots": self.shots, "lines": self.lines}
            body = json.dumps(state)
            if body != self.last:
                self.upload(f"{self.base}/progress.json", body.encode(), "application/json")
                self.last = body
        except Exception as exc:
            log.warning("progress tick failed: %s", exc)


def restore_inputs(conn, project_id, parent_id) -> None:
    """A script/voice change failed: the shown video is still the parent, so put its script + voiceover back."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT inputs FROM renders WHERE render_id = %s", (parent_id,))
            row = cur.fetchone()
            snap = row[0] if row else None
            if not snap:
                return
            cur.execute("UPDATE scripts SET beats = %s, hook_line = %s, updated_at = NOW() WHERE project_id = %s",
                        (json.dumps(snap["beats"]), snap.get("hook_line"), project_id))
            cur.execute("DELETE FROM voiceover_lines WHERE project_id = %s", (project_id,))
            for ln in snap["lines"]:
                cur.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path, duration_sec, alignment)"
                            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                            (project_id, ln["beat_index"], ln["text"], ln["voice_id"], ln["speed"], ln["model"], ln["storage_path"],
                             ln["duration_sec"], json.dumps(ln["alignment"]) if ln["alignment"] is not None else None))
    except Exception as exc:
        log.error("could not restore inputs of %s: %s", parent_id, exc)


def previous_words(conn, parent_id) -> list:
    """Word timings of the voiceover the parent video was made with (from renders.inputs)."""
    with conn.cursor() as cur:
        cur.execute("SELECT inputs FROM renders WHERE render_id = %s", (parent_id,))
        row = cur.fetchone()
    snap = row[0] if row else None
    out, offset = [], 0.0
    for ln in (snap or {}).get("lines", []):
        al = ln.get("alignment") or {}
        out += words_from_alignment(al, offset)
        offset += float(ln.get("duration_sec") or 0)
    prev = WORK / "input_prev"
    prev.mkdir(parents=True, exist_ok=True)
    (prev / "words_display.json").write_text(json.dumps(out))
    return out


def code_files(fresh: dict) -> list[str]:
    """The video's own code: .py files the render wrote or changed (not the skill's examples)."""
    out = []
    for p in list(WORK.glob("*.py")) + list((WORK / "skill").rglob("*.py")):
        if fresh.get(str(p.relative_to(WORK))) != p.read_bytes():
            out.append(str(p))
    return sorted(out)


def redo_prompt(skill_dir: Path, info: dict, changes: dict, prev_words: list, files: list[str]) -> str:
    old = changes.get("old") or {}
    new_lines = (WORK / "input" / "script.txt").read_text().strip()
    what = []
    for i in changes.get("lines") or []:
        what.append(f'- Line {int(i) + 1} was: "{old.get(str(i), "")}"')
    if changes.get("voice"):
        what.append("- The narrator (voice and/or speed) changed: same words for the other lines, new timing everywhere.")
    return f"""You are the animation editor inside SwipeUp Animation. A finished video was made from a creator's own animation skill. The creator changed its voiceover in Studio, so the video must follow the new voiceover. Then render it again.

What changed:
{chr(10).join(what)}
The full new script: {new_lines}

Files:
- /work/input: the NEW voiceover (voice.wav, {info['duration']} s), words.json / words_display.json (new word timings), script.txt, beats.json. Already prepared.
- /work/input_prev/words_display.json: the OLD word timings the current code was timed to ({len(prev_words)} words).
- The video's own code (written for the old voiceover): {", ".join(files) or "find it in /work"}. /work/NOTES.md may say how it renders and mixes. The skill is in {skill_dir} (SKILL.md); read only what you need.

Do this:
1. Re-time: every time in the code that sits on a word (shot starts in the shot list, cue and sound times, the last-word / follow / duration constants, caption tokens) moves to that word's NEW time. For unchanged lines match words by order and use a small python script to map old -> new times instead of editing by hand.
2. Changed lines: update the caption text/tokens to the new words, and redraw the shots of those lines so they show what the new words say, in the skill's style. Keep every other shot as it is.
3. Render the WHOLE video with every CPU core, mix the sound and encode exactly as the video was made before, to /work/output/final.mp4. Check: duration about {info['duration']} s, and one still per changed shot (view_image).
4. Update /work/NOTES.md. Call done with one plain sentence for the creator.
Be fast and cheap: aim for about 10 tool calls. If the change can't work (for example the code can't be found), call cannot with a short reason. You have at most {int(EDIT_MAX_MINUTES)} minutes."""


def edit_history(conn, parent_id) -> list:
    """(instruction, reply) of the earlier chat edits this one builds on, oldest first."""
    out, cur_id = [], parent_id
    with conn.cursor() as cur:
        for _ in range(50):
            cur.execute("SELECT parent_id, instruction, reply FROM renders WHERE render_id = %s", (cur_id,))
            row = cur.fetchone()
            if row is None or row[0] is None:
                break
            out.append((row[1] or "", row[2] or "done"))
            cur_id = row[0]
    return out[::-1]


def words_near(inp: Path, at_sec, span: float = 2.0) -> str:
    if at_sec is None:
        return ""
    try:
        words = json.loads((inp / "words_display.json").read_text())
    except Exception:
        return ""
    return " ".join(w for s, e, w in words if e >= at_sec - span and s <= at_sec + span)


def cut_video(src: Path, dst: Path, segments: list) -> None:
    """Same cut as api/studio.py: keep `segments` of src in order."""
    has_audio = bool(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0",
                                     str(src)], capture_output=True, text=True).stdout.strip())
    parts, joins = [], []
    for i, (s, e) in enumerate(segments):
        parts.append(f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}]")
        if has_audio:
            parts.append(f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}]")
        joins.append(f"[v{i}][a{i}]" if has_audio else f"[v{i}]")
    graph = ";".join(parts) + ";" + "".join(joins) + f"concat=n={len(segments)}:v=1:a={1 if has_audio else 0}[v]" + ("[a]" if has_audio else "")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-filter_complex", graph, "-map", "[v]"]
    if has_audio:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
    subprocess.run(cmd, check=True, capture_output=True)


def carry_cuts(conn, rid, uid, parent_id, video_path: str) -> None:
    """Put the parent's timeline cuts on top of the new video."""
    with conn.cursor() as cur:
        cur.execute("SELECT edit_segments FROM renders WHERE render_id = %s", (parent_id,))
        row = cur.fetchone()
    segments = row[0] if row else None
    if isinstance(segments, str):
        segments = json.loads(segments)
    if not segments:
        return
    src = WORK / "output" / "carry_src.mp4"
    _bucket().blob(video_path).download_to_filename(str(src))
    dst = WORK / "output" / "carry_cut.mp4"
    cut_video(src, dst, segments)
    path = f"remixes/{uid}/animate/{rid}-edit.mp4"
    _bucket().blob(path).upload_from_filename(str(dst), content_type="video/mp4")
    with conn.cursor() as cur:
        cur.execute("UPDATE renders SET edit_segments = %s, edited_path = %s, edited_at = NOW() WHERE render_id = %s",
                    (json.dumps(segments), path, rid))


def main() -> int:
    conn = db()
    try:
        return _main(conn)
    finally:
        conn.close()   # releases the linger lock


def _main(conn) -> int:
    t0 = time.monotonic()
    job = claim(conn)
    code = process(conn, job) if job is not None else 0
    if job is None:
        log.info("nothing queued")
    # stay up for chat edits, unless another execution already does
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LINGER_LOCK,))
        if not cur.fetchone()[0]:
            return code
    idle_since = time.monotonic()
    while True:
        if TASK_TIMEOUT - (time.monotonic() - t0) < EDIT_MAX_MINUTES * 60 + 300:
            return code
        job = claim(conn, edits_only=True)
        if job is not None:
            process(conn, job)
            idle_since = time.monotonic()
            continue
        if time.monotonic() - idle_since > LINGER_SECONDS:
            log.info("no edits for %ds, exiting", LINGER_SECONDS)
            return code
        time.sleep(2)


def process(conn, job) -> int:
    rid, project_id, account_id, uid, style_path, parent_id, instruction, at_sec, kind, changes = job
    log.info("render %s project %s account %s%s", rid, project_id, account_id, f" (edit of {parent_id})" if parent_id else "")
    try:
        if WORK.exists():
            shutil.rmtree(WORK)
        (WORK / "output").mkdir(parents=True)
        set_step(conn, rid, "Loading your style")
        skill_dir = safe_extract(_bucket().blob(style_path).download_as_bytes(), WORK / "skill")
        set_step(conn, rid, "Preparing the voiceover")
        info = build_inputs(conn, project_id, WORK / "input")
        _clean_env(); (WORK / "tmp").mkdir(exist_ok=True)   # creates home/ + tmp/ before _give hands /work over
        if parent_id and kind == "redo":
            set_step(conn, rid, "Opening your video's files")
            fresh = skill_snapshot(skill_dir)
            restore_work(parent_id)
            _give(WORK)
            run_setup(skill_dir)
            prev_words = previous_words(conn, parent_id)
            text = redo_prompt(skill_dir, info, changes or {}, prev_words, code_files(fresh))
            summary = run_agent(conn, rid, text, "Update the video to the new voiceover now.", tools=EDIT_TOOLS,
                                max_minutes=EDIT_MAX_MINUTES, max_turns=EDIT_MAX_TURNS, model=EDIT_MODEL)
        elif parent_id:
            set_step(conn, rid, "Opening your video's files")
            fresh = skill_snapshot(skill_dir)
            restore_work(parent_id)
            prev = fetch_previous(conn, parent_id)
            (WORK / "splice.sh").write_text(SPLICE_SH)
            _give(WORK)
            run_setup(skill_dir)
            shot = find_shot(fresh, at_sec)
            text = edit_prompt(skill_dir, info, instruction or "", at_sec, edit_history(conn, parent_id), words_near(WORK / "input", at_sec),
                               shot_block(shot, video_fps(prev)))
            summary = run_agent(conn, rid, text, "Make the change now.", tools=EDIT_TOOLS,
                                max_minutes=EDIT_MAX_MINUTES, max_turns=EDIT_MAX_TURNS, model=EDIT_MODEL)
        else:
            _give(WORK)
            set_step(conn, rid, "Reading your skill")
            live = Progress(rid, uid, info).start("planning")
            try:
                summary = run_agent(conn, rid, system_prompt(skill_dir, info), "Make the video now. Start by reading the SKILL.md.")
            finally:
                live.stop("finishing")
        set_step(conn, rid, "Uploading the video")
        path = finish_upload(conn, rid, uid, project_id)
        if parent_id and kind != "redo":     # a redo changes the timing, so old cuts don't fit
            set_step(conn, rid, "Putting your cuts back")
            carry_cuts(conn, rid, uid, parent_id, path)
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'done', step = 'Done', video_path = %s, reply = %s, finished_at = NOW() WHERE render_id = %s",
                        (path, (summary or "")[:500] if parent_id else None, rid))
            cur.execute("UPDATE projects SET status = 'exported', updated_at = NOW() WHERE project_id = %s", (project_id,))
        log.info("render %s done: %s", rid, summary[:300])
        return 0
    except CannotDo as exc:
        log.info("edit %s declined: %s", rid, exc)
        if kind == "redo":
            restore_inputs(conn, project_id, parent_id)
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'failed', error = %s, finished_at = NOW() WHERE render_id = %s",
                        (str(exc)[:500], rid))
        return 0
    except Exception as exc:
        log.error("render %s failed: %s\n%s", rid, exc, traceback.format_exc())
        if kind == "redo":
            restore_inputs(conn, project_id, parent_id)
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'failed', error = %s, finished_at = NOW() WHERE render_id = %s",
                        (f"{type(exc).__name__}: {exc}"[:500], rid))
        return 1


if __name__ == "__main__":
    sys.exit(main())

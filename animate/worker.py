"""animate — Cloud Run Job that turns a Studio project into an MP4 with the channel's own animation skill.

LOCKED IN (migration 0047, api/sandbox.py, cloud-setup.sh): this job runs code a
creator uploaded, so it has no database URL, no Claude key, a Google service
account without any rights, and a network that only reaches Google's own
addresses (no internet). swipeup-api starts one execution per USER with a
ticket in SANDBOX_TOKEN. With it the job can only claim that user's queued
renders, ask Claude through swipeup-api (model and cost cap set there), fetch
its inputs and upload its outputs through signed URLs.

Steps per render:
 1. POST /sandbox/claim → the render + signed URLs for the skill zip, voice lines,
    (for edits) the parent's work files and video.
 2. Download the skill → /work/skill; build script.txt, voice.wav, words.json → /work/input
 3. Run Claude as an agent with bash / file / image tools. The agent's shell runs
    as an unprivileged user without this process's env. It reads SKILL.md and
    writes /work/output/final.mp4.
 4. Upload final.mp4 + work.zip (code/plans, for later edits) and POST /sandbox/finish.
    Kit styles that draw in a web browser (three.js, canvas): this job does NOT draw.
    The agent writes the plan + the soundtrack and /work/output/draw.json; we upload
    the skill folder (site.zip) + audio.m4a and the creator's own browser draws the
    frames (status 'drawing', api/animate.py draw_site + drawn, migration 0048).

Chat edits (migration 0043): a render with parent_id restores the parent's work
files and changes only what the creator asked; the parent's timeline cuts are
put back on top (edited.mp4). After its work the execution waits up to
ANIMATE_LINGER_SECONDS for more edits from the same user.

Env: SANDBOX_TOKEN (set per execution by swipeup-api), SWIPEUP_API_URL,
ANIMATE_MAX_MINUTES (50), ANIMATE_MAX_TURNS (160), ANIMATE_EDIT_MAX_MINUTES (20),
ANIMATE_EDIT_MAX_TURNS (60), ANIMATE_LINGER_SECONDS (600).
"""
from __future__ import annotations

import base64
import hashlib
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
import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("animate")

BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")   # only for public video URLs in the live storyboard
API_URL = os.getenv("SWIPEUP_API_URL", "https://swipeup-api-evjvpogc2q-uc.a.run.app").rstrip("/")
MODEL = os.getenv("ANIMATE_MODEL", "claude-opus-5-5")   # the server decides; this is only a label
MAX_MINUTES = float(os.getenv("ANIMATE_MAX_MINUTES", "50"))
MAX_TURNS = int(os.getenv("ANIMATE_MAX_TURNS", "160"))
EDIT_MAX_MINUTES = float(os.getenv("ANIMATE_EDIT_MAX_MINUTES", "20"))
EDIT_MAX_TURNS = int(os.getenv("ANIMATE_EDIT_MAX_TURNS", "60"))
# After its work, ONE execution stays up this long to take chat edits at once
# (a new execution needs ~1.5 min to start). Others exit. Studio opening starts one.
LINGER_SECONDS = float(os.getenv("ANIMATE_LINGER_SECONDS", "600"))
TASK_TIMEOUT = float(os.getenv("ANIMATE_TASK_TIMEOUT", "3600"))
EDIT_MODEL = os.getenv("ANIMATE_EDIT_MODEL", "claude-sonnet-5-6")
# $ per million tokens (input, output); cache writes 1.25x input, cache reads 0.05x input.
PRICES = {"claude-opus-5-6": (4, 20), "claude-opus-5-5": (4, 20), "claude-sonnet-5-6": (2, 10), "claude-sonnet-5-5": (2, 10)}
WORK = Path(os.getenv("ANIMATE_WORK", "/work"))


# ── swipeup-api (the only thing this job can talk to) ────────────────────────

class Api:
    """Calls swipeup-api's /sandbox routes with this execution's ticket."""

    def __init__(self, token: str, base: str = API_URL, transport=None):
        self.token, self.base = token, base
        self.http = httpx.Client(timeout=httpx.Timeout(120, connect=20), transport=transport)

    def post(self, path: str, body: dict | None = None, tries: int = 4) -> dict:
        for k in range(tries):
            try:
                r = self.http.post(f"{self.base}/sandbox/{path}", json=body or {}, headers={"Authorization": f"Bearer {self.token}"})
                if r.status_code < 500:
                    r.raise_for_status()
                    return r.json()
                log.warning("api %s: HTTP %s", path, r.status_code)
            except httpx.TransportError as exc:
                log.warning("api %s: %s", path, exc)
            time.sleep(2 * (k + 1))
        raise RuntimeError(f"swipeup-api {path} not reachable")

    def claim(self, edits_only: bool = False):
        return self.post("claim", {"edits_only": edits_only}).get("render")

    def step(self, note: str) -> None:
        try:
            self.post("step", {"step": note[:200]}, tries=1)
        except Exception as exc:  # progress is best effort
            log.warning("step update failed: %s", exc)

    def live(self, name: str, data: bytes) -> None:
        self.post("live", {"name": name, "data_b64": base64.b64encode(data).decode()}, tries=1)

    def upload(self, name: str, path: Path) -> None:
        u = self.post("upload-url", {"name": name})
        with open(path, "rb") as f:
            r = self.http.put(u["url"], content=f, timeout=600, headers={
                "Content-Type": u["content_type"], "x-goog-content-length-range": f"0,{u['max_bytes']}"})
        r.raise_for_status()

    def download(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", url, timeout=600) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
        return dest

    def finish(self, ok: bool, reply: str = "", error: str = "", cuts: bool = False, draw: dict | None = None,
               library: dict | None = None) -> None:
        body = {"ok": ok, "reply": reply[:500], "error": error[:500], "cuts": cuts}
        if draw is not None:
            body["draw"] = draw
        if library is not None:
            body["library"] = library
        if getattr(self, "steps", None):
            body["steps"] = self.steps[-200:]
        self.post("finish", body)

    def bye(self) -> None:
        try:
            self.post("bye", tries=1)
        except Exception:
            pass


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


def build_inputs(api, spec: dict, inp: Path) -> dict:
    inp.mkdir(parents=True, exist_ok=True)
    beats, lines = spec.get("beats") or [], spec.get("lines") or []
    if not lines:
        raise RuntimeError("no voiceover lines")
    parts, words_disp, offset = [], [], 0.0
    for ln in lines:
        idx, align = ln["beat_index"], ln.get("alignment")
        mp3 = api.download(ln["url"], inp / f"line{idx:02d}.mp3")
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
    script = " ".join((ln.get("text") or "").strip() for ln in lines)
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
    {"name": "done", "description": "Call once /work/output/final.mp4 exists and you checked it (for a skill that draws in a browser: once "
     "/work/output/draw.json and /work/output/audio.m4a exist). Ends the job.",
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

LIBRARY_RULE = """NEW THINGS FOR THE STYLE: if this video needs an object, prop, set, pose, character or effect that the skill's library doesn't have yet, add it to the library itself, the way the skill says new pieces are added (its library file, its list of things / poses, and its own test), not as one-off code inside this video's own files. Draw it in the same look as the existing pieces and keep it general (no words, names or details that only this story uses), so later videos can reuse it. Don't change or remove existing pieces. If you added anything, write /work/output/library.json:
{{"added": [{{"name": "short name", "what": "one line: what it is and how to use it"}}], "files": ["every library file you changed or added, as a path relative to {skill_dir}"]}}
List only library files, never this video's own plan, script, film or sound files. Run the skill's own checks after adding. Skip library.json if you added nothing."""

NOTES_RULE = ("Before you call done, write /work/NOTES.md for whoever edits this video later: which files make the video, "
              "the exact commands to render and to mix the sound, and one line per shot with its time range and what it shows.")


BROWSER_HINTS = re.compile(r"three\.js|three\.module|webgl|puppeteer|playwright|headless|chrome|<canvas|getContext\(", re.I)


def draws_in_browser(skill_dir: Path) -> bool:
    """A kit style whose pictures are drawn by a web page (three.js / canvas). Only picks the prompt;
    the agent itself decides by writing draw.json."""
    if not any(skill_dir.rglob("*.html")):
        return False
    for f in list(skill_dir.rglob("*.md"))[:40] + list(skill_dir.rglob("*.mjs"))[:40] + list(skill_dir.rglob("*.html"))[:10]:
        try:
            if BROWSER_HINTS.search(f.read_text(errors="ignore")[:200_000]):
                return True
        except OSError:
            pass
    return False


def browser_prompt(skill_dir: Path, info: dict) -> str:
    return f"""THIS SKILL DRAWS ITS PICTURES IN A WEB BROWSER. There is no browser on this machine and you must NOT draw, render or screenshot any frame or still: the creator's own device draws the video in their browser from your plan, after you finish. Node 22 and Python (numpy, scipy) are installed for the skill's other tools. Do this instead of rendering:
1. Follow the skill up to the step where it would draw: write its plan / film files for THIS voiceover and run its own checks until they pass (that replaces looking at stills). Keep the skill's normal, full-quality settings: the creator's graphics card does the drawing.
2. Sound: make the complete final soundtrack the way the skill does (voice, effects, music, its own mixer), exactly {info['duration']} s long or the plan's length. If its mixer needs a video file, give it a black silent video of the right size, fps and length (ffmpeg -f lavfi -i color=black:s=WxH:r=FPS:d=SECONDS) and take the audio out of its result. Save it as /work/output/audio.m4a (AAC).
3. Write /work/output/draw.json, how the browser draws the video:
   {{"page": "...", "fps": 24, "width": 720, "height": 1280, "duration": 45.2, "ready": "...", "draw": "...", "canvas": "..."}}
   - page: the HTML page that draws, as a path relative to {skill_dir} (e.g. "kit/page.html?film=../films/x/film.js&w=720&h=1280"), with the query string the skill's own render tool passes. The folder {skill_dir} is served as-is by a web server, so the page's relative links work, but a path inside the query must NOT start with "/": write it relative to the file that loads it (a module's import() resolves from that module's own folder).
   - fps, width, height: what the skill's own render step uses. duration: the video length in seconds.
   - ready: a JavaScript expression that is true once the page has loaded the video (e.g. "window.ready").
   - draw: a JavaScript expression that draws the picture at time t in seconds (e.g. "render(t)"); it may return a promise.
   - canvas: a JavaScript expression for the canvas that holds the finished picture (e.g. "C" or "document.querySelector('canvas')").
   Read the skill's own render tool to see exactly how it drives the page, and copy that.
4. Check that draw.json, audio.m4a and the plan files exist, then call done. Do not make final.mp4.
Be quick and cheap: this should take a few minutes. Read only the files the skill tells you to, write the plan once, fix only what the checks name. Call progress with a short note at each stage (the creator sees it). Before done, write /work/NOTES.md: the plan files and the exact commands that made the plan and the sound."""


WORK_RULE = """HOW TO WORK CHEAPLY: every step re-sends the whole conversation, so the number of steps and the size of tool outputs are what this video costs.
- Read everything you need in as few steps as possible: several read_file calls in ONE reply, not one file per reply. SKILL.md is already below; don't read it again.
- Skim big files with bash (grep -n, head, sed -n 'a,bp') instead of reading them whole, and pipe long command output through tail -n 40.
- Write each plan file once, complete, then run the skill's checks. Fix only what a check names, with edit_file, not by rewriting whole files.
- Do several independent things in one reply (e.g. write the plan and the sound cues, then run both checks in one bash call)."""


def skill_preload(skill_dir: Path, limit: int = 40_000) -> str:
    """SKILL.md and the folder's file list, put into the cached system prompt so the agent doesn't spend steps on them."""
    try:
        text = (skill_dir / "SKILL.md").read_text(errors="replace")
    except OSError:
        return ""
    files = sorted(str(p.relative_to(skill_dir)) for p in skill_dir.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and "node_modules" not in p.parts)
    listing = "\n".join(files[:300]) + (f"\n... and {len(files) - 300} more" if len(files) > 300 else "")
    return (f"\n\n<file path=\"{skill_dir}/SKILL.md\">\n{text[:limit]}\n</file>\n\n"
            f"Files in {skill_dir}:\n{listing}")


def system_prompt(skill_dir: Path, info: dict) -> str:
    browser = browser_prompt(skill_dir, info) if draws_in_browser(skill_dir) else ""
    RENDER_PART = f"""Deliver /work/output/final.mp4 (the format the skill asks for; if it does not say: 1080x1920, H.264, AAC, voice on top). Work inside /work (scratch space is yours). Run the skill's setup once if it has one. Check stills before the full render, fix what looks wrong, then render once and check the result with ffprobe and a few frames. Use every CPU core for the render (several processes) when the skill shows how.

You have about {int(MAX_MINUTES)} minutes in total, so do not loop on polish: one round of stills, fixes, then the full render. Call progress with a short note at each stage (the creator sees it). {NOTES_RULE} Call done when final.mp4 is ready."""
    return f"""You are the animation renderer inside SwipeUp Animation. A creator uploaded their own animation skill; your job is to make ONE finished video with it, exactly the way they would on their own computer with Claude Code.

The skill folder is {skill_dir} . Its SKILL.md is at the end of these instructions: follow it. Its workflow, style rules, file names and tools win over anything you would do by default. Copy the closest worked example in the skill rather than starting from scratch.

Inputs (already prepared from the creator's Studio project, in /work/input):
- script.txt: the script as spoken.
- beats.json: the script split into beats.
- voice.wav: the final voiceover (44.1 kHz mono), already recorded and levelled. Do NOT re-record, cut or tighten it unless the skill says the take must be edited.
- words.json: word timings [start_s, end_s, word] (lowercase, no punctuation) from the voice engine. words_display.json: same with the original spelling and punctuation.
  These timings are exact, so if the skill's workflow aligns or transcribes audio to get word times, you can use words.json instead (convert it to whatever format the skill's files expect).
Voice length {info['duration']} s, {info['words']} words.
This machine has no internet. If the skill records its own voice or calls a voice or other outside service, use voice.wav and words.json instead, in the format the skill accepts for an own recording (resample and split it as needed, keep every word). If the skill writes its own script or story, everything spoken comes from script.txt as it is; follow the skill for everything else (pictures, shots, captions, sound).

{browser or RENDER_PART}

{LIBRARY_RULE.format(skill_dir=skill_dir)}

{WORK_RULE}

There is no human to ask: decide yourself.{skill_preload(skill_dir)}"""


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
        ctx["api"].step(args.get("note", "")); return "ok"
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


KEEP_RECENT = 4            # the last few messages always stay whole
PRUNE_AT = 60_000          # chars of old, prunable text before one prune pass (keeps the prompt cache stable in between)


def _prunable(m: dict) -> int:
    n = 0
    for b in m["content"] if isinstance(m["content"], list) else []:
        if not isinstance(b, dict) or b.get("pruned"):
            continue
        if b.get("type") == "tool_result":
            c = b.get("content")
            n += len(c) if isinstance(c, str) and len(c) > 1200 else (20_000 if isinstance(c, list) else 0)
        elif b.get("type") == "tool_use" and b.get("name") in ("write_file", "edit_file"):
            n += sum(len(str(v)) for k, v in b.get("input", {}).items() if k in ("content", "old", "new") and len(str(v)) > 600)
    return n


def prune_history(messages: list) -> int:
    """Each step re-sends the whole conversation, so old file reads, check outputs, pictures and
    the text of files already written are cut to a short note once they pile up. Returns chars cut."""
    old = messages[1:-KEEP_RECENT] if len(messages) > KEEP_RECENT + 1 else []
    if sum(_prunable(m) for m in old) < PRUNE_AT:
        return 0
    cut = 0
    for m in old:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if not isinstance(b, dict) or b.get("pruned"):
                continue
            if b.get("type") == "tool_result":
                c = b.get("content")
                if isinstance(c, list):
                    b["content"] = "[picture viewed earlier, removed to save space]"
                    cut += 20_000
                elif isinstance(c, str) and len(c) > 1200:
                    b["content"] = c[:400] + f"\n[... {len(c) - 600} chars of this older output removed to save space; read or run it again if you need it ...]\n" + c[-200:]
                    cut += len(c) - 600
                else:
                    continue
                b["pruned"] = True
            elif b.get("type") == "tool_use" and b.get("name") in ("write_file", "edit_file"):
                inp = b.get("input", {})
                for k in ("content", "old", "new"):
                    v = inp.get(k)
                    if isinstance(v, str) and len(v) > 600:
                        inp[k] = v[:200] + f"\n[... {len(v) - 200} chars, saved in the file; read it if you need it ...]"
                        cut += len(v) - 200
                b["pruned"] = True
    return cut


def _api_messages(messages: list) -> list:
    """The conversation without our bookkeeping keys."""
    return [{"role": m["role"], "content": [{k: v for k, v in b.items() if k != "pruned"} if isinstance(b, dict) else b
                                            for b in m["content"]] if isinstance(m["content"], list) else m["content"]}
            for m in messages]


class CannotDo(Exception):
    """The edit agent said the request can't be done (shown to the creator)."""


def claude_client(api):
    """Anthropic SDK pointed at swipeup-api's proxy. Plain-number timeout: the SDK
    runs on its own httpx fork and refuses an httpx.Timeout object."""
    return anthropic.Anthropic(base_url=f"{API_URL}/sandbox", api_key=api.token, max_retries=3, timeout=900.0)


def _tool_label(a: dict) -> str:
    return str(a.get("path") or a.get("command") or a.get("note") or a.get("summary") or "")[:100]


def run_agent(api, rid, system_text: str, first: str, tools=None, max_minutes: float = MAX_MINUTES, max_turns: int = MAX_TURNS,
              model: str = MODEL) -> str:
    # Claude goes through swipeup-api: it adds the key, sets the model and stops at the cost cap.
    client = claude_client(api)
    ctx = {"api": api, "rid": rid, "done": None, "cannot": None, "edit": tools is not None and tools is not TOOLS}
    messages = [{"role": "user", "content": [{"type": "text", "text": first}]}]
    usage = {"in": 0, "out": 0, "cost": 0.0}
    steps = ctx["steps"] = api.steps = []     # per-step cost, sent with finish (renders.steps)
    t0 = time.monotonic()
    system = [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]
    tools = tools or TOOLS
    for turn in range(max_turns):
        left = max_minutes - (time.monotonic() - t0) / 60
        if left <= 0:
            raise RuntimeError("ran out of time")
        if left < 8 and turn % 5 == 0:
            messages[-1]["content"].append({"type": "text", "text": f"[{left:.0f} minutes left: finish the render and call done now.]"})
        cut = prune_history(messages)
        _move_cache_mark(messages)
        try:
            with client.messages.stream(model=model, max_tokens=32000, system=system, tools=tools,
                                        messages=_api_messages(messages)) as stream:
                msg = stream.get_final_message()
        except anthropic.APIStatusError as exc:
            if exc.status_code == 402:
                raise RuntimeError("this video used up its AI budget") from exc
            raise
        u = msg.usage
        cin = (u.input_tokens or 0); cw = getattr(u, "cache_creation_input_tokens", 0) or 0; cr = getattr(u, "cache_read_input_tokens", 0) or 0
        usage["in"] += cin + cw + cr; usage["out"] += u.output_tokens or 0
        p_in, p_out = PRICES.get(model, (4, 20))
        step_cost = (cin * p_in + cw * p_in * 1.25 + cr * p_in * 0.05 + (u.output_tokens or 0) * p_out) / 1e6
        usage["cost"] += step_cost
        steps.append({"turn": turn, "s": round(time.monotonic() - t0), "in": cin, "cache_write": cw, "cache_read": cr,
                      "out": u.output_tokens or 0, "cost": round(step_cost, 4), "pruned": cut,
                      "tools": [f"{b.name} {_tool_label(b.input)}"[:120] for b in msg.content if b.type == "tool_use"]})
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in msg.content]})
        calls = [b for b in msg.content if b.type == "tool_use"]
        if not calls:
            if (WORK / "output" / "final.mp4").exists() or (WORK / "output" / "draw.json").exists():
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

def _inside_work(p: Path) -> bool:
    """A real file under /work (the skill's code could plant symlinks to elsewhere)."""
    try:
        return not p.is_symlink() and p.resolve().is_relative_to(WORK.resolve())
    except OSError:
        return False


def finish_upload(api) -> None:
    out = WORK / "output" / "final.mp4"
    if not out.exists() or not _inside_work(out) or out.stat().st_size < 10000:
        raise RuntimeError("no final.mp4 was made")
    if out.stat().st_size > 80 * 1024 * 1024:  # keep downloads sane
        small = WORK / "output" / "final_small.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(small)], check=True)
        out = small
    api.upload("final.mp4", out)
    # keep the work files (code, plan, mix) for later edits; skip frames, audio and the skill itself
    zpath = WORK / "tmp" / "work.zip"
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in WORK.rglob("*"):
            rel = p.relative_to(WORK)
            if p.suffix in (".py", ".json", ".txt", ".md", ".sh", ".js", ".html") and rel.parts[0] not in ("home", "tmp", "output") \
                    and _inside_work(p) and p.is_file() and p.stat().st_size < 2_000_000:
                zf.write(p, str(rel))
    api.upload("work.zip", zpath)


SITE_SKIP = {".wav", ".mp3", ".flac", ".ogg", ".aiff", ".aif", ".m4a", ".mp4", ".mov", ".zip", ".npz", ".npy", ".pt", ".onnx", ".pkl"}


def finish_draw_upload(api, skill_dir: Path) -> dict:
    """Kit style: upload the skill folder with the video's plan (site.zip, what the browser loads)
    and the soundtrack; returns draw.json for the API."""
    out = WORK / "output"
    draw_file, audio = out / "draw.json", out / "audio.m4a"
    if not _inside_work(draw_file) or not _inside_work(audio) or audio.stat().st_size < 1000:
        raise RuntimeError("the plan or the soundtrack is missing")
    draw = json.loads(draw_file.read_text())
    if not isinstance(draw, dict):
        raise RuntimeError("draw.json is not an object")
    page = str(draw.get("page", "")).split("?")[0]
    if not page or not (skill_dir / page).is_file():
        raise RuntimeError(f"draw.json names a page that doesn't exist: {page}")
    zpath = WORK / "tmp" / "site.zip"
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in skill_dir.rglob("*"):
            if p.is_file() and _inside_work(p) and p.suffix.lower() not in SITE_SKIP and p.stat().st_size < 30_000_000 \
                    and "__pycache__" not in p.parts and "node_modules" not in p.parts:
                zf.write(p, str(p.relative_to(skill_dir)))
    api.upload("site.zip", zpath)
    api.upload("audio.m4a", audio)
    try:   # plan + code for later edits, like a drawn video
        wz = WORK / "tmp" / "work.zip"
        with zipfile.ZipFile(wz, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in WORK.rglob("*"):
                rel = p.relative_to(WORK)
                if p.suffix in (".py", ".json", ".txt", ".md", ".sh", ".js", ".mjs", ".html") and rel.parts[0] not in ("home", "tmp") \
                        and _inside_work(p) and p.is_file() and p.stat().st_size < 2_000_000:
                    zf.write(p, str(rel))
        api.upload("work.zip", wz)
    except Exception as exc:
        log.warning("work.zip upload failed: %s", exc)
    return draw


LIB_EXT = {".js", ".mjs", ".ts", ".py", ".json", ".md", ".txt", ".svg", ".css", ".html", ".glsl", ".yaml", ".yml"}


def file_hashes(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


def library_update(skill_dir: Path, style_zip: bytes, before: dict) -> tuple[dict, Path] | None:
    """New pieces the agent added to the style's library (output/library.json) -> the style zip with
    those files swapped in, so the next video of this style has them. Only listed library files that
    really changed go back; this video's own films / plans never do."""
    lib_file = WORK / "output" / "library.json"
    if not lib_file.is_file() or not _inside_work(lib_file):
        return None
    try:
        lib = json.loads(lib_file.read_text())
    except ValueError:
        log.warning("library.json is not JSON")
        return None
    root = WORK / "skill"
    added = [{"name": str(a.get("name", ""))[:60], "what": str(a.get("what", ""))[:200]}
             for a in (lib.get("added") or []) if isinstance(a, dict) and a.get("name")][:20]
    files = {}
    for f in (lib.get("files") or [])[:40]:
        p = (skill_dir / str(f)).resolve()
        try:
            rel = str(p.relative_to(root.resolve()))
        except ValueError:
            continue
        parts = Path(rel).parts
        if (not p.is_file() or p.suffix.lower() not in LIB_EXT or p.stat().st_size > 2_000_000
                or {"films", "film", "output", "node_modules", "__pycache__"} & {x.lower() for x in parts}):
            continue
        if hashlib.sha256(p.read_bytes()).hexdigest() != before.get(rel):
            files[rel] = p
    if not added or not files:
        return None
    out = WORK / "tmp" / "style.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(style_zip)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for i in src.infolist():
            if i.filename not in files:
                dst.writestr(i, src.read(i))
        for rel, p in files.items():
            dst.write(p, rel)
    log.info("style library: %s in %s", [a["name"] for a in added], list(files))
    return {"added": added, "files": sorted(files)}, out


def send_library(api, skill_dir: Path, style_zip: bytes, before: dict) -> dict | None:
    try:
        up = library_update(skill_dir, style_zip, before)
        if up is None:
            return None
        api.upload("style.zip", up[1])
        return up[0]
    except Exception as exc:   # the video still ships without it
        log.warning("style library not saved: %s", exc)
        return None


def restore_work(api, parent: dict) -> None:
    """Unpack the parent render's work files into /work, over the fresh skill
    (skills like Anmol's keep the per-video code, rNNN.py, inside the skill
    folder). Input/output are rebuilt, not restored."""
    zf = zipfile.ZipFile(api.download(parent["work_url"], WORK / "tmp" / "prev_work.zip"))
    for i in zf.infolist():
        n = i.filename
        parts = n.split("/")
        if i.is_dir() or n.startswith("/") or ".." in parts or parts[0] in ("input", "output", "home", "tmp"):
            continue
        target = WORK / n
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(i) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)


def fetch_previous(api, parent: dict) -> Path:
    """The parent's uncut video, so an edit can re-render one shot and splice it in."""
    if not parent.get("video_url"):
        raise RuntimeError("the earlier video is missing")
    return api.download(parent["video_url"], WORK / "prev" / "final.mp4")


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

    def _upload(self, path: str, data: bytes, ctype: str) -> None:
        raise RuntimeError("no uploader")   # process() passes api.live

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


def previous_words(parent: dict) -> list:
    """Word timings of the voiceover the parent video was made with (the server reads renders.inputs)."""
    out = parent.get("prev_words") or []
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


def carry_cuts(api, parent: dict) -> bool:
    """Put the parent's timeline cuts on top of the new video (uploaded as edited.mp4)."""
    segments = parent.get("edit_segments")
    if isinstance(segments, str):
        segments = json.loads(segments)
    if not segments:
        return False
    src = WORK / "output" / "final_small.mp4"
    if not src.exists():
        src = WORK / "output" / "final.mp4"
    dst = WORK / "tmp" / "carry_cut.mp4"
    cut_video(src, dst, segments)
    api.upload("edited.mp4", dst)
    return True


def main() -> int:
    token = os.environ.get("SANDBOX_TOKEN")
    if not token:
        log.error("no SANDBOX_TOKEN: this job is started by swipeup-api, one execution per user")
        return 0
    api = Api(token)
    try:
        return _main(api)
    finally:
        api.bye()


def _main(api) -> int:
    t0 = time.monotonic()
    job = api.claim()
    code = process(api, job) if job is not None else 0
    if job is None:
        log.info("nothing queued")
    # stay up for this user's chat edits (a fresh execution needs ~1.5 min to start)
    idle_since = time.monotonic()
    while True:
        if TASK_TIMEOUT - (time.monotonic() - t0) < EDIT_MAX_MINUTES * 60 + 300:
            return code
        try:
            job = api.claim(edits_only=True)
        except Exception as exc:
            log.info("ticket ended: %s", exc)
            return code
        if job is not None:
            process(api, job)
            idle_since = time.monotonic()
            continue
        if time.monotonic() - idle_since > LINGER_SECONDS:
            log.info("no edits for %ds, exiting", LINGER_SECONDS)
            return code
        time.sleep(2)


def process(api, job: dict) -> int:
    rid, uid, parent_id, kind = job["render_id"], job["user_id"], job.get("parent_id"), job.get("kind")
    api.steps = []
    parent, instruction, at_sec, changes = job.get("parent") or {}, job.get("instruction"), job.get("at_sec"), job.get("changes")
    log.info("render %s project %s%s", rid, job["project_id"], f" (edit of {parent_id})" if parent_id else "")
    try:
        if WORK.exists():
            shutil.rmtree(WORK)
        (WORK / "output").mkdir(parents=True)
        (WORK / "tmp").mkdir()
        api.step("Loading your style")
        style_zip = api.download(job["style_url"], WORK / "tmp" / "skill.zip").read_bytes()
        skill_dir = safe_extract(style_zip, WORK / "skill")
        before = file_hashes(WORK / "skill")
        (WORK / "tmp" / "skill.zip").unlink()
        api.step("Preparing the voiceover")
        info = build_inputs(api, job, WORK / "input")
        _clean_env()   # creates home/ before _give hands /work over
        if parent_id and kind == "redo":
            api.step("Opening your video's files")
            fresh = skill_snapshot(skill_dir)
            restore_work(api, parent)
            _give(WORK)
            run_setup(skill_dir)
            prev_words = previous_words(parent)
            text = redo_prompt(skill_dir, info, changes or {}, prev_words, code_files(fresh))
            summary = run_agent(api, rid, text, "Update the video to the new voiceover now.", tools=EDIT_TOOLS,
                                max_minutes=EDIT_MAX_MINUTES, max_turns=EDIT_MAX_TURNS, model=EDIT_MODEL)
        elif parent_id:
            api.step("Opening your video's files")
            fresh = skill_snapshot(skill_dir)
            restore_work(api, parent)
            prev = fetch_previous(api, parent)
            (WORK / "splice.sh").write_text(SPLICE_SH)
            _give(WORK)
            run_setup(skill_dir)
            shot = find_shot(fresh, at_sec)
            history = [tuple(h) for h in parent.get("history") or []]
            text = edit_prompt(skill_dir, info, instruction or "", at_sec, history, words_near(WORK / "input", at_sec),
                               shot_block(shot, video_fps(prev)))
            summary = run_agent(api, rid, text, "Make the change now.", tools=EDIT_TOOLS,
                                max_minutes=EDIT_MAX_MINUTES, max_turns=EDIT_MAX_TURNS, model=EDIT_MODEL)
        else:
            _give(WORK)
            api.step("Reading your skill")
            live = Progress(rid, uid, info, upload=lambda path, data, ctype: api.live(path.rsplit("/", 1)[1], data)).start("planning")
            try:
                summary = run_agent(api, rid, system_prompt(skill_dir, info), "Make the video now. SKILL.md is in your instructions; read the other files it tells you to (together, in one step).")
            finally:
                live.stop("finishing")
        if not parent_id and (WORK / "output" / "draw.json").exists():
            api.step("Sending the plan to your device")
            draw = finish_draw_upload(api, skill_dir)
            api.finish(True, reply=summary or "", draw=draw, library=send_library(api, skill_dir, style_zip, before))
            log.info("render %s planned for the browser: %s", rid, (summary or "")[:300])
            return 0
        api.step("Uploading the video")
        finish_upload(api)
        cuts = False
        if parent_id and kind != "redo":     # a redo changes the timing, so old cuts don't fit
            api.step("Putting your cuts back")
            cuts = carry_cuts(api, parent)
        library = None if parent_id else send_library(api, skill_dir, style_zip, before)
        api.finish(True, reply=summary or "", cuts=cuts, library=library)
        log.info("render %s done: %s", rid, (summary or "")[:300])
        return 0
    except CannotDo as exc:
        log.info("edit %s declined: %s", rid, exc)
        api.finish(False, error=str(exc))
        return 0
    except Exception as exc:
        log.error("render %s failed: %s\n%s", rid, exc, traceback.format_exc())
        try:
            api.finish(False, error=f"{type(exc).__name__}: {exc}")
        except Exception as exc2:
            log.error("could not report failure of %s: %s", rid, exc2)
        return 1


if __name__ == "__main__":
    sys.exit(main())

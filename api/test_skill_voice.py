"""The voice a skill names is found in the ElevenLabs library and saved for the channel.
No Postgres and no network: a tiny fake keeps the two tables."""
import io
import zipfile
from contextlib import contextmanager

import pytest

import animate
import voice

DENZEL, OTHER = "dhwafD61uVd8h85wAZSE", "Ab3dEf6hIj9kLm2nOp5q"
OWNER = "a" * 64
LIBRARY = [
    {"voice_id": DENZEL, "public_owner_id": OWNER, "name": "Denzel - Deep and warm", "gender": "male", "rate": 1, "cloned_by_count": 9},
    {"voice_id": OTHER, "public_owner_id": OWNER, "name": "Denzela", "rate": 1, "cloned_by_count": 99},
    {"voice_id": "Zz3dEf6hIj9kLm2nOp5q", "public_owner_id": OWNER, "name": "Pricey", "rate": 3},
]


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, t in files.items():
            zf.writestr(n, t)
    return buf.getvalue()


def _named(files):
    return animate.inspect_skill_zip(_zip(files))["voices"]


@pytest.mark.parametrize("md", [
    f"---\nname: a\nvoice: {DENZEL}\n---\n",
    f"---\nname: a\nvoice: ElevenLabs {DENZEL}\n---\n",
    f"---\nname: a\n---\nUse `voice_id`: `{DENZEL}`.",
    f"---\nname: a\n---\nPOST https://api.elevenlabs.io/v1/text-to-speech/{DENZEL}/with-timestamps",
    f"---\nname: a\n---\nhttps://elevenlabs.io/app/voice-library?voiceId={DENZEL}",
])
def test_id_in_skill_md(md):
    assert _named({"s/SKILL.md": md}) == [DENZEL]


def test_id_in_other_files_and_env():
    md = "---\nname: a\n---\nhello"
    assert _named({"s/SKILL.md": md, "s/tools/say.py": f'VOICE_ID = "{DENZEL}"'}) == [DENZEL]
    assert _named({"s/SKILL.md": md, "s/config.json": '{"voiceId": "%s"}' % DENZEL}) == [DENZEL]
    assert _named({"s/SKILL.md": md, "s/run.sh": f"export ELEVENLABS_VOICE_ID={DENZEL}"}) == [DENZEL]


def test_names_and_order():
    assert _named({"s/SKILL.md": "---\nname: a\nvoice: Denzel (ElevenLabs)\n---\n"}) == ["Denzel"]
    assert _named({"s/SKILL.md": "---\nname: a\n---\n**ElevenLabs voice:** Denzel\n"}) == ["Denzel"]
    # SKILL.md goes before what lies in another file
    assert _named({"s/SKILL.md": "---\nname: a\n---\nElevenLabs voice: Denzel", "s/a.py": f'voice_id="{OTHER}"'}) == ["Denzel", OTHER]


def test_a_described_voice_does_not_hide_the_id():
    assert _named({"s/SKILL.md": f"---\nname: a\nvoice: calm and slow\n---\nvoice_id: {DENZEL}"}) == ["calm and slow", DENZEL]


def test_no_voice_named():
    assert _named({"s/SKILL.md": "---\nname: a\n---\nThe voice: calm and slow. voice_id: YOUR_VOICE_ID_GOES_HERE", "s/a.js": "const voice = say(line)"}) == []


@pytest.fixture
def db(monkeypatch):
    presets = [["calm_narrator", "Calm Narrator", "", "", [], "elevenlabs", "el_calm"]]
    saved, added, searches = {}, [], []

    class Cur:
        rows: list = []

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def fetchone(self): return self.rows[0] if self.rows else None
        def fetchall(self): return self.rows

        def execute(self, sql, args=()):
            if sql.startswith("INSERT INTO account_voices"):
                saved[args[0]] = args[1]
            elif sql.startswith("INSERT INTO voice_presets"):
                presets.append([args[0], args[1], args[2], args[3], args[4], "elevenlabs", args[5]])
            elif "WHERE voice_id = %s" in sql:
                self.rows = [(1,) for p in presets if p[0] == args[0]]
            else:
                self.rows = [tuple(p) for p in presets]

    class Pool:
        @contextmanager
        def connection(self):
            yield type("Conn", (), {"cursor": lambda s: Cur(), "commit": lambda s: None})()

    def search(params):
        searches.append(params["search"])
        q = params["search"].lower()
        return {"voices": [v for v in LIBRARY if q in v["name"].lower() or q == v["voice_id"].lower()]}

    monkeypatch.setattr(voice, "get_pool", lambda: Pool())
    monkeypatch.setattr(voice, "LIBRARY_SEARCH", search)
    monkeypatch.setattr(voice, "LIBRARY_ADD", lambda o, v, n: added.append(v))
    monkeypatch.setattr(voice, "VOICE_NAME", lambda v: "")
    return saved, added, searches


def test_library_voice_is_added_once_and_saved(db):
    saved, added, searches = db
    for wanted in (DENZEL, "denzel"):   # by id, then by name
        out = voice.select_skill_voice("acc1", [wanted])
        assert out["voice"] == {"voice_id": f"lib_{DENZEL}", "name": "Denzel - Deep and warm"}
    assert saved == {"acc1": f"lib_{DENZEL}"} and added == [DENZEL]
    voice.select_skill_voice("acc2", [DENZEL])           # known now: no new search
    assert saved["acc2"] == f"lib_{DENZEL}" and searches == [DENZEL, "denzel"]


def test_id_the_search_does_not_match(db, monkeypatch):
    saved, added, searches = db
    monkeypatch.setattr(voice, "LIBRARY_SEARCH", lambda p: {"voices": [v for v in LIBRARY if p["search"] in v["name"]]})
    monkeypatch.setattr(voice, "VOICE_NAME", lambda v: "Denzel")
    voice.select_skill_voice("acc1", [DENZEL])
    assert saved == {"acc1": f"lib_{DENZEL}"}


def test_never_a_near_miss_and_never_an_error(db, monkeypatch):
    saved, added, searches = db
    for w in ("Den", "Pricey", "Qq3dEf6hIj9kLm2nOp5q"):
        assert voice.select_skill_voice("acc1", [w]) == {"wanted": w, "voice": None}
    assert voice.select_skill_voice("acc1", []) is None

    def down(p):
        raise voice.VoiceError(502, "down")
    monkeypatch.setattr(voice, "LIBRARY_SEARCH", down)
    assert voice.select_skill_voice("acc1", [DENZEL])["voice"] is None
    assert saved == {} and added == []


def test_second_voice_when_the_first_is_gone(db):
    saved, _, _ = db
    assert voice.select_skill_voice("acc1", ["Gone", "Calm Narrator"])["voice"]["voice_id"] == "calm_narrator"
    assert saved == {"acc1": "calm_narrator"}

"""Kit styles drawn in the creator's browser (migration 0048): no database needed."""
import io
import zipfile

import pytest

import animate
import sandbox

GOOD = {"page": "kit/page.html?film=../films/x/film.js", "fps": 24, "width": 720, "height": 1280, "duration": 45.2,
        "ready": "window.ready", "draw": "render(t)", "canvas": "C"}


def test_clean_draw_keeps_known_keys():
    out = sandbox.clean_draw({**GOOD, "extra": 1})
    assert out == GOOD


@pytest.mark.parametrize("bad", [{"page": "/kit/page.html"}, {"page": "../x.html"}, {"fps": 0}, {"width": True},
                                 {"duration": 9999}, {"draw": None}])
def test_clean_draw_refuses(bad):
    with pytest.raises(ValueError):
        sandbox.clean_draw({**GOOD, **bad})


def test_bridge_goes_after_doctype():
    html = animate._with_bridge(b"<!doctype html><title>x</title>")
    assert html.startswith(b"<!doctype html><script>") and html.endswith(b"<title>x</title>")
    assert animate._with_bridge(b"<p>hi</p>").startswith(b"<script>")


def test_draw_site_serves_from_zip(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("kit/page.html", "<!doctype html><canvas></canvas>")
        zf.writestr("kit/a.js", "export default 1")
    rid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(animate, "GET", lambda path: buf.getvalue())
    animate._site_zip.cache_clear()
    sig = animate._site_sig(rid)
    r = animate.draw_site(rid, sig, "kit/a.js")
    assert r.body == b"export default 1" and r.media_type == "text/javascript"
    assert b"createImageBitmap" in animate.draw_site(rid, sig, "kit/page.html").body
    for path, s in (("kit/a.js", "0" * 32), ("../etc/passwd", sig), ("kit/none.js", sig)):
        with pytest.raises(animate.HTTPException):
            animate.draw_site(rid, s, path)

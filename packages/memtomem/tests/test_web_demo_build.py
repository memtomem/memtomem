"""The browser-only Web UI demo build (``tools/web-demo``).

The deploy job records the demo's API answers from a real ``mm web`` and
smoke-tests the result in Chromium; these checks catch, without a browser, an
``index.html`` change that would break the static build, and a corpus note
that is not marked synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_DEMO = _ROOT / "tools" / "web-demo"
_STATIC = _ROOT / "packages" / "memtomem" / "src" / "memtomem" / "web" / "static"


def _load_build():
    spec = importlib.util.spec_from_file_location("web_demo_build", _DEMO / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_index_rewrite_keeps_every_asset_relative_and_loads_the_api_layer_first() -> None:
    html = _load_build().rewrite_index((_STATIC / "index.html").read_text(encoding="utf-8"))

    assert not re.search(r'\s(?:href|src)="/(?!/)', html), "a root-relative asset is left"
    mock = html.index('<script src="demo/mock-api.js">')
    first_ui_script = min(m.start() for m in re.finditer(r'<script src="(?!demo/)', html))
    assert mock < first_ui_script
    assert 'class="mm-demo-banner"' in html
    for asset in re.findall(r'\s(?:href|src)="([^"#?]+)', html):
        if asset.startswith(("http", "demo/")):
            continue
        assert (_STATIC / asset).is_file(), f"index.html points at a missing file: {asset}"


def test_build_copies_the_ui_and_the_demo_layer(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures.json"
    fixtures.write_text(
        json.dumps(
            {
                "schema": 1,
                "recorded_at": "2026-01-01T00:00:00Z",
                "home": "/home/demo",
                "responses": {"GET /api/system/ui-mode": {"status": 200, "body": {"mode": "prod"}}},
            }
        ),
        encoding="utf-8",
    )
    site = tmp_path / "site"

    _load_build().build(fixtures, site)

    for name in ("app.js", "style.css", "locales/en.json", "locales/ko.json", ".nojekyll"):
        assert (site / name).is_file(), name
    for name in ("mock-api.js", "demo.css", "fixtures.json"):
        assert (site / "demo" / name).is_file(), name
    assert (site / "app.js").read_bytes() == (_STATIC / "app.js").read_bytes()
    assert 'src="app.js?' in (site / "index.html").read_text(encoding="utf-8")


def test_build_refuses_empty_fixtures(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures.json"
    fixtures.write_text(json.dumps({"responses": {}}), encoding="utf-8")

    with pytest.raises(SystemExit, match="no recorded responses"):
        _load_build().build(fixtures, tmp_path / "site")


@pytest.mark.parametrize("note", sorted((_DEMO / "corpus").rglob("*.md")), ids=lambda p: p.name)
def test_every_corpus_note_says_it_is_synthetic(note: Path) -> None:
    text = note.read_text(encoding="utf-8")
    assert "Synthetic demo" in text or "합성 데모" in text, note

"""Build the browser-only Web UI demo as a static site.

Copies the real ``mm web`` static files unchanged, adds ``demo/`` (the
in-browser API layer, its banner and the recorded ``fixtures.json`` from
``record.py``), and rewrites only ``index.html``: root-relative asset paths
become relative so the site works under any sub-path (GitHub Pages serves it
at ``/<repo>/``), the API layer loads before the UI's own scripts, and a
banner says that the data is synthetic.

Usage (from the repository root)::

    uv run python tools/web-demo/build.py --fixtures build/web-demo/fixtures.json \\
        --out build/web-demo/site
    python -m http.server -d build/web-demo/site 8000   # then open http://127.0.0.1:8000/

Standard library only, so the deploy job needs nothing but Python.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
STATIC = REPO_ROOT / "packages" / "memtomem" / "src" / "memtomem" / "web" / "static"

HEAD_INJECT = """\
  <meta name="description" content="Interactive demo of the memtomem Web UI with synthetic data." />
  <link rel="stylesheet" href="demo/demo.css" />
  <script src="demo/mock-api.js"></script>
"""

BANNER = """\
  <div class="mm-demo-banner" role="note">
    <span data-demo-lang="en"><strong>Demo</strong> · synthetic data in your browser only;
      changes reset on reload. <a href="https://github.com/memtomem/memtomem#install">Install memtomem</a>
      to use it with your own notes.</span>
    <span data-demo-lang="ko" hidden><strong>데모</strong> · 브라우저 안에서만 동작하는 합성 데이터입니다.
      새로고침하면 초기화됩니다. 내 노트로 쓰려면
      <a href="https://github.com/memtomem/memtomem/blob/main/README.ko.md">memtomem을 설치</a>하세요.</span>
  </div>
"""

# Root-relative ``href``/``src`` values (``/app.js``), not protocol-relative
# ones (``//host``).
_ROOT_RELATIVE = re.compile(r'(\s(?:href|src)=")/(?!/)')


def rewrite_index(html: str) -> str:
    out, n = _ROOT_RELATIVE.subn(r"\1", html)
    if n == 0:
        raise SystemExit("index.html has no root-relative assets; did its layout change?")
    out = out.replace("<title>memtomem</title>", "<title>memtomem · Web UI demo</title>", 1)
    if "</head>" not in out or "<body>" not in out:
        raise SystemExit("index.html has no </head> or <body>; did its layout change?")
    # The API layer has to be in place before any UI script runs: some call
    # the API while they load.
    first_script = out.find("<script")
    if first_script != -1 and first_script < out.find("</head>"):
        raise SystemExit("index.html now loads a script in <head>; inject the API layer before it.")
    out = out.replace("</head>", HEAD_INJECT + "</head>", 1)
    out = out.replace("<body>\n", "<body>\n" + BANNER, 1)
    return out


def build(fixtures: Path, out: Path) -> None:
    data = json.loads(fixtures.read_text(encoding="utf-8"))
    if not data.get("responses"):
        raise SystemExit(f"{fixtures} has no recorded responses; run record.py first.")
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(STATIC, out)
    index = out / "index.html"
    index.write_text(rewrite_index(index.read_text(encoding="utf-8")), encoding="utf-8")
    demo = out / "demo"
    demo.mkdir()
    for name in ("mock-api.js", "demo.css"):
        shutil.copy2(HERE / name, demo / name)
    (demo / "fixtures.json").write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    # Pages would otherwise run the site through Jekyll, which skips some files.
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Built the Web UI demo in {out} ({len(data['responses'])} recorded responses)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixtures", type=Path, required=True, help="record.py's output")
    parser.add_argument("--out", type=Path, required=True, help="site directory to (re)create")
    args = parser.parse_args()
    build(args.fixtures, args.out)


if __name__ == "__main__":
    main()

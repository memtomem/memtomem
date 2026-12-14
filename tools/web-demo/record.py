"""Record the API responses the browser-only Web UI demo replays.

The demo (``build.py``) serves the real ``mm web`` static files with a small
in-browser API layer instead of a server. This script produces what that
layer replays: it indexes the synthetic corpus in ``corpus/`` into a
throwaway ``HOME``, starts the real ``mm web`` against it, walks every tab
and Settings section in headless Chromium, and saves each JSON response the
page asked for. Because the responses come from the real server, the demo
stays in step with the routes' shapes; nothing here is hand-written API data.

Only the synthetic corpus is ever indexed: ``HOME`` and ``USERPROFILE`` point
at a fresh temporary directory, every ``MEMTOMEM_*`` variable is dropped, and
the recording fails if the real home, the repository path or the temporary
path survives the rewrite to ``/home/demo``.

Usage (from the repository root, after ``uv sync``)::

    uv run playwright install chromium   # once
    uv run python tools/web-demo/record.py --out build/web-demo/fixtures.json

``--chromium PATH`` (or ``MM_DEMO_CHROMIUM``) launches a Chromium binary of
your own instead of Playwright's download.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
CORPUS = HERE / "corpus"
DEMO_HOME = "/home/demo"
PROJECT_NAME = "pinecrest-planner"

# Main tabs, in nav order. Tags and Timeline only show in Advanced mode, which
# the crawl turns on before the page loads.
TABS = ["home", "search", "sources", "context-gateway", "index", "tags", "timeline", "settings"]
# Queries run through the real search box so the history the demo shows was
# made by the real pipeline. The demo answers new queries itself.
SEARCH_QUERIES = ["websocket reconnect", "session cookie", "flaky test"]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMTOMEM_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CACHE_HOME=str(home / ".cache"),
        NO_COLOR="1",
    )
    return env


def _mm() -> list[str]:
    exe = Path(sys.executable).with_name("mm")
    if exe.exists():
        return [str(exe)]
    found = shutil.which("mm")
    if not found:
        raise SystemExit("`mm` not found; run this with the workspace's Python (`uv run`).")
    return [found]


def _run(args: list[str], env: dict[str, str], cwd: Path) -> None:
    proc = subprocess.run(args, env=env, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"{' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")


def seed_home(home: Path) -> Path:
    """Copy the corpus into ``home`` and index it. Returns the project dir."""
    memories = home / "memories"
    shutil.copytree(CORPUS / "memories", memories)
    shutil.copytree(CORPUS / "home", home, dirs_exist_ok=True)
    # The canonical Store holds the same artifacts the runtime dirs do, so the
    # Connections tab shows them as managed rather than as untracked copies.
    for kind in ("skills", "agents", "commands"):
        src = home / ".claude" / kind
        if src.is_dir():
            shutil.copytree(src, home / ".memtomem" / kind, dirs_exist_ok=True)
    project = home / "projects" / PROJECT_NAME
    project.mkdir(parents=True)
    # The same artifacts at project scope, which the Connections tab opens on.
    for store in (".claude", ".memtomem"):
        for kind in ("skills", "agents", "commands"):
            src = home / store / kind
            if src.is_dir():
                shutil.copytree(src, project / store / kind)

    env = _clean_env(home)
    mm = _mm()
    _run(
        [
            *mm,
            "init",
            "--non-interactive",
            "--preset",
            "minimal",
            "--memory-dir",
            str(memories),
            "--auto-ns",
            "--mcp",
            "skip",
        ],
        env,
        project,
    )
    _run([*mm, "index", str(memories)], env, project)
    _spread_dates(home / ".memtomem" / "memtomem.db", memories)
    return project


def _spread_dates(db_path: Path, memories: Path) -> None:
    """Give each note its own day so Home and Timeline show a history.

    A fresh index stamps every chunk with the same second. Notes are spread
    over the last ten weeks in a fixed order (file names sort by folder, and
    the dated handoff and meeting notes sort by date), newest last.
    """
    files = sorted(str(p) for p in memories.rglob("*.md"))
    now = datetime.now(UTC).replace(microsecond=0)
    con = sqlite3.connect(db_path)
    try:
        for i, path in enumerate(files):
            days_ago = (len(files) - 1 - i) * 5 + (i % 3)
            stamp = (now - timedelta(days=days_ago, hours=i % 7)).isoformat().replace("+00:00", "Z")
            con.execute(
                "UPDATE chunks SET created_at = ?, updated_at = ? WHERE source_file = ?",
                (stamp, stamp, path),
            )
        con.commit()
    finally:
        con.close()


def _wait_for(url: str, proc: subprocess.Popen[bytes], timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"mm web exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.3)
    raise SystemExit(f"mm web did not answer {url} within {timeout:.0f}s")


def crawl(base: str, chromium: str | None) -> dict[str, Any]:
    """Walk the UI and collect ``{"GET /api/...": {"status", "body"}}``."""
    from playwright.sync_api import Response, sync_playwright

    recorded: dict[str, Any] = {}
    errors: list[str] = []

    def keep(resp: Response) -> None:
        req = resp.request
        path = urlsplit(resp.url).path
        if req.method != "GET" or not path.startswith("/api/"):
            return
        if "application/json" not in (resp.headers.get("content-type") or ""):
            return
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 - a body the page could not parse either
            return
        parts = urlsplit(resp.url)
        key = f"GET {parts.path}" + (f"?{parts.query}" if parts.query else "")
        recorded[key] = {"status": resp.status, "body": body}

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium) if chromium else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script(
            "localStorage.setItem('m2m-app-simple','0');"
            "localStorage.setItem('m2m-welcome-dismissed','1');"
        )
        page.on("response", keep)
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def settle(ms: int = 900) -> None:
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(ms)

        page.goto(base)
        page.wait_for_selector("html[data-booted=true]")
        settle()
        for tab in TABS:
            page.click(f".tab-btn[data-tab='{tab}']")
            settle()
            if tab == "search":
                for query in SEARCH_QUERIES:
                    page.fill("#search-input", query)
                    page.press("#search-input", "Enter")
                    settle(600)
            if tab in ("settings", "context-gateway"):
                panel = f"#tab-{tab}"
                sections = page.eval_on_selector_all(
                    f"{panel} button.settings-nav-btn[data-section]",
                    "els => [...new Set(els.filter(e => !e.hidden && e.style.display !== 'none')"
                    "  .map(e => e.dataset.section))]",
                )
                print(f"  {tab}: {sections}", file=sys.stderr)
                for section in sections:
                    page.eval_on_selector(
                        f"{panel} button.settings-nav-btn[data-section='{section}']",
                        "el => el.click()",
                    )
                    settle(500)

        # Entity reads the crawl reaches only by clicking one row each. Ask for
        # every row directly so any source or chunk the visitor opens replays.
        sources = (
            recorded.get("GET /api/sources?limit=10000", {}).get("body", {}).get("sources", [])
        )
        urls: list[str] = []
        for src in sources:
            path = quote(src["path"], safe="")
            urls += [f"/api/chunks?source={path}&limit=100", f"/api/sources/content?path={path}"]
        for url in urls:
            page.evaluate("u => fetch(u).then(r => r.text())", url)
        settle(300)
        chunk_ids = [
            c["id"]
            for key, entry in recorded.items()
            if key.startswith("GET /api/chunks?source=")
            for c in (entry["body"] or {}).get("chunks", [])
        ]
        for cid in chunk_ids:
            for suffix in ("", "/source", "/frontmatter", "/similar?top_k=5"):
                page.evaluate("u => fetch(u).then(r => r.text())", f"/api/chunks/{cid}{suffix}")
        settle(300)
        browser.close()

    if errors:
        raise SystemExit("The real UI threw while recording:\n" + "\n".join(errors))
    return recorded


def scrub(data: Any, replacements: list[tuple[str, str]]) -> Any:
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    for old, new in replacements:
        text = text.replace(json.dumps(old)[1:-1], json.dumps(new)[1:-1])
    return json.loads(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="fixtures.json to write")
    parser.add_argument("--chromium", default=os.environ.get("MM_DEMO_CHROMIUM"))
    args = parser.parse_args()

    real_home = str(Path.home())
    with tempfile.TemporaryDirectory(prefix="mm-web-demo-") as tmp:
        home = Path(tmp).resolve()
        project = seed_home(home)
        port = _free_port()
        base = f"http://127.0.0.1:{port}/"
        env = _clean_env(home)
        proc = subprocess.Popen(
            [*_mm(), "web", "--port", str(port), "--mode", "prod"],
            env=env,
            cwd=project,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_for(base + "api/system/ui-mode", proc)
            recorded = crawl(base, args.chromium)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    replacements = [
        (quote(str(home), safe=""), quote(DEMO_HOME, safe="")),
        (str(home), DEMO_HOME),
        (f"127.0.0.1:{port}", "demo.invalid"),
    ]
    recorded = scrub(recorded, replacements)
    text = json.dumps(recorded, ensure_ascii=False)
    leaks = {str(home), tmp, str(REPO_ROOT), real_home} - {"", "/"}
    for leak in leaks | {quote(p, safe="") for p in leaks}:
        if leak in text:
            raise SystemExit(f"Refusing to write fixtures: {leak!r} is still in a response.")
    fixtures = {
        "schema": 1,
        "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "home": DEMO_HOME,
        "responses": dict(sorted(recorded.items())),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(fixtures, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"Recorded {len(recorded)} responses to {args.out}")


if __name__ == "__main__":
    main()

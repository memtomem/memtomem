"""Check a built Web UI demo in headless Chromium before it is published.

Serves the site under a sub-path, as GitHub Pages does (``/memtomem/``),
opens every main tab, runs a search, adds a memory and finds it again. Fails
on a page error, a console error, a static file that does not load, or an
API request the demo has no answer for.

Usage::

    uv run python tools/web-demo/smoke.py --site build/web-demo/site
"""

from __future__ import annotations

import argparse
import functools
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PREFIX = "/memtomem/"
TABS = ["home", "search", "sources", "context-gateway", "index", "tags", "timeline", "settings"]


class _Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        if not path.startswith(PREFIX):
            return str(Path(self.directory) / "__outside_the_site__")
        return super().translate_path("/" + path[len(PREFIX) :])

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib name
        pass


def run(site: Path, chromium: str | None) -> list[str]:
    from playwright.sync_api import sync_playwright

    handler = functools.partial(_Handler, directory=str(site))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}{PREFIX}"
    problems: list[str] = []
    try:
        with sync_playwright() as p:
            browser = (
                p.chromium.launch(executable_path=chromium) if chromium else p.chromium.launch()
            )
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.add_init_script(
                "localStorage.setItem('m2m-app-simple','0');"
                "localStorage.setItem('m2m-welcome-dismissed','1');"
            )

            def on_console(msg) -> None:  # noqa: ANN001 - playwright ConsoleMessage
                if msg.type == "error" or "[mm demo] no recorded answer" in msg.text:
                    problems.append(f"console {msg.type}: {msg.text}")

            def on_response(resp) -> None:  # noqa: ANN001 - playwright Response
                if resp.status >= 400 and "/api/" not in resp.url:
                    problems.append(f"HTTP {resp.status} {resp.url}")

            page.on("console", on_console)
            page.on("pageerror", lambda exc: problems.append(f"page error: {exc}"))
            page.on("response", on_response)
            page.goto(base)
            page.wait_for_selector("html[data-booted=true]")
            page.wait_for_load_state("networkidle")
            for tab in TABS:
                page.click(f".tab-btn[data-tab='{tab}']")
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(400)

            page.click(".tab-btn[data-tab='index']")
            page.fill("#add-title", "Smoke check")
            page.fill("#add-content", "The demo keeps a note about the zephyrine rollout.")
            page.click("#add-btn")
            page.wait_for_timeout(500)
            page.click(".tab-btn[data-tab='search']")
            page.fill("#search-input", "zephyrine")
            page.press("#search-input", "Enter")
            page.wait_for_timeout(800)
            if "zephyrine" not in page.inner_text("#tab-search"):
                problems.append("a memory added in the demo was not found by search")
            browser.close()
    finally:
        server.shutdown()
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--site", type=Path, required=True, help="build.py's output directory")
    parser.add_argument("--chromium", default=os.environ.get("MM_DEMO_CHROMIUM"))
    args = parser.parse_args()
    problems = run(args.site.resolve(), args.chromium)
    if problems:
        raise SystemExit("Web UI demo smoke check failed:\n  " + "\n  ".join(problems))
    print("Web UI demo smoke check passed.")


if __name__ == "__main__":
    main()

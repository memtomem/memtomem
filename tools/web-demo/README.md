# Browser-only Web UI demo

An interactive copy of the `mm web` UI that runs entirely in the browser, so
people can try it without installing anything. It is published to GitHub
Pages from `main` by [`web-demo.yml`](../../.github/workflows/web-demo.yml):
<https://memtomem.github.io/memtomem/>.

Everything it shows is synthetic: the notes in [`corpus/notes/`](corpus/notes/) and
the skills, agents and commands in [`corpus/artifacts/`](corpus/artifacts/) belong to
a fictional project, "Pinecrest Planner". Nothing a visitor types leaves the
page, and a reload starts over.

## How it works

The demo serves the real static files from
`packages/memtomem/src/memtomem/web/static/` unchanged. Only `index.html` is
rewritten, to load assets by relative path (Pages serves the site under
`/memtomem/`), to load `demo/mock-api.js` before the UI's own scripts, and to
add a banner.

`mock-api.js` wraps `window.fetch` and answers `/api/*` from
`fixtures.json`. Those answers are not written by hand: `record.py` indexes
the synthetic corpus into a throwaway `HOME`, starts the real `mm web`
against it, walks every tab and Settings section in headless Chromium, and
saves each JSON response. When a route or the UI changes, the next run on
`main` records again, so the demo follows the real shapes.

What a visitor can do:

| Part of the UI | In the demo |
| --- | --- |
| Search, with namespace and tag filters | Ranked in the browser (keyword) over the synthetic corpus |
| Add a memory, edit its tags, delete it | Applied in the browser until reload |
| Home, Sources, Tags, Timeline, Connections, Settings | Recorded from the real server, counts kept current |
| Any other change (re-index, settings, Connections push, ...) | Refused with a read-only notice |

## Build it locally

From the repository root, after `uv sync`:

```bash
uv run playwright install chromium        # once
uv run python tools/web-demo/record.py --out build/web-demo/fixtures.json
uv run python tools/web-demo/build.py --fixtures build/web-demo/fixtures.json --out build/web-demo/site
uv run python tools/web-demo/smoke.py --site build/web-demo/site
python -m http.server -d build/web-demo/site 8000   # open http://127.0.0.1:8000/
```

`record.py` and `smoke.py` take `--chromium PATH` (or `MM_DEMO_CHROMIUM`) to
use a Chromium binary of your own. `record.py` refuses to write fixtures
that still contain the temporary home, your real home or the repository
path.

`smoke.py` serves the site under `/memtomem/` the way Pages does and fails on
a page error, a console error, a missing static file, or an API request the
demo has no answer for (the console logs `[mm demo] no recorded answer for
...`). If a new view needs an answer, make `record.py` visit it.

## Publishing

The `publish` job force-pushes the built site to the `gh-pages` branch. Pages
has to be set once to serve that branch: Settings → Pages → Build and
deployment → Deploy from a branch → `gh-pages` / `(root)`.

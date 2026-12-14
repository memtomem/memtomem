"""Screenshot comparison for the prod tabs (desktop light/dark, mobile light).

Each case boots the SPA against the smoke matrix's populated stubs, opens one
tab and compares a full-viewport screenshot with the PNG committed under
``screenshots/``. The behaviour specs already pin what the UI does; this pins
what it looks like, so a CSS change that shifts, hides or recolours something
on a tab nobody opened shows up as a failing case.

What keeps the pixels stable from run to run and from a laptop to CI:

* **viewport and scale** — fixed size, ``device_scale_factor=1``;
* **fonts** — ``--font``/``--mono`` are pointed at Liberation Sans/Mono, which
  ``playwright install --with-deps`` installs on every Ubuntu runner. The app's
  own stack (Inter, JetBrains Mono, system-ui) depends on what the machine has;
* **time** — the page clock is fixed and the context runs in UTC with ``en-US``,
  so relative dates and the activity heatmap do not move;
* **motion** — reduced motion, ``animations="disabled"`` and a hidden caret;
* **data** — every ``/api/**`` call is answered by the smoke matrix stubs.

Anti-aliasing still differs a little between Chromium builds, so a pixel only
counts as changed when one channel moves by more than ``CHANNEL_TOLERANCE``,
and a case fails when more than ``MAX_CHANGED_RATIO`` of its pixels change.

**Updating baselines** after an intended UI change::

    MEMTOMEM_UPDATE_SCREENSHOTS=1 uv run pytest \\
        packages/memtomem/tests/web/test_visual_regression.py -m browser

then look at the changed PNGs before committing them. On a mismatch the actual
image and a diff mask are written to ``build/screenshot-diffs/`` (uploaded by
the browser CI job), so a CI-only difference can be inspected or adopted.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from .conftest import goto_after_i18n_init
from .test_ui_smoke_matrix import _install_smoke_stubs

pytestmark = pytest.mark.browser

BASELINE_DIR = Path(__file__).with_name("screenshots")
DIFF_DIR = Path(__file__).resolve().parents[4] / "build" / "screenshot-diffs"
UPDATE = os.environ.get("MEMTOMEM_UPDATE_SCREENSHOTS") == "1"

CHANNEL_TOLERANCE = 40
MAX_CHANGED_RATIO = 0.002

# A month after the stubbed chunks' timestamps (2026-05-15), at noon UTC.
FIXED_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)

DESKTOP = (1280, 800)
MOBILE = (390, 844)

PROD_TABS = (
    "home",
    "search",
    "sources",
    "context-gateway",
    "index",
    "tags",
    "timeline",
    "settings",
)

CASES = (
    [pytest.param(tab, "light", DESKTOP, id=f"{tab}-light-desktop") for tab in PROD_TABS]
    + [pytest.param(tab, "dark", DESKTOP, id=f"{tab}-dark-desktop") for tab in PROD_TABS]
    + [
        pytest.param(tab, "light", MOBILE, id=f"{tab}-light-mobile")
        for tab in ("home", "search", "sources")
    ]
)

_PIN_FONTS = """
:root, [lang] {
  --font: 'Liberation Sans', sans-serif !important;
  --mono: 'Liberation Mono', monospace !important;
}
"""


@pytest.fixture
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "device_scale_factor": 1,
        "locale": "en-US",
        "timezone_id": "UTC",
        "reduced_motion": "reduce",
        "color_scheme": "light",
    }


def _changed_ratio(expected: Image.Image, actual: Image.Image) -> tuple[float, Image.Image]:
    """Share of pixels where some channel moved by more than the tolerance,
    and a black/white mask of those pixels."""
    diff = ImageChops.difference(expected.convert("RGB"), actual.convert("RGB"))
    red, green, blue = diff.split()
    widest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = widest.point(lambda value: 255 if value > CHANNEL_TOLERANCE else 0)
    changed = mask.histogram()[255]
    return changed / (mask.width * mask.height), mask


def _open_tab(page, base_url: str, tab: str, theme: str, viewport: tuple[int, int]) -> None:
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.clock.set_fixed_time(FIXED_NOW)
    page.add_init_script(f"try {{ localStorage.setItem('m2m-theme', '{theme}'); }} catch (e) {{}}")
    _install_smoke_stubs(page, "prod")
    goto_after_i18n_init(page, f"{base_url}/#{tab}", lang="en")
    page.wait_for_function(
        "tab => document.querySelector('.tab-btn.active')?.dataset.tab === tab",
        arg=tab,
    )
    page.wait_for_load_state("networkidle")
    page.evaluate("() => document.fonts.ready")
    # Several chained fetches render after ``networkidle``; wait for 300 ms
    # without a DOM change.
    settled = page.evaluate(
        """() => new Promise(resolve => {
              let timer;
              const finish = ok => { observer.disconnect(); clearTimeout(timer); resolve(ok); };
              const observer = new MutationObserver(() => {
                clearTimeout(timer);
                timer = setTimeout(() => finish(true), 300);
              });
              observer.observe(document.body, {
                subtree: true, childList: true, attributes: true, characterData: true,
              });
              timer = setTimeout(() => finish(true), 300);
              setTimeout(() => finish(false), 5000);
            })"""
    )
    assert settled, "DOM kept changing for 5 s"
    assert page.locator("html").get_attribute("data-theme") == theme


@pytest.mark.parametrize(("tab", "theme", "viewport"), CASES)
def test_tab_matches_baseline(
    page, mm_web_url: str, request, tab: str, theme: str, viewport: tuple[int, int]
) -> None:
    _open_tab(page, mm_web_url, tab, theme, viewport)
    name = f"{request.node.callspec.id}.png"
    png = page.screenshot(animations="disabled", caret="hide", style=_PIN_FONTS)
    baseline = BASELINE_DIR / name

    if UPDATE:
        BASELINE_DIR.mkdir(exist_ok=True)
        baseline.write_bytes(png)
        return

    assert baseline.exists(), (
        f"no baseline {baseline.relative_to(BASELINE_DIR.parent)}; "
        "run with MEMTOMEM_UPDATE_SCREENSHOTS=1 to create it"
    )

    from io import BytesIO

    actual = Image.open(BytesIO(png))
    with Image.open(baseline) as expected:
        expected.load()
    if expected.size != actual.size:
        ratio, mask = 1.0, None
    else:
        ratio, mask = _changed_ratio(expected, actual)
    if ratio <= MAX_CHANGED_RATIO:
        return

    DIFF_DIR.mkdir(parents=True, exist_ok=True)
    actual_path = DIFF_DIR / name
    actual_path.write_bytes(png)
    if mask is not None:
        mask.save(DIFF_DIR / name.replace(".png", ".diff.png"))
    pytest.fail(
        f"{name}: {ratio:.2%} of pixels changed (limit {MAX_CHANGED_RATIO:.2%}). "
        f"Actual image and diff mask: {actual_path.parent}. If the change is intended, "
        "update the baseline (see this module's docstring)."
    )

"""The Settings banner for a config file that could not be used at all (#4336).

``config_load_warnings`` then carries ``section: null``, which must select its
own sentence in both languages instead of filling the section one.
"""

from __future__ import annotations

import json

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

_PATH = "/home/u/.memtomem/config.json"
_REASON = "not a JSON object"
_BANNER = "#config-reload-banner"


@pytest.mark.parametrize(
    ("lang", "expected"),
    [
        (
            "en",
            f"The config file {_PATH} could not be used: {_REASON}. "
            "The whole file is ignored until it is fixed.",
        ),
        (
            "ko",
            f"{_PATH} 설정 파일을 사용할 수 없습니다. 고칠 때까지 파일 전체를 무시합니다. ({_REASON})",
        ),
    ],
)
def test_the_banner_names_the_file(page, mm_web_url: str, lang: str, expected: str) -> None:
    payload = {
        "search": {"default_top_k": 10},
        "config_mtime_ns": 1000,
        "config_reload_error": None,
        "config_load_warnings": [
            {"section": None, "path": _PATH, "error": _REASON, "fix": "fix it"}
        ],
    }
    install_default_stubs(page)
    page.route(
        "**/api/config",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(payload)
        ),
    )
    goto_after_i18n_init(
        page, mm_web_url, lang=lang, probe_key="settings.config.load_file_unusable"
    )
    page.wait_for_function("() => !!STATE.serverConfig")

    page.evaluate("() => _renderReloadBanner(STATE.serverConfig)")

    assert page.locator(_BANNER).text_content() == expected
    assert "warn" in page.locator(_BANNER).get_attribute("class")

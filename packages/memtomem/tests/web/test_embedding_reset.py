"""The mismatch dialog warns even for orphan vectors (#3295)."""

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("vectors", [0, 1])
def test_embedding_reset_confirmation(page, mm_web_url, vectors):
    install_default_stubs(page)
    status = {
        "has_mismatch": True,
        "model_mismatch": True,
        "stored": {"provider": "onnx", "model": "old", "dimension": 384},
        "configured": {"provider": "onnx", "model": "new", "dimension": 384},
        "coverage": {"total": 0, "with_dense": 0, "percent": 0},
        "vector_count": 0,
    }
    page.route("**/api/embedding-status", lambda route: route.fulfill(json=status))
    goto_after_i18n_init(page, mm_web_url, lang="en")
    button = page.locator("#emb-reset-btn")
    button.wait_for(state="visible")
    # An orphan vector can appear after the banner was rendered.
    status["vector_count"] = vectors
    button.click()
    page.locator("#confirm-message").wait_for(state="visible")
    message = page.locator("#confirm-message").inner_text()
    assert ("All indexed vectors will be deleted" if vectors else "No chunks or vectors") in message


@pytest.mark.parametrize(
    ("update", "expected_fragment"),
    [
        (
            {
                "configured": {"provider": "ollama", "model": "", "dimension": 8},
                "missing_setting": "embedding.model",
            },
            "embedding.model",
        ),
        (
            {"rejected_sections": ["[embedding] in config.d/20.json: not a JSON object."]},
            "config.d/20.json",
        ),
    ],
    ids=["missing-setting", "rejected-fragment"],
)
def test_embedding_reset_click_stops_when_config_blocks_reset(
    page, mm_web_url, update, expected_fragment
):
    """If config becomes incomplete or rejected before the click, refresh the banner and stop (#4458)."""
    install_default_stubs(page)
    status = {
        "has_mismatch": True,
        "model_mismatch": True,
        "stored": {"provider": "ollama", "model": "model-a", "dimension": 8},
        "configured": {"provider": "ollama", "model": "model-b", "dimension": 8},
        "coverage": {"total": 1, "with_dense": 1, "percent": 100.0},
        "vector_count": 1,
    }
    page.route("**/api/embedding-status", lambda route: route.fulfill(json=status))
    goto_after_i18n_init(page, mm_web_url, lang="en")
    button = page.locator("#emb-reset-btn")
    button.wait_for(state="visible")

    status.update(update)
    button.click()

    button.wait_for(state="hidden")
    assert page.locator("#confirm-modal").is_hidden()
    assert expected_fragment in page.locator("#emb-banner-msg").inner_text()

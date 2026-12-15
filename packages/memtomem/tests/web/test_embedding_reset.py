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
        "vector_count": vectors,
    }
    page.route("**/api/embedding-status", lambda route: route.fulfill(json=status))
    goto_after_i18n_init(page, mm_web_url, lang="en")
    page.locator("#emb-reset-btn").click()
    message = page.locator("#confirm-message").inner_text()
    assert ("All indexed vectors will be deleted" if vectors else "No chunks or vectors") in message

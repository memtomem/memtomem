"""Direct boundary tests for is_secret_key and mask_secrets.

Pins the behavior of configuration secret masking across dicts, lists,
tuples, empty values, and non-mutation contracts.

See https://github.com/memtomem/memtomem/issues/2983
"""

from copy import deepcopy

import pytest

from memtomem.secret_masking import is_secret_key, mask_secrets, shown_name


@pytest.mark.parametrize(
    "key",
    [
        "API_KEY",
        "api_key",
        "Api_Key",
        "Secret",
        "secret",
        "SECRET",
        "langfuse_secret_key",
        "LANGFUSE_SECRET_KEY",
        "openai_secret_key",
    ],
)
def test_is_secret_key_positive(key: str) -> None:
    """Secret keys are detected case-insensitively and via suffix."""
    assert is_secret_key(key) is True


@pytest.mark.parametrize(
    "key",
    [
        "api_keys",
        "API_KEYS",
        "password",
        "PASSWORD",
        "token",
        "username",
        "secret_token",
    ],
)
def test_is_secret_key_negative(key: str) -> None:
    """Non-matching field names return False."""
    assert is_secret_key(key) is False


def test_mask_secrets_empty_values_not_masked() -> None:
    """Empty string and None secret fields remain unchanged."""
    data = {"n": {"secret": ""}}
    assert mask_secrets(data) == {"n": {"secret": ""}}

    data_none = {"n": {"secret": None}}
    assert mask_secrets(data_none) == {"n": {"secret": None}}


def test_mask_secrets_none_vs_zero_operand() -> None:
    """None is left as-is, while zero (0) is considered non-empty and masked."""
    input_data = [{"API_KEY": None}, {"api_key": 0}]
    expected = [{"API_KEY": None}, {"api_key": "***"}]
    assert mask_secrets(input_data) == expected


def test_mask_secrets_tuple_shape_preserved() -> None:
    """Tuples are walked recursively without turning into lists."""
    input_data = {"tup": ({"secret": "s"},)}
    result = mask_secrets(input_data)
    assert result == {"tup": ({"secret": "***"},)}
    assert isinstance(result["tup"], tuple)


def test_mask_secrets_does_not_mutate_input() -> None:
    """Input objects are never modified in place."""
    test_cases = [
        {"n": {"secret": ""}},
        [{"API_KEY": None}, {"api_key": 0}],
        {"tup": ({"secret": "s"},)},
        {"api_key": "val", "nested": [{"secret": "s"}], "tags": ("a", "b")},
    ]

    for original in test_cases:
        snapshot = deepcopy(original)
        _ = mask_secrets(original)
        assert original == snapshot


def test_mask_secrets_primitives_and_empty_containers() -> None:
    """Scalar primitives and empty collections pass through unaltered."""
    assert mask_secrets("plain-string") == "plain-string"
    assert mask_secrets(42) == 42
    assert mask_secrets(True) is True
    assert mask_secrets(None) is None
    assert mask_secrets({}) == {}
    assert mask_secrets([]) == []
    assert mask_secrets(()) == ()


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("http://localhost:11434", "http://localhost:11434"),
        ("https://api.example.com/v1", "https://api.example.com/v1"),
        ("https://user:pw@api.example.com/v1?key=k#f", "https://***@api.example.com/v1?***"),
        ("https://token@api.example.com", "https://***@api.example.com"),
        ("https://[::1]:8443/v1", "https://[::1]:8443/v1"),
        ("localhost:11434", "localhost:11434"),
        ("https://API.example.com/openai/v1/", "https://API.example.com/openai/v1/"),
        ("https://gateway.example.com/token/v1", "https://gateway.example.com/***"),
        ("https://münchen.example/v1", "https://münchen.example/v1"),
        ("", ""),
        # Where the credential ends cannot be told, so nothing is shown.
        ("https://user:pa/ss@api.example.com/v1", "***"),
        ("https://user:12/ss@api.example.com/v1", "***"),
        ("https://user:12?ss@api.example.com/v1", "***"),
        ("https://user:12#ss@api.example.com/v1", "***"),
        ("https://api.example.com\\token", "***"),
        ("https://api.example.com token", "***"),
        ("https://api.example.com\ntoken", "***"),
        ("https://api.example.com%20token", "***"),
        ("https://user:pw\\@api.example.com", "***"),
        ("https://[::1%token]/v1", "***"),
        ("token://api.example.com", "***"),
        ("user:1234", "***"),
        ("user:pw@api.example.com", "***"),
        ("https://[broken", "***"),
        ("Bearer token", "***"),
    ],
)
def test_an_endpoint_shows_its_host_and_path(url: str, shown: str) -> None:
    assert mask_secrets(url, "llm.base_url") == shown


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://hooks.example.com/services/T0/B0/x", "https://hooks.example.com/***"),
        ("https://hooks.example.com/", "https://hooks.example.com/"),
        ("https://hooks.example.com/v1", "https://hooks.example.com/***"),
        ("socks5h://user:pw@proxy.example.com:1080", "socks5h://***@proxy.example.com:1080"),
        ("https://hooks.example.com\\token", "***"),
        ("localhost:8080", "***"),
        ("hooks.example.com/services/T0/B0/x", "***"),
    ],
)
def test_a_webhook_shows_its_host_only(url: str, shown: str) -> None:
    """Its path is often the credential."""
    assert mask_secrets(url, "webhook.url") == shown


@pytest.mark.parametrize("value", [["https://h/x"], {"child": "https://h/x"}, 5])
def test_a_url_setting_that_is_not_text_is_masked_whole(value: object) -> None:
    assert mask_secrets(value, "webhook.url") == "***"
    assert mask_secrets({"webhook": {"url": value}}) == {"webhook": {"url": "***"}}


def test_a_flattened_name_below_a_setting_follows_that_setting() -> None:
    """``mm init`` flattens the file first, which leaves the last part ordinary."""
    assert mask_secrets("https://h/x", "webhook.url.child") == "***"
    assert mask_secrets("x", "webhook.secret.child") == "***"
    assert mask_secrets("x", "session_trace.langfuse_public_key.child") == "***"
    assert mask_secrets("x", "webhook.urlish") == "x"


def test_the_case_of_a_name_does_not_matter() -> None:
    assert mask_secrets("https://u:p@h/x", "webhook.URL") == "https://***@h/***"
    assert mask_secrets("pk", "session_trace.LANGFUSE_PUBLIC_KEY") == "***"


def test_a_public_key_is_masked_by_its_full_name_only() -> None:
    assert mask_secrets("pk", "session_trace.langfuse_public_key") == "***"
    assert mask_secrets({"session_trace": {"langfuse_public_key": "pk"}}) == {
        "session_trace": {"langfuse_public_key": "***"}
    }
    assert is_secret_key("langfuse_public_key") is False


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("webhook.url", "webhook.url"),
        ("webhook.url.https://h/token", "webhook.url"),
        ("webhook.urlish.child", "webhook.urlish.child"),
        ("custom.secret.value", "custom.secret.value"),
        ("webhook.Proxy.https://h/token", "webhook.Proxy"),
        ("mmr.enabled", "mmr.enabled"),
    ],
)
def test_a_name_below_a_url_setting_is_cut(name: str, shown: str) -> None:
    assert shown_name(name) == shown

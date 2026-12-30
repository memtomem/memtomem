"""What ``memtomem.history.secrets`` removes from commit messages, and what it leaves."""

from __future__ import annotations

import re
import time

import pytest

from memtomem import privacy
from memtomem.history.secrets import MARK, mask_secrets

_BEGIN, _END = (f"-----{word} PRIVATE KEY-----" for word in ("BEGIN", "END"))


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("token ghp_" + "a1" * 18 + " leaked", "a1a1"),
        ("key AKIA" + "ABCD1234" * 2 + " leaked", "ABCD1234"),
        ("password=hunter2 then", "hunter2"),
        ("password: correct horse battery\nnext line", "battery"),
        ("password:\n  hunter2\nnext line", "hunter2"),
        ("DB_PASSWORD='hun ter2'\"x9\" next", "ter2"),
        ('{"password": "hun\\"ter2", "user": "x"}', "ter2"),
        ('api_key = """abc\ndef"""\nnext', "def"),
        ("postgres://app:hunterpass@db.example.org/x", "hunterpass"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("Authorization: Bearer " + "ab12" * 100, "ab12"),
        ('WEBHOOK_SECRET="abcd1234$tail"', "tail"),
        ('WEBHOOK_SECRET="abcd1234 hunter2" next', "hunter2"),
        ("CLIENT_SECRET='abcd1234;efgh5678'", "efgh5678"),
        ('{"client_secret": "abcd1234, hun\\"ter2", "user": "x"}', "ter2"),
        ('"Authorization": "Bearer ' + "ab12" * 6 + ' hunter2"', "hunter2"),
        ('WEBHOOK_SECRET="abcd1234 hunter2', "hunter2"),
        # A value that ends in ``=`` is not a label.
        ('{"client_secret": "abcd1234=, hunter2", "user": "x"}', "hunter2"),
        ('WEBHOOK_SECRET="abcd1234=; hunter2"', "hunter2"),
        ('WEBHOOK_SECRET="abcd1234\nhunter2" next', "hunter2"),
        ("password:\n  'hun\n  ter2'\nnext line", "ter2"),
        ('password=one password="two\nbattery"\nkeep', "battery"),
        ('the passphrase is "' + "word " * 62 + 'battery"', "battery"),
        ("the passphrase is “" + "word " * 62 + "battery”", "battery"),
        ('the passphrase is "don\'t forget horse battery" now', "battery"),
        ('the passphrase is "that\'s horse battery" now', "battery"),
        ("the passphrase is 'say \\'horse\\' battery' now", "battery"),
        ('the passphrase is \\"that\'s horse battery\\" now', "battery"),
        ("CI used sk-ant-oat01-" + "Zz9_" * 10, "Zz9_"),
        ('log {\\"password\\": \\"hunter2\\"}', "hunter2"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N", "dozj"),
    ],
)
def test_secrets_go_with_their_whole_value(text: str, secret: str) -> None:
    masked, count = mask_secrets(f"Before.\n\n{text}\n\nAfter.")
    assert secret not in masked
    assert count >= 1
    assert MARK in masked
    assert masked.startswith("Before.")
    assert masked.endswith("After.")
    assert not privacy.scan_with_escape_views(masked)
    assert mask_secrets(masked) == (masked, 0)


_HEX = "3f9a1c07e5b8d2461a0c"
_TOKEN = "q7Rw2LmZx9TbV4sKd8Ny"
_MORE = [
    # Issuers' formats.
    "sk-proj-" + _TOKEN * 2,
    "dop_v1_" + _HEX * 3 + "abcd",
    f"SG.{_TOKEN}ab.{_TOKEN * 2}abc",
    f"https://hooks.slack.com/services/T0ABCDEFG/B0ABCDEFG/{_TOKEN}abcd",
    f"https://discord.com/api/webhooks/123456789012345678/{_TOKEN * 3}",
    f"5012345678:AA{_TOKEN}{_TOKEN[:13]}",
    f"MTk4NjIyNDgzNDcxOTI1MjQ4.Cl2FMQ.{_TOKEN}{_TOKEN[:7]}",
    f"DefaultEndpointsProtocol=https;AccountName=demo;AccountKey={_TOKEN * 4}ab/+cd==",
    f"https://acme.blob.core.windows.net/x?sv=2022&sig={_TOKEN * 2}%3D",
    "hvs.CAESI" + _TOKEN * 4,
    "GOCSPX-" + _TOKEN + "abcd1234",
    "gsk_" + _TOKEN * 2,
    "dckr_pat_" + _TOKEN,
    "dapi" + _HEX + "0123456789ab",
    "key-" + _HEX + "0123456789ab",
    "PMAK-" + _HEX + "abcd-" + _HEX + "0123456789abcd",
    "lin_api_" + _TOKEN * 2,
    "shpat_" + _HEX + "0123456789ab",
    "sbp_" + _HEX * 2,
    "tskey-auth-kAbCdEf1CNTRL-" + _TOKEN,
    "AGE-SECRET-KEY-1" + "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"[:29] * 2,
    # A word says what it is.
    f"machine ci.example login bot password {_TOKEN[:9]}",
    "the staging password is zebrafish.",
    "the password for the staging box was changed to zebra-Fish7!",
    "I reset the root password to zebraFish77",
    "use zebraFish77 as the password",
    "log in with bob and zebraFish77",
    "login alice123: zebra-Fish77",
    "credentials are admin / zebraFish77",
    'the passphrase is "correct horse battery staple"',
    "**Password**: `zebraFish77`",
    "| user | password |\n|---|---|\n| bob | zebraFish77 |",
    "deploy --user bot --password zebraFish77",
    "curl -u admin:zebraFish77 https://ci.example/",
    "sshpass -p zebraFish77 ssh host",
    "CREATE USER app IDENTIFIED BY 'zebrafish'",
    "Server=db;Uid=app;Pwd=zebraFish77;",
    "ftp bob:zebraFish77@files.example.com",
    f"https://{_TOKEN}@github.com/acme/x.git",
    "mysql://root:zebrafish@db/app",
    f"the API key is {_HEX}0123456789ab",
    f"X-Auth-Token: {_HEX}0123456789ab",
    f"Cookie: sessionid={_TOKEN}; theme=dark",
    f'{{\\"client_token\\": \\"{_TOKEN}\\"}}',
    f"PrivateKey = {_TOKEN * 2}abc=",
    "the PIN is 482193",
    "verification code is 482193",
    "seed phrase: " + "legal winner thank year " * 3,
    f"스테이징 비밀번호는 {_TOKEN[:16]} 입니다",
    "비번은 zebraFish77 이에요",
    "비밀번호를 zebraFish77로 바꿨다",
    "zebraFish77 가 비밀번호입니다",
    "admin / zebraFish77 로 로그인하세요",
    f"토큰은 {_TOKEN}입니다",
    "パスワードはzebraFish77です",
    "密码是 zebraFish77",
    "la contraseña es zebraFish77",
    # Nothing says it, but it looks random.
    f"{_TOKEN}",
    f"{_TOKEN[:11]}/{_TOKEN[:15]}+{_TOKEN[3:19]}=",
    # Keys cut at either end.
    f"-----BEGIN OPENSSH PRIVATE KEY-----\n{_TOKEN * 3}\n{_TOKEN * 3}",
    f"{_TOKEN * 3}\n{_TOKEN}abcd\n-----END EC PRIVATE KEY-----",
    f'key: "-----BEGIN PRIVATE KEY-----\\n{_TOKEN * 3}\\n-----END PRIVATE KEY-----\\n"',
]
_TELLTALE = re.compile(
    "|".join(
        (
            _HEX[:12],
            "zebra",
            "QPZRY",
            "QPZRY",
            "battery",
            "482193",
            "winner",
            *(_TOKEN[n : n + 8] for n in range(13)),
        )
    ),
    re.IGNORECASE,
)
_IN_COMMIT = (
    "Send credentials from the uploader\n\nThe gateway rejects anonymous uploads, because it checks "
    "the caller before the size limit. The uploader now sends\n\n{0}\n\nOtherwise it fails late.",
    "Work around the proxy ({0})\n\nThe proxy drops idle connections after 60 seconds, so the pool "
    "must not keep them longer. Tested with {0} against staging.",
)


@pytest.mark.parametrize("text", _MORE)
def test_known_and_announced_secrets_leave_no_piece(text: str) -> None:
    assert _TELLTALE.search(text)
    for form in (
        *_IN_COMMIT,
        "Uploads to staging fail. Use this: {0}",
        "I used {0} and it worked.",
    ):
        masked, count = mask_secrets(form.format(text))
        assert not _TELLTALE.search(masked), masked
        assert count >= 1
        assert not privacy.scan_with_escape_views(masked)
        assert mask_secrets(masked) == (masked, 0)


@pytest.mark.parametrize(
    "text",
    [
        "Reverts 3f9a1c07e5b8d2461a0c3f9a1c07e5b8d2461a0c, see 1a2b3c4d.",
        "Request 123e4567-e89b-12d3-a456-426614174000 failed twice.",
        "integrity sha512-q7Rw2LmZx9TbV4sKd8Nyq7Rw2LmZx9TbV4sKd8Ny== changed in the lockfile",
        "go.sum has h1:q7Rw2LmZx9TbV4sKd8Nyq7Rw2LmZx9TbV4sKd8Ny= twice",
        "TestA11yIconButtonNames and test_issue_799_sync_all_status_coverage pass now",
        "See packages/memtomem/src/memtomem/context/settings_doctor.py:635 and MODEL_SHA256.",
        "Built manylinux_2_17_x86_64.manylinux2014_x86_64 wheels for cp312-abi3",
        "The password is never stored, only hashed with argon2id, and the token is required.",
        "The password is hidden by default; a missing password is an error.",
        "Set MEMTOMEM_EMBEDDING__MODEL=bge-m3 before the first run",
        "The first pass: collect the names. The second pass keeps two pins.",
        "비밀번호는 저장하지 않고 해시만 남긴다. 토큰은 하루 뒤 만료된다.",
        "git clone https://github.com/pallets/click and git@github.com:pallets/click.git",
        "Use the key `search.top_k` or pass `key=str.lower` to sort by name",
    ],
)
def test_hashes_names_and_prose_stay(text: str) -> None:
    assert mask_secrets(text) == (text, 0)


def test_what_follows_a_quoted_value_or_its_line_stays() -> None:
    masked, _ = mask_secrets('the passphrase is "that\'s horse battery" since May')
    assert masked == f'the passphrase is "{MARK}" since May'
    masked, _ = mask_secrets("We set\nWEBHOOK_SECRET=dGVz1DEyMzQ= in staging\nand it worked")
    assert masked == f"We set\n{MARK}\nand it worked"


def test_only_the_paragraph_of_a_hidden_hit_is_dropped() -> None:
    masked, count = mask_secrets('keep\n\nrun \\"api_key\\": \\"abc\\" now\n\nkeep too')
    assert (masked, count) == (f"keep\n\n{MARK}\n\nkeep too", 1)


def test_addresses_are_masked_and_lookalikes_are_not() -> None:
    masked, count = mask_secrets(
        "Ask jane.doe+x@mail.example.co.uk; git@github.com:o/r, foo@1.2.3, icon@2x.png, "
        "run@app.service, @pytest.fixture"
    )
    assert count == 0
    assert masked == (
        "Ask [email]; git@github.com:o/r, foo@1.2.3, icon@2x.png, run@app.service, @pytest.fixture"
    )


@pytest.mark.parametrize(
    "unit",
    [
        *("a", "x@", "aB3", "/", "\n", "\\n", "<!--", "sk-", "eyJ.", "a:b@", "x://a:"),
        *(
            "password ",
            "password: ",
            "password is ",
            "token=",
            'secret="',
            "비밀번호는 ",
            "login a ",
        ),
        *("-----BEGIN PRIVATE KEY-----\n", "-----END PRIVATE KEY-----\n", "| password |\n|---|\n"),
        "aB3dE is the password ",
        *("END PRIVATE KEY ", "a: |\n", "ghp_a1a1a1a1a1a1a1\\\n"),
    ],
)
def test_masking_is_linear(unit: str) -> None:
    # A quadratic rule takes minutes on one of these, not seconds.
    started = time.monotonic()
    mask_secrets(unit * (200_000 // len(unit)))
    assert time.monotonic() - started < 30


@pytest.mark.parametrize(
    "text",
    [
        "x\n" + " " * 20_000 + "-" * 20_000 + "X\ny",
        "A" * 40_000 + "X\ny",
        "-" * 40_000 + "!",
        "-----BEGIN PRIVATE KEY-----\n" + "-" * 40_000 + "!",
        "-----BEGIN PRIVATE KEY-----\n" + "\\" * 40_000 + "!",
        "-----BEGIN PRIVATE KEY-----\n" + "\t" * 40_000 + "!",
        "| " * 20_000 + "\n-----END PRIVATE KEY-----",
        "BEGIN" + " " * 40_000 + "!",
        "|key" * 100_000 + "|\n|---|\n" + "|foo" * 100_000 + "|",
        "login|abc123|" * 32_000,
        "ghp_a1a1a1a1a1a1 " * 64_000,
    ],
    ids=["rule", "name", "dashes", "key-dashes", "key-backslashes", "key-tabs", "above-a-key"]
    + ["key-spaces", "columns", "logins", "tokens"],
)
def test_a_line_that_almost_matches_costs_no_more(text: str) -> None:
    started = time.monotonic()
    mask_secrets(text)
    assert time.monotonic() - started < 10


def test_the_rest_of_a_wrapped_token_goes_when_it_runs_into_the_next_one() -> None:
    token = "ghp_" + "a1" * 18
    text = f"The staging deploy token was set to: {token}\n1//0{'A1' * 10}/secret_tail done"
    assert mask_secrets(text)[0] == f"The staging deploy token was set to: {MARK} done"


@pytest.mark.parametrize(
    "text",
    [
        f"{_BEGIN}\nMIIEvQIBADANBgkq\n+g==\n{_END}",
        # Cut at the start: a line that begins with the plus of a diff and one of its own.
        f"+ MIIEvQIBADANBgkq\n+ +g==\n+ {_END}",
        f"MIIEvQIBADANBgkq\n\n+g==\n{_END}",
        # Cut at the end: a continued line, and a short last one.
        f"{_BEGIN}\nMIIEvQIBADANBgkq \\",
        f"{_BEGIN}\nMIIEvQIBADANBgkq\nq7Rw2LmZ",
        # Lines that no other rule takes for a secret.
        f"> {_BEGIN}\n> aaaabbbbcccc\n> dddd",
        "---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----\naaaabbbbcccc",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\naaaabbbbcccc",
        f'key = "{_BEGIN}\\naaaabbbbcccc\\n{_END}"',
        "password: |\n  zebraFish77\n  battery",
        "db_pass: >-\n  zebrafish",
        "dbPassword: |\n  zebrafish",
        "api_key: |\n  zebrafish",
        "auth: |\n  zebrafish",
        "토큰: |\n  zebrafish",
        "password: &shared |\n  hunter2\n  battery",
        "password:          >-\n  redfox",
        f"{_BEGIN.lower()}\naaaabbbbcccc\n{_END.lower()}",
        '"client_secret": !!str |2  # staging\n  zebrafish',
    ],
)
def test_a_message_with_a_secret_of_many_lines_keeps_its_title_only(text: str) -> None:
    masked = f"Rotate the deploy credentials\n\n{MARK}"
    assert mask_secrets(f"Rotate the deploy credentials\n\nBefore.\n{text}\n\nAfter.") == (
        masked,
        1,
    )
    assert mask_secrets(masked) == (masked, 0)


@pytest.mark.parametrize(
    "text",
    [
        f"Use {_BEGIN}\naaaabbbbcccc",
        f"{_BEGIN} aaaabbbbcccc",
        f"+ +g==\n+ {_END}",
        f"MIIEvQIBADANBgkq\n{_END}",
        f"MIIE\n{_END}\nThis paste was truncated.",
    ],
)
def test_a_title_with_a_piece_of_a_key_goes_too(text: str) -> None:
    assert mask_secrets(text) == (MARK, 1)


@pytest.mark.parametrize(
    "text",
    [
        "Begin private key rotation\n\nThe old one is a year old.",
        "Run the linter\n\nrun: |\n  ruff check\n  ruff format",
        "Fix the command\n\nhotkey: |\n  ctrl-shift-f\n\nAvoid binding it twice.",
        "Split words\n\ntokenizer: |\n  a b\nauthor: |\n  a b\n스키마: |\n  a b",
        "Read the header\n\nBEGIN PUBLIC KEY is not one of ours.",
    ],
)
def test_other_blocks_and_words_about_keys_stay(text: str) -> None:
    assert mask_secrets(text) == (text, 0)


@pytest.mark.parametrize("rest", ["a1a1a1a1a1a1", "abcdef", "a1a1a1\\\nabcdef"])
@pytest.mark.parametrize("before", ["The CI token is ", "TOKEN="])
def test_a_token_continued_with_a_backslash_goes_whole(before: str, rest: str) -> None:
    masked, _ = mask_secrets(f"Fix CI\n\n{before}ghp_{'a1' * 12}\\\n{rest}\nand more")
    assert "a1a1" not in masked and "abcdef" not in masked
    assert masked.startswith("Fix CI") and masked.endswith("\nand more")

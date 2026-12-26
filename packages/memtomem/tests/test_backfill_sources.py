"""The readers behind ``mm backfill``: what they keep, what they mask, whose files they open."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from memtomem import privacy
from memtomem.backfill.sources import (
    collect_all,
    collect_commits,
    collect_github,
    collect_sessions,
    github,
    mask_secrets,
)
from memtomem.backfill.sources.secrets import MARK
from memtomem.backfill.sources.text import make_item, without_dumps
from memtomem.backfill.tree import HistoryError

WHY = (
    "The cache is keyed by the resolved path, because two links to one file used to "
    "produce two entries and the second one was never invalidated."
)


def _git(cwd: Path, *args: str, message: bytes | None = None, day: int = 1, **env: str) -> str:
    stamp = f"2026-03-{day:02}T12:00:00Z"
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        input=message,
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "A Person",
            "GIT_AUTHOR_EMAIL": "person@example.com",
            "GIT_COMMITTER_NAME": "A Person",
            "GIT_COMMITTER_EMAIL": "person@example.com",
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
            **env,
        },
    )
    return done.stdout.decode().strip()


def _init(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    return path


def _commit(
    repo: Path, message: str | bytes, day: int = 1, name: str = "cache.py", **env: str
) -> str:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a") as out:
        out.write(f"{day}\n")
    _git(repo, "add", "-A")
    raw = message if isinstance(message, bytes) else message.encode()
    _git(repo, "commit", "-q", "--cleanup=verbatim", "-F", "-", message=raw, day=day, **env)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init(tmp_path / "work" / "project")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


# -- commits --


def test_commits_newest_first_without_trailers(repo: Path) -> None:
    old = _commit(repo, f"Key the cache by path\n\n{WHY}", day=1)
    new = _commit(
        repo,
        f"Drop the lock\n\n{WHY}\n\nFixes: #7\nCo-Authored-By: Some One <one@example.com>\n"
        "Signed-off-by: Two <two@example.com>\nClaude-Session: https://claude.ai/code/session_1\n",
        day=2,
        name="src/ünï code.py",
    )
    items = collect_commits(repo)
    assert [i.ref for i in items] == [f"commit:{new[:12]}", f"commit:{old[:12]}"]
    assert items[0].text == f"Drop the lock\n\n{WHY}\n\nFixes: #7"
    assert (items[0].title, items[0].date) == ("Drop the lock", "2026-03-02")
    assert items[0].files == ("src/ünï code.py",)
    assert [i.ref for i in collect_commits(repo, limit=1)] == [f"commit:{new[:12]}"]
    assert [i.ref for i in collect_commits(repo, until=old)] == [f"commit:{old[:12]}"]


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Fix typo", "commit:short"),
        (f"release version 8.1.8\n\n{WHY}", "commit:release"),
        (f"chore(release): v0.3.1 (#12)\n\n{WHY}", "commit:release"),
        (f"Prepare release 23.10.1 (#3969)\n\n{WHY}", "commit:release"),
        ("Bump pytest from 7.0 to 8.0 (#3)\n\nBumps pytest.", "commit:dependency_bump"),
        (f"Update things\n\n{WHY}\n\nupdated-dependencies:\n- x", "commit:dependency_bump"),
    ],
)
def test_commits_that_say_nothing_are_counted(repo: Path, message: str, reason: str) -> None:
    _commit(repo, message)
    skipped: Counter[str] = Counter()
    assert collect_commits(repo, skipped=skipped) == []
    assert skipped == {reason: 1}


@pytest.mark.parametrize(
    "message",
    [
        'Revert "Use a pool"',
        f"Release the lock before waiting\n\n{WHY}",
        f"fix: version 2 stores open read-only\n\n{WHY}",
        f"Bump pytest from 7.0 to 8.0\n\n{WHY} {WHY}",
        "Bump the timeout, because a cold start on a slow disk takes more than the ten seconds",
    ],
)
def test_commits_that_only_look_like_noise_are_kept(repo: Path, message: str) -> None:
    _commit(repo, message)
    assert len(collect_commits(repo)) == 1


def test_bots_are_dropped_by_author(repo: Path) -> None:
    _commit(repo, f"Update the lock\n\n{WHY}", GIT_AUTHOR_NAME="dependabot[bot]")
    assert collect_commits(repo) == []


def test_a_merge_counts_only_with_a_description(repo: Path) -> None:
    _commit(repo, f"Start\n\n{WHY}")
    for day, (branch, message) in enumerate(
        {
            "a": f"Merge pull request #41 from someone/fix\n\nKey by path\n\n{WHY}",
            "b": "Merge branch 'b'",
            "c": f"Merge branch 'c' into 'main'\n\nWait less\n\n{WHY}\n\nSee merge request g/p!9",
        }.items(),
        start=2,
    ):
        _git(repo, "checkout", "-q", "-b", branch)
        _commit(repo, "wip", day=day, name=f"{branch}.py")
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "-q", "--no-ff", "-m", message, branch, day=day)
    pulls = [i for i in collect_commits(repo) if i.kind == "pull"]
    assert [(i.ref, i.title, i.files) for i in pulls] == [
        ("pull:9", "Wait less", ("c.py",)),
        ("pull:41", "Key by path", ("a.py",)),
    ]
    assert "See merge request" not in pulls[0].text


def test_odd_encodings_and_long_messages(repo: Path) -> None:
    _commit(repo, f"Café in Latin-1\n\n{WHY}".encode("latin-1"))
    _git(repo, "config", "i18n.commitEncoding", "latin-1")
    _commit(repo, f"Café déclaré\n\n{WHY}".encode("latin-1"), day=2)
    _git(repo, "config", "--unset", "i18n.commitEncoding")
    _commit(repo, f"Long\n\n{'word ' * 9000}the end", day=3)
    long, declared, undeclared = collect_commits(repo)
    assert declared.title == "Café déclaré"
    assert undeclared.title.startswith("Caf")
    assert len(long.text) <= 6000
    assert long.text.endswith("the end")
    for item in (long, declared, undeclared):
        item.text.encode()


def test_words_without_spaces_count(repo: Path) -> None:
    _commit(repo, "キャッシュは解決済みのパスをキーにする。リンクが二つあると古い項目が残るため。")
    assert len(collect_commits(repo)) == 1


def test_empty_repository_folder_and_bad_revision(repo: Path, tmp_path: Path) -> None:
    skipped: Counter[str] = Counter()
    assert collect_commits(repo, skipped=skipped) == []
    assert collect_commits(tmp_path, skipped=skipped) == []
    assert skipped == {"commit:no_history": 2}
    _commit(repo, f"Start\n\n{WHY}")
    for revision in ("nowhere", "--all"):
        with pytest.raises(HistoryError):
            collect_commits(repo, until=revision)


def test_detached_head_and_linked_worktree(repo: Path, tmp_path: Path) -> None:
    first = _commit(repo, f"First\n\n{WHY}")
    _commit(repo, f"Second\n\n{WHY}", day=2)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked), first)
    assert [i.title for i in collect_commits(linked)] == ["First"]
    _git(repo, "checkout", "-q", "--detach", first)
    assert [i.title for i in collect_commits(repo)] == ["First"]


def test_the_environment_cannot_point_at_another_repository(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, f"Ours\n\n{WHY}")
    other = _init(tmp_path / "other")
    _commit(other, f"Theirs\n\n{WHY}")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert [i.title for i in collect_commits(repo)] == ["Ours"]


# -- masking --

_KEY_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj\n"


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
        ("CI used sk-ant-oat01-" + "Zz9_" * 10, "Zz9_"),
        (f"-----BEGIN PRIVATE KEY-----\n{_KEY_BODY}-----END PRIVATE KEY-----\nnext", "MIIE"),
        (f"> -----BEGIN RSA PRIVATE KEY-----\n> {_KEY_BODY}\nnext words here", "VJTUt9Us"),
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


def test_no_secret_gets_through_a_collector(repo: Path, home: Path) -> None:
    lines = []
    for n, text in enumerate(_MORE):
        _commit(repo, _IN_COMMIT[n % 2].format(text), day=1 + n % 28)
        lines.append(_claude_line(repo, "user", f"Uploads to staging fail. Use this: {text}"))
        lines.append(_claude_line(repo, "assistant", _said(f"I used {text} and it worked.")))
    _write_lines(_claude_path(home, repo), lines)
    items, _ = collect_all(repo, {"home": home, "github": False})
    assert {i.kind for i in items} == {"commit", "session"}
    assert sum(i.kind == "commit" for i in items) == len(_MORE)
    for item in items:
        assert not _TELLTALE.search(f"{item.title}\n{item.text}"), item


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


def test_every_field_of_an_item_is_masked() -> None:
    token = "ghp_" + "a1" * 18
    split = token[:8] + "\u200b" + token[8:]
    item = make_item(
        "commit:1", "commit", "2026-01-01", f"Use {token}", f"{split} a@b.org", ["a.py", token]
    )
    assert item.title == f"Use {MARK}"
    assert item.text == f"{MARK} [email]"
    assert item.files == ("a.py",)


def test_a_secret_on_the_cut_is_gone_not_halved() -> None:
    token = "ghp_" + "a1" * 18
    for lead in range(3950, 4010, 7):
        item = make_item(
            "commit:1", "commit", "2026-01-01", "t", f"{'x ' * (lead // 2)}{token} " * 2
        )
        assert "a1a1" not in item.text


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
    ],
)
def test_masking_is_linear(unit: str) -> None:
    # A quadratic rule takes minutes on one of these, not seconds.
    started = time.monotonic()
    make_item("commit:1", "commit", "2026-01-01", "t", unit * (200_000 // len(unit)))
    assert time.monotonic() - started < 30


def test_pasted_files_are_cut_and_short_code_stays() -> None:
    log = "\n".join(f"line {n}" for n in range(100))
    code = "\n".join(["```", *["x = 1"] * 30, "```"])
    text = without_dumps(f"Look:\n\n{log}\n\nand\n\n{code}\n\n```\ny = 2\n```\nend")
    assert "line 2" in text
    assert "line 50" not in text
    assert "x = 1" not in text
    assert "y = 2" in text
    assert text.endswith("end")


# -- sessions --


def _write_lines(path: Path, records: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _claude_line(cwd: Path, role: str, content: object, minute: int = 0, **more: object) -> dict:
    return {
        "type": role,
        "cwd": str(cwd),
        "timestamp": f"2026-03-05T10:{minute:02}:00.000Z",
        "message": {"role": role, "content": content},
        **more,
    }


def _claude_path(home: Path, cwd: Path, name: str = "s1") -> Path:
    slug = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(cwd))
    return home / ".claude" / "projects" / slug / f"{name}.jsonl"


ASK = "Why does the cache keep two entries for one file? Please find out before changing it."


def _said(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def test_claude_session_keeps_questions_and_closing_words(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    call = [
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo / "cache.py")}},
    ]
    _write_lines(
        _claude_path(home, repo),
        [
            {"type": "summary", "summary": "no cwd"},
            "not json {",
            "[1, 2]",
            '{"cwd": 3, "type": "user"}',
            _claude_line(repo, "user", f"{ASK}<system-reminder>hidden rule</system-reminder>"),
            _claude_line(repo, "assistant", [{"type": "thinking", "thinking": "secret thought"}]),
            _claude_line(repo, "assistant", call, 1),
            _claude_line(repo, "user", [{"type": "tool_result", "content": "tool output"}], 2),
            _claude_line(repo, "user", "expanded skill", 2, isMeta=True),
            _claude_line(repo, "assistant", _said("side work"), 2, isSidechain=True),
            {
                **_claude_line(repo, "attachment", None, 3),
                "attachment": {"type": "queued_command", "prompt": "Keep the old key format."},
            },
            _claude_line(repo, "assistant", _said(f"Fixed. {WHY} password=hunter2"), 4),
            _claude_line(
                repo,
                "user",
                "<command-name>/ship</command-name><command-args>to staging only</command-args>",
                5,
            ),
        ],
    )
    (item,) = collect_sessions(repo, home=home, limit=10)
    assert item.ref == "session:claude/s1#0-4"
    assert (item.kind, item.date, item.files) == ("session", "2026-03-05", ("cache.py",))
    assert item.title.startswith(ASK[:40])
    assert item.text == (
        f"User: {ASK}\n\nUser: Keep the old key format.\n\n"
        f"Assistant: Fixed. {WHY} {MARK}\n\nUser: to staging only"
    )


def test_only_this_repository_is_read(
    repo: Path, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "x")
    linked, removed = tmp_path / "linked", repo / ".claude" / "worktrees" / "gone"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked))
    inner = _init(repo / "vendor" / "clone")
    sibling = _init(repo.parent / "project-two")
    outside = _init(tmp_path / "elsewhere")
    places = {
        "top": repo,
        "below": repo / "src",
        "linked": linked,
        "removed": removed,
        "inner": inner,
        "sibling": sibling,
        "outside": outside,
    }
    for name, place in places.items():
        _write_lines(
            _claude_path(home, place, name), [_claude_line(place, "user", f"{name}: {ASK}")]
        )
        _write_lines(
            home / f".codex/sessions/2026/03/05/rollout-2026-03-05T10-00-00-{name}.jsonl",
            [
                {"type": "session_meta", "payload": {"cwd": str(place)}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"codex {name}: {ASK}"}],
                    },
                },
            ],
        )
    opened: list[str] = []
    real = Path.open

    def watch(self: Path, *args: object, **kwargs: object):
        opened.append(self.name)
        return real(self, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(Path, "open", watch)
    items = collect_sessions(repo, home=home, limit=50)
    ours = {"top", "below", "linked", "removed"}
    said = {i.text.removeprefix("User: ").partition(":")[0] for i in items}
    assert said == ours | {f"codex {name}" for name in ours}
    # The folder name alone rules this one out, so its file is not even opened.
    assert "outside.jsonl" not in opened


def test_a_session_that_moves_away_loses_only_that_part(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    _commit(repo, "x")
    other = _init(tmp_path / "other")
    _write_lines(
        _claude_path(home, repo),
        [
            _claude_line(repo, "user", ASK),
            _claude_line(other, "user", "The other project's plans are private, keep them out", 1),
            _claude_line(repo, "assistant", _said(WHY), 2),
        ],
    )
    (item,) = collect_sessions(repo, home=home, limit=10)
    assert item.text == f"User: {ASK}\n\nAssistant: {WHY}"


def test_long_sessions_split_and_only_the_last_part_changes(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    lines = []
    for n in range(20):
        lines += [
            _claude_line(repo, "user", f"Question {n}: {ASK}", 2 * n),
            _claude_line(repo, "assistant", _said(f"Answer {n}: " + f"{WHY} " * 6), 2 * n + 1),
        ]
    path = _claude_path(home, repo)
    _write_lines(path, lines[:30])
    before = collect_sessions(repo, home=home, limit=50)
    again = collect_sessions(repo, home=home, limit=50)
    _write_lines(path, lines[:31])
    after = collect_sessions(repo, home=home, limit=50)
    assert before == again
    assert len(before) > 1
    assert after[-len(before) + 1 :] == before[1:]
    assert before[0].ref not in {i.ref for i in after}
    ends = [i.ref.removeprefix("session:claude/s1#").split("-") for i in reversed(after)]
    assert ends[0][0] == "0"
    assert ends[-1][1] == "30"
    assert [int(a) for a, _ in ends[1:]] == [int(b) + 1 for _, b in ends[:-1]]
    assert all(len(i.text) <= 6000 for i in after)
    assert len(collect_sessions(repo, home=home, limit=1)) == 1


def test_a_resumed_session_is_not_read_twice(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    first = [_claude_line(repo, "user", ASK), _claude_line(repo, "assistant", _said(WHY), 1)]
    _write_lines(_claude_path(home, repo, "a"), first)
    _write_lines(_claude_path(home, repo, "b"), first)
    assert len(collect_sessions(repo, home=home, limit=10)) == 1


def test_sessions_stop_at_until(repo: Path, home: Path) -> None:
    sha = _commit(repo, "x", day=4)
    _commit(repo, "y", day=6)
    _write_lines(_claude_path(home, repo), [_claude_line(repo, "user", ASK)])
    assert collect_sessions(repo, home=home, limit=5, until=sha) == []
    assert len(collect_sessions(repo, home=home, limit=5, until="HEAD")) == 1


def _codex_message(role: str, text: str, **more: object) -> dict:
    kind = "input_text" if role == "user" else "output_text"
    content = [{"type": kind, "text": text}]
    return {"type": "message", "role": role, "content": content, **more}


def test_codex_session(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    payloads = [
        _codex_message("user", "# AGENTS.md instructions for /x\n\n<INSTRUCTIONS>r</INSTRUCTIONS>"),
        _codex_message("user", f"<environment_context>\n<cwd>{repo}</cwd>\n</environment_context>"),
        _codex_message("developer", "developer rules"),
        _codex_message("user", ASK),
        _codex_message("assistant", "Looking.", phase="commentary"),
        {"type": "function_call", "name": "shell", "arguments": "{}"},
        {"type": "function_call_output", "output": "tool output"},
        _codex_message("assistant", WHY, phase="final_answer"),
    ]
    meta = {"id": "abc", "cwd": str(repo), "source": "cli"}
    stamp = {"timestamp": "2026-03-07T00:00:00Z"}
    folder = home / ".codex" / "sessions" / "2026" / "03" / "07"
    _write_lines(
        folder / "rollout-2026-03-07T00-00-00-new.jsonl",
        [
            {**stamp, "type": "session_meta", "payload": meta},
            *({**stamp, "type": "response_item", "payload": p} for p in payloads),
            {**stamp, "type": "event_msg", "payload": {"type": "agent_message", "message": WHY}},
        ],
    )
    # Before late 2025 each line was the bare payload and only the prompt named the folder.
    _write_lines(folder / "rollout-2025-06-01-old.jsonl", [{"id": "old"}, *payloads])
    _write_lines(
        folder / "rollout-2026-03-07T00-00-00-sub.jsonl",
        [
            {"type": "session_meta", "payload": {**meta, "source": {"subagent": "review"}}},
            {"type": "response_item", "payload": _codex_message("user", ASK)},
        ],
    )
    items = collect_sessions(repo, home=home, limit=10)
    assert {i.text for i in items} == {f"User: {ASK}\n\nAssistant: {WHY}"}
    assert len(items) == 2
    assert any(i.date == "2026-03-07" for i in items)


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs the zstd program")
def test_codex_compressed_session(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    path = home / ".codex/sessions/rollout-2026-03-07T00-00-00-z.jsonl"
    _write_lines(
        path,
        [
            {"type": "session_meta", "payload": {"cwd": str(repo)}},
            {"type": "response_item", "payload": _codex_message("user", ASK)},
        ],
    )
    subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
    assert len(collect_sessions(repo, home=home, limit=10)) == 1


def test_gemini_sessions(repo: Path, home: Path, tmp_path: Path) -> None:
    _commit(repo, "x")
    top = str(repo.resolve())
    base = home / ".gemini" / "tmp"
    user = {"id": "1", "type": "user", "timestamp": "2026-03-08T00:00:00Z", "content": ASK}
    answer = {"id": "2", "type": "gemini", "content": [{"text": WHY}], "thoughts": [{"x": 1}]}
    old = {"sessionId": "old", "messages": [user, {"type": "info", "content": "note"}, answer]}
    hashed = base / hashlib.sha256(top.encode()).hexdigest() / "chats"
    hashed.mkdir(parents=True)
    (hashed / "session-old.json").write_text(json.dumps(old))
    (hashed / "session-bad.json").write_text('{"messages": [')
    _write_lines(
        base / "project" / "chats" / "session-new.jsonl",
        [
            {"sessionId": "new", "projectHash": "h"},
            {**user, "content": [{"text": f"Now: {ASK}"}]},
            {**answer, "id": "3", "content": "withdrawn answer"},
            {"$rewindTo": "3"},
            {**answer, "content": f"Now: {WHY}"},
        ],
    )
    (base / "project" / ".project_root").write_text(top)
    _write_lines(base / "other" / "chats" / "session-x.jsonl", [{"sessionId": "x"}, user])
    (base / "other" / ".project_root").write_text(str(_init(tmp_path / "other")))
    texts = {i.ref: i.text for i in collect_sessions(repo, home=home, limit=10)}
    assert texts == {
        "session:gemini/old#0-1": f"User: {ASK}\n\nAssistant: {WHY}",
        "session:gemini/new#0-1": f"User: Now: {ASK}\n\nAssistant: Now: {WHY}",
    }


def _opencode_parts(text: str) -> list[dict]:
    return [
        {"type": "text", "text": "added by the agent", "synthetic": True},
        {"type": "reasoning", "text": "thought"},
        {"type": "text", "text": text},
    ]


def test_opencode_databases_and_files(repo: Path, home: Path, tmp_path: Path) -> None:
    _commit(repo, "x")
    other = _init(tmp_path / "other")
    base = home / ".local" / "share" / "opencode"
    base.mkdir(parents=True)
    created = 1_772_900_000_000
    with sqlite3.connect(base / "opencode.db") as db:
        db.executescript(
            "CREATE TABLE session (id, directory, parent_id);"
            "CREATE TABLE message (id, session_id, data, time_created);"
            "CREATE TABLE part (id, message_id, session_id, data);"
            "CREATE TABLE session_v2 (id, directory, parent_id);"
            "CREATE TABLE session_message (id, session_id, type, seq, data, time_created);"
            "CREATE TABLE session_part (message_id, session_id, ordinal, type, data);"
        )
        for key, place, parent in (
            ("one", repo, None),
            ("sub", repo, "one"),
            ("theirs", other, None),
        ):
            db.execute("INSERT INTO session VALUES (?, ?, ?)", (key, str(place), parent))
            for n, (role, text) in enumerate(
                (("user", f"{key} {ASK}"), ("assistant", f"{key} {WHY}"))
            ):
                data = json.dumps({"role": role})
                db.execute(
                    "INSERT INTO message VALUES (?,?,?,?)", (f"{key}{n}", key, data, created)
                )
                for i, part in enumerate(_opencode_parts(text)):
                    row = (f"{key}{n}{i}", f"{key}{n}", key, json.dumps(part))
                    db.execute("INSERT INTO part VALUES (?,?,?,?)", row)
        db.execute("INSERT INTO session_v2 VALUES ('two', ?, NULL)", (str(repo),))
        user = json.dumps({"text": f"two {ASK}"})
        db.execute("INSERT INTO session_message VALUES ('m1','two','user',1,?,?)", (user, created))
        db.execute(
            "INSERT INTO session_message VALUES ('m2','two','assistant',2,'{}',?)", (created,)
        )
        text = json.dumps({"text": WHY})
        db.execute("INSERT INTO session_part VALUES ('m2','two',0,'text',?)", (text,))
    db.close()
    storage = base / "storage"
    for path, value in {
        "session/p/three.json": {"id": "three", "directory": str(repo)},
        "message/three/m1.json": {"id": "m1", "role": "user", "time": {"created": created}},
        "part/m1/p1.json": {"type": "text", "text": f"three {ASK}"},
        "session/p/one.json": {"id": "one", "directory": str(repo)},
    }.items():
        (storage / path).parent.mkdir(parents=True, exist_ok=True)
        (storage / path).write_text(json.dumps(value))
    before = sorted(p.name for p in base.iterdir())
    texts = {i.ref: i.text for i in collect_sessions(repo, home=home, limit=10)}
    assert texts == {
        "session:opencode/one#0-1": f"User: one {ASK}\n\nAssistant: one {WHY}",
        "session:opencode/two#0-1": f"User: two {ASK}\n\nAssistant: {WHY}",
        "session:opencode/three#0-0": f"User: three {ASK}",
    }
    assert sorted(p.name for p in base.iterdir()) == before


def test_cursor_reads_only_the_chats_of_this_workspace(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    _commit(repo, "x")
    base = home / ".config" / "Cursor" / "User"
    for name, place, chat in (("w1", repo, "c1"), ("w2", _init(tmp_path / "other"), "c2")):
        folder = base / "workspaceStorage" / name
        folder.mkdir(parents=True)
        (folder / "workspace.json").write_text(json.dumps({"folder": place.resolve().as_uri()}))
        db = sqlite3.connect(folder / "state.vscdb")
        db.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
        chats = json.dumps({"allComposers": [{"composerId": chat}]})
        db.execute("INSERT INTO ItemTable VALUES ('composer.composerData', ?)", (chats,))
        db.commit()
        db.close()
    (base / "globalStorage").mkdir()
    db = sqlite3.connect(base / "globalStorage" / "state.vscdb")
    db.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value BLOB)")
    for chat in ("c1", "c2"):
        heads = [{"bubbleId": b} for b in ("1", "2", "3", "missing")]
        rows = {
            f"composerData:{chat}": {
                "createdAt": 1_772_900_000_000,
                "fullConversationHeadersOnly": heads,
            },
            f"bubbleId:{chat}:1": {"type": 1, "text": f"{chat} {ASK}"},
            f"bubbleId:{chat}:2": {"type": 2, "text": "", "toolFormerData": {"name": "read"}},
            f"bubbleId:{chat}:3": {"type": 2, "text": WHY},
        }
        for key, value in rows.items():
            db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (key, json.dumps(value).encode()))
    db.commit()
    db.close()
    (item,) = collect_sessions(repo, home=home, limit=10)
    assert (item.ref, item.text) == (
        "session:cursor/c1#0-1",
        f"User: c1 {ASK}\n\nAssistant: {WHY}",
    )


def test_broken_stores_are_counted_not_raised(repo: Path, home: Path) -> None:
    _commit(repo, "x")
    base = home / ".local" / "share" / "opencode"
    base.mkdir(parents=True)
    (base / "opencode.db").write_bytes(b"not a database" * 100)
    _claude_path(home, repo).parent.mkdir(parents=True)
    _claude_path(home, repo).write_bytes(b"\xff\xfe\x00{}\n" + b"[" * 100_000 + b"\n")
    skipped: Counter[str] = Counter()
    assert collect_sessions(repo, home=home, limit=10, skipped=skipped) == []
    assert skipped["session:opencode_unreadable"] == 1


# -- GitHub --


def _comment(text: str, who: str = "MEMBER", day: int = 3, kind: str = "User") -> dict:
    return {
        "authorAssociation": who,
        "body": text,
        "createdAt": f"2026-03-{day:02}T00:00:00Z",
        "author": {"__typename": kind},
    }


def _node(number: int, day: int, **more: object) -> dict:
    return {
        "number": number,
        "title": f"Change {number}",
        "body": f"{WHY}<!-- template -->\n- [ ] unticked",
        "closedAt": f"2026-03-{day:02}T00:00:00Z",
        "author": {"login": "someone"},
        "authorAssociation": "NONE",
        "comments": {"nodes": []},
        **more,
    }


@pytest.fixture
def answers(repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    """What GitHub holds; two nodes to a page."""
    _git(repo, "remote", "add", "origin", "git@github.com:acme/project.git")
    held: dict[str, list[dict]] = {"pullRequests": [], "issues": []}

    def run(gh: str, *args: str) -> SimpleNamespace:
        if args[0] == "auth":
            return SimpleNamespace(returncode=0, stdout=b"token")
        assert "owner=acme" in args
        assert "name=project" in args
        nodes = held["issues" if "issues(" in " ".join(args) else "pullRequests"]
        start = next((int(a.removeprefix("after=")) for a in args if a.startswith("after=")), 0)
        more = {"hasNextPage": start + 2 < len(nodes), "endCursor": str(start + 2)}
        page = {"pageInfo": more, "nodes": nodes[start : start + 2]}
        body = {"data": {"repository": {"page": page}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body).encode())

    monkeypatch.setattr(github, "_run", run)
    monkeypatch.setattr(github.shutil, "which", lambda name: f"/bin/{name}")
    return held


def test_github_keeps_the_body_and_the_last_maintainer_comments(
    repo: Path, answers: dict[str, list[dict]]
) -> None:
    comments = [
        _comment("I disagree with all of this, sorry about that", "NONE"),
        _comment("Coverage went up by two percent in this run", "MEMBER", kind="Bot"),
        *(_comment(f"Round {n}: " + "still not convinced " * 40, day=n) for n in range(1, 20)),
        _comment("Merged, because the token=ghp_" + "a1" * 18 + " path is dead", day=20),
    ]
    files = {"nodes": [{"path": "cache.py"}]}
    answers["pullRequests"] = [
        _node(5, 21, mergedAt="2026-03-21T00:00:00Z", files=files, comments={"nodes": comments}),
        _node(4, 9, title="Bump x from 1 to 2"),
        _node(3, 8, body="short"),
        _node(2, 7),
    ]
    answers["issues"] = [
        _node(8, 22),
        _node(7, 20, comments={"nodes": [_comment("We will not do this, it breaks old stores")]}),
    ]
    skipped: Counter[str] = Counter()
    items = collect_github(repo, limit=10, skipped=skipped)
    assert [i.ref for i in items] == ["pull:5", "issue:7", "pull:2"]
    pull = items[0]
    assert (pull.date, pull.files) == ("2026-03-21", ("cache.py",))
    assert pull.text.startswith(f"Change 5\n\n{WHY}")
    assert len(pull.text) <= 6000
    assert "Round 19" in pull.text
    assert "Round 1:" not in pull.text
    assert "a1a1" not in pull.text
    assert "Merged, because" in pull.text
    for absent in ("disagree", "Coverage", "template", "unticked"):
        assert absent not in pull.text
    assert skipped == {
        "github:bump_or_release": 1,
        "github:short": 1,
        "github:issue_without_maintainer": 1,
    }
    assert [i.ref for i in collect_github(repo, limit=1)] == ["pull:5"]


def test_github_stops_at_until(repo: Path, answers: dict[str, list[dict]]) -> None:
    sha = _commit(repo, "x", day=10)
    late = _comment("Reopened later for a different and better reason", day=12)
    answers["pullRequests"] = [_node(2, 11), _node(1, 9, comments={"nodes": [late]})]
    (item,) = collect_github(repo, limit=10, until=sha)
    assert item.ref == "pull:1"
    assert "Reopened" not in item.text


def test_github_says_why_it_has_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def reason() -> dict[str, int]:
        skipped: Counter[str] = Counter()
        assert collect_github(repo, limit=5, skipped=skipped) == []
        return dict(skipped)

    failed = SimpleNamespace(returncode=1, stdout=b"")
    assert reason() == {"github:origin_is_not_github": 1}
    _git(repo, "remote", "add", "origin", "https://github.com.evil.example/acme/project")
    assert reason() == {"github:origin_is_not_github": 1}
    _git(repo, "remote", "set-url", "origin", "https://github.com/acme/project")
    monkeypatch.setattr(github.shutil, "which", lambda name: None)
    assert reason() == {"github:gh_not_installed": 1}
    monkeypatch.setattr(github.shutil, "which", lambda name: "gh")
    monkeypatch.setattr(github, "_run", lambda *a: failed)
    assert reason() == {"github:gh_not_logged_in": 1}
    monkeypatch.setattr(github, "_logged_in", lambda gh: True)
    assert reason() == {"github:pulls_not_readable": 1, "github:issues_not_readable": 1}


# -- all together --


def test_collect_all(repo: Path, home: Path, answers: dict[str, list[dict]]) -> None:
    _commit(repo, f"Change 2 (#2)\n\n{WHY}", day=2)
    own = _commit(repo, f"A commit of its own\n\n{WHY}", day=3)
    _write_lines(_claude_path(home, repo), [_claude_line(repo, "user", ASK)])
    answers["pullRequests"] = [_node(2, 2)]
    options = SimpleNamespace(home=home, limit=None)
    items, skipped = collect_all(repo, options)
    assert [i.ref for i in items] == ["session:claude/s1#0-0", f"commit:{own[:12]}", "pull:2"]
    assert skipped == {"commit:same_as_pull": 1}
    items, _ = collect_all(repo, {"home": home, "limit": 1, "github": False})
    assert [i.kind for i in items] == ["session"]
    items, _ = collect_all(repo, {"home": home, "sessions": False, "github": False})
    assert [i.kind for i in items] == ["commit", "commit"]

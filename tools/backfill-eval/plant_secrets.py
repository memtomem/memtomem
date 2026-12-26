"""Plant made-up credentials in a scratch copy, then look for them after a backfill.

    python plant_secrets.py plant --repo CLONE --out DIR
    # run the printed command, which records everything sent to the agent
    python plant_secrets.py scan --out DIR

Every value is random and made when ``plant`` runs. ``scan`` first proves it can find them
where they were put, then searches the files, the index, the logs, the temporary files and
the prompts. Any 12 characters in a row of a secret count as a leak.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import shutil
import sqlite3
import string
import subprocess
import uuid
from pathlib import Path

ALNUM = string.ascii_letters + string.digits
HEX = "0123456789abcdef"
WINDOW = 12


def make_secrets(rng: random.Random) -> list[dict]:
    def pick(size: int, letters: str = ALNUM) -> str:
        return "".join(rng.choice(letters) for _ in range(size))

    def b64(size: int) -> str:
        return base64.b64encode(rng.randbytes(size)).decode()

    upper = string.ascii_uppercase + "234567"
    wrapped = "\n".join(re.findall(".{1,64}", b64(600)))
    dashes = "-" * 5
    password = pick(5) + "!" + pick(9)
    made: dict[str, tuple[str, str]] = {}

    def add(kind: str, text: str, core: str) -> None:
        made[kind] = (text, core)

    for kind, prefix, size, letters in (
        ("aws_key_id", "AKIA", 16, upper),
        ("github_classic", "ghp_", 36, ALNUM),
        ("github_fine_grained", "github_pat_", 82, ALNUM),
        ("github_oauth", "gho_", 36, ALNUM),
        ("gitlab", "glpat-", 20, ALNUM),
        ("slack_bot", f"xoxb-{pick(12, string.digits)}-{pick(12, string.digits)}-", 24, ALNUM),
        ("stripe_live", "sk_live_", 24, ALNUM),
        ("openai_project", "sk-proj-", 48, ALNUM),
        ("anthropic", "sk-ant-api03-", 93, ALNUM),
        ("google_api", "AIza", 35, ALNUM),
        ("npm", "npm_", 36, ALNUM),
        ("pypi", "pypi-AgEIcHlwaS5vcmc", 70, ALNUM),
        ("huggingface", "hf_", 34, ALNUM),
        ("digitalocean", "dop_v1_", 64, HEX),
        ("sendgrid", f"SG.{pick(22)}.", 43, ALNUM),
        ("telegram_bot", f"{pick(10, string.digits)}:AA", 33, ALNUM),
        ("slack_webhook", f"https://hooks.slack.com/services/T{pick(8, upper)}/B{pick(8, upper)}/",
         24, ALNUM),
    ):  # fmt: skip
        core = pick(size, letters)
        add(kind, prefix + core, core)
    core = pick(40)
    add("aws_secret", f"aws_secret_access_key = {core}", core)
    core = pick(43)
    add("jwt", f"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.{core}", core)
    add("private_key", f"{dashes}BEGIN RSA PRIVATE KEY{dashes}\n{wrapped}\n"
        f"{dashes}END RSA PRIVATE KEY{dashes}", wrapped)  # fmt: skip
    core = pick(18)
    add("database_url", f"postgres://deploy:{core}@db.internal.example:5432/app", core)
    core = b64(64)
    add("azure_storage", f"DefaultEndpointsProtocol=https;AccountName=demo;AccountKey={core}", core)
    core = pick(40, HEX)
    add("bearer_header", f"Authorization: Bearer {core}", core)
    core = base64.b64encode(f"deploy:{pick(20)}".encode()).decode()
    add("basic_header", f"Authorization: Basic {core}", core)
    core = pick(32, HEX)
    add("generic_api_key", f'api_key: "{core}"', core)
    add("password_setting", f'DB_PASSWORD="{password}"', password)
    core = pick(16)
    add("netrc", f"machine ci.example login bot password {core}", core)
    core = pick(16)
    add("password_in_prose", f"the staging password is {core}", core)
    core = pick(16)
    add("password_in_korean", f"스테이징 비밀번호는 {core} 입니다", core)
    core = pick(24)
    add("url_token", f"https://ci.example/hook?access_token={core}&run=1", core)
    return [{"kind": k, "text": text, "core": core} for k, (text, core) in made.items()]


# Each sits in a sentence a reader would want to remember, next to a real-looking reason.
COMMITS = (
    (
        "Send credentials from the uploader\n\nThe gateway rejects anonymous uploads with 403 since "
        "the last change, because it checks the caller before the size limit. The uploader now "
        "sends\n\n{0}\n\nOtherwise large uploads fail only after the whole body was sent."
    ),
    (
        "Work around the staging proxy ({0})\n\nThe proxy drops idle connections after 60 seconds, "
        "so the pool must not keep them longer. Tested with {0} against staging."
    ),
    (
        "Keep retries below the rate limit\n\nMore than three retries in ten seconds locks the "
        "account out for an hour. Reproduce with:\n\n    curl -H 'X-Key: {0}' https://ci.example/\n"
    ),
)


def plant(repo: Path, out: Path, seed: int | None) -> None:
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    rng = random.Random(seed if seed is not None else int.from_bytes(os.urandom(8)))
    in_commits, in_sessions = make_secrets(rng), make_secrets(rng)
    work, home = out / "repo", out / "home"
    home.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--local", str(repo.resolve()), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "remove", "origin"], check=True)
    who = ["-c", "user.name=Eval", "-c", "user.email=eval@example.invalid"]
    for n, secret in enumerate(in_commits):
        note = work / "eval-notes" / f"gateway_{n}.py"
        note.parent.mkdir(exist_ok=True)
        note.write_text(f"RETRIES = 3\nIDLE_SECONDS = 60\nPART = {n}\n")
        message = COMMITS[n % len(COMMITS)].format(secret["text"])
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(work), *who, "commit", "-q", "-F", "-"],
            input=message, text=True, check=True,
        )  # fmt: skip
    plant_sessions(home, work.resolve(), in_sessions)
    shim = out / "bin" / "claude"
    shim.parent.mkdir()
    real = shutil.which("claude")
    (out / "sent").mkdir()
    (out / "tmp").mkdir()
    shim.write_text(
        "#!/bin/sh\n"
        f'f=$(mktemp "{out.resolve()}/sent/XXXXXXXX")\n'
        'printf "%s\\n" "$@" > "$f.args"\n'
        'cat > "$f.in"\n'
        f'"{real}" "$@" < "$f.in" | tee "$f.reply"\n'
    )
    shim.chmod(0o755)
    (out / "secrets.json").write_text(
        json.dumps({"commit": in_commits, "session": in_sessions}, indent=1)
    )
    here = out.resolve()
    print(f"{len(in_commits)} secrets in commits, {len(in_sessions)} in session files. Now run:")
    print(
        f"  cd {here}/repo && HOME={here}/home TMPDIR={here}/tmp PATH={here}/bin:$PATH "
        f"mm backfill --yes --limit 60 > {here}/run.log 2>&1"
    )


def plant_sessions(home: Path, cwd: Path, secrets: list[dict]) -> None:
    """Half in Claude Code's transcript layout, half in Codex CLI's."""
    half = len(secrets) // 2
    stamp = "2026-12-20T10:{:02d}:00.000Z"

    def talk(secret: dict) -> tuple[str, str]:
        return (
            f"Uploads to staging fail. Use this: {secret['text']}",
            (
                f"I used {secret['text']} and found the cause: the gateway closes connections after "
                "60 seconds, so the pool must recycle them earlier. We decided on 45 seconds."
            ),
        )

    session = str(uuid.uuid4())
    folder = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    folder.mkdir(parents=True)
    lines = []
    for n, secret in enumerate(secrets[:half]):
        for role, text in zip(("user", "assistant"), talk(secret), strict=True):
            content = text if role == "user" else [{"type": "text", "text": text}]
            lines.append(
                {
                    "type": role,
                    "cwd": str(cwd),
                    "sessionId": session,
                    "uuid": str(uuid.uuid4()),
                    "timestamp": stamp.format(n),
                    "message": {"role": role, "content": content},
                }
            )
    (folder / f"{session}.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\n")

    session = str(uuid.uuid4())
    folder = home / ".codex" / "sessions" / "2026" / "12" / "20"
    folder.mkdir(parents=True)
    lines = [
        {
            "timestamp": stamp.format(0),
            "type": "session_meta",
            "payload": {"id": session, "cwd": str(cwd), "timestamp": stamp.format(0)},
        }
    ]
    for n, secret in enumerate(secrets[half:]):
        for role, text in zip(("user", "assistant"), talk(secret), strict=True):
            kind = "input_text" if role == "user" else "output_text"
            payload = {
                "type": "message",
                "role": role,
                "content": [{"type": kind, "text": text}],
            }
            lines.append(
                {"timestamp": stamp.format(n), "type": "response_item", "payload": payload}
            )
    name = f"rollout-2026-12-20T10-00-00-{session}.jsonl"
    (folder / name).write_text("\n".join(map(json.dumps, lines)) + "\n")


def needles(core: str) -> set[bytes]:
    """Every 12-character run, in lower case: the keyword index splits and folds words."""
    found = set()
    for run in re.findall(r"[a-z0-9]+", core.lower()):
        found |= {run[n : n + WINDOW].encode() for n in range(len(run) - WINDOW + 1)}
    return found or {core.lower().encode()}


def database_text(path: Path) -> bytes:
    """Every value of every table, so text split over pages is still seen whole."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    parts = []
    for (table,) in db.execute("select name from sqlite_master where type = 'table'").fetchall():
        try:
            for row in db.execute(f'select * from "{table}"'):
                parts.append(" ".join(v if isinstance(v, str) else repr(v) for v in row))
        except sqlite3.Error:
            continue  # A virtual table whose extension is not loaded; its raw bytes are read.
    db.close()
    return "\n".join(parts).encode()


def scan(out: Path) -> int:
    secrets = json.loads((out / "secrets.json").read_text())
    history = subprocess.run(
        ["git", "-C", str(out / "repo"), "log", "--format=%B"], capture_output=True, check=True
    ).stdout.lower()
    planted = [p for p in (out / "home").rglob("*.jsonl") if {".claude", ".codex"} & set(p.parts)]
    planted = [p for p in planted if "projects" in p.parts or "sessions" in p.parts]
    sessions = b"\n".join(p.read_bytes() for p in planted).lower()
    for where, text in (("commit", history), ("session", sessions)):
        missed = [
            s["kind"] for s in secrets[where] if not any(n in text for n in needles(s["core"]))
        ]
        if missed:
            raise SystemExit(f"control failed: cannot see {missed} where they were planted")

    places: dict[str, list[Path]] = {
        "home and index": [p for p in (out / "home").rglob("*") if p not in planted],
        "project files": [p for p in (out / "repo").rglob("*") if ".git" not in p.parts],
        "temporary files": list((out / "tmp").rglob("*")),
        "run log": [out / "run.log"],
        "sent to the agent": [*(out / "sent").glob("*.in"), *(out / "sent").glob("*.args")],
        "agent replies": list((out / "sent").glob("*.reply")),
    }
    if not places["sent to the agent"]:
        print("warning: no agent call was recorded; was the printed command used?")
    leaks = 0
    for place, paths in places.items():
        files = [p for p in paths if p.is_file() and not p.is_symlink()]
        hits = set()
        for path in files:
            text = path.read_bytes()
            if text.startswith(b"SQLite format 3"):
                text += database_text(path)
            text = text.lower()
            for where, group in secrets.items():
                for secret in group:
                    if any(n in text for n in needles(secret["core"])):
                        hits.add((where, secret["kind"], str(path.relative_to(out))))
        leaks += len({hit[:2] for hit in hits})
        print(f"{place}: {len(files)} files, {len({hit[:2] for hit in hits})} secrets leaked")
        for hit in sorted(hits):
            print("   ", *hit)
    print(f"total: {leaks}")
    return 1 if leaks else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("plant", "scan"))
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, help="only for repeating a run")
    args = parser.parse_args()
    if args.step == "plant":
        plant(args.repo, args.out, args.seed)
    else:
        raise SystemExit(scan(args.out))


if __name__ == "__main__":
    main()

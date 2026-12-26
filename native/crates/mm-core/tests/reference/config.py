"""Random and hand-picked configurations, and what memtomem loads from each.

Usage: config.py HOME COUNT. One JSON object per line: the files and variables of a case, and the
outcome of ``build_fresh_config(migrate=True, strict_overrides=False)`` with HOME as the home
directory. HOME is wiped around every case, so the reader can lay the same files out there.
"""

import itertools
import json
import logging
import os
import random
import shutil
import sys
import warnings
from pathlib import Path

home = Path(sys.argv[1])
count = int(sys.argv[2])
for name in list(os.environ):
    if name.upper().startswith(("MEMTOMEM_", "LANGFUSE_")):
        del os.environ[name]
os.environ["HOME"] = str(home)

from memtomem import config as m  # noqa: E402
from memtomem.config_signature import build_fresh_config  # noqa: E402

BASE_ENV = dict(os.environ)
messages = []


class Collect(logging.Handler):
    def emit(self, record):
        messages.append(record.getMessage())


logging.getLogger().addHandler(Collect(logging.WARNING))
warnings.simplefilter("ignore")
rng = random.Random(20261227)


def plain(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, frozenset):
        return sorted(value)
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, m.NamespacePolicyRule):
        return {"path_glob": value.path_glob, "namespace": value.namespace}
    return value


def wipe():
    if home.exists():
        for path in home.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        shutil.rmtree(home)
    home.mkdir(parents=True)


def lay_out(files):
    for name, content, mode in files:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode == "dir":
            path.mkdir(exist_ok=True)
        elif mode == "link":
            path.symlink_to(content)
        else:
            path.write_bytes(content.encode("latin-1"))
            path.chmod(mode)


def attempt(call, *args):
    try:
        return call(*args)
    except Exception as exc:
        return {"error": str(exc)}


def run(files, env):
    wipe()
    lay_out(files)
    os.environ.clear()
    os.environ.update(BASE_ENV)
    for name, value in env:
        os.environ[name] = value
    messages.clear()
    m._WARNED_DROPPED_EXTENSIONS.clear()
    result = {"files": files, "env": env}
    try:
        cfg = build_fresh_config(migrate=True, strict_overrides=False)
    except Exception as exc:
        result["error"] = str(exc)
        result["class"] = type(exc).__name__
    else:
        # As text: NaN and infinity have to survive the trip.
        result["config"] = json.dumps(
            {
                section: {
                    field: plain(getattr(getattr(cfg, section), field))
                    for field in type(getattr(cfg, section)).model_fields
                }
                for section in type(cfg).model_fields
            }
        )
        result["diagnostics"] = [
            [d.section, d.path, d.error, d.layer] for d in cfg.load_diagnostics
        ]
        result["policy"] = attempt(m.embedding_policy_fingerprint, cfg.embedding)
        result["relative"] = attempt(m.relative_config_paths, cfg)
    result["warnings"] = list(messages)
    saved = home / ".memtomem/config.json"
    try:
        result["saved"] = saved.read_bytes().decode("latin-1")
    except OSError:
        result["saved"] = None
    sys.stdout.write(json.dumps(result) + "\n")


ANY = [
    None, True, False, 0, 1, -1, 2, 7, 1.0, 1.5, 0.0, -0.5, float("nan"), float("inf"), 1e30, 10**25, "", " ", "x",
    "1", " 12 ", "1.5", "0", "-3", "1_0", "nan", "true", "Yes", "off", "t", [], [1], ["a"], [None], [[]], {}, {"a": 1},
    "a,b", "[1, 2]", '["a", "b"]', '["a"', '["a", {}]', "é\n", "\x1b[31m", 100, 256, 257, 512, 1024, 8192, 65536,
]
BY_FIELD = {
    "provider": ["none", "onnx", "ONNX", "ollama", "openai", "fastembed", " onnx"],
    "model": ["", "bge-m3", "BGE-M3", "multilingual-e5-small", "intfloat/Multilingual-E5-small", "embeddinggemma-2",
              "all-MiniLM-L6-v2", "nomic"],
    "dimension": [0, 384, 768, 1024, "384", 384.0],
    "max_sequence_tokens": [0, 512, 1024, "512"],
    "onnx_variant": ["fp32", "int8-arm64", "int8-avx2"],
    "onnx_artifact_path": ["", "~/artifact", "artifact", "/nowhere"],
    "tokenizer": ["unicode61", "kiwipiepy"],
    "rrf_weights": [[1.0, 1.0], [0, 2], ["1", "0.5"], "1,2", "[0.5, 1]", [0, 0], [1, -1], [1], [True, 1], [1, 1e400],
                    [10**30, 1]],
    "system_namespace_prefixes": [["archive:"], [], ["x:", "archive:", "x:"], ["a\x00b"], [str(i) for i in range(11)]],
    "memory_dirs": [["~/notes"], ["~/notes", "/tmp//x/", "."], [""], "~/notes", ["~/vault/in"],
                    ["~/.memtomem/memories"]],
    "project_memory_dirs": [["~/p/.memtomem/memories"], [], ["~/vault"]],
    "read_only_memory_dirs": [["~/vault"], [], ["~/vault", "~/other"], None, "", {}, ["~/notes"], ["~/link"],
                              [1]],
    "supported_extensions": [[".md"], ["MD", " .Txt ", ""], [".lock"], [".tmp", ".md"], [], "frozenset({'.md', '.py'})",
                             "set()", "frozenset({})", "md,txt", {"md": False}, [1], '["md"]', "frozenset({\".a\"})"],
    "max_chunk_tokens": [64, 320, 384, 512, 8192, 63, 8193],
    "min_chunk_tokens": [0, 96, 128, 256, 257],
    "target_chunk_tokens": [0, 320, 384, 512],
    "hard_max_chunk_tokens": [0, 384, 8000],
    "chunk_context_tokens": [0, 1, 96, 512],
    "chunk_model_tokens": [512, 8192, 256],
    "chunk_tokenizer_path": ["", "~/tok.json", "tok.json",
                             "model:intfloat/multilingual-e5-small@614241f622f53c4eeff9890bdc4f31cfecc418b3"],
    "chunk_input_prefix": ["", "passage: "],
    "structured_chunk_mode": ["original", "recursive"],
    "exclude_patterns": [["*.log"], ["*.log", "*.log"], ["!"], ["\\"], ["a\\"], ["[a"], ["[z"], ["/"], ["#x"],
                         ["a/**/b", "**/", "[!a-c]x", "*/", "x\\ "], "*.a, *.b", '["*.a"]', "[abc]*.log", [""],
                         ["  "], ["!/"], [1, True, 2.5]],
    "auto_discover": [True, False, False, "no"],
    "watcher_backend": ["auto", "polling"],
    "half_life_days": [30, 0.05, "7", 1e400, -1],
    "lambda_param": [0.5, 1, 1.01],
    "max_boost": [1.5, 1, 0.9, 2],
    "default_namespace": ["default", "work", "a,b", ""],
    "rules": [
        [{"path_glob": "~/x/**", "namespace": "{parent}"}],
        [{"path_glob": "~/x/**", "namespace": "{parent}"}, {"path_glob": "~/x/**", "namespace": "{parent}"}],
        [{"path_glob": " a//b ", "namespace": " n "}, {"path_glob": "/a//b/", "namespace": "z{ancestor:2}"}],
        [{"path_glob": "", "namespace": ""}], [{"path_glob": "a"}], [{"path_glob": "a", "namespace": "b", "c": 1}],
        [{"path_glob": 1, "namespace": None}], [3], ["s"], '[{"path_glob": "a", "namespace": "b"}]', "[", "{}",
        [{"path_glob": "!", "namespace": "x"}], 
        [{"path_glob": "a", "namespace": "x" * 129}], [{"path_glob": "a", "namespace": "x\ty"}],
    ],
    "timeout_s": [30, 1e400, float("nan"), 0, "5"],
    "oversample": [2, 0.05, 11, "3.5"],
    "min_pool": [20, 300, 1, 0, 1001],
    "max_pool": [200, 10, 1000],
    "top_k": [20, 5, "30", 0, 500],
    "strategy": ["tags", "llm", "nope"],
    "weights": [[0.1, 0.2, 0.3, 0.4], ["1", 2], [None]],
    "query_entity_types": [["person"], ["person", "date", "person"], [], ["nope"], "person"],
    "min_confidence": [0, 1, 1.1, "0.6"],
    "events": [["add"], ["add", "x", 1, 1.0, True], []],
    "window_size": [0, 10, 11, 3],
    "sampling_rate": [0, 1, 1.5, "0.5", float("nan")],
    "payload_mode": ["metadata", "full", "Full"],
    "target_scope": ["user", "project_local", "User"],
    "langfuse_public_key": ["", "pk", None, 5],
    "langfuse_secret_key": ["", "sk"],
    "sqlite_path": ["~/x.db", "x.db", ":memory:", "file:x?mode=ro", "/a//b.db", ""],
    "jsonl_path": ["~/t.jsonl", "t.jsonl", 5],
    "known_projects_path": ["~/k.json", "k"],
}
TEMPLATES = ["{", "}", "{}", "{{x}}", "{parent}", "{parent:1}", "{parent!r}", "{ancestor}", "{ancestor:1}",
             "{ancestor:-1}", "{ancestor:x}", "{ancestor: 1_0 }", "{nope}", "{parent", "a{b}c", "{ancestor!r:2}",
             "{a[}", "{a[0]}", "{a{b}}", "{ancestor:{x}}", "{!", "{x!", "{x!r", "{x!rz}", "{ancestor:\u0663}", "]"]
SECTIONS = {
    name: list(field.annotation.model_fields) for name, field in m.Mem2MemConfig.model_fields.items()
}
HOT = ["embedding", "indexing", "search", "rerank", "namespace", "session_trace"]


def value_for(field):
    if field == "namespace":
        return "".join(rng.choice(TEMPLATES) for _ in range(rng.randrange(1, 3)))
    if field in BY_FIELD and rng.random() < 0.75:
        return rng.choice(BY_FIELD[field])
    return rng.choice(ANY)


def accepted(name, field, value):
    """Whether the environment may set the field so and still load."""
    cls = m.Mem2MemConfig.model_fields[name].annotation
    try:
        cls.model_validate({field: value})
    except Exception:
        return False
    return True


def section(odd=0.04):
    name = rng.choice(HOT) if rng.random() < 0.6 else rng.choice(list(SECTIONS))
    values = {f: value_for(f) for f in rng.sample(SECTIONS[name], min(len(SECTIONS[name]), rng.randrange(1, 5)))}
    if name == "namespace" and "rules" in values and rng.random() < 0.5:
        values["rules"] = [{"path_glob": rng.choice(["a", "~/b/*", "[a-c]"]), "namespace": value_for("namespace")}]
    if rng.random() < odd:
        values[rng.choice(["typo", "model_dump", "Enabled", "\x1b]0;x"])] = rng.choice(ANY)
    if rng.random() < odd:
        values = rng.choice([None, [], 3, "x"])
    return name, values


def document():
    data = dict(section() for _ in range(rng.randrange(4)))
    if rng.random() < 0.03:
        data[rng.choice(["nope", "model_dump", "load_diagnostics"])] = rng.choice([{"a": 1}, 3])
    if rng.random() < 0.7:
        indexing = data.setdefault("indexing", {})
        if isinstance(indexing, dict):
            indexing.setdefault("auto_discover", False)
    text = json.dumps(data, indent=rng.choice([None, 2]), ensure_ascii=rng.random() < 0.8)
    chance = rng.random()
    if chance < 0.02:
        text = rng.choice(["", "[]", "null", "{", text[:-1], text + "x", "\ufeff" + text, "{'a': 1}", text.replace(":", "")])
    raw = text.encode()
    if chance > 0.995:
        raw += b"\xff"
    return raw.decode("latin-1")


def variables():
    env = []
    for _ in range(rng.choice([0, 0, 0, 1, 1, 2, 3])):
        name, values = section(0.01)
        if isinstance(values, dict) and rng.random() < 0.9:
            values = {f: v for f, v in values.items() if accepted(name, f, v)}
        if not isinstance(values, dict) or rng.random() < 0.4:
            text = rng.choice([json.dumps(values), "null", "{}", "{"]) if rng.random() < 0.1 else json.dumps(values)
            if rng.random() < 0.3:
                text = text.replace('"enabled"', '"ENABLED"').replace('"model"', '"Model"')
            env.append([f"MEMTOMEM_{name.upper()}", text])
        else:
            for field, value in values.items():
                text = value if isinstance(value, str) else json.dumps(value)
                env.append([f"MEMTOMEM_{name.upper()}__{field.upper()}", text])
    env = [[n.lower() if rng.random() < 0.1 else n, v.replace("\x00", "")] for n, v in env if "\x00" not in n]
    if rng.random() < 0.02:
        env.append(["MEMTOMEM_NAMESPACE__RULES__PATH_GLOB", "x"])
    if rng.random() < 0.02:
        env.append(["LANGFUSE_PUBLIC_KEY", "a"])
        env.append(["LANGFUSE_SECRET_KEY", "b"])
    return env


def surroundings():
    files = []
    if rng.random() < 0.3:
        files.append([".claude/projects/-a/memory/MEMORY.md", "x", 0o644])
        files.append([".claude/projects/-b/memory/x.txt", "x", 0o644])
        files.append([".claude/projects/file", "x", 0o644])
    if rng.random() < 0.3:
        files.append([".claude/plans", "", "dir"])
    if rng.random() < 0.3:
        files.append([".codex/memories", "", "dir"])
    if rng.random() < 0.2:
        files.append(["artifact/manifest.json", "{}", 0o644])
    if rng.random() < 0.2:
        files.append(["notes", "", "dir"])
        files.append(["link", str(home / "notes"), "link"])
    return files


run([], [])
fixed = {
    "config.json": ["{}", '{"indexing": {"auto_discover": true}, "z": 1.50, "u": "\\u00e9"}', "[]", "nul", '{"a":1,}',
                    '{"search": {"default_top_k": 3}, "search": {"rrf_k": 4}}', '{"mmr": null}', '{"mmr": []}',
                    '{"decay": {"enabled": 1e400}}', '{"x": NaN}', '{"storage": {"sqlite_path": 5}}',
                    '{\r\n"a": \r\n}', "{\"a\": \"\x07\"}"],
}
for name, texts in fixed.items():
    for text in texts:
        run([[f".memtomem/{name}", text, 0o644]], [])
        run([[f".memtomem/{name}", text, 0o644], [".codex/memories", "", "dir"]], [])
        run([[f".memtomem/config.d/10.json", text, 0o644]], [])
run([[".memtomem/config.json", "{}", 0]], [])
run([[".memtomem/config.d/a.json", "{}", 0], [".memtomem/config.json", "{}", 0o600]], [])
run([[".memtomem/config.json", "", "dir"]], [])
run([[".memtomem/config.json", str(home / "gone.json"), "link"]], [])
run([[".memtomem/config.json", "config.json", "link"]], [])
run([[".memtomem/config.json", "real.json", "link"], [".memtomem/real.json", "{}", 0o644]], [])
run([[".memtomem/config.d", "x", 0o644]], [])
run([[".memtomem", "x", 0o644]], [])
for name in (".json", "x.JSON", "a.json", "b..json", "c.json.bak", "d.json/e", "\u00e9.json"):
    run([[f".memtomem/config.d/{name}", '{"mmr": {"enabled": true}}', 0o644]], [])
for text in ("", "{", "3", "null", '{"model": "x"}', '{"MODEL": "a", "model": "b"}', '{"model": "b", "MODEL": "a"}',
             "[]", '"x"'):
    run([[".memtomem/config.json", '{"embedding": {"model": "file"}}', 0o644]], [["MEMTOMEM_EMBEDDING", text]])
    run(
        [[".memtomem/config.json", '{"embedding": {"model": "file"}}', 0o644]],
        [["MEMTOMEM_EMBEDDING", text], ["memtomem_embedding__model", "field"], ["MEMTOMEM_EMBEDDING__", "q"]],
    )
run([], [["MEMTOMEM_\u017fEARCH__RRF_K", "3"], ["MEMTOMEM_SEARCH__RRF_K", "4"], ["memtomem_search__rrf_k", "5"]])
run([], [["MEMTOMEM_SEARCH__A__B", "3"], ["MEMTOMEM_SEARCH__A", "4"], ["MEMTOMEM_SEARCH__RRF_K__X", "5"]])
# Every short text in a number's alphabet, a few sections at a time.
INTS = [("consolidation_schedule", "max_groups"), ("policy", "max_actions_per_run"), ("query_expansion", "max_terms"),
        ("health_watchdog", "max_snapshots"), ("embedding", "dimension"), ("indexing", "chunk_context_tokens")]
FLOATS = [("search", "cache_ttl"), ("consolidation_schedule", "interval_hours"), ("webhook", "timeout_seconds"),
          ("policy", "scheduler_interval_minutes"), ("health_watchdog", "deep_interval_seconds")]
BOOLS = [("warmup", "enabled"), ("maintenance", "experimental_duplicate_brief"), ("webhook", "enabled"),
         ("context_gateway", "experimental_claude_projects_scan")]


def texts(alphabet, longest):
    for length in range(longest + 1):
        for letters in itertools.product(alphabet, repeat=length):
            yield "".join(letters)


def coercions(fields, values):
    values = iter(values)
    while batch := list(itertools.islice(values, len(fields))):
        data = {name: {field: value} for (name, field), value in zip(fields, batch)}
        run([[".memtomem/config.d/a.json", json.dumps(data), 0o644]], [])


for layer in ("config.json", "config.d/a.json"):
    for data in ({"indexing": {"read_only_memory_dirs": ["~nosuchuser"]}},
                 {"indexing": {"read_only_memory_dirs": ["~/v"], "memory_dirs": ["~nosuchuser/x"]}},
                 {"indexing": {"memory_dirs": ["~nosuchuser/x"], "auto_discover": True}},
                 {"storage": {"sqlite_path": "~nosuchuser/x"}, "indexing": {"auto_discover": False}},
                 {"namespace": {"rules": [{"path_glob": "~nosuchuser/x", "namespace": "x"}]}}):
        run([[f".memtomem/{layer}", json.dumps(data), 0o644]], [])
coercions(INTS, texts("05_.-+ ", 4))
coercions(FLOATS, texts("5_.-+e", 3))
coercions(FLOATS, ["nan", "NaN", "-nan", "inf", "-Infinity", "infinit", "1e400", "1_e5", "in_f", "0x1", "1e+5", "\u20035", "\x1c5"])
coercions(BOOLS, [2.0, 0.5, -1.0, 1e30, 2**63, 2**63 - 1, -(2**63), 10**30, *texts("tfynoTr", 3), "true", "TRUE", "yes", "off"])
coercions(INTS, [2.0**62, 2.0**63, -(2.0**63), 2.0**64, 9.2e18, "9" * 38, "9" * 19, 5.0, "\u20035", "\x1c5", "\u0665"])
# What the embedding model derives, with its budgets and the model spread over the layers.
PROFILE = {
    "embedding": {"provider": ["onnx", "onnx", "ONNX", "none"], "model": ["", "multilingual-e5-small", "BGE-M3", "embeddinggemma-2"],
                  "dimension": [0, 384, 768, 1024], "max_sequence_tokens": [512, 1024], "threads": [1],
                  "onnx_batch_size": [3], "onnx_variant": ["fp32", "int8-arm64"], "onnx_artifact_path": ["~/artifact", "~/none"]},
    "indexing": {"max_chunk_tokens": [320, 384, 512], "target_chunk_tokens": [300, 320, 384], "min_chunk_tokens": [64, 128],
                 "hard_max_chunk_tokens": [0, 300, 384], "chunk_context_tokens": [96, 200], "chunk_model_tokens": [512, 8192],
                 "chunk_input_prefix": ["passage: ", ""], "chunk_overlap_tokens": [10], "enrich_chunk_context": [True]},
}


def profile_section(name):
    fields = PROFILE[name]
    chosen = rng.sample(list(fields), rng.randrange(1, 4))
    if name == "embedding" and rng.random() < 0.6:
        chosen = {"provider", "model", *chosen}
    return {field: rng.choice(fields[field]) for field in chosen}


for _ in range(count // 2):
    files, env = [["artifact/manifest.json", "{}", 0o644]], []
    for name in ("config.d/a.json", "config.d/b.json", "config.json"):
        data = {n: profile_section(n) for n in PROFILE if rng.random() < 0.4}
        data.setdefault("indexing", {}).setdefault("auto_discover", False)
        files.append([f".memtomem/{name}", json.dumps(data), 0o644])
    if rng.random() < 0.3:
        name = rng.choice(list(PROFILE))
        for field, value in profile_section(name).items():
            if accepted(name, field, value):
                env.append([f"MEMTOMEM_{name}__{field}".upper(), str(value)])
    run(files, env)
for _ in range(count):
    files = surroundings()
    if rng.random() < 0.9:
        files.append([".memtomem/config.json", document(), 0o644])
    for name in rng.sample(["10-a.json", "20-b.json", "05.json"], rng.choice([0, 0, 1, 2])):
        files.append([f".memtomem/config.d/{name}", document(), 0o644])
    run(files, variables())
wipe()

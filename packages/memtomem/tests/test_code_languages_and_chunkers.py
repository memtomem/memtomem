"""Comprehensive tests for expanded code language support, chunkers, guards, and upload gating."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from memtomem.chunking.bounded import TokenBudget, chunk_code
from memtomem.chunking.code_languages import (
    DEFAULT_SUPPORTED_EXTENSIONS,
    GENERIC_CODE_EXTENSIONS,
    NEVER_INDEX_EXTENSIONS,
    TREESITTER_SPECS,
)
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.chunking.javascript import JavaScriptChunker
from memtomem.chunking.python_code import PythonChunker
from memtomem.chunking.registry import build_chunker_registry
from memtomem.chunking.treesitter_code import TreeSitterCodeChunker
from memtomem.config import (
    FIELD_CONSTRAINTS,
    IndexingConfig,
    Mem2MemConfig,
    _WARNED_DROPPED_EXTENSIONS,
    coerce_and_validate,
    load_config_overrides,
)
from memtomem.context._atomic import DIRTY_SKIP_SUFFIXES
from memtomem.indexing.dir_stats import _count_files_on_disk
from memtomem.indexing.engine import IndexEngine
from memtomem.indexing.watcher import _MarkdownEventHandler
from memtomem.models import ChunkType, IndexingStats
from memtomem.tools.export_import import _dict_to_chunk

_REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _non_blank_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _chunk_non_blank_lines(chunks) -> list[str]:
    out: list[str] = []
    for chunk in chunks:
        out.extend(line for line in chunk.content.splitlines() if line.strip())
    return out


# ---------------------------------------------------------------------------
# 1. SSOT invariants & plugin parity
# ---------------------------------------------------------------------------


class TestExtensionInvariantsAndParity:
    def test_default_supported_extensions_count_and_disjoint_from_reserved(self) -> None:
        assert len(DEFAULT_SUPPORTED_EXTENSIONS) == 27
        assert NEVER_INDEX_EXTENSIONS.isdisjoint(DEFAULT_SUPPORTED_EXTENSIONS)
        assert {".lock", ".tmp", ".bak"} <= NEVER_INDEX_EXTENSIONS
        assert DIRTY_SKIP_SUFFIXES <= NEVER_INDEX_EXTENSIONS

    def test_plain_text_not_in_tier2_default_registry(self) -> None:
        for ext in (".txt", ".csv", ".ini", ".cfg"):
            assert ext not in GENERIC_CODE_EXTENSIONS
            assert ext not in DEFAULT_SUPPORTED_EXTENSIONS
        registry = build_chunker_registry(IndexingConfig())
        for ext in (".txt", ".csv", ".ini", ".cfg", ".lock", ".tmp", ".bak"):
            assert registry.get(ext) is None

    def test_claude_automation_hook_dispatch_parity(self) -> None:
        """hook_dispatch.py SUPPORTED_SUFFIXES stays identical to DEFAULT_SUPPORTED_EXTENSIONS."""
        hook_path = (
            _REPO_ROOT
            / "packages"
            / "memtomem-claude-automation-plugin"
            / "bin"
            / "hook_dispatch.py"
        )
        tree = ast.parse(hook_path.read_text(encoding="utf-8"))
        found: set[str] | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "SUPPORTED_SUFFIXES":
                        value = ast.literal_eval(node.value)
                        assert isinstance(value, set)
                        found = set(value)
        assert found is not None, "SUPPORTED_SUFFIXES not found in hook_dispatch.py"
        assert found == set(DEFAULT_SUPPORTED_EXTENSIONS)


# ---------------------------------------------------------------------------
# 2. Tier-1A variant extensions (.pyi, .cjs, .mts, .cts, .tsx JSX)
# ---------------------------------------------------------------------------


class TestPythonAndJSTSVariants:
    def test_python_stub_pyi(self) -> None:
        chunker = PythonChunker()
        assert ".pyi" in chunker.supported_extensions()
        chunks = chunker.chunk_file(Path("stubs.pyi"), "def compute(x: int) -> str: ...\n")
        assert len(chunks) == 1
        assert chunks[0].metadata.chunk_type == ChunkType.PYTHON_FUNCTION
        assert chunks[0].metadata.heading_hierarchy == ("stubs", "compute")

    @pytest.mark.parametrize(
        ("filename", "expected_lang"),
        [
            ("mod.cjs", "javascript"),
            ("mod.mts", "typescript"),
            ("mod.cts", "typescript"),
        ],
    )
    def test_js_ts_module_variants(self, filename: str, expected_lang: str) -> None:
        chunker = JavaScriptChunker()
        code = "export function greet(name) {\n  return name;\n}\n"
        chunks = chunker.chunk_file(Path(filename), code)
        assert len(chunks) == 1
        assert chunks[0].metadata.language == expected_lang
        assert chunks[0].metadata.heading_hierarchy == ("mod", "greet")

    def test_tsx_uses_tsx_grammar_for_jsx(self) -> None:
        chunker = JavaScriptChunker()
        tsx = (
            "interface Props { label: string }\n\n"
            "export function Badge({ label }: Props) {\n"
            '  return <span className="badge">{label}</span>;\n'
            "}\n"
        )
        chunks = chunker.chunk_file(Path("Badge.tsx"), tsx)
        hierarchies = [c.metadata.heading_hierarchy for c in chunks]
        assert ("Badge", "Props") in hierarchies
        assert ("Badge", "Badge") in hierarchies
        assert all(c.metadata.language == "typescript" for c in chunks)


# ---------------------------------------------------------------------------
# 3. Tier-1B 10-language AST & lossless non-bounded invariant
# ---------------------------------------------------------------------------


_LANGUAGE_SAMPLES: list[tuple[str, str, str, list[str], ChunkType]] = [
    (
        "main.go",
        "go",
        'package main\n\nconst version = "1.0"\n\nvar count = 0\n\n'
        "type Server struct {\n\tPort int\n}\n\n"
        "// 한 🙂\nfunc (s *Server) Start() error {\n\treturn nil\n}\n\n"
        "func helper() int {\n\treturn 42\n}\n",
        ["Server", "Start", "helper"],
        ChunkType.CODE_CLASS,
    ),
    (
        "lib.rs",
        "rust",
        "use std::io;\n\nconst LIMIT: usize = 16;\n\n"
        "struct Worker {\n    id: usize,\n}\n\n"
        "impl Worker {\n    fn run(&self) {}\n}\n\n"
        "fn compute() -> usize {\n    LIMIT\n}\n",
        ["Worker", "compute"],
        ChunkType.CODE_CLASS,
    ),
    (
        "App.java",
        "java",
        "package demo;\n\nimport java.util.List;\n\n"
        "public class App {\n    public int run() {\n        return 1;\n    }\n}\n\n"
        "interface Runner {\n    void go();\n}\n",
        ["App", "Runner"],
        ChunkType.CODE_CLASS,
    ),
    (
        "util.c",
        "c",
        "#include <stdio.h>\n#define MAX_N 10\n\n"
        "struct Point {\n    int x;\n};\n\n"
        "int add(int a, int b) {\n    return a + b;\n}\n",
        ["Point", "add"],
        ChunkType.CODE_FUNCTION,
    ),
    (
        "api.h",
        "c",
        "#ifndef API_H\n#define API_H\n#define VERSION 2\nint proto_fn(int x);\n\n"
        "struct Handle {\n    int fd;\n};\n\n"
        "#endif\n",
        ["Handle"],
        ChunkType.CODE_CLASS,
    ),
    (
        "cpp_header.h",
        "cpp",
        "#pragma once\n\nnamespace engine {\nclass Widget {\npublic:\n    void draw();\n};\n}\n",
        ["engine"],
        ChunkType.CODE_CLASS,
    ),
    (
        "math.cpp",
        "cpp",
        "#include <vector>\n\n"
        "template<typename T>\nT double_val(T x) {\n    return x + x;\n}\n\n"
        "class Matrix {\npublic:\n    int size() const { return 0; }\n};\n",
        ["double_val", "Matrix"],
        ChunkType.CODE_CLASS,
    ),
    (
        "Service.cs",
        "csharp",
        "using System;\n\nnamespace Demo;\n\n"
        "public class Service {\n    public int Ping() => 1;\n}\n\n"
        "public interface IService {\n    int Ping();\n}\n",
        ["Service", "IService"],
        ChunkType.CODE_CLASS,
    ),
    (
        "Main.kt",
        "kotlin",
        "val globalFlag = true\n\n"
        "class Engine {\n    fun start() {}\n}\n\n"
        "fun main() {\n    println(globalFlag)\n}\n",
        ["Engine", "main"],
        ChunkType.CODE_CLASS,
    ),
    (
        "Model.swift",
        "swift",
        "import Foundation\n\n"
        "struct User {\n    let name: String\n}\n\n"
        "func greet(user: User) -> String {\n    return user.name\n}\n",
        ["User", "greet"],
        ChunkType.CODE_CLASS,
    ),
    (
        "worker.rb",
        "ruby",
        "require 'json'\n\n"
        "class Worker\n  def perform\n    true\n  end\nend\n\n"
        "def helper\n  42\nend\n",
        ["Worker", "helper"],
        ChunkType.CODE_CLASS,
    ),
    (
        "deploy.sh",
        "bash",
        "#!/usr/bin/env bash\nset -euo pipefail\nENV_NAME=prod\n\n"
        'deploy_step() {\n  echo "deploying $ENV_NAME"\n}\n\n'
        'echo "starting"\ndeploy_step\necho "done"\n',
        ["deploy_step"],
        ChunkType.CODE_FUNCTION,
    ),
]


class TestTreeSitterCodeChunker:
    @pytest.mark.parametrize(
        ("filename", "expected_lang", "source", "expected_symbols", "expected_type"),
        _LANGUAGE_SAMPLES,
        ids=[s[0] for s in _LANGUAGE_SAMPLES],
    )
    def test_ast_chunking_and_lossless_non_bounded_lines(
        self,
        filename: str,
        expected_lang: str,
        source: str,
        expected_symbols: list[str],
        expected_type: ChunkType,
    ) -> None:
        chunker = TreeSitterCodeChunker()
        chunks = chunker.chunk_file(Path(filename), source)
        assert chunks
        assert all(c.metadata.language == expected_lang for c in chunks)
        # Lossless invariant: every non-blank source line appears in chunk output.
        assert _chunk_non_blank_lines(chunks) == _non_blank_lines(source)
        # Non-overlapping ascending 1-based line ranges.
        prev_end = 0
        for c in chunks:
            assert c.metadata.start_line >= 1
            assert c.metadata.start_line <= c.metadata.end_line
            assert c.metadata.start_line > prev_end
            prev_end = c.metadata.end_line
        # Expected symbols extracted.
        names = {
            c.metadata.heading_hierarchy[-1]
            for c in chunks
            if len(c.metadata.heading_hierarchy) > 1
        }
        for sym in expected_symbols:
            assert sym in names, f"missing {sym} in {names} for {filename}"
        types = {c.metadata.chunk_type for c in chunks}
        assert expected_type in types
        assert ChunkType.CODE_BLOCK in types  # inter-symbol/leading/trailing code preserved

    @pytest.mark.parametrize("types_inside", [False, True], ids=["before-0.25", "since-0.25"])
    def test_types_of_a_file_scoped_namespace_are_top_level(self, types_inside: bool) -> None:
        """Both trees tree-sitter-c-sharp gives for ``namespace Demo;`` (#4514)."""

        def node(kind: str, *children: SimpleNamespace) -> SimpleNamespace:
            return SimpleNamespace(type=kind, children=list(children))

        name, types = node("identifier"), [node("class_declaration"), node("enum_declaration")]
        root = (
            node("compilation_unit", node("file_scoped_namespace_declaration", name, *types))
            if types_inside
            else node("compilation_unit", node("file_scoped_namespace_declaration", name), *types)
        )
        found = TreeSitterCodeChunker._iter_top_level_nodes(root)
        kinds = {n.type for n in types}
        assert [n for n in found if n.type in kinds] == types

    def test_pure_c_header_with_cpp_words_in_comments_stays_c(self) -> None:
        chunker = TreeSitterCodeChunker()
        header = (
            "/* this class of bugs in namespace foo with template<T> */\n"
            'static const char *msg = "class namespace template";\n\n'
            "struct Foo {\n    int x;\n};\n"
        )
        chunks = chunker.chunk_file(Path("pure_c.h"), header)
        assert chunks
        assert all(c.metadata.language == "c" for c in chunks)
        names = {
            c.metadata.heading_hierarchy[-1]
            for c in chunks
            if len(c.metadata.heading_hierarchy) > 1
        }
        assert "Foo" in names

    def test_has_error_falls_back_to_generic_code_block(self) -> None:
        chunker = TreeSitterCodeChunker()
        broken = "func broken( {\n    return ???\n}\n"
        chunks = chunker.chunk_file(Path("broken.go"), broken)
        assert len(chunks) == 1
        assert chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK
        assert chunks[0].metadata.language == "go"
        assert chunks[0].content == broken.rstrip("\n")

    def test_missing_grammar_falls_back_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from memtomem.chunking import treesitter_code

        def boom(*_args, **_kwargs):
            raise ImportError("no tree_sitter_go")

        monkeypatch.setattr(treesitter_code, "parse_with_spec", boom)
        chunker = TreeSitterCodeChunker()
        chunks = chunker.chunk_file(Path("main.go"), "package main\n\nfunc main() {}\n")
        assert chunks
        assert all(c.metadata.chunk_type == ChunkType.CODE_BLOCK for c in chunks)
        assert all(c.metadata.language == "go" for c in chunks)

    def test_all_10_grammars_abi_compatible(self) -> None:
        import tree_sitter
        from tree_sitter import Language

        for spec in TREESITTER_SPECS:
            lang = Language(spec.load_language())
            assert (
                tree_sitter.MIN_COMPATIBLE_LANGUAGE_VERSION
                <= lang.abi_version
                <= tree_sitter.LANGUAGE_VERSION
            ), f"{spec.name} abi {lang.abi_version} outside bounds"


# ---------------------------------------------------------------------------
# 4. GenericCodeChunker & bounded.chunk_code
# ---------------------------------------------------------------------------


class TestGenericAndBoundedCode:
    def test_generic_splits_large_blocks_with_accurate_line_numbers(self) -> None:
        cfg = IndexingConfig(max_chunk_tokens=12, target_chunk_tokens=10, min_chunk_tokens=4)
        chunker = GenericCodeChunker(indexing_config=cfg)
        lines = [f"SELECT {i} AS col_{i};" for i in range(1, 9)]
        content = "\n".join(lines[:4]) + "\n\n" + "\n".join(lines[4:]) + "\n"
        chunks = chunker.chunk_file(Path("queries.sql"), content)
        assert len(chunks) >= 2
        assert all(c.metadata.chunk_type == ChunkType.CODE_BLOCK for c in chunks)
        assert all(c.metadata.language == "sql" for c in chunks)
        assert _chunk_non_blank_lines(chunks) == lines

    def test_bounded_chunk_code_multilang_lossless_and_within_budget(self, tmp_path: Path) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tok = tokenizers.Tokenizer(
            tokenizers.models.BPE(vocab={ch: i for i, ch in enumerate(alphabet)}, merges=[])
        )
        tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tok.save(str(tok_path))
        cfg = IndexingConfig(
            hard_max_chunk_tokens=256,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=96,
            chunk_model_tokens=384,
            max_chunk_tokens=256,
            target_chunk_tokens=200,
            min_chunk_tokens=48,
        )
        budget = TokenBudget(cfg)
        for filename, expected_lang, source, _, _ in _LANGUAGE_SAMPLES:
            chunks = chunk_code(tmp_path / filename, source, cfg)
            assert "".join(c.content for c in chunks) == source, filename
            for c in chunks:
                assert budget.count(c.content) <= cfg.hard_max_chunk_tokens
                assert budget.count(c.retrieval_content, special=True) <= cfg.chunk_model_tokens
                assert c.metadata.language == expected_lang

    def test_bounded_kotlin_signature_excludes_body(self, tmp_path: Path) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tok = tokenizers.Tokenizer(
            tokenizers.models.BPE(vocab={ch: i for i, ch in enumerate(alphabet)}, merges=[])
        )
        tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tok.save(str(tok_path))
        cfg = IndexingConfig(
            hard_max_chunk_tokens=160,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=96,
            chunk_model_tokens=300,
            max_chunk_tokens=160,
            target_chunk_tokens=120,
            min_chunk_tokens=32,
        )
        source = (
            "class Engine {\n"
            "    fun start(port: Int) {\n"
            '        val secretBodyMarker = "BODY_SHOULD_NOT_BE_IN_SIGNATURE"\n'
            "        println(port)\n"
            "    }\n"
            "}\n"
        )
        chunks = chunk_code(tmp_path / "Engine.kt", source, cfg)
        assert chunks
        assert "".join(c.content for c in chunks) == source
        for c in chunks:
            assert "BODY_SHOULD_NOT_BE_IN_SIGNATURE" not in c.metadata.retrieval_context


# ---------------------------------------------------------------------------
# 5. Config drop+warn, FIELD_CONSTRAINTS write_validator, live swap, case folding
# ---------------------------------------------------------------------------


class TestConfigAndEngineContracts:
    def test_write_validator_rejects_reserved_and_empty(self) -> None:
        constraint = FIELD_CONSTRAINTS["indexing.supported_extensions"]
        assert coerce_and_validate([".MD", "go", ".py", ".c++"], constraint) == [
            ".c++",
            ".go",
            ".md",
            ".py",
        ]
        for bad in (".lock", ".tmp", ".bak", "LOCK"):
            with pytest.raises(ValueError, match="reserved internal extension"):
                coerce_and_validate([".md", bad], constraint)
        with pytest.raises(ValueError, match="at least one extension"):
            coerce_and_validate([], constraint)

    @pytest.mark.parametrize(
        "malformed",
        ["*.go", "src/.go", r"src\.go", ".tar.gz", ".go rs", ".", ""],
    )
    def test_write_validator_rejects_unmatchable_extensions(self, malformed: str) -> None:
        constraint = FIELD_CONSTRAINTS["indexing.supported_extensions"]
        with pytest.raises(ValueError, match="invalid"):
            coerce_and_validate([".md", malformed], constraint)

    def test_config_json_load_falls_back_to_defaults_when_only_reserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _WARNED_DROPPED_EXTENSIONS.clear()
        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        override = tmp_path / "config.json"
        override.write_text(
            json.dumps(
                {
                    "indexing": {
                        "memory_dirs": [str(mem_dir)],
                        "supported_extensions": [".lock"],
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("memtomem.config._CONFIG_OVERRIDE_PATH", override)
        cfg = Mem2MemConfig()
        with caplog.at_level(logging.WARNING, logger="memtomem.config"):
            load_config_overrides(cfg, migrate=False)
        assert cfg.indexing.memory_dirs == [mem_dir]
        assert cfg.indexing.supported_extensions == DEFAULT_SUPPORTED_EXTENSIONS
        warnings_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "falling back to defaults" in warnings_text

    @pytest.mark.parametrize("saved", [[], [""]])
    def test_config_json_load_keeps_an_empty_list_empty(
        self,
        saved: list[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A list saved empty admitted no file to a directory scan or a watcher event
        # before reserved suffixes were filtered at load; it must not widen to the
        # defaults on upgrade.
        _WARNED_DROPPED_EXTENSIONS.clear()
        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        (mem_dir / "note.md").write_text("# kept out\n", encoding="utf-8")
        override = tmp_path / "config.json"
        override.write_text(
            json.dumps(
                {"indexing": {"memory_dirs": [str(mem_dir)], "supported_extensions": saved}}
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("memtomem.config._CONFIG_OVERRIDE_PATH", override)
        cfg = Mem2MemConfig()
        with caplog.at_level(logging.WARNING, logger="memtomem.config"):
            load_config_overrides(cfg, migrate=False)
        assert cfg.indexing.memory_dirs == [mem_dir]
        assert cfg.indexing.supported_extensions == frozenset()
        assert "falling back to defaults" not in caplog.text
        engine = IndexEngine(storage=None, embedder=None, config=cfg.indexing)  # type: ignore[arg-type]
        assert engine.discover_indexable_files(mem_dir, True, path_scope="explicit") == []
        loop = asyncio.new_event_loop()
        try:
            q: asyncio.Queue[Path] = asyncio.Queue()
            handler = _MarkdownEventHandler(q, loop, engine.active_extensions())
            loop.run_until_complete(asyncio.sleep(0))
            handler._enqueue(str(mem_dir / "note.md"))
            loop.run_until_complete(asyncio.sleep(0))
            assert q.empty()
        finally:
            loop.close()

    def test_config_json_load_drops_reserved_without_losing_memory_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _WARNED_DROPPED_EXTENSIONS.clear()
        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        override = tmp_path / "config.json"
        override.write_text(
            json.dumps(
                {
                    "indexing": {
                        "memory_dirs": [str(mem_dir)],
                        "supported_extensions": [".md", ".lock", ".tmp", ".bak", ".GO"],
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("memtomem.config._CONFIG_OVERRIDE_PATH", override)
        cfg = Mem2MemConfig()
        with caplog.at_level(logging.WARNING, logger="memtomem.config"):
            load_config_overrides(cfg, migrate=False)
        assert cfg.indexing.memory_dirs == [mem_dir]
        assert cfg.indexing.supported_extensions == frozenset({".md", ".go"})
        warnings_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "Ignoring reserved internal extension" in warnings_text
        assert "replacement field" not in warnings_text

    def test_live_section_swap_updates_registry_discovery_and_txt_contract(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "notes.txt").write_text("hello plain text\n", encoding="utf-8")
        (tmp_path / "plan.org").write_text("* Heading\nbody\n", encoding="utf-8")
        engine = IndexEngine(storage=None, embedder=None, config=IndexingConfig())  # type: ignore[arg-type]

        # Default config: .txt and .org are unregistered and excluded.
        assert engine._registry.get(".txt") is None
        assert ".txt" not in engine.active_extensions()
        assert engine.discover_indexable_files(tmp_path, True, path_scope="explicit") == []

        # Hot-reload swaps the entire IndexingConfig object on engine._config.
        engine._config = IndexingConfig(supported_extensions=frozenset({".md", ".txt", ".org"}))
        assert ".txt" in engine._registry.supported_extensions()
        assert ".org" in engine._registry.supported_extensions()
        assert engine._registry.get(".txt") is not None
        discovered = {
            p.name for p in engine.discover_indexable_files(tmp_path, True, path_scope="explicit")
        }
        assert discovered == {"notes.txt", "plan.org"}
        chunks = engine.chunk_content(tmp_path / "notes.txt", "hello plain text\n")
        assert len(chunks) == 1
        assert chunks[0].metadata.chunk_type == ChunkType.RAW_TEXT

    @pytest.mark.parametrize("recursive", [True, False])
    def test_case_insensitive_discovery_dir_stats_and_watcher(
        self, tmp_path: Path, recursive: bool
    ) -> None:
        (tmp_path / "MAIN.GO").write_text("package main\nfunc main() {}\n", encoding="utf-8")
        (tmp_path / "README.MD").write_text("# Hi\n", encoding="utf-8")
        (tmp_path / "ignored.LOCK").write_text("lock\n", encoding="utf-8")

        engine = IndexEngine(storage=None, embedder=None, config=IndexingConfig())  # type: ignore[arg-type]
        found = {
            p.name
            for p in engine.discover_indexable_files(tmp_path, recursive, path_scope="explicit")
        }
        assert found == {"MAIN.GO", "README.MD"}

        count = _count_files_on_disk(tmp_path, engine.active_extensions(), [tmp_path])
        assert count == 2

        loop = asyncio.new_event_loop()
        try:
            q: asyncio.Queue[Path] = asyncio.Queue()
            handler = _MarkdownEventHandler(q, loop, engine.active_extensions())
            assert ".go" in handler._supported
            assert ".lock" not in handler._supported
            # Simulate enqueue directly on the loop thread.
            loop.run_until_complete(asyncio.sleep(0))
            handler._enqueue(str(tmp_path / "MAIN.GO"))
            handler._enqueue(str(tmp_path / "ignored.LOCK"))
            loop.run_until_complete(asyncio.sleep(0))
            queued = []
            while not q.empty():
                queued.append(q.get_nowait().name)
            assert queued == ["MAIN.GO"]
        finally:
            loop.close()

    def test_export_import_unknown_chunk_type_falls_back_to_raw_text(self) -> None:
        record = {
            "id": "00000000-0000-0000-0000-000000000001",
            "content": "hello",
            "content_hash": "abc",
            "source_file": "/tmp/a.md",
            "chunk_type": "future_unknown_type",
        }
        chunk, _relations = _dict_to_chunk(record)
        assert chunk.metadata.chunk_type == ChunkType.RAW_TEXT


# ---------------------------------------------------------------------------
# 6. MCP mem_config write surface + Web upload dynamic gating
# ---------------------------------------------------------------------------


class TestMCPConfigAndWebUpload:
    def test_mcp_mem_config_can_set_and_reject_supported_extensions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.server.helpers import _set_config_key

        override = tmp_path / "config.json"
        monkeypatch.setattr("memtomem.config._CONFIG_OVERRIDE_PATH", override)
        cfg = Mem2MemConfig()

        rejected = _set_config_key(cfg, "indexing.supported_extensions", ".md,.lock")
        assert "reserved internal extension" in rejected

        applied = _set_config_key(cfg, "indexing.supported_extensions", ".md,.go,.txt")
        assert "indexing.supported_extensions" in applied
        assert cfg.indexing.supported_extensions == frozenset({".go", ".md", ".txt"})

    @pytest.mark.asyncio
    async def test_web_upload_gates_on_live_active_extensions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from helpers import set_home
        from httpx import ASGITransport, AsyncClient
        from memtomem.web.app import create_app

        set_home(monkeypatch, tmp_path)
        cfg_dir = tmp_path / ".memtomem"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.json").write_text("{}", encoding="utf-8")
        cfg = Mem2MemConfig()
        cfg.storage.sqlite_path = tmp_path / "mem.db"
        cfg.indexing.memory_dirs = [tmp_path / "mem"]
        (tmp_path / "mem").mkdir()
        cfg.search.enable_dense = False
        app = create_app(cfg)
        engine = IndexEngine(storage=AsyncMock(), embedder=AsyncMock(), config=cfg.indexing)
        engine.index_file = AsyncMock(  # type: ignore[method-assign]
            return_value=IndexingStats(
                total_files=1,
                total_chunks=1,
                indexed_chunks=1,
                skipped_chunks=0,
                deleted_chunks=0,
                duration_ms=1.0,
            )
        )
        app.state.config = cfg
        app.state.index_engine = engine
        app.state.storage = AsyncMock()
        app.state.search_pipeline = AsyncMock()
        app.state.configured = True
        app.state.setup_required = False

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Default config: .go accepted, .txt rejected before promotion.
            resp = await client.post(
                "/api/upload",
                files=[
                    ("files", ("main.go", b"package main\nfunc main() {}\n", "text/plain")),
                    ("files", ("notes.txt", b"hello\n", "text/plain")),
                ],
            )
            assert resp.status_code == 200
            by_name = {f["filename"]: f for f in resp.json()["files"]}
            assert by_name["main.go"]["error"] is None
            assert by_name["notes.txt"]["error"] == "Unsupported type: .txt"
            assert not (tmp_path / ".memtomem" / "uploads" / "notes.txt").exists()

            # Opt in .txt and remove .go via live config swap.
            engine._config = IndexingConfig(supported_extensions=frozenset({".md", ".txt"}))
            resp2 = await client.post(
                "/api/upload",
                files=[
                    ("files", ("notes.txt", b"hello\n", "text/plain")),
                    ("files", ("other.go", b"package main\n", "text/plain")),
                ],
            )
            assert resp2.status_code == 200
            by_name2 = {f["filename"]: f for f in resp2.json()["files"]}
            assert by_name2["notes.txt"]["error"] is None
            assert by_name2["other.go"]["error"] == "Unsupported type: .go"

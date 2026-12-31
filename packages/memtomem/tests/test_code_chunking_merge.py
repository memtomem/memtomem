"""Code chunking unification, JS/TS AST spans, merge homogeneity guards, and DB refresh tests."""

from __future__ import annotations

import builtins
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from memtomem.chunking.bounded import _javascript_structure, chunk_code
from memtomem.chunking.javascript import JavaScriptChunker
from memtomem.chunking.python_code import PythonChunker
from memtomem.chunking.treesitter_code import TreeSitterCodeChunker
from memtomem.config import IndexingConfig, StorageConfig
from memtomem.indexing.engine import IndexEngine, _can_merge, _merge_short_chunks
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.storage.sqlite_backend import SqliteBackend


@pytest.fixture
def byte_bounded_config(tmp_path: Path) -> IndexingConfig:
    tokenizers = pytest.importorskip("tokenizers")
    alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
    tok = tokenizers.Tokenizer(
        tokenizers.models.BPE(
            vocab={ch: idx for idx, ch in enumerate(alphabet)},
            merges=[],
        )
    )
    tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
    tok_path = tmp_path / "tok.json"
    tok.save(str(tok_path))
    return IndexingConfig(
        hard_max_chunk_tokens=384,
        chunk_tokenizer_path=str(tok_path),
        chunk_context_tokens=96,
        chunk_model_tokens=512,
        max_chunk_tokens=384,
        target_chunk_tokens=320,
        min_chunk_tokens=96,
    )


class TestBoundedAndUnboundedJsTsSymmetry:
    @pytest.mark.parametrize(
        ("snippet", "expected_type", "expected_hierarchy"),
        [
            (
                "export class AdaptiveBreaker {\n  private count = 0;\n}\n",
                ChunkType.CODE_CLASS,
                ("mod", "AdaptiveBreaker"),
            ),
            (
                "export const computeDelay = (attempt: number): number => {\n"
                "  return attempt * 2;\n};\n",
                ChunkType.JS_FUNCTION,
                ("mod", "computeDelay"),
            ),
            (
                "declare namespace TelemetryBus {\n  type EventId = string;\n}\n",
                ChunkType.CODE_CLASS,
                ("mod", "TelemetryBus"),
            ),
            (
                "export interface RetryShape {\n  readonly maxAttempts: number;\n}\n",
                ChunkType.CODE_CLASS,
                ("mod", "RetryShape"),
            ),
            (
                "export enum CircuitMode {\n  Closed = 'closed',\n  Open = 'open',\n}\n",
                ChunkType.CODE_CLASS,
                ("mod", "CircuitMode"),
            ),
        ],
    )
    def test_single_declaration_symmetry_with_trailing_newline(
        self,
        byte_bounded_config: IndexingConfig,
        tmp_path: Path,
        snippet: str,
        expected_type: ChunkType,
        expected_hierarchy: tuple[str, ...],
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        path = tmp_path / "mod.ts"

        unbounded_chunks = JavaScriptChunker().chunk_file(path, snippet)
        bounded_chunks = chunk_code(path, snippet, byte_bounded_config)

        assert len(unbounded_chunks) == 1
        assert len(bounded_chunks) == 1
        assert unbounded_chunks[0].metadata.chunk_type == expected_type
        assert bounded_chunks[0].metadata.chunk_type == expected_type
        assert unbounded_chunks[0].metadata.heading_hierarchy == expected_hierarchy
        assert bounded_chunks[0].metadata.heading_hierarchy == expected_hierarchy

    @pytest.mark.parametrize(
        ("snippet", "expected_type"),
        [
            ("export default () => {\n  return 1;\n};\n", ChunkType.JS_FUNCTION),
            ("export default async (req: object) => {\n  return req;\n};\n", ChunkType.JS_FUNCTION),
            ("export default function () {\n  return 1;\n}\n", ChunkType.JS_FUNCTION),
            ("export default class {\n  a() {\n    return 1;\n  }\n}\n", ChunkType.CODE_CLASS),
        ],
    )
    def test_anonymous_default_exports_classified_in_both_chunkers(
        self,
        byte_bounded_config: IndexingConfig,
        tmp_path: Path,
        snippet: str,
        expected_type: ChunkType,
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        path = tmp_path / "anon.ts"
        unbounded_chunks = JavaScriptChunker().chunk_file(path, snippet)
        bounded_chunks = chunk_code(path, snippet, byte_bounded_config)

        assert len(unbounded_chunks) == 1
        assert len(bounded_chunks) == 1
        assert unbounded_chunks[0].metadata.chunk_type == expected_type
        assert bounded_chunks[0].metadata.chunk_type == expected_type
        assert len(bounded_chunks[0].metadata.heading_hierarchy) == 2

    def test_bare_parameter_arrow_functions_do_not_leak_param_name(
        self, byte_bounded_config: IndexingConfig, tmp_path: Path
    ) -> None:
        pytest.importorskip("tree_sitter_javascript")
        export_src = "export default x => {\n  return x + 1;\n};\n"
        js_path = tmp_path / "a.js"
        unbounded = JavaScriptChunker().chunk_file(js_path, export_src)
        bounded = chunk_code(js_path, export_src, byte_bounded_config)
        assert len(unbounded) == 1
        assert unbounded[0].metadata.chunk_type == ChunkType.JS_FUNCTION
        assert unbounded[0].metadata.heading_hierarchy == ("a",)
        assert len(bounded) == 1
        assert bounded[0].metadata.chunk_type == ChunkType.JS_FUNCTION
        assert bounded[0].metadata.heading_hierarchy == ("a", "arrow_function")

        callback_src = "[1].map(item => {\n  return item + 1;\n});\n"
        symbols, _ = _javascript_structure(js_path, callback_src)
        assert [s.name for s in symbols] == ["arrow_function"]

    def test_minified_one_line_js_class_does_not_duplicate_line_per_method(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("tree_sitter_javascript")
        methods = " ".join(f"m{i}() {{ return {i}; }}" for i in range(200))
        one_line = f"class Minified {{ {methods} }}\n"
        chunks = JavaScriptChunker(max_chunk_tokens=120).chunk_file(tmp_path / "min.js", one_line)
        total_chars = sum(len(c.content) for c in chunks)
        assert len(chunks) <= 2
        assert total_chars <= len(one_line)

    @pytest.mark.parametrize("suffix", [".js", ".ts"])
    def test_arrow_function_class_fields_subdivide_as_functions(
        self, tmp_path: Path, suffix: str
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        pytest.importorskip("tree_sitter_javascript")
        fields = "\n\n".join(
            f"  handler_{i:02d} = (x) => {{\n    return x + {i};\n  }};" for i in range(15)
        )
        src = f"class Handlers {{\n{fields}\n}}\n"
        chunks = JavaScriptChunker(max_chunk_tokens=80).chunk_file(
            tmp_path / f"handlers{suffix}", src
        )
        assert any(
            c.metadata.chunk_type == ChunkType.JS_FUNCTION
            and c.metadata.heading_hierarchy == ("handlers", "Handlers", "handler_14")
            for c in chunks
        )


class TestPythonChunkerLosslessAndSubdivision:
    def test_preserves_imports_constants_and_subdivides_large_class(self) -> None:
        methods = "\n\n".join(
            f"    def step_{i:02d}(self, x: int) -> int:\n        return x + {i}" for i in range(25)
        )
        source = (
            '"""Module header docstring."""\n\n'
            "import os\n"
            "MAX_WORKERS = 8\n\n"
            f'class BigPipeline:\n    """Class doc."""\n\n{methods}\n\n'
            "if __name__ == '__main__':\n    print(MAX_WORKERS)\n"
        )
        chunker = PythonChunker(max_chunk_tokens=120)
        chunks = chunker.chunk_file(Path("pipeline_mod.py"), source)

        doc_chunks = [
            c for c in chunks if c.metadata.heading_hierarchy == ("pipeline_mod", "__module_doc__")
        ]
        assert len(doc_chunks) == 1
        assert doc_chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK

        assert any(
            c.metadata.chunk_type == ChunkType.CODE_BLOCK and "MAX_WORKERS = 8" in c.content
            for c in chunks
        )
        assert any(
            c.metadata.chunk_type == ChunkType.CODE_BLOCK and "__main__" in c.content
            for c in chunks
        )
        method_chunks = [
            c
            for c in chunks
            if c.metadata.heading_hierarchy[:2] == ("pipeline_mod", "BigPipeline")
            and len(c.metadata.heading_hierarchy) == 3
        ]
        assert len(method_chunks) >= 20
        assert all(c.metadata.chunk_type == ChunkType.PYTHON_FUNCTION for c in method_chunks)

    def test_stdlib_ast_fallback_when_treesitter_python_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_import = builtins.__import__

        def block_ts_python(name: str, *args, **kwargs):
            if name == "tree_sitter_python":
                raise ImportError("simulated missing tree_sitter_python")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_ts_python)
        source = (
            '"""Fallback docstring."""\n'
            "import sys\n"
            "LIMIT = 3\n\n"
            "def compute() -> int:\n"
            "    return LIMIT\n"
        )
        chunks = PythonChunker().chunk_file(Path("stdlib_only.py"), source)
        assert any(
            c.metadata.chunk_type == ChunkType.CODE_BLOCK and "LIMIT = 3" in c.content
            for c in chunks
        )
        assert any(
            c.metadata.chunk_type == ChunkType.PYTHON_FUNCTION
            and c.metadata.heading_hierarchy == ("stdlib_only", "compute")
            for c in chunks
        )

    def test_treesitter_large_rust_impl_subdivision(self) -> None:
        pytest.importorskip("tree_sitter_rust")
        fns = "\n\n".join(
            f"    pub fn op_{i:02d}(&self, v: usize) -> usize {{\n        v + {i}\n    }}"
            for i in range(20)
        )
        rs = f"pub struct Engine;\n\nimpl Engine {{\n{fns}\n}}\n"
        chunker = TreeSitterCodeChunker(
            indexing_config=IndexingConfig(
                max_chunk_tokens=120,
                target_chunk_tokens=100,
                min_chunk_tokens=40,
            )
        )
        chunks = chunker.chunk_file(Path("engine.rs"), rs)
        member_hierarchies = [
            c.metadata.heading_hierarchy for c in chunks if len(c.metadata.heading_hierarchy) == 3
        ]
        assert ("engine", "Engine", "op_19") in member_hierarchies

    def test_oversized_single_function_splits_while_preserving_hierarchy(self) -> None:
        long_body = "\n".join(f"    step_{i} = x + {i}" for i in range(60))
        py_src = f"def giant_fn(x: int) -> int:\n{long_body}\n    return step_59\n"
        pieces = PythonChunker(max_chunk_tokens=80).chunk_file(Path("huge.py"), py_src)
        assert len(pieces) >= 2
        assert all(p.metadata.heading_hierarchy == ("huge", "giant_fn") for p in pieces)
        assert all(p.metadata.chunk_type == ChunkType.PYTHON_FUNCTION for p in pieces)

    @pytest.mark.parametrize("block_ts", [False, True])
    def test_subdivided_python_class_preserves_every_inter_member_and_trailing_comment(
        self, monkeypatch: pytest.MonkeyPatch, block_ts: bool
    ) -> None:
        if block_ts:
            real_import = builtins.__import__

            def _no_ts(name: str, *args, **kwargs):
                if name == "tree_sitter_python":
                    raise ImportError("blocked")
                return real_import(name, *args, **kwargs)

            monkeypatch.setattr(builtins, "__import__", _no_ts)

        methods_a = "\n\n".join(
            f"    def alpha_{i}(self) -> int:\n        return {i}" for i in range(12)
        )
        methods_b = "\n\n".join(
            f"    def beta_{i}(self) -> int:\n        return {i}" for i in range(12)
        )
        class_src = (
            "class CommentedClass:\n"
            '    """Header doc."""\n\n'
            f"{methods_a}\n\n"
            "    # SECTION note\n"
            "    # TODO: fix race\n\n"
            f"{methods_b}\n\n"
            "    # TRAILING comment inside class\n"
        )
        chunks = PythonChunker(max_chunk_tokens=90).chunk_file(Path("comments.py"), class_src)
        expected_lines = [ln for ln in class_src.splitlines() if ln.strip()]
        emitted_lines = [ln for c in chunks for ln in c.content.splitlines() if ln.strip()]
        assert emitted_lines == expected_lines

    def test_oversized_methodless_constants_class_respects_max_tokens(self) -> None:
        attrs = "\n".join(f"    CONST_{i:03d} = {i}" for i in range(250))
        src = f"class ConstantsOnly:\n{attrs}\n"
        chunks = PythonChunker(max_chunk_tokens=60).chunk_file(Path("consts.py"), src)
        assert len(chunks) > 5
        assert all(c.metadata.chunk_type == ChunkType.PYTHON_CLASS for c in chunks)
        assert all(c.metadata.heading_hierarchy == ("consts", "ConstantsOnly") for c in chunks)

    @pytest.mark.parametrize("block_ts", [False, True])
    def test_unclaimed_comments_and_oversized_module_docstring_preserved_across_parsers(
        self, monkeypatch: pytest.MonkeyPatch, block_ts: bool
    ) -> None:
        if block_ts:
            real_import = builtins.__import__

            def _no_ts(name: str, *args, **kwargs):
                if name == "tree_sitter_python":
                    raise ImportError("blocked")
                return real_import(name, *args, **kwargs)

            monkeypatch.setattr(builtins, "__import__", _no_ts)

        # 1) Statement-only module with leading, middle, and trailing standalone comments
        stmt_src = (
            "# deployment rationale\n"
            "PORT = 8080\n"
            "# mid-file note\n"
            "HOST = '127.0.0.1'\n"
            "# migration warning\n"
        )
        stmt_chunks = PythonChunker().chunk_file(Path("settings.py"), stmt_src)
        assert len(stmt_chunks) == 1
        assert stmt_chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK
        assert stmt_chunks[0].content == stmt_src.rstrip("\n")

        # 2) Comment-only Python file
        comment_only_src = "# architectural rationale\n# follow-up checklist\n"
        comment_chunks = PythonChunker().chunk_file(Path("notes_only.py"), comment_only_src)
        assert len(comment_chunks) == 1
        assert comment_chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK
        assert "# architectural rationale" in comment_chunks[0].content
        assert "# follow-up checklist" in comment_chunks[0].content

        # 3) Standalone banner comments separated by blank lines around functions + indented tail
        mixed_src = (
            "# === Section Banner ===\n\n"
            "def compute() -> int:\n"
            "    return 42\n"
            "    # indented tail inside compute\n\n"
            "# standalone inter-symbol note\n\n"
            "def finish() -> None:\n"
            "    pass\n\n"
            "# trailing module note\n"
        )
        mixed_chunks = PythonChunker().chunk_file(Path("mixed_mod.py"), mixed_src)
        expected_nonblank = [ln for ln in mixed_src.splitlines() if ln.strip()]
        emitted_nonblank = [ln for c in mixed_chunks for ln in c.content.splitlines() if ln.strip()]
        assert emitted_nonblank == expected_nonblank
        code_blocks = [c for c in mixed_chunks if c.metadata.chunk_type == ChunkType.CODE_BLOCK]
        assert len(code_blocks) == 3

        # 4) Oversized multiline module docstring splits within max_chunk_tokens while retaining
        #    the ("doc_mod", "__module_doc__") heading hierarchy and all docstring lines.
        from memtomem.chunking.code_ast import estimate_code_tokens

        doc_lines = "\n".join(
            f"Module specification detail line {i:03d} with descriptive words." for i in range(40)
        )
        raw_docstring = f'"""\n{doc_lines}\n"""'
        oversized_doc_src = f"{raw_docstring}\n\ndef entry() -> int:\n    return 1\n"
        doc_split_chunks = PythonChunker(max_chunk_tokens=60).chunk_file(
            Path("doc_mod.py"), oversized_doc_src
        )
        mod_doc_chunks = [
            c
            for c in doc_split_chunks
            if c.metadata.heading_hierarchy == ("doc_mod", "__module_doc__")
        ]
        assert len(mod_doc_chunks) >= 3
        assert all(c.metadata.chunk_type == ChunkType.CODE_BLOCK for c in mod_doc_chunks)
        assert all(estimate_code_tokens(c.content) <= 60 for c in mod_doc_chunks)
        reconstructed_doc_nonblank = [
            ln for c in mod_doc_chunks for ln in c.content.splitlines() if ln.strip()
        ]
        expected_doc_nonblank = [ln for ln in raw_docstring.splitlines() if ln.strip()]
        assert reconstructed_doc_nonblank == expected_doc_nonblank


class TestCodeMergeProtectionInvariants:
    def _code_chunk(
        self,
        body: str,
        hierarchy: tuple[str, ...],
        ctype: ChunkType,
        start: int,
        end: int,
        suffix: str = ".py",
    ) -> Chunk:
        return Chunk(
            content=body,
            metadata=ChunkMetadata(
                source_file=Path(f"m{suffix}"),
                heading_hierarchy=hierarchy,
                chunk_type=ctype,
                start_line=start,
                end_line=end,
                language="python",
            ),
        )

    def test_forbids_heterogeneous_and_cross_scope_code_merges(self) -> None:
        doc = self._code_chunk('"""Doc."""', ("m", "__module_doc__"), ChunkType.CODE_BLOCK, 1, 1)
        imp = self._code_chunk("import os", ("m",), ChunkType.CODE_BLOCK, 3, 3)
        cls_a = self._code_chunk("class A:\n    pass", ("m", "A"), ChunkType.PYTHON_CLASS, 5, 6)
        nested_cls = self._code_chunk(
            "    class Inner:\n        pass",
            ("m", "A", "Inner"),
            ChunkType.PYTHON_CLASS,
            7,
            8,
        )
        cls_b = self._code_chunk("class B:\n    pass", ("m", "B"), ChunkType.PYTHON_CLASS, 10, 11)
        last_method = self._code_chunk(
            "    def last(self):\n        return 1",
            ("m", "A", "last"),
            ChunkType.PYTHON_FUNCTION,
            12,
            13,
        )
        top_fn = self._code_chunk(
            "def top():\n    return 2",
            ("m", "top"),
            ChunkType.PYTHON_FUNCTION,
            15,
            16,
        )

        assert not _can_merge(doc, top_fn, current_is_short=True)
        assert not _can_merge(imp, top_fn, current_is_short=True)
        assert not _can_merge(cls_a, top_fn, current_is_short=True)
        assert not _can_merge(nested_cls, cls_b, current_is_short=True)
        assert not _can_merge(last_method, top_fn, current_is_short=True)

    def test_short_sibling_classes_pack_with_symbols_breadcrumb(self) -> None:
        err_a = self._code_chunk(
            "class ErrA(Exception):\n    pass", ("m", "ErrA"), ChunkType.PYTHON_CLASS, 1, 2
        )
        err_b = self._code_chunk(
            "class ErrB(Exception):\n    pass", ("m", "ErrB"), ChunkType.PYTHON_CLASS, 4, 5
        )
        err_c = self._code_chunk(
            "class ErrC(Exception):\n    pass", ("m", "ErrC"), ChunkType.PYTHON_CLASS, 7, 8
        )
        merged = _merge_short_chunks(
            [err_a, err_b, err_c], min_tokens=100, max_tokens=300, target_tokens=200
        )
        assert len(merged) == 1
        out = merged[0]
        assert out.metadata.chunk_type == ChunkType.PYTHON_CLASS
        assert out.metadata.heading_hierarchy == ("m",)
        assert "Symbols: ErrA, ErrB, ErrC" in out.metadata.retrieval_context

    def test_homogeneous_sibling_function_merge_preserves_clean_body_and_breadcrumb(self) -> None:
        f1 = self._code_chunk(
            "def f1():\n    return 1", ("m", "A", "f1"), ChunkType.PYTHON_FUNCTION, 1, 2
        )
        f2 = self._code_chunk(
            "def f2():\n    return 2", ("m", "A", "f2"), ChunkType.PYTHON_FUNCTION, 4, 5
        )
        merged = _merge_short_chunks([f1, f2], min_tokens=100, max_tokens=300, target_tokens=200)
        assert len(merged) == 1
        out = merged[0]
        assert out.metadata.chunk_type == ChunkType.PYTHON_FUNCTION
        assert out.metadata.heading_hierarchy == ("m", "A")
        assert out.content == "def f1():\n    return 1\n\ndef f2():\n    return 2"
        assert out.metadata.retrieval_context.splitlines()[0] == "m > A"
        assert "Symbols: f1, f2" in out.metadata.retrieval_context
        assert out.retrieval_content.startswith("m > A\nSymbols: f1, f2\n\ndef f1():")

    def test_chained_three_or_more_top_level_functions_pack_without_crossing_into_class_methods(
        self,
    ) -> None:
        top_fns = [
            self._code_chunk(
                f"def fn_{i}():\n    return {i}",
                ("m", f"fn_{i}"),
                ChunkType.PYTHON_FUNCTION,
                i * 3 + 1,
                i * 3 + 2,
            )
            for i in range(8)
        ]
        packed_top = _merge_short_chunks(top_fns, min_tokens=128, max_tokens=512, target_tokens=384)
        assert len(packed_top) == 1
        assert packed_top[0].metadata.heading_hierarchy == ("m",)
        assert "Symbols: fn_0, fn_1, fn_2, fn_3, fn_4, fn_5, fn_6, fn_7" in (
            packed_top[0].metadata.retrieval_context
        )

        m_a = self._code_chunk(
            "    def a(self):\n        return 1",
            ("m", "A", "a"),
            ChunkType.PYTHON_FUNCTION,
            1,
            2,
        )
        m_b = self._code_chunk(
            "    def b(self):\n        return 2",
            ("m", "A", "b"),
            ChunkType.PYTHON_FUNCTION,
            4,
            5,
        )
        top = self._code_chunk(
            "def top():\n    return 3",
            ("m", "top"),
            ChunkType.PYTHON_FUNCTION,
            8,
            9,
        )
        mixed = _merge_short_chunks(
            [m_a, m_b, top], min_tokens=128, max_tokens=512, target_tokens=384
        )
        assert len(mixed) == 2
        assert mixed[0].metadata.heading_hierarchy == ("m", "A")
        assert "def top" not in mixed[0].content
        assert mixed[1].metadata.heading_hierarchy == ("m", "top")


@pytest.mark.asyncio
async def test_update_chunk_line_ranges_refreshes_chunk_type_without_reembedding(
    tmp_path: Path,
) -> None:
    storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "refresh.db"), dimension=4)
    await storage.initialize()
    try:
        src = tmp_path / "legacy.py"
        src.write_text("LIMIT = 42\n", encoding="utf-8")
        embedder = AsyncMock()
        embedder.dimension = 4
        embedder.model_name = "mock-4d"
        embedder.embed_texts = AsyncMock(return_value=[[0.5, 0.5, 0.0, 0.0]])

        legacy = Chunk(
            content="LIMIT = 42",
            metadata=ChunkMetadata(
                source_file=src,
                heading_hierarchy=("legacy",),
                chunk_type=ChunkType.RAW_TEXT,
                start_line=1,
                end_line=1,
                language="",
            ),
            embedding=[0.5, 0.5, 0.0, 0.0],
        )
        await storage.upsert_chunks([legacy])

        engine = IndexEngine(
            storage,
            embedder,
            IndexingConfig(memory_dirs=[str(tmp_path)], min_chunk_tokens=0),
        )
        stats = await engine.index_file(src, force=False, path_scope="explicit")
        assert not stats.errors
        embedder.embed_texts.assert_not_called()

        stored = await storage.list_chunks_by_source(src, limit=None)
        assert len(stored) == 1
        assert stored[0].id == legacy.id
        assert stored[0].metadata.chunk_type == ChunkType.CODE_BLOCK
        assert stored[0].metadata.language == "python"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_duplicate_body_line_shift_and_chunk_links_recovery_semantics(
    tmp_path: Path,
) -> None:
    storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "dup.db"), dimension=4)
    await storage.initialize()
    try:
        embedder = AsyncMock()
        embedder.dimension = 4
        embedder.model_name = "mock-4d"
        embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.25, 0.25, 0.25, 0.25] for _ in texts]
        )
        engine = IndexEngine(
            storage,
            embedder,
            IndexingConfig(memory_dirs=[str(tmp_path)], min_chunk_tokens=0),
        )

        dup_file = tmp_path / "dup.py"
        dup_file.write_text("X = 1\n\ndef mid():\n    return 0\n\nX = 1\n", encoding="utf-8")
        assert not (await engine.index_file(dup_file, path_scope="explicit")).errors
        dup_file.write_text("# comment\n\ndef mid():\n    return 0\n\nX = 1\n", encoding="utf-8")
        assert not (await engine.index_file(dup_file, force=True, path_scope="explicit")).errors

        origin_file = tmp_path / "origin.py"
        target_file = tmp_path / "target.py"
        origin_file.write_text("def origin_fn():\n    return 1\n", encoding="utf-8")
        target_file.write_text("def target_fn():\n    return 1\n", encoding="utf-8")
        await engine.index_file(origin_file, path_scope="explicit")
        await engine.index_file(target_file, path_scope="explicit")

        origin_chunk = (await storage.list_chunks_by_source(origin_file, limit=None))[0]
        target_chunk = (await storage.list_chunks_by_source(target_file, limit=None))[0]
        db = storage._get_db()
        db.execute(
            "INSERT INTO chunk_links(source_id, target_id, namespace_target, created_at) "
            "VALUES (?, ?, ?, ?)",
            (str(origin_chunk.id), str(target_chunk.id), "default", "2026-12-26T00:00:00+00:00"),
        )
        db.commit()

        origin_file.write_text("def origin_fn():\n    return 999\n", encoding="utf-8")
        with pytest.raises(ValueError, match="linked chunk identities"):
            await engine.index_file(origin_file, force=True, path_scope="explicit")

        await storage.delete_by_source(origin_file)
        link_row = db.execute("SELECT source_id, target_id FROM chunk_links").fetchone()
        assert link_row == (None, str(target_chunk.id))
        assert not (await engine.index_file(origin_file, force=True, path_scope="explicit")).errors

        await storage.delete_by_source(target_file)
        assert db.execute("SELECT COUNT(*) FROM chunk_links").fetchone()[0] == 0
    finally:
        await storage.close()


class TestLeadingDocDecoratorAndJsCallableRegressions:
    def test_go_doc_comment_stays_attached_to_function_after_merge(self) -> None:
        pytest.importorskip("tree_sitter_go")
        src = (
            "package a\n\n"
            "// Backoff computes the exponential delay.\n"
            "func Backoff(attempt int) int {\n"
            "    return 1 << attempt\n"
            "}\n"
        )
        chunks = TreeSitterCodeChunker().chunk_file(Path("a.go"), src)
        merged = _merge_short_chunks(chunks, min_tokens=128, max_tokens=512, target_tokens=384)
        fn_chunks = [c for c in merged if c.metadata.chunk_type == ChunkType.CODE_FUNCTION]
        assert len(fn_chunks) == 1
        assert fn_chunks[0].metadata.heading_hierarchy == ("a", "Backoff")
        assert "// Backoff computes the exponential delay." in fn_chunks[0].content
        assert "func Backoff" in fn_chunks[0].content

    def test_rust_doc_comments_and_attributes_stay_attached_top_level_and_impl(self) -> None:
        pytest.importorskip("tree_sitter_rust")
        src = (
            "//! Crate header doc\n"
            "#![allow(dead_code)]\n\n"
            "/// Closes the pool.\n"
            "#[inline]\n"
            "pub fn close() {}\n"
        )
        chunks = TreeSitterCodeChunker().chunk_file(Path("pool.rs"), src)
        merged = _merge_short_chunks(chunks, min_tokens=128, max_tokens=512, target_tokens=384)
        fn_chunks = [c for c in merged if c.metadata.chunk_type == ChunkType.CODE_FUNCTION]
        assert len(fn_chunks) == 1
        assert fn_chunks[0].metadata.heading_hierarchy == ("pool", "close")
        assert "/// Closes the pool." in fn_chunks[0].content
        assert "#[inline]" in fn_chunks[0].content
        assert "//! Crate header doc" not in fn_chunks[0].content

        methods = "\n\n".join(
            f"    /// Operation {i}\n    #[inline]\n    pub fn op_{i}(&self) -> usize {{ {i} }}"
            for i in range(12)
        )
        impl_src = f"impl Pool {{\n{methods}\n}}\n"
        sub = TreeSitterCodeChunker(
            indexing_config=IndexingConfig(
                max_chunk_tokens=90, target_chunk_tokens=75, min_chunk_tokens=30
            )
        ).chunk_file(Path("pool.rs"), impl_src)
        op_5 = next(c for c in sub if c.metadata.heading_hierarchy == ("pool", "Pool", "op_5"))
        assert "/// Operation 5" in op_5.content
        assert "#[inline]" in op_5.content

    def test_typescript_controller_subdivision_attaches_jsdoc_and_decorators_to_methods(
        self,
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        methods = "\n\n".join(
            f"  /** Fetch user {i} profile. */\n"
            f"  @Get('/users/{i}')\n"
            f"  getUser{i}() {{\n"
            f"    return {{ id: {i} }};\n"
            f"  }}"
            for i in range(1, 7)
        )
        ts_src = f"@Controller('/users')\nexport class UsersController {{\n{methods}\n}}\n"
        chunks = JavaScriptChunker(max_chunk_tokens=90).chunk_file(Path("users.ts"), ts_src)
        fn_chunks = [c for c in chunks if c.metadata.chunk_type == ChunkType.JS_FUNCTION]
        assert len(fn_chunks) == 6
        for idx, ch in enumerate(fn_chunks, start=1):
            assert ch.metadata.heading_hierarchy == ("users", "UsersController", f"getUser{idx}")
            assert f"/** Fetch user {idx} profile. */" in ch.content
            assert f"@Get('/users/{idx}')" in ch.content
        # No stray CODE_CLASS chunk holds any method decorator or JSDoc
        for ch in chunks:
            if ch.metadata.chunk_type == ChunkType.CODE_CLASS:
                assert "@Get(" not in ch.content
                assert "Fetch user" not in ch.content

    def test_call_wrapped_callables_multi_declarators_and_minified_top_level_js(
        self, byte_bounded_config: IndexingConfig, tmp_path: Path
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        pytest.importorskip("tree_sitter_javascript")

        memo_src = "export const Card = React.memo(() => {\n  return <div />;\n});\n"
        tsx_path = tmp_path / "card.tsx"
        unbounded = JavaScriptChunker().chunk_file(tsx_path, memo_src)
        bounded = chunk_code(tsx_path, memo_src, byte_bounded_config)
        assert len(unbounded) == 1
        assert unbounded[0].metadata.chunk_type == ChunkType.JS_FUNCTION
        assert unbounded[0].metadata.heading_hierarchy == ("card", "Card")
        assert len(bounded) == 1
        assert bounded[0].metadata.chunk_type == ChunkType.JS_FUNCTION
        assert bounded[0].metadata.heading_hierarchy == ("card", "Card")

        multi_fn = JavaScriptChunker().chunk_file(
            tmp_path / "multi.js", "const a = () => 1, b = () => 2;\n"
        )
        assert len(multi_fn) == 1
        assert multi_fn[0].metadata.chunk_type == ChunkType.JS_FUNCTION
        assert multi_fn[0].metadata.heading_hierarchy == ("multi", "a")

        mixed = JavaScriptChunker().chunk_file(
            tmp_path / "mixed.js", "const a = () => 1, num = 42;\n"
        )
        assert len(mixed) == 1
        assert mixed[0].metadata.chunk_type == ChunkType.CODE_BLOCK

        # 1-line minified file with imports, 400 functions, and calls must not emit 400 copies
        fns = " ".join(f"function f{i}(){{return {i};}}" for i in range(400))
        minified = f'import x from "m"; {fns} f0();\n'
        min_chunks = JavaScriptChunker(max_chunk_tokens=200).chunk_file(
            tmp_path / "bundle.js", minified
        )
        assert sum(len(c.content) for c in min_chunks) <= len(minified)
        assert len(min_chunks) < 30

    def test_bounded_js_structure_skips_ordinary_call_expressions_and_avoids_double_card(
        self, byte_bounded_config: IndexingConfig, tmp_path: Path
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        pytest.importorskip("tree_sitter_javascript")

        # (1) setTimeout(() => { work(); }, 100); -> only arrow_function, never call_expression
        syms_timeout, _ = _javascript_structure(
            tmp_path / "t.js", "setTimeout(() => {\n  work();\n}, 100);\n"
        )
        assert [s.name for s in syms_timeout] == ["arrow_function"]

        # (2) useEffect + items.map inside outer -> outer + 2 arrow_functions, zero call_expression
        hook_src = (
            "function outer(items) {\n"
            "  useEffect(() => {\n    work();\n  }, []);\n"
            "  return items.map((x) => x + 1);\n"
            "}\n"
        )
        syms_hook, _ = _javascript_structure(tmp_path / "h.js", hook_src)
        assert [s.name for s in syms_hook] == ["outer", "arrow_function", "arrow_function"]

        # (3) export const Card = React.memo(() => ...) -> recorded once as Card (no Card > Card)
        body_lines = "\n".join(f"  const step_{i} = {i};" for i in range(30))
        big_card = (
            f"export const Card = React.memo(() => {{\n{body_lines}\n  return <div />;\n}});\n"
        )
        tsx_path = tmp_path / "card.tsx"
        syms_card, _ = _javascript_structure(tsx_path, big_card)
        assert [s.name for s in syms_card] == ["Card"]
        bounded_chunks = chunk_code(tsx_path, big_card, byte_bounded_config)
        assert len(bounded_chunks) >= 2
        assert all(c.metadata.heading_hierarchy == ("card", "Card") for c in bounded_chunks)

    @pytest.mark.parametrize(
        ("mod_name", "filename", "header", "open_decl", "method_fmt", "close_decl"),
        [
            (
                "tree_sitter_java",
                "A.java",
                "/** IMPORTANT class doc */\n// second comment line\n@Service",
                "public class A {",
                "    public int op_{i}(int v) {{\n        return v + {i};\n    }}",
                "}",
            ),
            (
                "tree_sitter_rust",
                "foo.rs",
                '/// Doc for impl\n#[cfg(feature = "x")]',
                "impl<A, B> Foo<A, B> {",
                "    pub fn op_{i}(&self, v: usize) -> usize {{\n        v + {i}\n    }}",
                "}",
            ),
            (
                "tree_sitter_c_sharp",
                "Ctrl.cs",
                "/// <summary>Controller doc</summary>\n[ApiController]",
                "public class Ctrl {",
                "    public int Op{i}(int v) {{\n        return v + {i};\n    }}",
                "}",
            ),
            (
                "tree_sitter_cpp",
                "a.cpp",
                "// Doc for A",
                "class A {",
                "public:\n    int op_{i}(int v) {{\n        return v + {i};\n    }}",
                "};",
            ),
        ],
    )
    def test_oversized_treesitter_classes_preserve_every_leading_doc_and_attribute_line(
        self,
        mod_name: str,
        filename: str,
        header: str,
        open_decl: str,
        method_fmt: str,
        close_decl: str,
    ) -> None:
        pytest.importorskip(mod_name)
        methods = "\n\n".join(method_fmt.format(i=i) for i in range(30))
        src = f"{header}\n{open_decl}\n{methods}\n{close_decl}\n"
        chunker = TreeSitterCodeChunker(
            indexing_config=IndexingConfig(
                max_chunk_tokens=90, target_chunk_tokens=75, min_chunk_tokens=30
            )
        )
        chunks = chunker.chunk_file(Path(filename), src)
        assert len(chunks) > 10
        expected_non_blank = [ln for ln in src.splitlines() if ln.strip()]
        emitted_non_blank = [ln for c in chunks for ln in c.content.splitlines() if ln.strip()]
        assert emitted_non_blank == expected_non_blank

    def test_chained_merge_preserves_generic_lifetime_and_operator_symbol_names(self) -> None:
        tricky_names = ("Foo<'a>", "operator<", "Foo<'a>", "Bar<A, B>")
        generic_chunks = [
            Chunk(
                content=f"// sym {idx}: {name}",
                metadata=ChunkMetadata(
                    source_file=Path("g.rs"),
                    heading_hierarchy=("g", name),
                    chunk_type=ChunkType.CODE_FUNCTION,
                    start_line=idx * 2 + 1,
                    end_line=idx * 2 + 1,
                    language="rust",
                ),
            )
            for idx, name in enumerate(tricky_names)
        ]
        merged = _merge_short_chunks(
            generic_chunks, min_tokens=128, max_tokens=512, target_tokens=384
        )
        assert len(merged) == 1
        assert "Symbols: Foo<'a>, operator<, Bar<A, B>" in merged[0].metadata.retrieval_context

    def test_sole_line_owners_stay_writable_and_export_default_comment_unwraps(self) -> None:
        pytest.importorskip("tree_sitter_typescript")
        pytest.importorskip("tree_sitter_javascript")
        pytest.importorskip("tree_sitter_go")

        engine = IndexEngine(None, None, IndexingConfig(min_chunk_tokens=0))  # type: ignore[arg-type]
        for filename, snippet in [
            ("f.ts", "export function f() {\n  return 1;\n};\n"),
            ("a.ts", "export class A {\n  x = 1;\n};\n"),
            ("imp.ts", "import a from 'a'; import b from 'b';\n"),
            ("g.go", "package p\n\nfunc A() {\n\treturn\n};\n"),
        ]:
            chunks = engine.chunk_content(Path(filename), snippet)
            assert chunks
            assert all(not c.metadata.source_read_only for c in chunks), (filename, chunks)

        go_overlap = engine.chunk_content(
            Path("ab.go"), "package p\n\nfunc A() {}; func B() {\n\treturn\n}\n"
        )
        fn_names = [
            c.metadata.heading_hierarchy
            for c in go_overlap
            if c.metadata.chunk_type == ChunkType.CODE_FUNCTION
        ]
        assert fn_names == [("ab", "A"), ("ab", "B")]
        assert all(
            c.metadata.source_read_only
            for c in go_overlap
            if c.metadata.chunk_type == ChunkType.CODE_FUNCTION
        )
        assert sum(c.content.count("func A() {}; func B() {") for c in go_overlap) == 1

        pytest.importorskip("tree_sitter_rust")
        rust_shared = TreeSitterCodeChunker().chunk_file(
            Path("s.rs"), "fn a() {\n} struct B {\n    x: i32,\n}\n"
        )
        assert sum(c.content.count("} struct B {") for c in rust_shared) == 1
        assert all(c.metadata.source_read_only for c in rust_shared)

        bar_body = "\n".join(f"    const s_{i} = {i};" for i in range(40))
        js_shared_cls = (
            "function x() {\n  return 1;\n} class A { foo() { return 1; }\n"
            f"  bar() {{\n{bar_body}\n  }}\n}}\n"
        )
        js_chunks = JavaScriptChunker(max_chunk_tokens=80).chunk_file(Path("sh.js"), js_shared_cls)
        assert sum(c.content.count("} class A { foo()") for c in js_chunks) == 1

        commented_default = JavaScriptChunker().chunk_file(
            Path("cls.js"), "export default /* c */ class A {\n  x() {}\n}\n"
        )
        assert len(commented_default) == 1
        assert commented_default[0].metadata.chunk_type == ChunkType.CODE_CLASS
        assert commented_default[0].metadata.heading_hierarchy == ("cls", "A")

    def test_non_wrapper_callback_results_remain_code_blocks_not_functions(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("tree_sitter_typescript")
        pytest.importorskip("tree_sitter_javascript")

        for snippet in [
            "const ids = rows.map((r) => r.id);\n",
            "const timer = setTimeout(() => {}, 100);\n",
            "export const total = items.reduce((a, b) => a + b, 0);\n",
        ]:
            chunks = JavaScriptChunker().chunk_file(tmp_path / "vals.ts", snippet)
            assert len(chunks) == 1
            assert chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK, snippet

        local_filter_src = (
            "function outer(items) {\n  const n = items.filter((x) => x > 0);\n  return n;\n}\n"
        )
        syms, _ = _javascript_structure(tmp_path / "local.js", local_filter_src)
        assert "n" not in [s.name for s in syms]

    @pytest.mark.parametrize("min_tokens", [128, 0])
    def test_python_subdivided_constants_class_and_same_line_docstring_preserve_exact_text(
        self, min_tokens: int
    ) -> None:
        engine = IndexEngine(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            IndexingConfig(
                min_chunk_tokens=min_tokens,
                max_chunk_tokens=512,
                target_chunk_tokens=384,
            ),
        )
        consts = "\n".join(f"    K{i} = {i}" for i in range(200))
        py_cls = f"class C:\n{consts}\n\n    def m(self) -> int:\n        return self.K0\n"
        cls_chunks = engine.chunk_content(Path("c.py"), py_cls)
        assert len(cls_chunks) <= 4
        src_lines = py_cls.splitlines()
        for ch in cls_chunks:
            expected_slice = "\n".join(src_lines[ch.metadata.start_line - 1 : ch.metadata.end_line])
            assert ch.content == expected_slice

        same_line_doc = engine.chunk_content(Path("d.py"), '"""doc"""; import os\n')
        assert len(same_line_doc) == 1
        assert same_line_doc[0].content == '"""doc"""; import os'
        assert same_line_doc[0].metadata.source_read_only is True


@pytest.mark.asyncio
async def test_memory_doctor_detects_chunk_type_drift_under_receipt_and_clears_after_reindex(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_typescript")
    from memtomem.cli import memory_doctor_cmd as doc_mod

    db_path = tmp_path / "doctor.db"
    storage = SqliteBackend(StorageConfig(sqlite_path=db_path), dimension=4)
    await storage.initialize()
    try:
        ts_file = tmp_path / "types.ts"
        ts_file.write_text("interface Shape {\n  x: number;\n}\n", encoding="utf-8")
        embedder = AsyncMock()
        embedder.dimension = 4
        embedder.model_name = "mock-4d"
        embedder.embed_texts = AsyncMock(return_value=[[0.4, 0.3, 0.2, 0.1]])

        engine = IndexEngine(
            storage,
            embedder,
            IndexingConfig(memory_dirs=[str(tmp_path)], min_chunk_tokens=0),
        )
        # First pass writes both the chunk row and a valid source_index_receipts entry.
        assert not (await engine.index_file(ts_file, path_scope="explicit")).errors
        assert embedder.embed_texts.call_count == 1

        # Simulate chunk_type drift under an existing receipt.
        db = storage._get_db()
        assert db.execute("SELECT COUNT(*) FROM source_index_receipts").fetchone()[0] == 1
        db.execute("UPDATE chunks SET chunk_type = 'js_function'")
        db.commit()

        rechunked = doc_mod._rechunk(engine, ts_file)
        before_state = doc_mod._read_source_state(db_path, str(ts_file))
        assert before_state is not None
        assert doc_mod._confirm_stale(before_state, rechunked) == "stale"

        # Plain index_file (force=False) must reject the stale receipt and repair chunk_type
        # in place without re-embedding.
        embedder.embed_texts.reset_mock()
        assert not (await engine.index_file(ts_file, force=False, path_scope="explicit")).errors
        embedder.embed_texts.assert_not_called()

        after_state = doc_mod._read_source_state(db_path, str(ts_file))
        assert after_state is not None
        assert doc_mod._confirm_stale(after_state, rechunked) == "fresh"
        stored = await storage.list_chunks_by_source(ts_file, limit=None)
        assert stored[0].metadata.chunk_type == ChunkType.CODE_CLASS
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_merged_code_chunks_with_omitted_comment_lines_refuse_mem_delete(
    bm25_only_components,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    from helpers import StubCtx
    from memtomem.server.context import AppContext
    from memtomem.server.tools import memory_crud

    comp, directory = bm25_only_components
    comp.config.indexing.supported_extensions = frozenset({".md", ".py", ".js"})
    comp.config.indexing.min_chunk_tokens = 64
    comp.config.indexing.target_chunk_tokens = 128
    comp.config.indexing.max_chunk_tokens = 256
    comp.index_engine = IndexEngine(comp.storage, comp.embedder, comp.config.indexing)

    # 1) Live JavaScriptChunker preserves standalone inter-function comments as CODE_BLOCK,
    # while blank-only gaps still allow homogeneous JS_FUNCTION siblings to merge cleanly.
    live_js = directory / "live_commented.js"
    original_js = "function a() { return 1; }\n\n// preserve this\n\nfunction b() { return 2; }\n"
    live_js.write_text(original_js, encoding="utf-8")

    blank_gap_js = directory / "blank_gap.js"
    blank_gap_js.write_text(
        "function a() { return 1; }\n\n\nfunction b() { return 2; }\n", encoding="utf-8"
    )

    assert not (await comp.index_engine.index_file(live_js)).errors
    assert not (await comp.index_engine.index_file(blank_gap_js)).errors

    live_chunks = await comp.storage.list_chunks_by_source(live_js, limit=None)
    assert [c.metadata.chunk_type for c in live_chunks] == [
        ChunkType.JS_FUNCTION,
        ChunkType.CODE_BLOCK,
        ChunkType.JS_FUNCTION,
    ]
    assert "// preserve this" in live_chunks[1].content

    (blank_chunk,) = await comp.storage.list_chunks_by_source(blank_gap_js, limit=None)
    assert (blank_chunk.metadata.start_line, blank_chunk.metadata.end_line) == (1, 4)
    assert blank_chunk.metadata.source_read_only is False
    assert blank_chunk.metadata.source_span_hash is not None

    # 2) Defensive merge invariant: if any chunker omits a non-blank source line
    # between two merged symbol chunks, _merge_pair marks the merged chunk
    # source_read_only so mem_delete cannot clobber the omitted line on disk.
    commented_js = directory / "commented.js"
    commented_js.write_text(original_js, encoding="utf-8")
    orig_js_chunk_file = JavaScriptChunker.chunk_file

    def _gap_omitting_chunk_file(
        self: JavaScriptChunker, file_path: Path, text: str
    ) -> list[Chunk]:
        chunks_out = orig_js_chunk_file(self, file_path, text)
        if file_path == commented_js:
            return [c for c in chunks_out if c.metadata.chunk_type == ChunkType.JS_FUNCTION]
        return chunks_out

    monkeypatch.setattr(JavaScriptChunker, "chunk_file", _gap_omitting_chunk_file)
    assert not (await comp.index_engine.index_file(commented_js)).errors

    (commented_chunk,) = await comp.storage.list_chunks_by_source(commented_js, limit=None)
    assert (commented_chunk.metadata.start_line, commented_chunk.metadata.end_line) == (1, 5)
    assert "// preserve this" not in commented_chunk.content
    assert commented_chunk.metadata.source_read_only is True
    assert commented_chunk.metadata.source_span_hash is None

    ctx = StubCtx(AppContext.from_components(comp))
    delete_out = await memory_crud.mem_delete(chunk_id=str(commented_chunk.id), ctx=ctx)
    assert "read_only" in delete_out or "read-only" in delete_out
    assert commented_js.read_text(encoding="utf-8") == original_js
    assert "// preserve this" in commented_js.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_python_comment_preservation_through_index_engine(
    bm25_only_components, monkeypatch
) -> None:
    comp, directory = bm25_only_components
    comp.config.indexing.supported_extensions = frozenset({".md", ".py"})
    comp.config.indexing.min_chunk_tokens = 64
    comp.config.indexing.target_chunk_tokens = 128
    comp.config.indexing.max_chunk_tokens = 256
    comp.index_engine = IndexEngine(comp.storage, comp.embedder, comp.config.indexing)

    commented_py = directory / "commented.py"
    commented_py.write_text('"""module"""\n# preserve this\nX = 1\n', encoding="utf-8")

    assert not (await comp.index_engine.index_file(commented_py)).errors
    (py_chunk,) = await comp.storage.list_chunks_by_source(commented_py, limit=None)
    assert "# preserve this" in py_chunk.content

    # Also verify with stdlib ast alone (simulating optional tree-sitter absence).
    def _force_stdlib(self: PythonChunker, file_path: Path, content: str) -> list[Chunk]:
        raise ImportError("tree_sitter_python unavailable")

    monkeypatch.setattr(PythonChunker, "_treesitter_chunk", _force_stdlib)
    assert not (await comp.index_engine.index_file(commented_py, force=True)).errors
    (stdlib_chunk,) = await comp.storage.list_chunks_by_source(commented_py, limit=None)
    assert "# preserve this" in stdlib_chunk.content


def test_python_chunker_finalizes_ast_items_at_most_once_per_file(monkeypatch) -> None:
    from memtomem.chunking import code_ast, python_code

    src = (
        '"""Module docstring."""\n\n'
        "# unclaimed banner comment\n\n"
        "CONST = 42\n\n"
        "def run() -> int:\n"
        "    return CONST\n"
    )
    calls = 0
    real_finalize = code_ast.finalize_python_ast_items

    def _spy(items, lines):
        nonlocal calls
        calls += 1
        return real_finalize(items, lines)

    monkeypatch.setattr(code_ast, "finalize_python_ast_items", _spy)
    monkeypatch.setattr(python_code, "finalize_python_ast_items", _spy)

    chunker = PythonChunker()
    stdlib_chunks = chunker._stdlib_ast_chunk(Path("sample.py"), src)
    assert calls == 1
    assert any("# unclaimed banner comment" in c.content for c in stdlib_chunks)

    calls = 0
    ts_chunks = chunker.chunk_file(Path("sample.py"), src)
    assert calls == 1
    assert [c.content for c in ts_chunks] == [c.content for c in stdlib_chunks]


def test_many_shared_line_declarations_mark_read_only_in_subsecond_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bisect as _bisect
    from memtomem.chunking import code_ast as _code_ast_mod
    from memtomem.chunking.code_ast import mark_shared_physical_lines_read_only

    bisect_calls = 0
    orig_bisect_left = _bisect.bisect_left

    def _counting_bisect_left(*args: object, **kwargs: object) -> int:
        nonlocal bisect_calls
        bisect_calls += 1
        return orig_bisect_left(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_code_ast_mod, "bisect_left", _counting_bisect_left)

    # 1) Direct helper check on 4,000 chunks across 4,000 shared physical lines:
    # exactly 1 binary search per chunk (4,000 probes, never 4,000 * 4,000).
    synth_chunks = [
        Chunk(
            content=f"fn_{idx}()",
            metadata=ChunkMetadata(
                source_file=Path("gen.js"),
                chunk_type=ChunkType.JS_FUNCTION,
                start_line=idx + 1,
                end_line=idx + 1,
            ),
        )
        for idx in range(4000)
    ]
    shared_set = set(range(1, 4001))
    mark_shared_physical_lines_read_only(synth_chunks, shared_set)
    assert bisect_calls == 4000
    assert all(c.metadata.source_read_only for c in synth_chunks)

    # 2) End-to-end JS two-declarations-per-line file when tree_sitter_javascript is installed
    try:
        import tree_sitter_javascript  # noqa: F401
    except ImportError:
        return
    from memtomem.chunking.javascript import JavaScriptChunker

    bisect_calls = 0
    js_lines = "\n".join(
        f"function a_{i}() {{ return {i}; }} function b_{i}() {{\n  return {i};\n}}"
        for i in range(1500)
    )
    js_chunks = JavaScriptChunker().chunk_file(Path("bundle.js"), js_lines)
    assert len(js_chunks) == 3000
    assert bisect_calls == 3000
    assert all(c.metadata.source_read_only for c in js_chunks)


@pytest.mark.parametrize("sep", ["\u2028", "\x0c", "\x85"], ids=["u2028", "formfeed", "u0085"])
def test_fence_enriched_merge_and_bound_chunks_preserve_non_lf_heading_breadcrumb(
    sep: str, tmp_path: Path
) -> None:
    tokenizers = pytest.importorskip("tokenizers")
    from memtomem.chunking.bounded import bound_chunks
    from memtomem.config import IndexingConfig
    from memtomem.indexing.engine import IndexEngine

    alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
    tok = tokenizers.Tokenizer(
        tokenizers.models.BPE(vocab={c: i for i, c in enumerate(alphabet)}, merges=[])
    )
    tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
    tok_path = tmp_path / "tok.json"
    tok.save(str(tok_path))

    heading = f"# Alpha{sep}Beta"
    md = (
        f"{heading}\n\n"
        "```python\n"
        "def part_one() -> int:\n"
        "    return 1\n"
        "```\n\n"
        "```python\n"
        "def part_two() -> int:\n"
        "    return 2\n"
        "```\n"
    )
    merge_cfg = IndexingConfig(
        min_chunk_tokens=120,
        target_chunk_tokens=200,
        max_chunk_tokens=400,
        enrich_markdown_code_fences=True,
    )
    merged = IndexEngine(None, None, merge_cfg).chunk_content(Path("guide.md"), md)
    assert len(merged) == 1
    assert merged[0].metadata.heading_hierarchy == (heading,)
    assert merged[0].metadata.retrieval_context.startswith(f"{heading}\n")

    bound_cfg = IndexingConfig(
        min_chunk_tokens=0,
        hard_max_chunk_tokens=80,
        chunk_tokenizer_path=str(tok_path),
        chunk_context_tokens=200,
        chunk_model_tokens=320,
        enrich_markdown_code_fences=True,
    )
    frags = bound_chunks(merged, bound_cfg)
    assert len(frags) >= 1
    for frag in frags:
        # The breadcrumb with the embedded separator must appear at most once per fragment
        assert frag.metadata.retrieval_context.count(heading) == 1


def test_typescript_overload_signatures_classify_as_js_function() -> None:
    pytest.importorskip("tree_sitter_typescript")
    from memtomem.chunking.javascript import JavaScriptChunker

    ts_src = (
        "function parse(input: string): number;\n\n"
        "export function format(value: number): string;\n\n"
        "declare function legacy(raw: unknown): void;\n\n"
        "function parse(input: string | number): number {\n"
        "  return Number(input);\n"
        "}\n"
    )
    chunks = JavaScriptChunker().chunk_file(Path("overloads.ts"), ts_src)
    assert len(chunks) == 4
    assert [c.metadata.chunk_type for c in chunks] == [
        ChunkType.JS_FUNCTION,
        ChunkType.JS_FUNCTION,
        ChunkType.JS_FUNCTION,
        ChunkType.JS_FUNCTION,
    ]
    assert [c.metadata.heading_hierarchy for c in chunks] == [
        ("overloads", "parse"),
        ("overloads", "format"),
        ("overloads", "legacy"),
        ("overloads", "parse"),
    ]


@pytest.mark.asyncio
async def test_update_chunk_line_ranges_repairs_malformed_persisted_overlap_columns(
    tmp_path: Path,
) -> None:
    from memtomem.config import StorageConfig
    from memtomem.storage.sqlite_backend import SqliteBackend

    storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "corrupt_overlap.db"), dimension=0)
    await storage.initialize()
    try:
        chunk = Chunk(
            content="def alpha() -> int:\n    return 1\n",
            metadata=ChunkMetadata(
                source_file=tmp_path / "alpha.py",
                chunk_type=ChunkType.PYTHON_FUNCTION,
                start_line=1,
                end_line=2,
                language="python",
            ),
        )
        await storage.upsert_chunks([chunk])
        db = storage._get_db()
        for bad_before, bad_after in (("bad", 0), (3.5, "oops"), (-7, -3), (b"raw", 1)):
            db.execute(
                "UPDATE chunks SET overlap_before=?, overlap_after=? WHERE id=?",
                (bad_before, bad_after, str(chunk.id)),
            )
            db.commit()
            repaired = await storage.update_chunk_line_ranges([chunk])
            assert repaired == 1
            row = db.execute(
                "SELECT overlap_before, overlap_after FROM chunks WHERE id=?",
                (str(chunk.id),),
            ).fetchone()
            assert row == (0, 0)
        assert await storage.update_chunk_line_ranges([chunk]) == 0
    finally:
        await storage.close()


def test_js_standalone_leading_intervening_and_trailing_comments_preserved() -> None:
    pytest.importorskip("tree_sitter_javascript")
    from memtomem.chunking.javascript import JavaScriptChunker

    chunker = JavaScriptChunker()

    # 1) Statement-only file with standalone leading and trailing comments
    boot_src = (
        "// important initialization rationale\n\n"
        'import "./bootstrap";\n\n'
        "// deployment constraint\n"
    )
    boot_chunks = chunker.chunk_file(Path("entry.js"), boot_src)
    joined_boot = "\n".join(c.content for c in boot_chunks)
    assert "// important initialization rationale" in joined_boot
    assert 'import "./bootstrap";' in joined_boot
    assert "// deployment constraint" in joined_boot
    assert all(c.metadata.chunk_type == ChunkType.CODE_BLOCK for c in boot_chunks)

    # 2) Leading, intervening, and trailing standalone comments around named declarations
    mod_src = (
        "// module license header\n\n"
        "// attached doc for alpha\n"
        "function alpha() {\n  return 1;\n}\n\n"
        "// intervening section rationale\n\n"
        "function beta() {\n  return 2;\n}\n\n"
        "// trailing footer note\n"
    )
    mod_chunks = chunker.chunk_file(Path("mod.js"), mod_src)
    assert [
        (
            c.metadata.heading_hierarchy,
            c.metadata.chunk_type,
            c.metadata.start_line,
            c.metadata.end_line,
        )
        for c in mod_chunks
    ] == [
        (("mod",), ChunkType.CODE_BLOCK, 1, 1),
        (("mod", "alpha"), ChunkType.JS_FUNCTION, 3, 6),
        (("mod",), ChunkType.CODE_BLOCK, 8, 8),
        (("mod", "beta"), ChunkType.JS_FUNCTION, 10, 12),
        (("mod",), ChunkType.CODE_BLOCK, 14, 14),
    ]
    assert "// attached doc for alpha" in mod_chunks[1].content


def test_bounded_js_multi_declarator_arrow_functions_classify_in_linear_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    from memtomem.chunking import code_ast as _code_ast_mod

    lexical_decl_calls = 0
    orig_uncached = _code_ast_mod._classify_js_declaration_uncached

    def _counting_uncached(node: object) -> tuple[str | None, ChunkType, object | None]:
        nonlocal lexical_decl_calls
        if getattr(node, "type", None) == "lexical_declaration":
            lexical_decl_calls += 1
        return orig_uncached(node)

    unwrap_calls = 0
    orig_unwrap_callable = _code_ast_mod._unwrap_js_callable_value

    def _counting_unwrap(node: object | None) -> object | None:
        nonlocal unwrap_calls
        unwrap_calls += 1
        return orig_unwrap_callable(node)

    monkeypatch.setattr(_code_ast_mod, "_classify_js_declaration_uncached", _counting_uncached)
    monkeypatch.setattr(_code_ast_mod, "_unwrap_js_callable_value", _counting_unwrap)

    n_decls = 600
    decls = ", ".join(f"fn_{idx} = () => {idx}" for idx in range(n_decls))
    src = f"const {decls};\n"
    symbols, _ = _javascript_structure(tmp_path / "many_arrows.js", src)
    assert len(symbols) == 1
    assert symbols[0].name == "fn_0"
    assert symbols[0].kind == "function"
    # The enclosing lexical_declaration is classified once (not 601 times) and
    # total callable unwrap work is linear (2 * N == 1,200, never N^2 == 360,000).
    assert lexical_decl_calls == 1
    assert unwrap_calls <= 2 * n_decls + 5


@pytest.mark.asyncio
async def test_js_class_expression_shared_closing_brace_before_newline_semicolon_refuses_delete(
    bm25_only_components,
    byte_bounded_config: IndexingConfig,
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")
    from helpers import StubCtx
    from memtomem.chunking.javascript import JavaScriptChunker
    from memtomem.server.context import AppContext
    from memtomem.server.tools import memory_crud

    # 1) Parenthesized and unparenthesized class expressions both classify as CODE_CLASS
    # across unbounded and bounded chunkers without emitting duplicate inner symbols.
    for cls_src, expected_h in (
        ("const C = class {\n  run() { return 1; }\n};\n", ("expr", "C")),
        ("const C = (class {\n  run() { return 1; }\n});\n", ("expr", "C")),
        ("export default (class {\n  run() { return 1; }\n});\n", ("expr",)),
    ):
        p = tmp_path / "expr.ts"
        unbounded = JavaScriptChunker().chunk_file(p, cls_src)
        bounded = chunk_code(p, cls_src, byte_bounded_config)
        assert len(unbounded) == 1
        assert len(bounded) == 1
        assert unbounded[0].metadata.chunk_type == ChunkType.CODE_CLASS
        assert bounded[0].metadata.chunk_type == ChunkType.CODE_CLASS
        assert unbounded[0].metadata.heading_hierarchy == expected_h

    # 2) Oversized ``const C = class { ... last() {} }\n;\n`` marks ``last`` read-only
    # even though ``raw_outer_end`` lands on the following ``;`` line, refusing mem_delete.
    comp, directory = bm25_only_components
    comp.config.indexing.supported_extensions = frozenset({".js"})
    comp.config.indexing.min_chunk_tokens = 0
    comp.config.indexing.target_chunk_tokens = 30
    comp.config.indexing.max_chunk_tokens = 60
    comp.index_engine = IndexEngine(comp.storage, comp.embedder, comp.config.indexing)

    pad = "\n".join(f"    const step_{idx} = {idx};" for idx in range(25))
    cls_expr_js = (
        "const C = class {\n"
        "  first() {\n"
        f"{pad}\n"
        "    return 1;\n"
        "  }\n"
        "  last() { return 2; } }\n"
        ";\n"
    )
    js_file = directory / "cls_expr.js"
    js_file.write_text(cls_expr_js, encoding="utf-8")
    assert not (await comp.index_engine.index_file(js_file)).errors

    stored = await comp.storage.list_chunks_by_source(js_file, limit=None)
    last_chunks = [c for c in stored if c.metadata.heading_hierarchy == ("cls_expr", "C", "last")]
    assert len(last_chunks) == 1
    assert last_chunks[0].metadata.source_read_only is True
    assert last_chunks[0].metadata.source_span_hash is None

    ctx = StubCtx(AppContext.from_components(comp))
    delete_out = await memory_crud.mem_delete(chunk_id=str(last_chunks[0].id), ctx=ctx)
    assert "read_only" in delete_out or "read-only" in delete_out
    assert js_file.read_text(encoding="utf-8") == cls_expr_js


def _oversized_members(member: str, filler: str, shared_tail: str) -> str:
    """Forty members of a container, the first one closing with *shared_tail* after its brace."""
    out = []
    for i in range(40):
        body = "\n".join(filler.format(i=i, j=j) for j in range(12))
        tail = f"    }} {shared_tail}" if i == 0 else "    }"
        out.append(f"{member.format(i=i)}\n{body}\n        return 0;\n{tail}")
    return "\n".join(out)


@pytest.mark.parametrize(
    ("chunker", "name", "source", "shared_tail"),
    [
        pytest.param(
            TreeSitterCodeChunker,
            "engine.rs",
            "pub struct Engine {{ a: u64 }}\n\nimpl Engine {{\n{members}\n}}\n",
            "#[inline]",
            id="rust-attribute",
        ),
        pytest.param(
            JavaScriptChunker,
            "engine.ts",
            "export class Engine {{\n{members}\n}}\n",
            "@log()",
            id="ts-decorator",
        ),
    ],
)
def test_prefix_on_the_previous_members_closing_line_marks_both_members_read_only(
    chunker, name: str, source: str, shared_tail: str
) -> None:
    """``} #[inline]``: the next member's attribute sits on a line the previous member's chunk owns.

    Deleting or replacing either chunk alone would move the attribute, so both
    are read-only, and no other member of the container is.
    """
    rust = name.endswith(".rs")
    members = _oversized_members(
        "    pub fn method_{i}(&self) -> u64 {{" if rust else "    method{i}(): number {{",
        "        let v{j} = self.field_{j} + {i} * {j}; // filler to pass the token limit"
        if rust
        else "        const v{j} = this.field{j} + {i} * {j}; // filler to pass the token limit",
        shared_tail,
    )
    if rust:
        members = members.replace("        return 0;\n", "        0\n")
    content = source.format(members=members)
    chunks = chunker().chunk_file(Path("/tmp/shared-prefix") / name, content)

    lines = content.split("\n")
    shared_line = next(i + 1 for i, line in enumerate(lines) if shared_tail in line)
    owner = [c for c in chunks if c.metadata.start_line <= shared_line <= c.metadata.end_line]
    following = [c for c in chunks if c.metadata.start_line == shared_line + 1]
    assert len(owner) == 1 and len(following) == 1, [
        (c.metadata.start_line, c.metadata.end_line) for c in chunks
    ]
    assert shared_tail in owner[0].content
    read_only = [c for c in chunks if c.metadata.source_read_only]
    assert {id(c) for c in read_only} == {id(owner[0]), id(following[0])}, [
        (c.metadata.start_line, c.metadata.end_line) for c in read_only
    ]


@pytest.mark.parametrize(
    ("chunker", "name", "opening", "member", "filler", "closing"),
    [
        pytest.param(
            TreeSitterCodeChunker,
            "engine.rs",
            "impl Engine { #[inline]",
            "    pub fn method_{i}(&self) -> u64 {{",
            "        let v{j} = self.field_{j} + {i} * {j}; // filler to pass the token limit",
            "        0\n    }",
            id="rust-attribute",
        ),
        pytest.param(
            JavaScriptChunker,
            "engine.ts",
            "export class Engine { @log()",
            "    method{i}(): number {{",
            "        const v{j} = this.field{j} + {i} * {j}; // filler to pass the token limit",
            "        return 0;\n    }",
            id="ts-decorator",
        ),
    ],
)
def test_prefix_on_the_containers_opening_line_marks_header_and_first_member_read_only(
    chunker, name: str, opening: str, member: str, filler: str, closing: str
) -> None:
    """``impl Engine { #[inline]``: the first member's attribute sits on the container's line."""
    members = "\n".join(
        "\n".join([member.format(i=i), *(filler.format(i=i, j=j) for j in range(12)), closing])
        for i in range(40)
    )
    content = f"{opening}\n{members}\n}}\n"
    chunks = chunker().chunk_file(Path("/tmp/shared-prefix") / name, content)

    header = [c for c in chunks if c.metadata.start_line == 1]
    first = [c for c in chunks if c.metadata.start_line == 2]
    assert len(header) == 1 and len(first) == 1, [
        (c.metadata.start_line, c.metadata.end_line) for c in chunks
    ]
    assert header[0].metadata.end_line == 1
    read_only = [c for c in chunks if c.metadata.source_read_only]
    assert {id(c) for c in read_only} == {id(header[0]), id(first[0])}, [
        (c.metadata.start_line, c.metadata.end_line) for c in read_only
    ]

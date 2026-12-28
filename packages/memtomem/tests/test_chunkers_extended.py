"""Tests for PythonChunker, JavaScriptChunker, StructuredChunker, ChunkerRegistry,
and indexing utilities (hasher, differ)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.chunking.structured import StructuredChunker
from memtomem.chunking.registry import ChunkerRegistry
from memtomem.indexing.hasher import content_hash, file_hash
from memtomem.indexing.differ import compute_diff

from helpers import make_chunk

# ---------------------------------------------------------------------------
# Tree-sitter availability check
# ---------------------------------------------------------------------------

try:
    import tree_sitter  # noqa: F401
    import tree_sitter_python  # noqa: F401

    HAS_TS_PYTHON = True
except ImportError:
    HAS_TS_PYTHON = False

try:
    import tree_sitter_javascript  # noqa: F401

    HAS_TS_JS = True
except ImportError:
    HAS_TS_JS = False

needs_ts_python = pytest.mark.skipif(not HAS_TS_PYTHON, reason="tree-sitter-python not installed")
needs_ts_js = pytest.mark.skipif(not HAS_TS_JS, reason="tree-sitter-javascript not installed")

try:
    import tree_sitter_typescript  # noqa: F401

    HAS_TS_TS = True
except ImportError:
    HAS_TS_TS = False

needs_ts_ts = pytest.mark.skipif(not HAS_TS_TS, reason="tree-sitter-typescript not installed")


# ===================================================================
# PythonChunker
# ===================================================================


class TestPythonChunker:
    """Tests for chunking/python_code.py."""

    @pytest.fixture
    def chunker(self):
        from memtomem.chunking.python_code import PythonChunker

        return PythonChunker()

    def test_supported_extensions(self, chunker):
        assert ".py" in chunker.supported_extensions()

    def test_empty_file_returns_empty(self, chunker):
        assert chunker.chunk_file(Path("/test.py"), "") == []
        assert chunker.chunk_file(Path("/test.py"), "   \n  ") == []

    @needs_ts_python
    def test_module_with_function(self, chunker):
        code = '''\
def greet(name):
    """Say hello."""
    return f"Hello, {name}"
'''
        chunks = chunker.chunk_file(Path("/greet.py"), code)
        assert len(chunks) >= 1
        func_chunks = [c for c in chunks if c.metadata.chunk_type == ChunkType.PYTHON_FUNCTION]
        assert len(func_chunks) == 1
        assert "greet" in func_chunks[0].content

    @needs_ts_python
    def test_module_with_class(self, chunker):
        code = """\
class Dog:
    def bark(self):
        return "woof"
"""
        chunks = chunker.chunk_file(Path("/animals.py"), code)
        class_chunks = [c for c in chunks if c.metadata.chunk_type == ChunkType.PYTHON_CLASS]
        assert len(class_chunks) == 1
        assert "Dog" in class_chunks[0].content

    @needs_ts_python
    def test_module_docstring_extracted(self, chunker):
        code = '''\
"""This is a module docstring."""

def foo():
    pass
'''
        chunks = chunker.chunk_file(Path("/docmod.py"), code)
        # Expect the docstring chunk and the function chunk
        assert len(chunks) >= 2
        doc_chunks = [c for c in chunks if "__module_doc__" in c.metadata.heading_hierarchy]
        assert len(doc_chunks) == 1

    @needs_ts_python
    def test_heading_hierarchy_includes_module_stem(self, chunker):
        code = "def my_func(): pass\n"
        chunks = chunker.chunk_file(Path("/utils.py"), code)
        assert any("utils" in c.metadata.heading_hierarchy for c in chunks)

    @needs_ts_python
    def test_names_survive_multibyte_text_before_them(self, chunker):
        """Tree-sitter reports UTF-8 byte offsets; names must not shift after non-ASCII text."""
        code = (
            "# é 한 🙂\n"
            "def first():\n    return 1\n\n\n"
            "@decorator\ndef 함수():\n    return '🙂'\n\n\n"
            "class Second:\n    pass\n"
        )
        chunks = chunker.chunk_file(Path("/mod.py"), code)
        assert [c.metadata.heading_hierarchy for c in chunks] == [
            ("mod", "first"),
            ("mod", "함수"),
            ("mod", "Second"),
        ]

    def test_syntax_error_falls_back_to_whole_file(self, chunker):
        """Invalid Python should fall back to a CODE_BLOCK chunk."""
        bad_code = "def broken(\n    x = {unclosed"
        chunks = chunker.chunk_file(Path("/broken.py"), bad_code)
        assert len(chunks) == 1
        assert chunks[0].content == bad_code
        assert chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK

    def test_python_multiline_continuation_after_shared_docstring_line_is_read_only(self):
        from memtomem.chunking.python_code import PythonChunker

        code = '"""doc"""; value = (\n    1\n)\ndef clean() -> int:\n    return 2\n'
        py_chunker = PythonChunker()
        for chunks in (
            py_chunker.chunk_file(Path("/mod.py"), code),
            py_chunker._stdlib_ast_chunk(Path("/mod.py"), code),
        ):
            assert len(chunks) == 3
            doc_chunk, cont_chunk, fn_chunk = chunks
            assert doc_chunk.metadata.heading_hierarchy == ("mod", "__module_doc__")
            assert doc_chunk.metadata.source_read_only is True
            assert cont_chunk.metadata.chunk_type == ChunkType.CODE_BLOCK
            assert (cont_chunk.metadata.start_line, cont_chunk.metadata.end_line) == (2, 3)
            assert cont_chunk.metadata.source_read_only is True
            assert fn_chunk.metadata.heading_hierarchy == ("mod", "clean")
            assert fn_chunk.metadata.source_read_only is False

    def test_parenthesized_multiline_decorators_include_physical_opener_on_fn_class_and_method(
        self, tmp_path
    ):
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.chunking.bounded import chunk_code
        from memtomem.chunking.python_code import PythonChunker
        from memtomem.config import IndexingConfig

        method_filler = "\n".join(f"        step_{i} = {i}" for i in range(45))
        code = (
            "@(\n"
            "    top_decorator\n"
            ")\n"
            "def run():\n"
            "    return 1\n\n"
            "@(\n"
            "    class_decorator\n"
            ")\n"
            "class Service:\n"
            "    @(\n"
            "        method_decorator\n"
            "    )\n"
            "    def execute(self):\n"
            f"{method_filler}\n"
            "        return step_0\n"
        )
        small_chunker = PythonChunker(max_chunk_tokens=40)
        for chunks in (
            small_chunker.chunk_file(Path("/dec.py"), code),
            small_chunker._stdlib_ast_chunk(Path("/dec.py"), code),
        ):
            by_h = {c.metadata.heading_hierarchy: c for c in chunks}
            run_chunk = by_h[("dec", "run")]
            assert (run_chunk.metadata.start_line, run_chunk.metadata.end_line) == (1, 5)
            assert run_chunk.content.startswith("@(\n    top_decorator\n)\ndef run():")
            assert run_chunk.metadata.source_read_only is False

            # Class header starts on line 7 ("@(") and method starts on line 11 ("    @(")
            cls_header = by_h[("dec", "Service")]
            assert cls_header.metadata.start_line == 7
            assert cls_header.content.startswith("@(\n    class_decorator\n)\nclass Service:")

            exec_chunks = [
                c for c in chunks if c.metadata.heading_hierarchy == ("dec", "Service", "execute")
            ]
            assert exec_chunks
            assert exec_chunks[0].metadata.start_line == 11
            assert exec_chunks[0].content.lstrip().startswith("@(\n        method_decorator")

        # Bounded chunk_code (_python_structure) must also start symbols at physical "@(" line.
        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        short_code = (
            "@(\n"
            "    top_decorator\n"
            ")\n"
            "def run():\n"
            "    return 1\n\n"
            "@(\n"
            "    class_decorator\n"
            ")\n"
            "class CompactService:\n"
            "    @(\n"
            "        method_decorator\n"
            "    )\n"
            "    def execute(self):\n"
            "        return 2\n"
        )
        b_cfg = IndexingConfig(
            min_chunk_tokens=0,
            target_chunk_tokens=0,
            max_chunk_tokens=80,
            hard_max_chunk_tokens=80,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=128,
            chunk_model_tokens=512,
        )
        bounded_chunks = chunk_code(Path("/dec_bounded.py"), short_code, b_cfg)
        assert bounded_chunks[0].metadata.chunk_type == ChunkType.PYTHON_FUNCTION
        assert bounded_chunks[0].metadata.start_line == 1
        assert bounded_chunks[0].content.startswith("@(\n    top_decorator\n)")
        cls_bounded = [
            c for c in bounded_chunks if "CompactService" in c.metadata.heading_hierarchy
        ]
        assert cls_bounded
        assert cls_bounded[0].metadata.start_line == 7
        assert cls_bounded[0].content.startswith("@(\n    class_decorator\n)")


# ===================================================================
# JavaScriptChunker
# ===================================================================


class TestJavaScriptChunker:
    """Tests for chunking/javascript.py."""

    @pytest.fixture
    def chunker(self):
        from memtomem.chunking.javascript import JavaScriptChunker

        return JavaScriptChunker()

    def test_supported_extensions(self, chunker):
        exts = chunker.supported_extensions()
        assert ".js" in exts
        assert ".ts" in exts
        assert ".tsx" in exts

    def test_empty_file_returns_empty(self, chunker):
        assert chunker.chunk_file(Path("/empty.js"), "") == []

    @needs_ts_js
    def test_function_declaration(self, chunker):
        code = 'function greet(name) {\n  return "Hello " + name;\n}\n'
        chunks = chunker.chunk_file(Path("/greet.js"), code)
        assert len(chunks) >= 1
        assert any("greet" in c.content for c in chunks)

    @needs_ts_js
    def test_export_default_function(self, chunker):
        code = 'export default function main() {\n  console.log("ok");\n}\n'
        chunks = chunker.chunk_file(Path("/main.js"), code)
        assert len(chunks) >= 1

    @needs_ts_js
    def test_const_arrow_function(self, chunker):
        code = "const add = (a, b) => a + b;\n"
        chunks = chunker.chunk_file(Path("/math.js"), code)
        assert len(chunks) >= 1

    @needs_ts_js
    def test_names_survive_multibyte_text_before_them(self, chunker):
        """Tree-sitter reports UTF-8 byte offsets; names must not shift after non-ASCII text."""
        code = (
            "// é 한 🙂\n"
            "function first() {\n  return 1;\n}\n\n"
            "const 둘 = () => '🙂';\n\n"
            "export default function third() {}\n\n"
            "class Fourth {}\n"
        )
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        assert [c.metadata.heading_hierarchy for c in chunks] == [
            ("mod", "first"),
            ("mod", "둘"),
            ("mod", "third"),
            ("mod", "Fourth"),
        ]

    def test_syntax_error_falls_back(self, chunker):
        bad_js = "function broken( { unclosed"
        chunks = chunker.chunk_file(Path("/bad.js"), bad_js)
        assert len(chunks) == 1
        assert chunks[0].metadata.chunk_type == ChunkType.CODE_BLOCK

    @needs_ts_js
    def test_js_language_metadata(self, chunker):
        code = "function f() {}\n"
        chunks = chunker.chunk_file(Path("/app.js"), code)
        assert all(c.metadata.language == "javascript" for c in chunks)

    @needs_ts_ts
    @pytest.mark.parametrize("suffix", [".ts", ".tsx"])
    def test_typescript_declarations_are_named_chunks(self, chunker, suffix):
        code = (
            "interface Shape {\n  x: number;\n}\n"
            "type Id = string;\n"
            "enum Color {\n  Red,\n}\n"
            "abstract class Base {}\n"
            "class Circle extends Base {}\n"
            "export interface Exported {}\n"
            "export type Alias = Id;\n"
            "export enum Mode { A }\n"
            "export abstract class Shared {}\n"
            "export class Widget {}\n"
            "function area(s: Shape): number {\n  return s.x;\n}\n"
        )
        chunks = chunker.chunk_file(Path(f"/mod{suffix}"), code)
        assert [
            (
                c.metadata.heading_hierarchy,
                c.metadata.chunk_type,
                c.metadata.start_line,
                c.metadata.end_line,
            )
            for c in chunks
        ] == [
            (("mod", "Shape"), ChunkType.CODE_CLASS, 1, 3),
            (("mod", "Id"), ChunkType.CODE_BLOCK, 4, 4),
            (("mod", "Color"), ChunkType.CODE_CLASS, 5, 7),
            (("mod", "Base"), ChunkType.CODE_CLASS, 8, 8),
            (("mod", "Circle"), ChunkType.CODE_CLASS, 9, 9),
            (("mod", "Exported"), ChunkType.CODE_CLASS, 10, 10),
            (("mod", "Alias"), ChunkType.CODE_BLOCK, 11, 11),
            (("mod", "Mode"), ChunkType.CODE_CLASS, 12, 12),
            (("mod", "Shared"), ChunkType.CODE_CLASS, 13, 13),
            (("mod", "Widget"), ChunkType.CODE_CLASS, 14, 14),
            (("mod", "area"), ChunkType.JS_FUNCTION, 15, 17),
        ]

    @needs_ts_ts
    def test_typescript_declaration_only_file_does_not_fall_back(self, chunker):
        chunks = chunker.chunk_file(Path("/types.ts"), "interface Shape {\n  x: number;\n}\n")
        assert [(c.metadata.heading_hierarchy, c.metadata.chunk_type) for c in chunks] == [
            (("types", "Shape"), ChunkType.CODE_CLASS)
        ]

    @needs_ts_ts
    @pytest.mark.parametrize("suffix", [".ts", ".tsx"])
    def test_typescript_ambient_and_namespace_blocks_are_named_chunks(self, chunker, suffix):
        code = (
            "declare class Ambient {}\n"
            "declare function signature(): void;\n"
            'declare module "pkg" {}\n'
            "declare namespace Declared {}\n"
            "export declare class Exported {}\n"
            "namespace Outer {\n  export const x = 1;\n}\n"
            "namespace A.B {}\n"
            "export namespace Shared {}\n"
            "module Legacy {}\n"
            "main();\n"
            "function area(): number {\n  return 1;\n}\n"
        )
        chunks = chunker.chunk_file(Path(f"/mod{suffix}"), code)
        assert [
            (c.metadata.heading_hierarchy, c.metadata.start_line, c.metadata.end_line)
            for c in chunks
        ] == [
            (("mod", "Ambient"), 1, 1),
            (("mod", "signature"), 2, 2),
            (("mod", '"pkg"'), 3, 3),
            (("mod", "Declared"), 4, 4),
            (("mod", "Exported"), 5, 5),
            (("mod", "Outer"), 6, 8),
            (("mod", "A.B"), 9, 9),
            (("mod", "Shared"), 10, 10),
            (("mod", "Legacy"), 11, 11),
            (("mod",), 12, 12),
            (("mod", "area"), 13, 15),
        ]

    @needs_ts_js
    def test_exported_generator_and_var_are_named(self, chunker):
        code = "export function* gen() {}\nexport var counter = 1;\nexport let other = 2;\n"
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        assert [c.metadata.heading_hierarchy for c in chunks] == [
            ("mod", "gen"),
            ("mod", "counter"),
            ("mod", "other"),
        ]

    @needs_ts_js
    def test_destructuring_declarations_are_not_named_after_the_initializer(self, chunker):
        code = (
            "const {a, b} = obj;\n"
            "let [p] = items;\n"
            "export var {x} = source;\n"
            "export var [first] = list;\n"
            "const {skip} = other, next = 2;\n"
            "const alias = target;\n"
        )
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        assert [c.metadata.heading_hierarchy for c in chunks] == [
            ("mod",),
            ("mod",),
            ("mod",),
            ("mod",),
            ("mod", "next"),
            ("mod", "alias"),
        ]

    def test_ts_language_in_fallback(self, chunker):
        """TypeScript files should have language='typescript' even in fallback."""
        chunks = chunker.chunk_file(Path("/app.ts"), "const x = 1;")
        assert chunks[0].metadata.language == "typescript"

    @needs_ts_js
    def test_oversized_js_class_member_sharing_closing_line_retains_hierarchy_and_read_only(self):
        from memtomem.chunking.javascript import JavaScriptChunker
        from memtomem.config import IndexingConfig

        pad = "\n".join(f"    const step_{i} = {i};" for i in range(30))
        code = (
            "class Service {\n"
            "  first() {\n"
            f"{pad}\n"
            "    return 1;\n"
            "  } second() {\n"
            "    return 2;\n"
            "  }\n"
            "  third() {\n"
            "    return 3;\n"
            "  }\n"
            "}\n"
        )
        small_cfg = IndexingConfig(min_chunk_tokens=10, target_chunk_tokens=30, max_chunk_tokens=50)
        js_chunker = JavaScriptChunker(indexing_config=small_cfg)
        chunks = js_chunker.chunk_file(Path("/service.js"), code)

        by_hierarchy = {c.metadata.heading_hierarchy: c for c in chunks}
        assert ("service", "Service", "first") in by_hierarchy
        assert ("service", "Service", "second") in by_hierarchy
        assert ("service", "Service", "third") in by_hierarchy
        assert (
            by_hierarchy[("service", "Service", "second")].metadata.chunk_type
            == ChunkType.JS_FUNCTION
        )
        assert by_hierarchy[("service", "Service", "first")].metadata.source_read_only is True
        assert by_hierarchy[("service", "Service", "second")].metadata.source_read_only is True
        assert by_hierarchy[("service", "Service", "third")].metadata.source_read_only is False

    def test_oversized_treesitter_class_member_sharing_closing_line_retains_hierarchy_and_read_only(
        self,
    ):
        pytest.importorskip("tree_sitter_java")
        from memtomem.chunking.treesitter_code import TreeSitterCodeChunker
        from memtomem.config import IndexingConfig

        pad = "\n".join(f"        int step_{i} = {i};" for i in range(30))
        code = (
            "public class Service {\n"
            "    public int first() {\n"
            f"{pad}\n"
            "        return 1;\n"
            "    } public int second() {\n"
            "        return 2;\n"
            "    }\n"
            "    public int third() {\n"
            "        return 3;\n"
            "    }\n"
            "}\n"
        )
        small_cfg = IndexingConfig(min_chunk_tokens=10, target_chunk_tokens=30, max_chunk_tokens=50)
        ts_chunker = TreeSitterCodeChunker(indexing_config=small_cfg)
        chunks = ts_chunker.chunk_file(Path("/Service.java"), code)

        by_hierarchy = {c.metadata.heading_hierarchy: c for c in chunks}
        assert ("Service", "Service", "first") in by_hierarchy
        assert ("Service", "Service", "second") in by_hierarchy
        assert ("Service", "Service", "third") in by_hierarchy
        assert (
            by_hierarchy[("Service", "Service", "second")].metadata.chunk_type
            == ChunkType.CODE_FUNCTION
        )
        assert by_hierarchy[("Service", "Service", "first")].metadata.source_read_only is True
        assert by_hierarchy[("Service", "Service", "second")].metadata.source_read_only is True
        assert by_hierarchy[("Service", "Service", "third")].metadata.source_read_only is False

    @needs_ts_js
    def test_js_multiline_continuation_after_shared_decl_line_is_read_only(self, chunker):
        code = "function f() {} run(\n  value\n);\nfunction clean() {\n  return 1;\n}\n"
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        assert len(chunks) == 3
        fn_chunk, cont_chunk, clean_chunk = chunks
        assert fn_chunk.metadata.heading_hierarchy == ("mod", "f")
        assert fn_chunk.metadata.source_read_only is True
        assert cont_chunk.metadata.chunk_type == ChunkType.CODE_BLOCK
        assert (cont_chunk.metadata.start_line, cont_chunk.metadata.end_line) == (2, 3)
        assert cont_chunk.metadata.source_read_only is True
        assert clean_chunk.metadata.heading_hierarchy == ("mod", "clean")
        assert clean_chunk.metadata.source_read_only is False

    @needs_ts_js
    def test_js_same_line_statement_before_decl_leaves_next_line_function_writable(self, chunker):
        code = "run(); function f() {}\nfunction clean() {\n  return 1;\n}\n"
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        assert len(chunks) == 2
        shared_chunk, clean_chunk = chunks
        assert (shared_chunk.metadata.start_line, shared_chunk.metadata.end_line) == (1, 1)
        assert shared_chunk.metadata.source_read_only is True
        assert clean_chunk.metadata.heading_hierarchy == ("mod", "clean")
        assert (clean_chunk.metadata.start_line, clean_chunk.metadata.end_line) == (2, 4)
        assert clean_chunk.metadata.source_read_only is False

    @needs_ts_js
    def test_js_multiline_comment_spanning_declarations_marks_both_read_only(self, chunker):
        code = (
            "function a() {} /* comment\n"
            "continued */ function b() {}\n"
            "/* whole doc\n"
            " * owned by clean */\n"
            "function clean() {\n"
            "  return 1;\n"
            "}\n"
        )
        chunks = chunker.chunk_file(Path("/mod.js"), code)
        by_hierarchy = {c.metadata.heading_hierarchy: c for c in chunks}
        assert by_hierarchy[("mod", "a")].metadata.source_read_only is True
        assert by_hierarchy[("mod", "b")].metadata.source_read_only is True
        assert by_hierarchy[("mod", "clean")].metadata.source_read_only is False
        assert (
            by_hierarchy[("mod", "clean")].metadata.start_line,
            by_hierarchy[("mod", "clean")].metadata.end_line,
        ) == (3, 7)

    @needs_ts_js
    def test_large_file_with_many_multiline_doc_comments_uses_logarithmic_boundary_lookup(
        self, chunker, monkeypatch
    ):
        from memtomem.chunking import code_ast

        bisect_calls = 0
        real_left = code_ast.bisect_left
        real_right = code_ast.bisect_right

        def counting_left(a, x):
            nonlocal bisect_calls
            bisect_calls += 1
            return real_left(a, x)

        def counting_right(a, x):
            nonlocal bisect_calls
            bisect_calls += 1
            return real_right(a, x)

        monkeypatch.setattr(code_ast, "bisect_left", counting_left)
        monkeypatch.setattr(code_ast, "bisect_right", counting_right)

        documented = [
            f"/* doc {i}\n * details */\nfunction fn_{i}() {{\n  return {i};\n}}"
            for i in range(2500)
        ]
        code = (
            "function splitA() {} /* straddling\ncontinued */ function splitB() {}\n"
            + "\n".join(documented)
            + "\n"
        )
        chunks = chunker.chunk_file(Path("/large.js"), code)
        by_hierarchy = {c.metadata.heading_hierarchy: c for c in chunks}
        assert len(chunks) == 2502
        assert by_hierarchy[("large", "splitA")].metadata.source_read_only is True
        assert by_hierarchy[("large", "splitB")].metadata.source_read_only is True
        assert all(
            by_hierarchy[("large", f"fn_{i}")].metadata.source_read_only is False
            for i in range(2500)
        )
        # Exactly at most 2 binary searches per chunk (never O(C * K) = 6,250,000 checks).
        assert 0 < bisect_calls <= 2 * len(chunks)

    @needs_ts_ts
    def test_typescript_angle_bracket_assertions_and_commented_parens_classify_as_functions(
        self, chunker
    ):
        code = (
            "const f = <Handler>(() => 1);\n"
            "const g = (/* lead */ () => 2);\n"
            "const h = ((/* inner */ () => 3) as Handler)!;\n"
            "const memoized = React.memo(/* wrap */ () => 4);\n"
            "const nonCallable = <Config>({ retries: 3 });\n"
        )
        chunks = chunker.chunk_file(Path("/handlers.ts"), code)
        by_hierarchy = {c.metadata.heading_hierarchy: c.metadata.chunk_type for c in chunks}
        assert by_hierarchy[("handlers", "f")] == ChunkType.JS_FUNCTION
        assert by_hierarchy[("handlers", "g")] == ChunkType.JS_FUNCTION
        assert by_hierarchy[("handlers", "h")] == ChunkType.JS_FUNCTION
        assert by_hierarchy[("handlers", "memoized")] == ChunkType.JS_FUNCTION
        assert by_hierarchy[("handlers", "nonCallable")] == ChunkType.CODE_BLOCK

    @pytest.mark.parametrize(
        ("grammar_pkg", "filename", "code"),
        [
            (
                "tree_sitter_c",
                "/mod.c",
                (
                    "int a(void) { return 1; } /* comment\n"
                    "continued */ int b(void) { return 2; }\n"
                    "/* doc\n"
                    " * for clean */\n"
                    "int clean(void) { return 3; }\n"
                ),
            ),
            (
                "tree_sitter_rust",
                "/mod.rs",
                (
                    "fn a() -> i32 { 1 } /* comment\n"
                    "continued */ fn b() -> i32 { 2 }\n"
                    "/* doc\n"
                    " * for clean */\n"
                    "fn clean() -> i32 { 3 }\n"
                ),
            ),
        ],
    )
    def test_treesitter_multiline_comment_spanning_declarations_marks_both_read_only(
        self, grammar_pkg, filename, code
    ):
        pytest.importorskip(grammar_pkg)
        from memtomem.chunking.treesitter_code import TreeSitterCodeChunker

        chunks = TreeSitterCodeChunker().chunk_file(Path(filename), code)
        by_hierarchy = {c.metadata.heading_hierarchy: c for c in chunks}
        assert by_hierarchy[("mod", "a")].metadata.source_read_only is True
        assert by_hierarchy[("mod", "b")].metadata.source_read_only is True
        assert by_hierarchy[("mod", "clean")].metadata.source_read_only is False

    @pytest.mark.parametrize(
        ("grammar_pkg", "filename", "order1", "order2", "multi_order1", "multi_order2"),
        [
            (
                "tree_sitter_c",
                "/mod.c",
                "int x = 1; int f(void) { return 2; }\nint clean(void) { return 3; }\n",
                "int f(void) { return 2; } int x = 1;\nint clean(void) { return 3; }\n",
                "int x = 1; int f(void) {\n  return 2;\n}\nint clean(void) { return 3; }\n",
                "int f(void) {\n  return 2;\n} int x = (\n  1\n);\nint clean(void) { return 3; }\n",
            ),
            (
                "tree_sitter_rust",
                "/mod.rs",
                "const X: i32 = 1; fn f() -> i32 { 2 }\nfn clean() -> i32 { 3 }\n",
                "fn f() -> i32 { 2 } static X: i32 = 1;\nfn clean() -> i32 { 3 }\n",
                "const X: i32 = 1; fn f() -> i32 {\n  2\n}\nfn clean() -> i32 { 3 }\n",
                "fn f() -> i32 {\n  2\n} const X: (i32, i32) = (\n  1, 2\n);\nfn clean() -> i32 { 3 }\n",
            ),
        ],
    )
    def test_treesitter_top_level_non_symbol_shared_lines_mark_chunks_read_only(
        self, grammar_pkg, filename, order1, order2, multi_order1, multi_order2
    ):
        pytest.importorskip(grammar_pkg)
        from memtomem.chunking.treesitter_code import TreeSitterCodeChunker

        ts_chunker = TreeSitterCodeChunker()

        # Single-file single-line mixed declaration (no trailing symbol) must also be read-only.
        single_line = order1.splitlines()[0] + "\n"
        single_chunks = ts_chunker.chunk_file(Path(filename), single_line)
        assert single_chunks
        assert all(c.metadata.source_read_only is True for c in single_chunks)

        for sample in (order1, order2, multi_order1, multi_order2):
            chunks = ts_chunker.chunk_file(Path(filename), sample)
            clean_chunks = [c for c in chunks if c.metadata.heading_hierarchy == ("mod", "clean")]
            shared_chunks = [c for c in chunks if c.metadata.heading_hierarchy != ("mod", "clean")]
            assert len(clean_chunks) == 1
            assert clean_chunks[0].metadata.source_read_only is False
            assert shared_chunks
            assert all(c.metadata.source_read_only is True for c in shared_chunks)


# ===================================================================
# StructuredChunker
# ===================================================================


class TestStructuredChunker:
    """Tests for chunking/structured.py."""

    def test_json_top_level_keys(self):
        chunker = StructuredChunker()
        data = {"name": "Alice", "age": 30, "hobbies": ["reading", "hiking"]}
        content = json.dumps(data, indent=2)
        chunks = chunker.chunk_file(Path("/person.json"), content)
        assert len(chunks) >= 2  # at least name, age, hobbies
        all_text = " ".join(c.content for c in chunks)
        assert "Alice" in all_text

    # ``_find_key_lines`` searches every key from the first line. Searching each
    # key only after the previous one's line (to make the scan linear) broke
    # both of these, so they are pinned for the next attempt.

    def test_toml_table_is_not_traded_for_a_scoped_assignment(self):
        """``[a.b]`` makes ``a`` the first key although ``[a]`` comes last.

        Searching ``c`` after ``a``'s line would find ``c = 3`` under ``[a]``
        and drop the real ``[c]`` table from ``c``'s range.
        """
        import tomllib

        content = "[a.b]\nx = 1\n[c]\ny = 2\n[a]\nc = 3\n"
        keys = list(tomllib.loads(content))
        assert keys == ["a", "c"]
        ranges = StructuredChunker._find_key_lines(".toml", content, keys)
        assert ranges == {"c": (3, 4), "a": (5, 6)}

    def test_json_key_is_not_traded_for_a_later_nested_occurrence(self):
        """Only a key at a line start matches, so ``b`` (sharing ``a``'s line) is found nested.

        Searching ``c`` after that nested ``b`` would skip the top-level ``c``
        for the one nested in ``d``, and leave ``d``'s range empty.
        """
        content = '{\n"a": 1, "b": 2,\n"c": {\n"b": 3\n},\n"d": {\n"c": 4\n}\n}'
        keys = list(json.loads(content))
        ranges = StructuredChunker._find_key_lines(".json", content, keys)
        assert ranges["c"] == (3, 3)
        assert ranges["d"] == (6, 9)

    def test_yaml_sections(self):
        chunker = StructuredChunker()
        yaml_content = "server:\n  host: localhost\n  port: 8080\ndb:\n  name: mydb\n"
        chunks = chunker.chunk_file(Path("/config.yaml"), yaml_content)
        assert len(chunks) >= 2
        keys_in_hierarchy = set()
        for c in chunks:
            keys_in_hierarchy.update(c.metadata.heading_hierarchy)
        assert "server" in keys_in_hierarchy or "db" in keys_in_hierarchy

    def test_toml_parsing(self):
        chunker = StructuredChunker()
        toml_content = '[project]\nname = "memtomem"\nversion = "0.1.0"\n'
        chunks = chunker.chunk_file(Path("/pyproject.toml"), toml_content)
        assert len(chunks) >= 1
        assert any("memtomem" in c.content for c in chunks)

    def test_invalid_json_falls_back(self):
        chunker = StructuredChunker()
        bad = "{not valid json!!"
        chunks = chunker.chunk_file(Path("/broken.json"), bad)
        assert len(chunks) == 1
        assert chunks[0].content == bad

    def test_empty_content_returns_empty(self):
        chunker = StructuredChunker()
        assert chunker.chunk_file(Path("/empty.json"), "") == []
        assert chunker.chunk_file(Path("/empty.json"), "   ") == []

    def test_non_dict_top_level_falls_back(self):
        """A JSON array at top level should fall back to whole-file chunk."""
        chunker = StructuredChunker()
        content = json.dumps([1, 2, 3])
        chunks = chunker.chunk_file(Path("/array.json"), content)
        assert len(chunks) == 1

    def test_recursive_mode_splits_nested_dicts(self):
        chunker = StructuredChunker(mode="recursive", max_chunk_tokens=10)
        data = {
            "a": {"x": "value_x " * 20, "y": "value_y " * 20},
            "b": "short",
        }
        content = json.dumps(data, indent=2)
        chunks = chunker.chunk_file(Path("/nested.json"), content)
        # "b" is small enough for one chunk; "a" should be split into x and y
        assert len(chunks) >= 3
        hierarchies = [c.metadata.heading_hierarchy for c in chunks]
        assert any("x" in h for h in hierarchies)
        assert any("y" in h for h in hierarchies)

    def test_large_value_splitting_original_mode(self):
        chunker = StructuredChunker(mode="original", max_chunk_tokens=10)
        # Create a large section that exceeds max tokens (10 tokens * 3 chars = 30 chars)
        data = {"big": "x" * 200}
        content = json.dumps(data, indent=2)
        chunks = chunker.chunk_file(Path("/big.json"), content)
        assert len(chunks) >= 1

    def test_supported_extensions(self):
        chunker = StructuredChunker()
        exts = chunker.supported_extensions()
        assert ".json" in exts
        assert ".yaml" in exts
        assert ".yml" in exts
        assert ".toml" in exts


# ===================================================================
# ChunkerRegistry
# ===================================================================


class TestChunkerRegistry:
    """Tests for chunking/registry.py."""

    @pytest.fixture
    def registry(self):
        from memtomem.chunking.python_code import PythonChunker
        from memtomem.chunking.javascript import JavaScriptChunker
        from memtomem.chunking.markdown import MarkdownChunker

        return ChunkerRegistry(
            [
                PythonChunker(),
                JavaScriptChunker(),
                StructuredChunker(),
                MarkdownChunker(),
            ]
        )

    def test_get_python(self, registry):
        from memtomem.chunking.python_code import PythonChunker

        assert isinstance(registry.get(".py"), PythonChunker)

    def test_get_unknown_returns_none(self, registry):
        assert registry.get(".xyz") is None
        assert registry.get(".rs") is None

    def test_supported_extensions_includes_all(self, registry):
        exts = registry.supported_extensions()
        assert ".py" in exts
        assert ".js" in exts
        assert ".json" in exts
        assert ".md" in exts

    def test_chunk_file_dispatches_to_correct_chunker(self, registry):
        md_content = "# Title\n\nSome text."
        chunks = registry.chunk_file(Path("/readme.md"), md_content)
        assert len(chunks) >= 1
        assert "Title" in chunks[0].content or "Some text" in chunks[0].content

    def test_chunk_file_unknown_extension_returns_empty(self, registry):
        assert registry.chunk_file(Path("/data.csv"), "a,b,c") == []


# ===================================================================
# Indexing: hasher
# ===================================================================


class TestContentHash:
    """Tests for indexing/hasher.py."""

    def test_consistent_hash(self):
        """Same input always produces the same hash."""
        assert content_hash("hello") == content_hash("hello")

    def test_different_inputs_differ(self):
        assert content_hash("hello") != content_hash("world")

    def test_hash_is_hex_sha256(self):
        h = content_hash("test")
        assert len(h) == 64  # SHA-256 hex digest is 64 chars
        assert all(c in "0123456789abcdef" for c in h)

    def test_file_hash(self, tmp_path):
        p = tmp_path / "sample.txt"
        p.write_text("hello world", encoding="utf-8")
        h = file_hash(str(p))
        assert len(h) == 64


# ===================================================================
# Indexing: differ
# ===================================================================


class TestComputeDiff:
    """Tests for indexing/differ.py."""

    def _make_indexed_chunk(self, content: str, chunk_id: str | None = None) -> Chunk:
        """Create a chunk with a predictable content_hash."""
        c = make_chunk(content=content)
        if chunk_id is not None:
            from uuid import UUID

            c.id = UUID(chunk_id)
        return c

    def test_all_new_chunks(self):
        """No existing hashes means everything is new."""
        c1 = make_chunk("new content 1")
        c2 = make_chunk("new content 2")
        diff = compute_diff({}, [c1, c2])
        assert len(diff.to_upsert) == 2
        assert len(diff.to_delete) == 0
        assert len(diff.unchanged) == 0

    def test_all_unchanged(self):
        """When all hashes match, nothing to upsert or delete."""
        c1 = make_chunk("same content")
        existing = {str(c1.id): c1.content_hash}
        # Re-create chunk with same content_hash but new id
        c1_new = Chunk(
            content="same content",
            metadata=ChunkMetadata(source_file=Path("/tmp/test.md")),
            content_hash=c1.content_hash,
        )
        diff = compute_diff(existing, [c1_new])
        assert len(diff.unchanged) == 1
        assert len(diff.to_upsert) == 0
        # The unchanged chunk should have the existing ID reused
        assert diff.unchanged[0].id == c1.id

    def test_deleted_chunks_detected(self):
        """Existing chunks not in new set should be marked for deletion."""
        old_id = str(uuid4())
        existing = {old_id: "old_hash_abc"}
        diff = compute_diff(existing, [])
        assert len(diff.to_delete) == 1
        assert str(diff.to_delete[0]) == old_id

    def test_mixed_upsert_delete_unchanged(self):
        """A realistic scenario with some new, some deleted, some unchanged."""
        # Existing: chunk A (hash_a) and chunk B (hash_b)
        id_a = str(uuid4())
        id_b = str(uuid4())
        existing = {id_a: "hash_a", id_b: "hash_b"}

        # New chunks: chunk with hash_a (unchanged) and chunk C (new)
        chunk_same = Chunk(
            content="content_a",
            metadata=ChunkMetadata(source_file=Path("/tmp/test.md")),
            content_hash="hash_a",
        )
        chunk_new = make_chunk("brand new content")

        diff = compute_diff(existing, [chunk_same, chunk_new])
        assert len(diff.unchanged) == 1
        assert len(diff.to_upsert) == 1
        assert len(diff.to_delete) == 1  # hash_b is gone
        # Unchanged chunk gets the old ID
        from uuid import UUID

        assert diff.unchanged[0].id == UUID(id_a)
        # Deleted is chunk B
        assert str(diff.to_delete[0]) == id_b

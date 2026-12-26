//! Splits each pinned grammar into code and tables.
//!
//! A generated `parser.c` is mostly six constant arrays. This script reads those arrays from the
//! grammar crate, which it links, packs them into one compressed file, and compiles a copy of the
//! crate's `parser.c` from which the arrays are cut and whose entry point takes their addresses.
//! Any `parser.c` that does not have the expected shape stops the build.

use std::error::Error;
use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::process::Command;
use tree_sitter_language::LanguageFn;

type Res<T> = Result<T, Box<dyn Error>>;

struct Grammar {
    /// The C symbol is `tree_sitter_<name>`.
    name: &'static str,
    package: &'static str,
    /// The directory of `parser.c` in the package.
    dir: &'static str,
    language: LanguageFn,
}

const fn grammar(
    name: &'static str,
    package: &'static str,
    dir: &'static str,
    language: LanguageFn,
) -> Grammar {
    Grammar {
        name,
        package,
        dir,
        language,
    }
}

const GRAMMARS: [Grammar; 14] = [
    grammar(
        "bash",
        "tree-sitter-bash",
        "src",
        tree_sitter_bash::LANGUAGE,
    ),
    grammar("c", "tree-sitter-c", "src", tree_sitter_c::LANGUAGE),
    grammar(
        "c_sharp",
        "tree-sitter-c-sharp",
        "src",
        tree_sitter_c_sharp::LANGUAGE,
    ),
    grammar("cpp", "tree-sitter-cpp", "src", tree_sitter_cpp::LANGUAGE),
    grammar("go", "tree-sitter-go", "src", tree_sitter_go::LANGUAGE),
    grammar(
        "java",
        "tree-sitter-java",
        "src",
        tree_sitter_java::LANGUAGE,
    ),
    grammar(
        "javascript",
        "tree-sitter-javascript",
        "src",
        tree_sitter_javascript::LANGUAGE,
    ),
    grammar(
        "kotlin",
        "tree-sitter-kotlin-ng",
        "src",
        tree_sitter_kotlin_ng::LANGUAGE,
    ),
    grammar(
        "python",
        "tree-sitter-python",
        "src",
        tree_sitter_python::LANGUAGE,
    ),
    grammar(
        "ruby",
        "tree-sitter-ruby",
        "src",
        tree_sitter_ruby::LANGUAGE,
    ),
    grammar(
        "rust",
        "tree-sitter-rust",
        "src",
        tree_sitter_rust::LANGUAGE,
    ),
    grammar(
        "swift",
        "tree-sitter-swift",
        "src",
        tree_sitter_swift::LANGUAGE,
    ),
    grammar(
        "typescript",
        "tree-sitter-typescript",
        "typescript/src",
        tree_sitter_typescript::LANGUAGE_TYPESCRIPT,
    ),
    grammar(
        "tsx",
        "tree-sitter-typescript",
        "tsx/src",
        tree_sitter_typescript::LANGUAGE_TSX,
    ),
];

/// The C array and the `TSLanguage` field that points at it, in the order they are packed.
const TABLES: [(&str, &str); 6] = [
    ("ts_parse_table", "parse_table"),
    ("ts_small_parse_table", "small_parse_table"),
    ("ts_small_parse_table_map", "small_parse_table_map"),
    ("ts_parse_actions", "parse_actions"),
    ("ts_lex_modes", "lex_modes"),
    ("ts_primary_state_ids", "primary_state_ids"),
];

const SCANNER_FUNCTIONS: [&str; 6] = [
    "create",
    "destroy",
    "scan",
    "serialize",
    "deserialize",
    "reset",
];

/// Constants some scanners do not make static.
const SCANNER_GLOBALS: [&str; 9] = [
    "OPERATORS",
    "OP_ILLEGAL_TERMINATORS",
    "OP_SYMBOLS",
    "OP_SYMBOL_SUPPRESSOR",
    "RESERVED_OPS",
    "NON_CONSUMING_CROSS_SEMI_CHARS",
    "DIRECTIVES",
    "DIRECTIVE_SYMBOLS",
    "NON_IDENTIFIER_CHARS",
];

/// `TSLanguage` of ABI 14 and 15, as far as the last table.
#[repr(C)]
struct Header {
    abi: u32,
    symbols: u32,
    aliases: u32,
    tokens: u32,
    external_tokens: u32,
    states: u32,
    large_states: u32,
    productions: u32,
    fields: u32,
    max_alias: u16,
    parse_table: *const u16,
    small_parse_table: *const u16,
    small_parse_table_map: *const u32,
    parse_actions: *const [u8; 8],
    names_and_maps: [*const (); 8],
    lex_modes: *const u8,
    lex: [*const (); 3],
    external_scanner: [*const (); 7],
    primary_state_ids: *const u16,
}

/// The bytes of the six tables, each padded to a multiple of 8.
///
/// Their lengths are not in `TSLanguage`. The two that follow from the content end where the
/// last state's groups end, and after the last action list a state refers to: nothing past them
/// can be read by a parser.
fn tables(language: LanguageFn) -> Res<[Vec<u8>; 6]> {
    // SAFETY: a grammar crate returns its own static `TSLanguage`, whose layout is checked by
    // the ABI number below before anything past that number is read.
    unsafe {
        let p = language.into_raw()();
        let abi = *p.cast::<u32>();
        if abi != 14 && abi != 15 {
            return Err(format!("grammar ABI {abi}").into());
        }
        let h = &*p.cast::<Header>();
        let symbols = h.symbols as usize;
        let (states, large) = (h.states as usize, h.large_states as usize);
        let at = |table: *const u16, i: usize| *table.add(i) as usize;

        let mut last_action = 0;
        for state in 0..large {
            for symbol in 0..h.tokens as usize {
                last_action = last_action.max(at(h.parse_table, state * symbols + symbol));
            }
        }
        let mut small_end = 0;
        for state in 0..states - large {
            let mut i = *h.small_parse_table_map.add(state) as usize;
            let groups = at(h.small_parse_table, i);
            i += 1;
            for _ in 0..groups {
                let value = at(h.small_parse_table, i);
                let count = at(h.small_parse_table, i + 1);
                i += 2;
                if (i..i + count).any(|n| at(h.small_parse_table, n) < h.tokens as usize) {
                    last_action = last_action.max(value);
                }
                i += count;
            }
            small_end = small_end.max(i);
        }
        let actions = last_action + 1 + (*h.parse_actions.add(last_action))[0] as usize;
        let mode = if abi == 14 { 4 } else { 6 };

        let copy = |from: *const u8, bytes: usize| {
            let mut v = if bytes == 0 {
                Vec::new()
            } else {
                std::slice::from_raw_parts(from, bytes).to_vec()
            };
            v.resize(bytes.next_multiple_of(8), 0);
            v
        };
        Ok([
            copy(h.parse_table.cast(), large * symbols * 2),
            copy(h.small_parse_table.cast(), small_end * 2),
            copy(h.small_parse_table_map.cast(), (states - large) * 4),
            copy(h.parse_actions.cast(), actions * 8),
            copy(h.lex_modes, states * mode),
            copy(h.primary_state_ids.cast(), states * 2),
        ])
    }
}

fn cut(text: &mut String, from: &str, to: &str, with: &str) -> Res<()> {
    let start = text.find(from).ok_or_else(|| format!("no {from:?}"))?;
    if text[start + from.len()..].contains(from) {
        return Err(format!("more than one {from:?}").into());
    }
    let end = text[start..].find(to).ok_or_else(|| format!("no {to:?}"))? + start + to.len();
    text.replace_range(start..end, with);
    Ok(())
}

/// `parser.c` without the tables. The entry point becomes
/// `const TSLanguage *tree_sitter_<name>(const void *const *tables)`.
fn without_tables(source: &str, name: &str) -> Res<String> {
    let mut s = source.replace("\r\n", "\n");
    let mut fill = String::new();
    for (i, (array, field)) in TABLES.iter().enumerate() {
        let definition = s
            .lines()
            .find(|l| l.starts_with("static const ") && l.contains(&format!(" {array}[")))
            .map(|l| format!("\n{l}\n"));
        // A grammar whose states are all large has no small table.
        let Some(definition) = definition else {
            if i == 1 || i == 2 {
                continue;
            }
            return Err(format!("no {array}").into());
        };
        cut(&mut s, &definition, "\n};\n", "\n")?;
        cut(&mut s, &format!("    .{field} = "), "\n", "")?;
        writeln!(fill, "  language.{field} = tables[{i}];")?;
    }
    cut(
        &mut s,
        &format!("const TSLanguage *tree_sitter_{name}(void) {{"),
        "{",
        &format!("const TSLanguage *tree_sitter_{name}(const void *const *tables) {{"),
    )?;
    cut(
        &mut s,
        "  static const TSLanguage language = {",
        "{",
        "  static TSLanguage language = {",
    )?;
    cut(
        &mut s,
        "  return &language;",
        ";",
        &format!("{fill}  return &language;"),
    )?;
    Ok(s)
}

/// Where Cargo keeps the sources of each package.
fn package_dirs() -> Res<Vec<(String, PathBuf)>> {
    let run = |offline: bool| {
        let mut c = Command::new(std::env::var_os("CARGO").unwrap_or_else(|| "cargo".into()));
        c.args(["metadata", "--format-version", "1", "--locked"]);
        c.args([
            "--filter-platform",
            &std::env::var("TARGET").unwrap_or_default(),
        ]);
        if offline {
            c.arg("--offline");
        }
        c.output()
    };
    let mut out = run(true)?;
    if !out.status.success() {
        // Another package of the workspace may not be downloaded yet.
        out = run(false)?;
    }
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into());
    }
    let all: serde_json::Value = serde_json::from_slice(&out.stdout)?;
    let packages = all["packages"].as_array().ok_or("no packages")?;
    Ok(packages
        .iter()
        .filter_map(|p| {
            let dir = Path::new(p["manifest_path"].as_str()?).parent()?;
            Some((p["name"].as_str()?.to_string(), dir.to_path_buf()))
        })
        .collect())
}

fn main() -> Res<()> {
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_ENDIAN")? != "little" || cfg!(target_endian = "big") {
        return Err("the tables are packed in little-endian order".into());
    }
    let out = PathBuf::from(std::env::var("OUT_DIR")?);
    let dirs = package_dirs()?;
    let mut list = String::new();
    for g in &GRAMMARS {
        let name = g.name;
        let wrong = |e: Box<dyn Error>| format!("{}: {e}", g.package);
        let found: Vec<_> = dirs.iter().filter(|d| d.0 == g.package).collect();
        let [(_, dir)] = found[..] else {
            return Err(format!("{}: {} versions", g.package, found.len()).into());
        };
        let src = dir.join(g.dir);

        let tables = tables(g.language).map_err(wrong)?;
        let packed = tables.concat();
        let mut zstd = zstd::bulk::Compressor::new(19)?;
        // Unpacking holds a window of this size next to the tables.
        zstd.set_parameter(zstd::zstd_safe::CParameter::WindowLog(20))?;
        let blob = zstd.compress(&packed)?;
        let mut again = Vec::new();
        std::io::Read::read_to_end(
            &mut ruzstd::decoding::StreamingDecoder::new(&blob[..])?,
            &mut again,
        )?;
        if again != packed {
            return Err(format!("{}: tables do not unpack", g.package).into());
        }
        std::fs::write(out.join(format!("{name}.zst")), &blob)?;

        let source = std::fs::read_to_string(src.join("parser.c"))?;
        let parser = out.join(format!("{name}.c"));
        std::fs::write(&parser, without_tables(&source, name).map_err(wrong)?)?;

        let mut build = cc::Build::new();
        // For size: the lexers are switches over characters, a megabyte and a half of them.
        build.opt_level_str("s");
        build.std("c11").include(&src).warnings(false).file(&parser);
        if std::env::var("CARGO_CFG_TARGET_ENV")? == "msvc" {
            build.flag("-utf-8");
        }
        let scanner = src.join("scanner.c");
        if scanner.exists() {
            build.file(scanner);
        }
        if std::env::var("CARGO_CFG_TARGET_ENV")? == "musl" {
            for class in ["alpha", "alnum", "space", "upper", "lower"] {
                let ask = format!("isw{class}");
                build.define(&ask, format!("mm_{ask}").as_str());
            }
        }
        // Names of their own, so that a program may also link the grammar crate.
        let entry = format!("tree_sitter_{name}");
        build.define(&entry, format!("mm_{entry}").as_str());
        for f in SCANNER_FUNCTIONS {
            let f = format!("{entry}_external_scanner_{f}");
            build.define(&f, format!("mm_{f}").as_str());
        }
        for global in SCANNER_GLOBALS {
            build.define(global, format!("mm_{name}_{global}").as_str());
        }
        build.compile(&format!("mm_grammar_{name}"));

        let sizes: Vec<usize> = tables.iter().map(Vec::len).collect();
        writeln!(
            list,
            "grammar!({name}, {}, mm_{entry}, {sizes:?}, \"/{name}.zst\");",
            name.to_uppercase()
        )?;
    }
    std::fs::write(out.join("grammars.rs"), list)?;
    Ok(())
}

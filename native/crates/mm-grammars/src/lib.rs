//! The tree-sitter grammars, with their tables compressed.
//!
//! Tables are nine tenths of a grammar and shrink about twentyfold. A language's tables are
//! unpacked into memory the first time it is asked for, and stay there.

#[cfg(any(test, target_env = "musl"))]
pub mod ctype;

use std::ffi::c_void;
use std::sync::OnceLock;
use tree_sitter::Language;

const TABLES: usize = 6;

pub struct Grammar {
    name: &'static str,
    blob: &'static [u8],
    /// Bytes of each table in the unpacked blob, multiples of 8.
    sizes: [usize; TABLES],
    entry: unsafe extern "C" fn(*const *const c_void) -> *const (),
    language: OnceLock<Language>,
}

macro_rules! grammar {
    ($name:ident, $upper:ident, $entry:ident, $sizes:expr, $file:literal) => {
        unsafe extern "C" {
            fn $entry(tables: *const *const c_void) -> *const ();
        }
        pub static $upper: Grammar = Grammar {
            name: stringify!($name),
            blob: include_bytes!(concat!(env!("OUT_DIR"), $file)),
            sizes: $sizes,
            entry: $entry,
            language: OnceLock::new(),
        };
    };
}

include!(concat!(env!("OUT_DIR"), "/grammars.rs"));

pub static ALL: [&Grammar; 14] = [
    &BASH,
    &C,
    &C_SHARP,
    &CPP,
    &GO,
    &JAVA,
    &JAVASCRIPT,
    &KOTLIN,
    &PYTHON,
    &RUBY,
    &RUST,
    &SWIFT,
    &TSX,
    &TYPESCRIPT,
];

impl Grammar {
    pub fn name(&self) -> &'static str {
        self.name
    }

    /// Bytes the unpacked tables take.
    pub fn table_bytes(&self) -> usize {
        self.sizes.iter().sum()
    }

    pub fn language(&'static self) -> Language {
        self.language.get_or_init(|| self.unpack()).clone()
    }

    fn unpack(&self) -> Language {
        // `u64`, because the tables hold numbers of up to 4 bytes and actions are 8.
        let words = vec![0u64; self.table_bytes() / 8].leak();
        let base = words.as_mut_ptr().cast::<u8>();
        // SAFETY: the bytes of `words`, which nothing else refers to.
        let bytes = unsafe { std::slice::from_raw_parts_mut(base, self.table_bytes()) };
        // The build script unpacked this same blob and compared it.
        ruzstd::decoding::StreamingDecoder::new(self.blob)
            .map_err(|e| e.to_string())
            .and_then(|mut d| std::io::Read::read_exact(&mut d, bytes).map_err(|e| e.to_string()))
            .unwrap_or_else(|e| {
                panic!("the {} tables of this program are damaged: {e}", self.name)
            });
        let mut tables = [std::ptr::null(); TABLES];
        let mut at = 0;
        for (table, size) in tables.iter_mut().zip(self.sizes) {
            if size > 0 {
                *table = bytes[at..].as_ptr().cast::<c_void>();
            }
            at += size;
        }
        // SAFETY: the entry point stores six pointers in its static `TSLanguage` and returns it.
        // `OnceLock` runs it once, and the tables are leaked, so they live as long as it does.
        unsafe { Language::from_raw((self.entry)(tables.as_ptr()).cast()) }
    }
}

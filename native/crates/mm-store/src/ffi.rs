//! The C shim (`csrc/mm_shim.c`), behind safe signatures.

use std::ffi::{CStr, c_char, c_int};

use rusqlite::Connection;
use rusqlite::ffi::sqlite3;

unsafe extern "C" {
    fn mm_vec_register(db: *mut sqlite3) -> c_int;
    fn mm_vec_build() -> *const c_char;
    fn mm_l2_chunk(base: *const f32, q: *const f32, dim: usize, n: c_int, out: *mut f32);
    #[cfg(test)]
    fn mm_l2_scalar(a: *const f32, b: *const f32, dim: usize) -> f32;
    fn mm_fts_register(db: *mut sqlite3) -> c_int;
    fn mm_fts_tokens(
        db: *mut sqlite3,
        text: *const c_char,
        n: c_int,
        first: *mut c_char,
        cap: c_int,
        len: *mut c_int,
    ) -> c_int;
    #[cfg(unix)]
    fn mm_map_vfs() -> *const c_char;
    fn mm_bm25_idf(n_row: i64, n_hit: i64) -> f64;
    fn mm_bm25_rank(n: c_int, idf: *const f64, freq: *const f64, d: f64, avgdl: f64) -> f64;
}

fn check(rc: c_int) -> rusqlite::Result<()> {
    if rc == rusqlite::ffi::SQLITE_OK {
        Ok(())
    } else {
        Err(rusqlite::Error::SqliteFailure(
            rusqlite::ffi::Error::new(rc),
            None,
        ))
    }
}

/// The name of the VFS that keeps a database mapped, where there is one.
pub fn map_vfs() -> Option<&'static CStr> {
    #[cfg(unix)]
    {
        // SAFETY: a static NUL-terminated string, or null.
        let name = unsafe { mm_map_vfs() };
        // SAFETY: as above.
        (!name.is_null()).then(|| unsafe { CStr::from_ptr(name) })
    }
    #[cfg(not(unix))]
    None
}

/// Registers sqlite-vec on this connection.
pub fn register_vec(db: &Connection) -> rusqlite::Result<()> {
    // SAFETY: the handle is open for the duration of the call.
    check(unsafe { mm_vec_register(db.handle()) })
}

/// Registers `mm_hits` and `mm_bm25` on this connection.
pub fn register_fts(db: &Connection) -> rusqlite::Result<()> {
    // SAFETY: as above.
    check(unsafe { mm_fts_register(db.handle()) })
}

pub fn vec_build() -> String {
    // SAFETY: a static NUL-terminated string.
    unsafe { CStr::from_ptr(mm_vec_build()) }
        .to_string_lossy()
        .into_owned()
}

/// Distances of the first `out.len()` rows of a vec0 vector chunk to `query`.
pub fn l2_chunk(base: &[f32], query: &[f32], out: &mut [f32]) {
    assert!(base.len() >= query.len() * out.len());
    // SAFETY: the assertion covers every row read, and `out` holds one value per row.
    unsafe {
        mm_l2_chunk(
            base.as_ptr(),
            query.as_ptr(),
            query.len(),
            out.len() as c_int,
            out.as_mut_ptr(),
        );
    }
}

/// How many tokens unicode61 makes of `text`, and the first; `None` when it could not be asked.
pub fn tokens(db: &Connection, text: &str) -> Option<(usize, Vec<u8>)> {
    // Folding a character can lengthen it, by less than this.
    let mut first = vec![0_u8; text.len() * 3 + 16];
    let (n, cap) = (
        c_int::try_from(text.len()).ok()?,
        c_int::try_from(first.len()).ok()?,
    );
    let mut len = 0;
    // SAFETY: both buffers outlive the call and their lengths are passed.
    let count = unsafe {
        mm_fts_tokens(
            db.handle(),
            text.as_ptr().cast(),
            n,
            first.as_mut_ptr().cast(),
            cap,
            &mut len,
        )
    };
    first.truncate(usize::try_from(len).ok()?);
    Some((usize::try_from(count).ok()?, first))
}

pub fn bm25_idf(rows: i64, hits: i64) -> f64 {
    // SAFETY: a pure function.
    unsafe { mm_bm25_idf(rows, hits) }
}

pub fn bm25_rank(idf: &[f64], freq: &[f64], tokens: f64, avgdl: f64) -> f64 {
    assert_eq!(idf.len(), freq.len());
    // SAFETY: both slices hold `idf.len()` values.
    unsafe {
        mm_bm25_rank(
            idf.len() as c_int,
            idf.as_ptr(),
            freq.as_ptr(),
            tokens,
            avgdl,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The build this platform's Python wheel was made with; a mismatch rounds differently.
    #[test]
    fn simd_flags_are_the_reference_wheels() {
        let flags = vec_build();
        let want = match (cfg!(target_os = "macos"), cfg!(target_arch = "aarch64")) {
            (true, true) => "neon",
            (true, false) => "avx",
            _ => "",
        };
        let line = flags
            .lines()
            .find(|l| l.starts_with("Build flags:"))
            .unwrap_or_default();
        assert_eq!(line["Build flags:".len()..].trim(), want);
    }

    #[test]
    fn lanes_agree_with_the_scalar_distance() {
        if vec_build().contains("neon") || vec_build().contains("avx") {
            return;
        }
        let dim = 387;
        let value = |i: usize| ((i * 7919 % 10_007) as f32 - 5000.0) / 313.0;
        let base: Vec<f32> = (0..dim * 19).map(value).collect();
        let query: Vec<f32> = (0..dim).map(|i| value(i * 31 + 5)).collect();
        let mut out = vec![0.0; 19];
        l2_chunk(&base, &query, &mut out);
        for (row, got) in out.iter().enumerate() {
            // SAFETY: both vectors hold `dim` values.
            let want = unsafe { mm_l2_scalar(base[row * dim..].as_ptr(), query.as_ptr(), dim) };
            assert_eq!(got.to_bits(), want.to_bits());
        }
    }
}

//! Reading a memtomem store, and the writes a search causes. See ../../../DESIGN.md.
//!
//! The plain SQL of each search is kept beside its parallel form ([`Scan::Sql`]): it is what a
//! store of an unexpected shape falls back to, and what tests compare the fast form with.

// This lint overflows the stack of clippy 0.1.100 on rusqlite's `Params` bounds.
#![allow(clippy::needless_borrows_for_generic_args)]

pub mod actions;
mod bm25;
#[cfg(test)]
mod boundary_tests;
mod dense;
mod desk;
#[cfg(all(test, unix))]
mod desk_tests;
mod error;
mod ffi;
mod fts_index;
mod identity;
mod ledger;
mod listed;
mod open;
mod read;
mod rekey;
mod restamp;
mod row;
mod schema;
pub mod sessions;
mod snapshot;
pub mod sql;
mod upgrade;
pub mod write;
mod writes;

pub use desk::{Desk, Messenger};
pub use error::{StoreError, StoreResult};
pub use identity::{Mismatch, model_mismatch_for_stamp};
pub use ledger::Claim;
pub use listed::{SourceFileRow, StoreReport};
pub use open::{Scan, Store, StoreConfig};
pub use read::{ContextWindowRows, KnnRequest};
pub use restamp::change_empty_identity;
pub use row::uuid_str;
pub use rusqlite;
pub use sql::Filters;
pub use writes::Observation;

/// `VEC_MAX_KNN_K`: sqlite-vec refuses a larger K.
pub const VEC_MAX_KNN_K: usize = 4096;

/// The flags sqlite-vec was compiled with, as `vec_debug()` prints them.
pub fn vec_build_flags() -> String {
    ffi::vec_build()
}

#[cfg(all(test, target_os = "linux"))]
mod libm_tests {
    /// Values that musl alone rounds to a neighbour. A score of the Python program holds them.
    #[test]
    fn exp_and_log1p_are_those_of_glibc() {
        #[cfg(target_arch = "x86_64")]
        if !(std::is_x86_feature_detected!("fma") && std::is_x86_feature_detected!("avx2")) {
            return; // glibc too answers differently here.
        }
        let x = std::hint::black_box;
        assert_eq!(
            x(-13.173085636717103_f64).exp().to_bits(),
            0x3ebf_e519_5deb_f001
        );
        assert_eq!(
            x(-13.498454145342258_f64).exp().to_bits(),
            0x3eb7_0955_751f_ccaf
        );
        assert_eq!(
            x(-5.569883159022126_f64).exp().to_bits(),
            0x3f6f_3817_250f_ffad
        );
        assert_eq!(x(175.0_f64).ln_1p().to_bits(), 0x4014_ae93_5b3c_b89d);
        assert_eq!(x(1523.0_f64).ln_1p().to_bits(), 0x401d_50fd_f2c9_fd80);
    }
}

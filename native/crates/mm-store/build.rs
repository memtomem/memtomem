//! Compiles sqlite-vec 0.1.9 with the flags of the wheel the Python package uses on each target:
//! NEON on Apple silicon, AVX on Intel Macs, plain C elsewhere. The three round differently.

fn main() {
    let var = |name: &str| std::env::var(name).unwrap_or_default();
    let (os, arch) = (var("CARGO_CFG_TARGET_OS"), var("CARGO_CFG_TARGET_ARCH"));
    let mut cc = cc::Build::new();
    cc.file("csrc/mm_shim.c")
        .include("csrc")
        .include(var("DEP_SQLITE3_INCLUDE"))
        .define("SQLITE_CORE", None)
        .define("SQLITE_VEC_STATIC", None)
        .opt_level(3)
        .warnings(false)
        .flag_if_supported("-ffp-contract=off");
    match (os.as_str(), arch.as_str()) {
        ("macos", "aarch64") => {
            cc.define("SQLITE_VEC_ENABLE_NEON", None);
        }
        ("macos", "x86_64") => {
            cc.define("SQLITE_VEC_ENABLE_AVX", None).flag("-mavx");
        }
        _ => {}
    }
    if var("CARGO_CFG_TARGET_FAMILY") == "unix" {
        cc.file("csrc/mm_map_vfs.c");
    }
    if var("CARGO_CFG_TARGET_ENV") == "musl" {
        // The BSD names it uses are not in musl's stdint.h.
        for bits in ["8", "16", "64"] {
            cc.define(&format!("u_int{bits}_t"), format!("uint{bits}_t").as_str());
        }
        let math = |name: &str, flags: &[&str]| {
            let mut cc = cc::Build::new();
            cc.file("csrc/glibc_math.c")
                .opt_level(2)
                .flag("-fno-builtin");
            for flag in flags {
                cc.flag(flag);
            }
            cc.compile(name);
        };
        math("mm_glibc_math", &[]);
        if arch == "x86_64" {
            math("mm_glibc_math_fma", &["-DMM_FMA", "-mfma", "-mavx2"]);
        }
    }
    cc.compile("mm_shim");
    println!("cargo:rerun-if-changed=csrc");
    println!("cargo:rerun-if-changed=build.rs");
}

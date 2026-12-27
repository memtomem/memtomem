//! Links the ONNX Runtime built by `native/tools/build-onnxruntime.sh`.
//!
//! `MM_ORT_DIR`, else `native/third_party/onnxruntime/<target>`, holds `lib/` and `include/`.
//! Without it the crate still builds, local models report that they are not built in, and
//! `MM_REQUIRE_ORT=1` (set by the release build) turns that into an error.

use std::{env, path::PathBuf};

fn main() {
    println!("cargo::rustc-check-cfg=cfg(mm_ort)");
    println!("cargo::rerun-if-env-changed=MM_ORT_DIR");
    println!("cargo::rerun-if-env-changed=MM_REQUIRE_ORT");
    println!("cargo::rerun-if-changed=src/ort/shim.c");
    println!("cargo::rerun-if-changed=src/ort/apple_log_sink.cc");
    let var = |name: &str| env::var(name).unwrap_or_default();
    let target = var("TARGET");
    let dir = env::var_os("MM_ORT_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(var("CARGO_MANIFEST_DIR"))
                .join("../../third_party/onnxruntime")
                .join(&target)
        });
    let msvc = var("CARGO_CFG_TARGET_ENV") == "msvc";
    let archive = dir.join("lib").join(if msvc {
        "onnxruntime_mm.lib"
    } else {
        "libonnxruntime_mm.a"
    });
    println!("cargo::rerun-if-changed={}", archive.display());
    if !archive.is_file() {
        assert!(
            var("MM_REQUIRE_ORT") != "1",
            "no ONNX Runtime at {}: run native/tools/build-onnxruntime.sh",
            archive.display()
        );
        println!(
            "cargo::warning=no ONNX Runtime at {}; local models are left out",
            archive.display()
        );
        return;
    }
    println!("cargo::rustc-cfg=mm_ort");
    cc::Build::new()
        .file("src/ort/shim.c")
        .include(dir.join("include"))
        .define("ORT_API_MANUAL_INIT", None)
        .compile("mm_ort_shim");
    if var("CARGO_CFG_TARGET_OS") == "macos" {
        cc::Build::new()
            .cpp(true)
            .std("c++17")
            .file("src/ort/apple_log_sink.cc")
            .compile("mm_ort_log_sink");
    }
    println!(
        "cargo::rustc-link-search=native={}",
        dir.join("lib").display()
    );
    println!("cargo::rustc-link-lib=static=onnxruntime_mm");
    match var("CARGO_CFG_TARGET_OS").as_str() {
        "macos" => {
            println!("cargo::rustc-link-lib=c++");
        }
        "linux" => {
            // A static libstdc++ keeps the program free of the host's C++ runtime.
            let mut libraries = vec!["stdc++"];
            if var("CARGO_CFG_TARGET_ENV") == "musl" {
                // ONNX Runtime asks GCC's runtime for the features of an x86 processor, and rustc
                // links only the unwinder of it.
                libraries.push("gcc");
            }
            for library in libraries {
                println!("cargo::rustc-link-lib=static:-bundle={library}");
                let found =
                    std::process::Command::new(cc::Build::new().cpp(true).get_compiler().path())
                        .arg(format!("-print-file-name=lib{library}.a"))
                        .output();
                if let Ok(out) = found {
                    let path = PathBuf::from(String::from_utf8_lossy(&out.stdout).trim());
                    if let Some(parent) = path.parent() {
                        println!("cargo::rustc-link-search=native={}", parent.display());
                    }
                }
            }
        }
        "windows" => {
            for lib in ["advapi32", "dbghelp", "shlwapi"] {
                println!("cargo::rustc-link-lib={lib}");
            }
        }
        _ => {}
    }
}

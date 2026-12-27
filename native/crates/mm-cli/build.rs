//! Starting the Apple frameworks takes as long as a small search, and only a TLS connection calls
//! them. Marked so, each is started by its first call; before macOS 15 the mark does nothing.

fn main() {
    println!("cargo::rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").is_ok_and(|os| os == "macos") {
        for framework in ["CoreFoundation", "Security"] {
            println!("cargo::rustc-link-arg-bins=-Wl,-delay_framework,{framework}");
        }
    }
}

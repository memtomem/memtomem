//! A machine with this program alone, where each of its names is a copy, as on Windows.

use std::path::{Path, PathBuf};
use std::process::Command;

fn machine(name: &str, receipt: bool) -> (PathBuf, PathBuf) {
    let root = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("own-copies-{name}"));
    let _ = std::fs::remove_dir_all(&root);
    let bin = root.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    // Windows looks for this folder below the profile.
    std::fs::create_dir_all(root.join("home/AppData/Local/Temp")).unwrap();
    let ending = std::env::consts::EXE_SUFFIX;
    let names = ["mm", "memtomem", "memtomem-server"].map(|name| format!("{name}{ending}"));
    for name in &names {
        std::fs::copy(env!("CARGO_BIN_EXE_mm"), bin.join(name)).unwrap();
    }
    if receipt {
        // The second name is left from another version.
        let old = bin.join(&names[1]);
        let mut bytes = std::fs::read(&old).unwrap();
        bytes.push(0);
        std::fs::write(&old, bytes).unwrap();
        std::fs::write(bin.join("install-receipt.txt"), names.join("\r\n")).unwrap();
    }
    (root, bin)
}

fn run(root: &Path, bin: &Path, args: &[&str]) -> (Option<i32>, String) {
    let mut mm = Command::new(bin.join(format!("mm{}", std::env::consts::EXE_SUFFIX)));
    for (name, _) in std::env::vars_os() {
        let name = name.to_string_lossy().into_owned();
        if ["MEMTOMEM_", "UV_", "PIPX_", "XDG_"]
            .iter()
            .any(|start| name.starts_with(start))
        {
            mm.env_remove(name);
        }
    }
    let home = root.join("home");
    let output = mm
        .args(args)
        .current_dir(&home)
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .env("APPDATA", home.join("AppData/Roaming"))
        .env("LOCALAPPDATA", home.join("AppData/Local"))
        .env("PATH", bin)
        .output()
        .unwrap();
    let said = [output.stdout, output.stderr].concat();
    (
        output.status.code(),
        String::from_utf8_lossy(&said).into_owned(),
    )
}

#[test]
fn a_second_name_of_this_program_is_not_the_python_one() {
    for receipt in [false, true] {
        let (root, bin) = machine(if receipt { "receipt" } else { "bytes" }, receipt);
        let (code, said) = run(&root, &bin, &["warmup"]);
        assert_eq!(code, Some(1), "{said}");
        assert!(said.contains("no Python memtomem was found"), "{said}");
        let (code, said) = run(&root, &bin, &["setup", "--preset", "minimal"]);
        assert!(!said.contains("Python memtomem: found"), "{code:?} {said}");
        assert!(said.contains("Store: "), "{code:?} {said}");
        std::fs::remove_dir_all(&root).unwrap();
    }
}

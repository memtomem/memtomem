//! Runs the Python source this crate ports, for tests that compare with it.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("repository root")
}

/// The interpreter: `MEMTOMEM_REFERENCE_PYTHON`, or the `.venv` of this checkout or of the main
/// checkout this one is a worktree of.
fn interpreter() -> Option<PathBuf> {
    if let Some(python) = std::env::var_os("MEMTOMEM_REFERENCE_PYTHON") {
        return Some(python.into());
    }
    let python = |root: &Path| {
        let bin = if cfg!(windows) {
            ".venv/Scripts/python.exe"
        } else {
            ".venv/bin/python"
        };
        Some(root.join(bin)).filter(|python| python.exists())
    };
    let common = || {
        let git = Command::new("git")
            .args(["rev-parse", "--path-format=absolute", "--git-common-dir"])
            .current_dir(repo())
            .output()
            .ok()?;
        python(Path::new(String::from_utf8(git.stdout).ok()?.trim()).parent()?)
    };
    python(&repo()).or_else(common)
}

/// What `tests/reference/<script>` prints, or `None` when no reference interpreter is here. The
/// skip is written past libtest's capture, so a run without Python cannot look like a full one.
pub fn reference(script: &str, args: &[&str]) -> Option<String> {
    let Some(python) = interpreter() else {
        assert!(
            std::env::var_os("MEMTOMEM_REQUIRE_REFERENCE").is_none(),
            "no reference Python for {script}"
        );
        let _ = writeln!(
            std::io::stderr(),
            "\nSKIPPED {script}: no reference Python; set MEMTOMEM_REFERENCE_PYTHON"
        );
        return None;
    };
    let output = Command::new(python)
        .arg(
            Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("tests/reference")
                .join(script),
        )
        .args(args)
        .env("PYTHONPATH", repo().join("packages/memtomem/src"))
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::null())
        .stderr(Stdio::inherit())
        .output()
        .expect("run the reference Python");
    assert!(output.status.success(), "{script} failed");
    Some(String::from_utf8(output.stdout).expect("UTF-8 from the reference"))
}

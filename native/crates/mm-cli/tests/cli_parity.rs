//! The `mm` binary against the Python program, by every byte and exit code.

#[path = "../../mm-core/tests/common/mod.rs"]
mod common;

use std::process::Command;

#[test]
fn command_lines_end_as_python_ends_them() {
    let scratch = concat!(env!("CARGO_TARGET_TMPDIR"), "/cli-parity");
    if let Some(report) = common::reference("cli.py", &[env!("CARGO_BIN_EXE_mm"), scratch, "600"]) {
        println!("{report}");
    }
    let _ = std::fs::remove_dir_all(scratch);
}

#[cfg(unix)]
mod handoff {
    use super::Command;
    use std::os::unix::fs::PermissionsExt;
    use std::path::{Path, PathBuf};

    /// An empty directory with an `mm` that shows how it was called and exits with 7.
    fn stand_in(name: &str) -> PathBuf {
        let directory = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
        std::fs::create_dir_all(&directory).expect("a directory");
        let script = "#!/bin/sh\nprintf '<%s>' \"$@\"\ncat\necho told >&2\nexit 7\n";
        let program = directory.join("mm");
        std::fs::write(&program, script).expect("a program");
        std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o755)).expect("a mode");
        directory
    }

    fn mm() -> Command {
        let mut mm = Command::new(env!("CARGO_BIN_EXE_mm"));
        mm.env_remove("MEMTOMEM_PYTHON_MM")
            .env_remove("MEMTOMEM_NATIVE_PASSED");
        mm
    }

    #[test]
    fn arguments_streams_and_exit_code_pass_through() {
        use std::io::Write;
        let directory = stand_in("handoff-path");
        for (variable, value) in [
            ("PATH", directory.clone()),
            ("MEMTOMEM_PYTHON_MM", directory.join("mm")),
        ] {
            let path = if variable == "PATH" {
                value.clone()
            } else {
                PathBuf::from("/nowhere")
            };
            let mut child = mm()
                .args(["index", "a b", "", "--x=*"])
                .env("PATH", format!("{}:/bin:/usr/bin", path.display()))
                .env(
                    variable,
                    if variable == "PATH" {
                        format!("{}:/bin:/usr/bin", value.display()).into()
                    } else {
                        value.into_os_string()
                    },
                )
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("mm runs");
            child
                .stdin
                .take()
                .expect("stdin")
                .write_all(b"input")
                .expect("a reader");
            let output = child.wait_with_output().expect("mm ends");
            assert_eq!(output.status.code(), Some(7));
            assert_eq!(
                String::from_utf8_lossy(&output.stdout),
                "<index><a b><><--x=*>input"
            );
            assert_eq!(String::from_utf8_lossy(&output.stderr), "told\n");
        }
    }

    #[test]
    fn a_native_mm_on_the_path_is_not_a_python_one() {
        let directory = Path::new(env!("CARGO_TARGET_TMPDIR")).join("handoff-self");
        std::fs::create_dir_all(&directory).expect("a directory");
        for name in ["mm", "memtomem"] {
            let link = directory.join(name);
            let _ = std::fs::remove_file(&link);
            // One name is this program and the other a second copy of it.
            if name == "mm" {
                std::os::unix::fs::symlink(env!("CARGO_BIN_EXE_mm"), &link).expect("a link");
            } else {
                std::fs::copy(env!("CARGO_BIN_EXE_mm"), &link).expect("a copy");
            }
        }
        let output = mm()
            .arg("index")
            .env("PATH", &directory)
            .output()
            .expect("mm runs");
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        let told = String::from_utf8_lossy(&output.stderr);
        assert!(told.contains("no Python memtomem was found"), "{told}");
    }
}

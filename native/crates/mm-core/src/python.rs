//! Where a tool installer puts the Python memtomem. Installing this program gives its names in
//! `~/.local/bin` to this one, and the Python programs are then no longer on `PATH`.

use std::fs::File;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};

use crate::paths::Env;

/// What `install.ps1` leaves beside the programs it made, with their names.
const RECEIPT: &str = "install-receipt.txt";

/// Whether a program is this one under another name, or another version that our installer made.
/// On Windows the names are second names of one file, or copies where a drive has none.
pub fn is_native(path: &Path) -> bool {
    installed_by_us(path) || std::env::current_exe().is_ok_and(|own| same_program(&own, path))
}

fn installed_by_us(path: &Path) -> bool {
    let (Some(dir), Some(name)) = (path.parent(), path.file_name().and_then(|n| n.to_str())) else {
        return false;
    };
    // Windows PowerShell 5.1 writes this in the code page of the machine; the names are ASCII.
    std::fs::read(dir.join(RECEIPT)).is_ok_and(|names| {
        let names = String::from_utf8_lossy(&names);
        names
            .lines()
            .any(|line| line.trim().eq_ignore_ascii_case(name))
    })
}

fn same_program(own: &Path, path: &Path) -> bool {
    let same = || -> std::io::Result<bool> {
        let files = (File::open(own)?, File::open(path)?);
        let number = crate::files::identity(&files.0)?;
        if number.is_some() && number == crate::files::identity(&files.1)? {
            return Ok(true);
        }
        if files.0.metadata()?.len() != files.1.metadata()?.len() {
            return Ok(false);
        }
        let mut own = BufReader::with_capacity(1 << 16, files.0);
        let mut other = BufReader::with_capacity(1 << 16, files.1);
        loop {
            let (a, b) = (own.fill_buf()?, other.fill_buf()?);
            let n = a.len().min(b.len());
            if n == 0 {
                return Ok(a.len() == b.len());
            }
            if a[..n] != b[..n] {
                return Ok(false);
            }
            own.consume(n);
            other.consume(n);
        }
    };
    same().unwrap_or(false)
}

/// The program `name` of the memtomem that uv or pipx installed.
pub fn installed(env: &Env, name: &str) -> Option<PathBuf> {
    let set = |name: &str| {
        let value = env.get(name).filter(|value| !value.is_empty());
        value.map(PathBuf::from).filter(|path| path.is_absolute())
    };
    let home = set(if cfg!(windows) { "USERPROFILE" } else { "HOME" });
    let data = set("XDG_DATA_HOME").or_else(|| Some(home.as_ref()?.join(".local/share")));
    let uv = if cfg!(windows) {
        set("APPDATA").map(|dir| dir.join("uv").join("tools"))
    } else {
        data.as_ref().map(|dir| dir.join("uv/tools"))
    };
    let pipx = |dir: PathBuf| dir.join("venvs");
    let tools = [
        set("UV_TOOL_DIR").or(uv),
        set("PIPX_HOME").map(pipx),
        data.map(|dir| pipx(dir.join("pipx"))),
        home.as_ref().map(|dir| pipx(dir.join(".local/pipx"))),
        home.as_ref().map(|dir| pipx(dir.join("pipx"))),
    ];
    let program = if cfg!(windows) {
        PathBuf::from("Scripts").join(format!("{name}.exe"))
    } else {
        PathBuf::from("bin").join(name)
    };
    tools
        .into_iter()
        .flatten()
        .map(|dir| dir.join("memtomem").join(&program))
        .find(|path| path.is_file())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_copy_of_this_program_is_known_by_its_bytes_or_its_receipt() {
        let dir = std::env::temp_dir().join(format!("mm-core-copies-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let own = std::env::current_exe().unwrap();
        let (copy, other) = (dir.join("copy.exe"), dir.join("memtomem.exe"));
        std::fs::copy(&own, &copy).unwrap();
        assert!(is_native(&own) && is_native(&copy));
        let mut bytes = std::fs::read(&own).unwrap();
        *bytes.last_mut().unwrap() ^= 1;
        std::fs::write(&other, &bytes).unwrap();
        assert!(!is_native(&other));
        // Another version of ours, and beside it a program that is not on the receipt.
        std::fs::write(dir.join(RECEIPT), "mm.exe\r\nMemtomem.exe\r\n").unwrap();
        std::fs::write(&copy, "x").unwrap();
        assert!(is_native(&other) && !is_native(&copy));
        assert!(!is_native(&dir.join("none")));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn the_program_of_each_installer_is_found() {
        let home = std::env::temp_dir().join(format!("mm-core-python-{}", std::process::id()));
        for (variable, value, inside) in [
            ("X", "", ".local/share/uv/tools"),
            ("X", "", ".local/share/pipx/venvs"),
            ("UV_TOOL_DIR", "tools", "tools"),
        ] {
            let bin = home.join(inside).join("memtomem/bin");
            std::fs::create_dir_all(&bin).unwrap();
            let env = Env(vec![
                ("HOME".into(), home.clone().into()),
                (variable.into(), home.join(value).into()),
            ]);
            assert_eq!(installed(&env, "mm"), None);
            std::fs::write(bin.join("mm"), "").unwrap();
            assert_eq!(installed(&env, "mm"), Some(bin.join("mm")));
            std::fs::remove_dir_all(&home).unwrap();
        }
    }
}

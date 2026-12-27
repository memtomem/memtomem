//! Where a tool installer puts the Python memtomem. Installing this program gives its names in
//! `~/.local/bin` to this one, and the Python programs are then no longer on `PATH`.

use std::path::PathBuf;

use crate::paths::Env;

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

#[cfg(all(test, unix))]
mod tests {
    use super::*;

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

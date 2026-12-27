//! The keys Windows paths are stored under. A hold, a project and an exclusion compare them, so
//! each spelling of one file has to give one key and two files never the same.
#![cfg(windows)]

use mm_core::paths::{expanduser_in, is_link_loop, py_path, resolve};
use mm_core::sources::{is_within, norm_path, normalize_source_roots, source_is_excluded};
use std::path::{Path, PathBuf};

struct Temp(PathBuf);

impl Temp {
    /// A directory whose own name has two cases, spelled as the filesystem has it.
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("Mm-Paths-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Temp(resolve(&dir).unwrap())
    }

    fn path(&self, below: &str) -> String {
        format!(r"{}\{below}", self.0.display())
    }
}

impl Drop for Temp {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn junction(at: &str, to: &str) {
    let done = std::process::Command::new("cmd")
        .args(["/c", "mklink", "/J", at, to])
        .output()
        .unwrap();
    assert!(done.status.success(), "{done:?}");
}

/// Making a symbolic link needs a right that not every account has.
fn symlink(at: &str, to: &str, dir: bool) -> bool {
    use std::os::windows::fs::{symlink_dir, symlink_file};
    let made = if dir {
        symlink_dir(to, at)
    } else {
        symlink_file(to, at)
    };
    if let Err(e) = &made {
        eprintln!("not tested, no symbolic link: {e}");
    }
    made.is_ok()
}

#[test]
fn every_spelling_of_a_file_has_one_key() {
    let t = Temp::new("spelling");
    std::fs::create_dir_all(t.path(r"Notes\하위")).unwrap();
    let key = t.path(r"Notes\하위\Plan É.md");
    std::fs::write(&key, "x").unwrap();
    let mut chars = key.chars();
    let drive = chars.next().unwrap();
    let rest: String = chars.collect();
    for spelled in [
        key.clone(),
        key.to_uppercase(),
        key.to_lowercase(),
        key.replace('\\', "/"),
        format!("{}{rest}", drive.to_ascii_lowercase()),
        t.path(r"Notes\.\하위\\Plan É.md"),
        t.path(r"missing\..\Notes/하위\plan é.MD"),
        // Windows takes dots and spaces off the end of a name.
        format!("{key}. "),
    ] {
        assert_eq!(norm_path(&spelled), key, "{spelled}");
    }
    // The prefix a caller gives is kept, as `realpath` keeps it.
    assert_eq!(norm_path(&format!(r"\\?\{key}")), format!(r"\\?\{key}"));
}

#[test]
fn a_file_that_is_gone_keeps_the_case_it_was_named_with() {
    let t = Temp::new("gone");
    std::fs::create_dir_all(t.path("Notes")).unwrap();
    assert_eq!(
        norm_path(&t.path(r"nOTES\Sub\Gone.md").to_string()),
        t.path(r"Notes\Sub\Gone.md")
    );
    // A dot at the end is part of a name nothing answers to.
    assert_eq!(norm_path(&t.path(r"Notes\a.")), t.path(r"Notes\a."));
    assert_eq!(norm_path("nul"), r"\\.\NUL");
}

#[test]
fn a_root_without_a_drive_is_on_the_current_one() {
    let cwd = std::env::current_dir().unwrap();
    let cwd = cwd.to_str().unwrap();
    let drive = &cwd[..2];
    assert_eq!(norm_path("/mm-none/a.md"), format!(r"{drive}\mm-none\a.md"));
    let here = resolve(Path::new(cwd)).unwrap();
    let below = format!(r"{}\mm-none.md", here.display());
    assert_eq!(norm_path("mm-none.md"), below);
    assert_eq!(norm_path(&format!("{drive}mm-none.md")), below);
}

#[test]
fn a_share_is_not_the_drive_it_shows() {
    let t = Temp::new("share");
    std::fs::write(t.path("A.md"), "x").unwrap();
    let local = t.path("A.md");
    let share = format!(r"\\localhost\{}$\{}", &local[..1], &local[3..]);
    if std::fs::metadata(&share).is_err() {
        eprintln!("not tested, no administrative share: {share}");
        assert_eq!(norm_path(&share), share);
        return;
    }
    assert_eq!(
        norm_path(&share.replace('\\', "/").to_lowercase()).to_lowercase(),
        share.to_lowercase()
    );
    assert!(norm_path(&share).ends_with(&local[3..]));
    assert_ne!(norm_path(&share), norm_path(&local));
    assert!(is_within(
        &norm_path(&share),
        &norm_path(r"\\localhost\c$").replace("C$", &share[12..14])
    ));
}

#[test]
fn links_lead_to_the_key_of_their_target() {
    let t = Temp::new("links");
    std::fs::create_dir_all(t.path("Real")).unwrap();
    std::fs::write(t.path(r"Real\A.md"), "x").unwrap();
    junction(&t.path("Door"), &t.path("real"));
    for name in ["A.md", "a.MD"] {
        assert_eq!(
            norm_path(&t.path(&format!(r"door\{name}"))),
            t.path(r"Real\A.md")
        );
    }
    assert_eq!(norm_path(&t.path(r"door\gone.md")), t.path(r"Real\gone.md"));
    let roots = normalize_source_roots(&[t.path("DOOR")]);
    assert!(source_is_excluded(&t.path(r"real\a.md"), &roots));
    assert!(!source_is_excluded(&t.path(r"realm\a.md"), &roots));
    if symlink(&t.path("one.md"), r"Real\A.md", false) {
        assert_eq!(norm_path(&t.path("ONE.md")), t.path(r"Real\A.md"));
    }
}

#[test]
fn a_loop_is_one_place() {
    let t = Temp::new("loop");
    if !symlink(&t.path("loop"), r"loop\extra", true) {
        return;
    }
    assert!(is_link_loop(Path::new(&t.path("loop"))));
    let roots = normalize_source_roots(&[t.path("loop")]);
    assert!(source_is_excluded(&t.path(r"loop\extra\a.md"), &roots));
    assert!(source_is_excluded(&t.path(r"loop\a.md"), &roots));
    assert!(!source_is_excluded(&t.path("a.md"), &roots));
}

#[test]
fn containment_is_by_name_whatever_the_case() {
    assert!(is_within(r"C:\Notes\a.md", r"c:\notes"));
    assert!(is_within(r"C:\Notes", r"C:\Notes"));
    assert!(is_within(r"C:\Notes\a.md", r"C:\"));
    assert!(!is_within(r"C:\Notes2\a.md", r"C:\Notes"));
    assert!(!is_within(r"D:\Notes\a.md", r"C:\Notes"));
    assert!(!is_within(r"\\srv\share\a.md", r"C:\"));
    assert!(is_within(r"\\srv\Share\x\a.md", r"\\SRV\share\"));
}

#[test]
fn a_home_is_the_profile() {
    let env = |pairs: &[(&str, &str)]| {
        mm_core::paths::Env(pairs.iter().map(|(k, v)| (k.into(), v.into())).collect())
    };
    let profile = env(&[("UserProfile", "C:/Users/Me"), ("USERNAME", "Me")]);
    let expand = |env, p: &str| {
        expanduser_in(env, Path::new(&py_path(p))).map(|p| p.to_string_lossy().into_owned())
    };
    assert_eq!(expand(&profile, "~/a").unwrap(), r"C:\Users\Me\a");
    assert_eq!(expand(&profile, "~Me/a").unwrap(), r"C:\Users\Me\a");
    assert_eq!(expand(&profile, "~you/a").unwrap(), r"C:\Users\you\a");
    let older = env(&[("HOMEDRIVE", "D:"), ("HOMEPATH", r"\me")]);
    assert_eq!(expand(&older, "~/a").unwrap(), r"D:\me\a");
    assert!(expand(&older, "~you/a").is_err());
    assert!(expand(&env(&[("HOME", r"C:\x")]), "~/a").is_err());
}

#[test]
fn a_long_path_resolves_whether_it_exists_or_not() {
    let t = Temp::new("long");
    let dir = t.path(&format!(r"{}\{}", "d".repeat(100), "e".repeat(100)));
    let file = format!(r"{dir}\{}.md", "f".repeat(60));
    assert_eq!(resolve(Path::new(&file)).unwrap(), PathBuf::from(&file));
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(&file, "x").unwrap();
    assert_eq!(norm_path(&file.to_uppercase()), file);
}

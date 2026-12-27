//! Files that only save time. Each can be lost or damaged without changing an answer, and none
//! is read from a place that another user can write to.

use std::fs::File;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

use mm_core::paths::expanduser;
use sha2::{Digest, Sha256};

/// `~/.memtomem/cache/native`, which need not exist.
pub fn directory() -> Option<PathBuf> {
    let dir = expanduser(Path::new("~/.memtomem/cache/native")).ok()?;
    dir.is_absolute().then_some(dir)
}

pub(crate) fn sha256_raw(bytes: &[u8]) -> [u8; 32] {
    Sha256::digest(bytes).into()
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn sha256(bytes: &[u8]) -> String {
    hex(&sha256_raw(bytes))
}

/// The whole of a file in `dir`, unless someone else could have written it.
pub fn read(dir: &Path, name: &str) -> Option<Vec<u8>> {
    let mut file = private::open(dir, name).ok()?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).ok()?;
    Some(bytes)
}

/// Puts a file in `dir`, whole or not at all.
pub fn write(dir: &Path, name: &str, bytes: &[u8]) -> io::Result<()> {
    private::ensure(dir)?;
    let draft = dir.join(format!("{name}.{}.new", std::process::id()));
    let written = private::create(&draft)
        .and_then(|mut file| file.write_all(bytes))
        .and_then(|()| std::fs::rename(&draft, dir.join(name)));
    if written.is_err() {
        let _ = std::fs::remove_file(&draft);
    }
    written
}

fn memo(path: &Path) -> io::Result<String> {
    let path = std::path::absolute(path)?;
    Ok(format!(
        "{}.digest",
        &sha256(path.as_os_str().as_encoded_bytes())[..32]
    ))
}

/// The digest found when this file was last read, if nothing has touched it since.
pub fn remembered(path: &Path, dir: &Path) -> Option<String> {
    let now = private::identity(&File::open(path).ok()?).ok()??;
    let text = String::from_utf8(read(dir, &memo(path).ok()?)?).ok()?;
    let (digest, identity) = text.trim_end().split_once(' ')?;
    (identity == now && digest.len() == 64).then(|| digest.to_owned())
}

/// The SHA-256 of a file. With `dir` a file that has not changed since is not read again: every
/// write to one changes its status-change time, which no program can set back.
pub fn digest(path: &Path, dir: Option<&Path>) -> io::Result<String> {
    if let Some(known) = dir.and_then(|dir| remembered(path, dir)) {
        return Ok(known);
    }
    let mut file = File::open(path)?;
    let before = private::identity(&file)?;
    let mut hasher = Sha256::new();
    let mut buffer = vec![0u8; 1 << 20];
    loop {
        match file.read(&mut buffer)? {
            0 => break,
            n => hasher.update(&buffer[..n]),
        }
    }
    let digest = hex(&hasher.finalize());
    if let (Some(dir), Some(identity)) = (dir, before)
        && private::identity(&file)?.as_ref() == Some(&identity)
        && private::settled(&file)?
    {
        let _ = write(
            dir,
            &memo(path)?,
            format!("{digest} {identity}\n").as_bytes(),
        );
    }
    Ok(digest)
}

#[cfg(unix)]
mod private {
    use super::{File, Path, io};
    use std::fs::{DirBuilder, Metadata, OpenOptions};
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
    use std::time::{SystemTime, UNIX_EPOCH};

    fn ours(meta: &Metadata) -> io::Result<()> {
        // SAFETY: always succeeds.
        let user = unsafe { libc::geteuid() };
        if meta.uid() == user && meta.mode() & 0o022 == 0 {
            Ok(())
        } else {
            Err(io::ErrorKind::PermissionDenied.into())
        }
    }

    pub fn ensure(dir: &Path) -> io::Result<()> {
        DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
        ours(&std::fs::metadata(dir)?)
    }

    pub fn open(dir: &Path, name: &str) -> io::Result<File> {
        ours(&std::fs::metadata(dir)?)?;
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(dir.join(name))?;
        ours(&file.metadata()?)?;
        Ok(file)
    }

    pub fn create(path: &Path) -> io::Result<File> {
        OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)
    }

    pub fn identity(file: &File) -> io::Result<Option<String>> {
        let m = file.metadata()?;
        Ok(Some(format!(
            "{} {} {} {}.{} {}.{}",
            m.dev(),
            m.ino(),
            m.size(),
            m.mtime(),
            m.mtime_nsec(),
            m.ctime(),
            m.ctime_nsec()
        )))
    }

    /// Whether a later write must get another time than the last one: clocks are coarse.
    pub fn settled(file: &File) -> io::Result<bool> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_secs());
        let changed = u64::try_from(file.metadata()?.ctime()).unwrap_or(u64::MAX);
        Ok(changed.saturating_add(2) < now)
    }
}

/// The profile directory is its owner's alone, but a file has no time here that a program cannot
/// set, so a digest is never remembered.
#[cfg(not(unix))]
mod private {
    use super::{File, Path, io};

    pub fn ensure(dir: &Path) -> io::Result<()> {
        std::fs::create_dir_all(dir)
    }

    pub fn open(dir: &Path, name: &str) -> io::Result<File> {
        File::open(dir.join(name))
    }

    pub fn create(path: &Path) -> io::Result<File> {
        File::create(path)
    }

    pub fn identity(_: &File) -> io::Result<Option<String>> {
        Ok(None)
    }

    pub fn settled(_: &File) -> io::Result<bool> {
        Ok(false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("mm-tokens-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    #[cfg(unix)]
    fn a_digest_is_remembered_until_the_file_changes() {
        let dir = scratch("digest");
        let (file, kept) = (dir.join("f"), dir.join("cache"));
        std::fs::write(&file, "one").unwrap();
        let one = digest(&file, Some(&kept)).unwrap();
        // Written a moment ago, so another write could carry the same time.
        assert_eq!(remembered(&file, &kept), None);
        std::thread::sleep(std::time::Duration::from_millis(3100));
        assert_eq!(digest(&file, Some(&kept)).unwrap(), one);
        assert_eq!(remembered(&file, &kept), Some(one.clone()));

        let modified = std::fs::metadata(&file).unwrap().modified().unwrap();
        std::fs::write(&file, "two").unwrap();
        File::options()
            .write(true)
            .open(&file)
            .unwrap()
            .set_modified(modified)
            .unwrap();
        assert_eq!(remembered(&file, &kept), None);
        assert_eq!(digest(&file, Some(&kept)).unwrap(), sha256(b"two"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    #[cfg(unix)]
    fn a_file_that_others_can_write_is_not_read() {
        use std::os::unix::fs::PermissionsExt;
        let dir = scratch("mode");
        write(&dir, "f", b"x").unwrap();
        assert_eq!(read(&dir, "f").as_deref(), Some(&b"x"[..]));
        let open = std::fs::Permissions::from_mode(0o666);
        std::fs::set_permissions(dir.join("f"), open).unwrap();
        assert_eq!(read(&dir, "f"), None);
        std::fs::remove_dir_all(dir).unwrap();
    }
}

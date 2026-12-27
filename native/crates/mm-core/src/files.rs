//! What tells one file from another, and the locks that Python processes take too.

use crate::instance::platform;
use std::fs::File;
use std::io;
use std::path::Path;

pub use crate::instance::runtime_dir;
#[cfg(windows)]
pub use platform::final_path;
pub use platform::{is_regular, names};

/// `(st_dev, st_ino)`. On Windows the volume and the 128 bits that name a file on it.
pub type Identity = (u64, u128);

/// `None` where the filesystem gives a file no number.
pub fn identity(file: &File) -> io::Result<Option<Identity>> {
    Ok(Some(platform::file_identity(file)?).filter(|(_, number)| *number != 0))
}

/// [`identity`] of what `path` leads to, with a number of 0 where there is none.
pub fn stat_identity(path: &Path) -> io::Result<Identity> {
    platform::identity(path, true)
}

/// [`identity`] of what is at `path`, or of the link there when `follow` is false.
pub fn identity_at(path: &Path, follow: bool) -> io::Result<Option<Identity>> {
    Ok(Some(platform::identity(path, follow)?).filter(|(_, number)| *number != 0))
}

/// An exclusive lock on a file, given up when dropped.
#[derive(Debug)]
pub struct Lock(File);

impl Lock {
    /// One attempt. The file comes back when somebody else holds the lock.
    pub fn try_new(file: File) -> io::Result<Result<Self, File>> {
        Ok(match platform::try_lock(&file, false)? {
            true => Ok(Lock(file)),
            false => Err(file),
        })
    }

    pub fn file(&self) -> &File {
        &self.0
    }
}

impl Drop for Lock {
    fn drop(&mut self) {
        // Windows gives a closed file's lock up at a time of its own choosing.
        platform::unlock(&self.0);
    }
}

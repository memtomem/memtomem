//! Names the source this build indexes with, so that a receipt written by another build of the
//! same version is not trusted.

use std::hash::{DefaultHasher, Hash, Hasher};
use std::path::Path;

fn visit(dir: &Path, hasher: &mut DefaultHasher) -> std::io::Result<()> {
    let mut entries: Vec<_> = std::fs::read_dir(dir)?.collect::<Result<_, _>>()?;
    entries.sort_by_key(std::fs::DirEntry::file_name);
    for entry in entries {
        let path = entry.path();
        if path.is_dir() {
            visit(&path, hasher)?;
        } else {
            entry.file_name().hash(hasher);
            std::fs::read(&path)?.hash(hasher);
        }
    }
    Ok(())
}

fn main() -> std::io::Result<()> {
    let mut hasher = DefaultHasher::new();
    visit(Path::new("src"), &mut hasher)?;
    println!("cargo:rerun-if-changed=src");
    println!("cargo:rustc-env=MM_INDEX_SOURCE={:016x}", hasher.finish());
    Ok(())
}

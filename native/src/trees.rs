//! The two passes over every file that a restore beside the old tree adds: linking what is
//! unchanged into the new one and removing the old one. Several threads, without the interpreter.

use std::ffi::OsStr;
use std::fs::{self, Permissions};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;

fn named(path: &Path, e: io::Error) -> io::Error {
    io::Error::new(e.kind(), format!("{}: {e}", path.display()))
}

/// Hard link `new` to `old` for each pair whose old file has no other name. Returns the positions
/// of the others, which are for the caller to copy.
#[pyfunction]
pub fn link_files(
    py: Python<'_>,
    pairs: Vec<(PyBackedBytes, PyBackedBytes)>,
    threads: usize,
) -> PyResult<Vec<usize>> {
    let link = |first: usize, part: &[(PyBackedBytes, PyBackedBytes)]| -> io::Result<Vec<usize>> {
        let mut left = Vec::new();
        for (i, (old, new)) in part.iter().enumerate() {
            let old = Path::new(OsStr::from_bytes(old));
            if fs::symlink_metadata(old)
                .map_err(|e| named(old, e))?
                .nlink()
                == 1
            {
                fs::hard_link(old, OsStr::from_bytes(new)).map_err(|e| named(old, e))?;
            } else {
                left.push(first + i);
            }
        }
        Ok(left)
    };
    // Files come in the order of their paths: a part each keeps threads out of one folder.
    let size = pairs.len().div_ceil(threads.max(1)).max(1);
    let left = py.allow_threads(|| {
        std::thread::scope(|scope| {
            let parts: Vec<_> = pairs
                .chunks(size)
                .enumerate()
                .map(|(n, part)| scope.spawn(move || link(n * size, part)))
                .collect();
            let mut left = Vec::new();
            for part in parts {
                left.extend(part.join().expect("linking")?);
            }
            Ok::<_, io::Error>(left)
        })
    })?;
    Ok(left)
}

fn remove(root: &Path, threads: usize) -> io::Result<()> {
    if fs::symlink_metadata(root)?.file_type().is_symlink() {
        return Err(io::Error::other("a link is not a tree of our own"));
    }
    let mut folders = vec![root.to_path_buf()];
    let mut files: Vec<Vec<PathBuf>> = Vec::new();
    while let Some(folder) = folders.get(files.len()).cloned() {
        // One without write permission would keep what it holds.
        fs::set_permissions(&folder, Permissions::from_mode(0o700))
            .map_err(|e| named(&folder, e))?;
        let mut here = Vec::new();
        for found in fs::read_dir(&folder).map_err(|e| named(&folder, e))? {
            let found = found?;
            if found.file_type()?.is_dir() {
                folders.push(found.path());
            } else {
                here.push(found.path());
            }
        }
        files.push(here);
    }
    let next = AtomicUsize::new(0);
    let unlink = || -> io::Result<()> {
        while let Some(here) = files.get(next.fetch_add(1, Ordering::Relaxed)) {
            for file in here {
                fs::remove_file(file).map_err(|e| named(file, e))?;
            }
        }
        Ok(())
    };
    std::thread::scope(|scope| {
        let workers: Vec<_> = (0..threads.max(1)).map(|_| scope.spawn(unlink)).collect();
        workers
            .into_iter()
            .try_for_each(|w| w.join().expect("removing"))
    })?;
    // A folder was found after the one that holds it.
    for folder in folders.iter().rev() {
        fs::remove_dir(folder).map_err(|e| named(folder, e))?;
    }
    Ok(())
}

/// Remove a tree of our own, folders without write permission included.
#[pyfunction]
pub fn remove_tree(py: Python<'_>, root: PyBackedBytes, threads: usize) -> PyResult<()> {
    let root = Path::new(OsStr::from_bytes(&root));
    Ok(py.allow_threads(|| remove(root, threads))?)
}

/// Size, modification time, change time and inode.
type Stamp = (u64, i64, i64, u64);

/// The stamp of each path under `base` that is a regular file, in the order asked.
#[pyfunction]
pub fn stamps(
    py: Python<'_>,
    base: PyBackedBytes,
    paths: Vec<PyBackedBytes>,
    threads: usize,
) -> Vec<Option<Stamp>> {
    let base = Path::new(OsStr::from_bytes(&base));
    let stamp = |path: &PyBackedBytes| {
        let found = fs::symlink_metadata(base.join(OsStr::from_bytes(path))).ok()?;
        let nanos = |s: i64, ns: i64| s.saturating_mul(1_000_000_000).saturating_add(ns);
        found.is_file().then(|| {
            (
                found.len(),
                nanos(found.mtime(), found.mtime_nsec()),
                nanos(found.ctime(), found.ctime_nsec()),
                found.ino(),
            )
        })
    };
    let size = paths.len().div_ceil(threads.max(1)).max(1);
    py.allow_threads(|| {
        std::thread::scope(|scope| {
            let parts: Vec<_> = paths
                .chunks(size)
                .map(|part| scope.spawn(move || part.iter().map(stamp).collect::<Vec<_>>()))
                .collect();
            parts
                .into_iter()
                .flat_map(|part| part.join().expect("looking"))
                .collect()
        })
    })
}

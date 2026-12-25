//! Where carryon cuts data, and reading many small files at once. The cut must agree with
//! `cut_python` in `carryon/chunks.py` to the byte, because two clients have to cut the same file
//! at the same places.

use std::collections::HashSet;
use std::ffi::OsStr;
use std::fs::{File, OpenOptions};
use std::io::{ErrorKind, Read};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

#[cfg(target_os = "linux")]
mod mount;
mod trees;

/// The ends of the chunks of `data`. `gear` holds the 256 numbers of the rolling hash.
#[pyfunction]
fn cut(
    py: Python<'_>,
    data: &[u8],
    gear: &[u8],
    smallest: usize,
    largest: usize,
    mask: u32,
) -> PyResult<Vec<usize>> {
    let cutter = Cutter::new(gear, smallest, largest, mask)?;
    Ok(py.allow_threads(|| cutter.ends(data)))
}

struct Cutter {
    gear: [u32; 256],
    smallest: usize,
    largest: usize,
    mask: u32,
}

impl Cutter {
    fn new(gear: &[u8], smallest: usize, largest: usize, mask: u32) -> PyResult<Self> {
        if gear.len() != 1024 || smallest == 0 || largest < smallest {
            return Err(PyValueError::new_err(
                "not a gear table with sensible limits",
            ));
        }
        let mut table = [0u32; 256];
        for (entry, four) in table.iter_mut().zip(gear.as_chunks::<4>().0) {
            *entry = u32::from_le_bytes(*four);
        }
        Ok(Self {
            gear: table,
            smallest,
            largest,
            mask,
        })
    }

    fn ends(&self, data: &[u8]) -> Vec<usize> {
        ends(data, &self.gear, self.smallest, self.largest, self.mask)
    }
}

/// What a file looked like when the folder was walked: size, mtime, ctime, inode.
type Stamp = (u64, i64, i64, u64);

/// The id and length of each chunk of a file, or `None` if it changed.
type ReadFile = Option<Vec<([u8; 32], usize)>>;

/// The same as Python sees it.
type Handed = Option<Vec<(Py<PyBytes>, usize)>>;

fn stamp_of(info: &std::fs::Metadata) -> Stamp {
    let nanos = |seconds: i64, rest: i64| seconds * 1_000_000_000 + rest;
    (
        info.size(),
        nanos(info.mtime(), info.mtime_nsec()),
        nanos(info.ctime(), info.ctime_nsec()),
        info.ino(),
    )
}

/// The errors that mean the name no longer leads to the file that was walked.
fn gone(error: &std::io::Error) -> bool {
    // ELOOP has no stable ErrorKind: it is 40 on Linux and 62 on macOS.
    let looped = if cfg!(target_os = "linux") { 40 } else { 62 };
    matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory)
        || error.raw_os_error() == Some(looped)
}

/// Reads a file into `into`, which has the size the walk saw.
fn read_one(
    path: &Path,
    stamp: Stamp,
    into: &mut [u8],
    cutter: &Cutter,
) -> std::io::Result<ReadFile> {
    // A link is not followed: the name may have become one since the folder was walked.
    let flags = libc::O_NOFOLLOW | libc::O_NONBLOCK;
    let opened: std::io::Result<File> =
        OpenOptions::new().read(true).custom_flags(flags).open(path);
    let still = opened.and_then(|mut file| {
        file.read_exact(into)?;
        // One byte more shows that it grew, without reading on.
        let more = file.read(&mut [0])?;
        Ok((more, std::fs::symlink_metadata(path)?))
    });
    match still {
        Ok((0, info)) if stamp_of(&info) == stamp => {}
        Ok(_) => return Ok(None),
        Err(e) if gone(&e) || e.kind() == ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let mut start = 0;
    let chunks = cutter
        .ends(into)
        .into_iter()
        .map(|end| {
            let id = *blake3::hash(&into[start..end]).as_bytes();
            let length = end - start;
            start = end;
            (id, length)
        })
        .collect();
    Ok(Some(chunks))
}

/// Reads, cuts and hashes small files on `threads` threads, without holding the interpreter.
///
/// Returns the contents of all of them end to end, each as long as its stamp says, and for each the
/// id and length of its chunks, or `None` if it is no longer as its stamp says.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn read_files<'py>(
    py: Python<'py>,
    paths: Vec<Vec<u8>>,
    stamps: Vec<Stamp>,
    gear: &[u8],
    smallest: usize,
    largest: usize,
    mask: u32,
    threads: usize,
) -> PyResult<(Bound<'py, PyBytes>, Vec<Handed>)> {
    if paths.len() != stamps.len() {
        return Err(PyValueError::new_err("a stamp for every path"));
    }
    let cutter = Cutter::new(gear, smallest, largest, mask)?;
    let total = stamps.iter().map(|stamp| stamp.0 as usize).sum();
    let results: Vec<Mutex<Option<std::io::Result<ReadFile>>>> =
        paths.iter().map(|_| Mutex::new(None)).collect();
    let data = PyBytes::new_with(py, total, |mut rest| {
        // Each file has a part of its own, which only the thread that takes it writes.
        let parts: Vec<Mutex<&mut [u8]>> = stamps
            .iter()
            .map(|stamp| {
                let (part, after) = std::mem::take(&mut rest).split_at_mut(stamp.0 as usize);
                rest = after;
                Mutex::new(part)
            })
            .collect();
        py.allow_threads(|| {
            let next = AtomicUsize::new(0);
            let work = || loop {
                let at = next.fetch_add(1, Ordering::Relaxed);
                let Some(path) = paths.get(at) else { break };
                let path = Path::new(OsStr::from_bytes(path));
                let mut part = parts[at].lock().expect("no thread panics holding it");
                let read = read_one(path, stamps[at], &mut part, &cutter);
                *results[at].lock().expect("no thread panics holding it") = Some(read);
            };
            std::thread::scope(|scope| {
                for _ in 1..threads.clamp(1, 16) {
                    scope.spawn(work);
                }
                work();
            });
        });
        Ok(())
    })?;
    let files = results
        .into_iter()
        .zip(&paths)
        .map(|(result, path)| {
            let read = result
                .into_inner()
                .expect("no thread panics holding it")
                .expect("every file was read");
            let read = read.map_err(|e| {
                let name = String::from_utf8_lossy(path);
                PyOSError::new_err((e.raw_os_error(), e.to_string(), name.into_owned()))
            })?;
            Ok(read.map(|chunks| {
                chunks
                    .into_iter()
                    .map(|(id, length)| (PyBytes::new(py, &id).into(), length))
                    .collect()
            }))
        })
        .collect::<PyResult<Vec<Handed>>>()?;
    Ok((data, files))
}

fn ends(data: &[u8], gear: &[u32; 256], smallest: usize, largest: usize, mask: u32) -> Vec<usize> {
    let size = data.len();
    let (mut start, mut ends) = (0, Vec::new());
    if size > smallest {
        // A 32-bit gear hash forgets everything older than 32 bytes by itself.
        let mut hash = 0u32;
        for (at, &byte) in data.iter().enumerate() {
            hash = (hash << 1).wrapping_add(gear[usize::from(byte)]);
            if hash & mask != 0 {
                continue;
            }
            let end = at + 1;
            while end - start > largest {
                start += largest;
                ends.push(start);
            }
            if end - start >= smallest && end < size {
                start = end;
                ends.push(start);
            }
        }
    }
    while size - start > largest {
        start += largest;
        ends.push(start);
    }
    if size > 0 {
        ends.push(size);
    }
    ends
}

/// The ids of a large tree's chunks: as Python objects in a set they take several times the memory.
#[pyclass]
#[derive(Default)]
struct Ids(HashSet<[u8; 32]>);

#[pymethods]
impl Ids {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn add(&mut self, id: &[u8]) -> PyResult<()> {
        let id = id
            .try_into()
            .map_err(|_| PyValueError::new_err("not an id"))?;
        self.0.insert(id);
        Ok(())
    }

    fn __contains__(&self, id: &[u8]) -> bool {
        <[u8; 32]>::try_from(id).is_ok_and(|id| self.0.contains(&id))
    }

    fn __len__(&self) -> usize {
        self.0.len()
    }
}

#[pymodule]
fn carryon_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(cut, module)?)?;
    module.add_function(wrap_pyfunction!(read_files, module)?)?;
    #[cfg(target_os = "linux")]
    {
        module.add_function(wrap_pyfunction!(mount::mount, module)?)?;
        module.add_class::<mount::Mounted>()?;
    }
    module.add_function(wrap_pyfunction!(trees::link_files, module)?)?;
    module.add_function(wrap_pyfunction!(trees::remove_tree, module)?)?;
    module.add_function(wrap_pyfunction!(trees::stamps, module)?)?;
    module.add_class::<Ids>()
}

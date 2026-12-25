//! Where carryon cuts data, and reading many small files at once. The cut must agree with
//! `cut_python` in `carryon/chunks.py` to the byte, because two clients have to cut the same file
//! at the same places.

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

/// One file: its contents and the id and length of each chunk, or `None` if it changed.
type ReadFile = Option<(Vec<u8>, Vec<([u8; 32], usize)>)>;

/// The same as Python sees it.
type Handed = Option<(Py<PyBytes>, Vec<(Py<PyBytes>, usize)>)>;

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

fn read_one(path: &Path, stamp: Stamp, cutter: &Cutter) -> std::io::Result<ReadFile> {
    // A link is not followed: the name may have become one since the folder was walked.
    let flags = libc::O_NOFOLLOW | libc::O_NONBLOCK;
    let opened: std::io::Result<File> =
        OpenOptions::new().read(true).custom_flags(flags).open(path);
    let size = stamp.0 as usize;
    let mut data = Vec::with_capacity(size + 1);
    let still = opened.and_then(|file| {
        // One byte more than expected shows that it grew, without reading on into memory.
        file.take(stamp.0 + 1).read_to_end(&mut data)?;
        std::fs::symlink_metadata(path)
    });
    match still {
        Ok(info) if data.len() == size && stamp_of(&info) == stamp => {}
        Ok(_) => return Ok(None),
        Err(e) if gone(&e) => return Ok(None),
        Err(e) => return Err(e),
    }
    let mut start = 0;
    let chunks = cutter
        .ends(&data)
        .into_iter()
        .map(|end| {
            let id = *blake3::hash(&data[start..end]).as_bytes();
            let length = end - start;
            start = end;
            (id, length)
        })
        .collect();
    Ok(Some((data, chunks)))
}

/// Reads, cuts and hashes small files on `threads` threads, without holding the interpreter. For
/// each file in turn: its contents with the id and length of each chunk, or `None` if it is no
/// longer as `stamps` says.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn read_files(
    py: Python<'_>,
    paths: Vec<Vec<u8>>,
    stamps: Vec<Stamp>,
    gear: &[u8],
    smallest: usize,
    largest: usize,
    mask: u32,
    threads: usize,
) -> PyResult<Vec<Handed>> {
    if paths.len() != stamps.len() {
        return Err(PyValueError::new_err("a stamp for every path"));
    }
    let cutter = Cutter::new(gear, smallest, largest, mask)?;
    let results: Vec<Mutex<Option<std::io::Result<ReadFile>>>> =
        paths.iter().map(|_| Mutex::new(None)).collect();
    py.allow_threads(|| {
        let next = AtomicUsize::new(0);
        let work = || loop {
            let at = next.fetch_add(1, Ordering::Relaxed);
            let Some(path) = paths.get(at) else { break };
            let path = Path::new(OsStr::from_bytes(path));
            let read = read_one(path, stamps[at], &cutter);
            *results[at].lock().expect("no thread panics holding it") = Some(read);
        };
        std::thread::scope(|scope| {
            for _ in 1..threads.clamp(1, 16) {
                scope.spawn(work);
            }
            work();
        });
    });
    results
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
            Ok(read.map(|(data, chunks)| {
                let chunks = chunks
                    .into_iter()
                    .map(|(id, length)| (PyBytes::new(py, &id).into(), length))
                    .collect();
                (PyBytes::new(py, &data).into(), chunks)
            }))
        })
        .collect()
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

#[pymodule]
fn carryon_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(cut, module)?)?;
    module.add_function(wrap_pyfunction!(read_files, module)?)
}

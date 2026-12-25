//! The file system of `carryon mount`: a cache directory shown as it is, except that what a file
//! still misses is asked of Python before it is read or written. All else is answered here, by
//! several threads and without the interpreter. Linux only.

use std::collections::{HashMap, HashSet};
use std::ffi::{CStr, CString, OsStr, OsString};
use std::fs::{self, File, Metadata, OpenOptions, Permissions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{
    DirBuilderExt, DirEntryExt, FileExt, MetadataExt, OpenOptionsExt, PermissionsExt,
};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use fuser::{
    BackgroundSession, Config, Errno, FileAttr, FileHandle, FileType, Filesystem, FopenFlags,
    Generation, INodeNo, LockOwner, Mode, MountOption, OpenAccMode, OpenFlags, Owner, RenameFlags,
    ReplyAttr, ReplyCreate, ReplyData, ReplyDirectory, ReplyEmpty, ReplyEntry, ReplyOpen,
    ReplyStatfs, ReplyWrite, Request, SecurityContext, SetAttr, TimeOrNow, WriteFlags,
};
use pyo3::exceptions::PyOSError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Set on a file of the cache whose contents are not all there.
const PENDING: &CStr = c"user.carryon.pending";
/// The mode and time of a file as they are to be seen, where the cache's own differ.
const MODE_NOTE: &CStr = c"user.carryon.mode";
const MTIME_NOTE: &CStr = c"user.carryon.mtime";
/// Written into the cache from outside the mount, so the kernel must not remember it.
const ORDER: &str = ".carryon-order";
/// How long the kernel may remember a name or attributes: everything else changes through it.
const KEPT: Duration = Duration::from_secs(600);
const THREADS: usize = 8;
const ROOT: u64 = 1;

/// The names an inode was last seen under, the latest first: (its folder's inode, the name).
type Names = HashMap<u64, Vec<(u64, OsString)>>;
type Listing = Arc<Vec<(u64, FileType, OsString)>>;

struct Shared {
    tree: PathBuf,
    /// Python's `_Cache`: `bring`, `drop` and `utime`.
    cache: PyObject,
    names: RwLock<Names>,
    files: Mutex<HashMap<u64, Arc<File>>>,
    folders: Mutex<HashMap<u64, Listing>>,
    next: AtomicU64,
    /// inode: (the ctime it has in the cache, the one to show)
    ctimes: Mutex<HashMap<u64, (i64, i64)>>,
    /// Files in the order they were first opened.
    order: Mutex<(HashSet<u64>, Vec<Vec<u8>>)>,
    started: Instant,
    used: AtomicU64,
    asked: AtomicUsize,
    gone: AtomicBool,
}

enum At<'a> {
    Path(&'a Path),
    File(&'a File),
}

fn c_path(path: &Path) -> io::Result<CString> {
    CString::new(path.as_os_str().as_bytes()).map_err(|_| io::ErrorKind::InvalidInput.into())
}

/// The value of an extended attribute that holds a number, or None if it is not set.
fn note(at: &At, name: &CStr) -> Option<i64> {
    let mut value = [0u8; 32];
    let into = value.as_mut_ptr().cast();
    // SAFETY: the name and path are NUL-terminated and the buffer is as long as said.
    let length = unsafe {
        match at {
            At::Path(path) => libc::lgetxattr(
                c_path(path).ok()?.as_ptr(),
                name.as_ptr(),
                into,
                value.len(),
            ),
            At::File(file) => libc::fgetxattr(file.as_raw_fd(), name.as_ptr(), into, value.len()),
        }
    };
    let length = usize::try_from(length).ok()?;
    std::str::from_utf8(&value[..length]).ok()?.parse().ok()
}

fn pending(file: &File) -> bool {
    // SAFETY: a size of zero asks only whether the attribute is there.
    unsafe { libc::fgetxattr(file.as_raw_fd(), PENDING.as_ptr(), std::ptr::null_mut(), 0) >= 0 }
}

fn check(result: libc::c_int) -> io::Result<()> {
    if result < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn time(ns: i64) -> SystemTime {
    let span = Duration::from_nanos(ns.unsigned_abs());
    if ns < 0 {
        UNIX_EPOCH - span
    } else {
        UNIX_EPOCH + span
    }
}

fn nanos(at: SystemTime) -> i64 {
    match at.duration_since(UNIX_EPOCH) {
        Ok(after) => after.as_nanos() as i64,
        Err(before) => -(before.duration().as_nanos() as i64),
    }
}

fn kind(found: fs::FileType) -> FileType {
    if found.is_dir() {
        FileType::Directory
    } else if found.is_symlink() {
        FileType::Symlink
    } else {
        FileType::RegularFile
    }
}

fn read_full(file: &File, offset: u64, size: usize) -> io::Result<Vec<u8>> {
    let mut data = vec![0; size];
    let mut done = 0;
    while done < size {
        match file.read_at(&mut data[done..], offset + done as u64)? {
            0 => break,
            count => done += count,
        }
    }
    data.truncate(done);
    Ok(data)
}

impl Shared {
    fn touch(&self) {
        let now = self.started.elapsed().as_millis() as u64;
        self.used.store(now, Ordering::Relaxed);
    }

    fn path(&self, mut ino: u64) -> Result<PathBuf, Errno> {
        let names = self.names.read().expect("names");
        let mut parts = Vec::new();
        while ino != ROOT {
            let (parent, name) = names
                .get(&ino)
                .and_then(|n| n.first())
                .ok_or(Errno::ENOENT)?;
            parts.push(name);
            ino = *parent;
            if parts.len() > 4096 {
                return Err(Errno::ELOOP);
            }
        }
        let mut path = self.tree.clone();
        path.extend(parts.iter().rev());
        Ok(path)
    }

    fn child(&self, parent: INodeNo, name: &OsStr) -> Result<PathBuf, Errno> {
        Ok(self.path(parent.0)?.join(name))
    }

    fn attr(&self, ino: u64, found: &Metadata, at: &At) -> FileAttr {
        let mut perm = (found.mode() & 0o7777) as u16;
        let mut mtime = found.mtime() * 1_000_000_000 + found.mtime_nsec();
        if found.is_file() {
            if let Some(mode) = note(at, MODE_NOTE) {
                perm = (mode & 0o7777) as u16;
            }
            if let Some(noted) = note(at, MTIME_NOTE) {
                mtime = noted;
            }
        }
        let here = found.ctime() * 1_000_000_000 + found.ctime_nsec();
        let ctime = match self.ctimes.lock().expect("ctimes").get(&found.ino()) {
            Some(&(noted, shown)) if noted == here => shown,
            _ => here,
        };
        FileAttr {
            ino: INodeNo(ino),
            size: found.len(),
            blocks: found.len().div_ceil(512), // of what is there once it is fetched
            atime: time(found.atime() * 1_000_000_000 + found.atime_nsec()),
            mtime: time(mtime),
            ctime: time(ctime),
            crtime: time(ctime),
            kind: kind(found.file_type()),
            perm,
            nlink: found.nlink() as u32,
            uid: found.uid(),
            gid: found.gid(),
            rdev: 0,
            blksize: 4096,
            flags: 0,
        }
    }

    /// Look `name` up in `parent` and remember that its inode goes by it.
    fn entry(&self, parent: u64, name: &OsStr) -> Result<(Duration, FileAttr), Errno> {
        let path = self.path(parent)?.join(name);
        let found = fs::symlink_metadata(&path)?;
        let ino = found.ino();
        let named = (parent, name.to_os_string());
        let mut names = self.names.write().expect("names");
        let all = names.entry(ino).or_default();
        all.retain(|other| *other != named);
        all.insert(0, named);
        drop(names);
        let ttl = if parent == ROOT && name == ORDER {
            Duration::ZERO
        } else {
            KEPT
        };
        Ok((ttl, self.attr(ino, &found, &At::Path(&path))))
    }

    fn answer(&self, parent: INodeNo, name: &OsStr, reply: ReplyEntry) {
        match self.entry(parent.0, name) {
            Ok((ttl, attr)) => reply.entry(&ttl, &attr, Generation(0)),
            Err(e) => reply.error(e),
        }
    }

    fn unname(&self, ino: u64, parent: u64, name: &OsStr) {
        if let Some(all) = self.names.write().expect("names").get_mut(&ino) {
            all.retain(|(p, n)| !(*p == parent && n == name));
        }
    }

    fn is_order(&self, ino: u64) -> bool {
        let names = self.names.read().expect("names");
        let first = names.get(&ino).and_then(|n| n.first());
        first.is_some_and(|(parent, name)| *parent == ROOT && name == ORDER)
    }

    fn now(&self, ino: u64, file: Option<FileHandle>) -> Result<(Duration, FileAttr), Errno> {
        let ttl = if self.is_order(ino) {
            Duration::ZERO
        } else {
            KEPT
        };
        if let Some(file) = file.and_then(|fh| self.file(fh).ok()) {
            return Ok((ttl, self.attr(ino, &file.metadata()?, &At::File(&file))));
        }
        let path = self.path(ino)?;
        let found = fs::symlink_metadata(&path)?;
        Ok((ttl, self.attr(ino, &found, &At::Path(&path))))
    }

    fn file(&self, fh: FileHandle) -> Result<Arc<File>, Errno> {
        let files = self.files.lock().expect("files");
        files.get(&fh.0).cloned().ok_or(Errno::EBADF)
    }

    fn keep(&self, file: File) -> FileHandle {
        let fh = self.next.fetch_add(1, Ordering::Relaxed);
        self.files.lock().expect("files").insert(fh, Arc::new(file));
        FileHandle(fh)
    }

    /// Call into Python. What goes wrong there reaches the program that asked as an error.
    fn ask(&self, call: impl FnOnce(Python<'_>, &PyObject) -> PyResult<()>) -> Result<(), Errno> {
        Python::with_gil(|py| {
            call(py, &self.cache).map_err(|e| {
                let code = e
                    .value(py)
                    .getattr("errno")
                    .and_then(|n| n.extract::<i32>());
                if !e.is_instance_of::<PyOSError>(py) {
                    eprintln!("carryon mount: {e}");
                }
                code.map_or(Errno::EIO, Errno::from_i32)
            })
        })
    }

    /// Fetch what the bytes from `start` on, `size` of them or all, still miss.
    fn bring(&self, file: &File, start: u64, size: Option<u32>) -> Result<(), Errno> {
        self.asked.fetch_add(1, Ordering::Relaxed);
        let done = self.ask(|py, cache| {
            cache.call_method1(py, "bring", (file.as_raw_fd(), start, size))?;
            Ok(())
        });
        self.asked.fetch_sub(1, Ordering::Relaxed);
        done
    }

    /// Make sure nothing will be written into the file at `path`: fetch all of it, or give up
    /// what is missing if its contents are about to go.
    fn settle(&self, path: &Path, going: bool) -> Result<(), Errno> {
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)?;
        if going {
            self.ask(|py, cache| {
                cache.call_method1(py, "drop", (file.as_raw_fd(),))?;
                Ok(())
            })
        } else if pending(&file) {
            self.bring(&file, 0, None)
        } else {
            Ok(())
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn change(
        &self,
        ino: u64,
        mode: Option<u32>,
        uid: Option<u32>,
        gid: Option<u32>,
        size: Option<u64>,
        atime: Option<i64>,
        mtime: Option<i64>,
    ) -> Result<(), Errno> {
        let path = self.path(ino)?;
        let name = c_path(&path)?;
        if let Some(mode) = mode.map(|m| m & 0o7777) {
            if fs::symlink_metadata(&path)?.is_file() {
                // In the cache its owner may always write it, to fill it in.
                fs::set_permissions(&path, Permissions::from_mode(mode | 0o200))?;
                let value = mode.to_string();
                // SAFETY: NUL-terminated strings, and the value with its length.
                unsafe {
                    if mode & 0o200 != 0 {
                        libc::lremovexattr(name.as_ptr(), MODE_NOTE.as_ptr());
                    } else {
                        check(libc::lsetxattr(
                            name.as_ptr(),
                            MODE_NOTE.as_ptr(),
                            value.as_ptr().cast(),
                            value.len(),
                            0,
                        ))?;
                    }
                }
            } else {
                fs::set_permissions(&path, Permissions::from_mode(mode))?;
            }
        }
        if uid.is_some() || gid.is_some() {
            std::os::unix::fs::lchown(&path, uid, gid)?;
        }
        if let Some(size) = size {
            self.settle(&path, size == 0)?;
            let file = OpenOptions::new()
                .write(true)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&path)?;
            file.set_len(size)?;
        }
        if atime.is_some() || mtime.is_some() {
            self.ask(|py, cache| {
                let path = PyBytes::new(py, path.as_os_str().as_bytes());
                cache.call_method1(py, "utime", (path, atime, mtime))?;
                Ok(())
            })?;
        }
        Ok(())
    }

    fn opened(&self, ino: u64, flags: i32) -> Result<(FileHandle, FopenFlags), Errno> {
        let path = self.path(ino)?;
        let access = OpenFlags(flags).acc_mode();
        let going = flags & libc::O_TRUNC != 0;
        // Writing may change part of a chunk, so all of the file has to be there first.
        if access != OpenAccMode::O_RDONLY || going {
            self.settle(&path, going)?;
        }
        {
            let mut order = self.order.lock().expect("order");
            if order.0.insert(ino) {
                if let Ok(relative) = path.strip_prefix(&self.tree) {
                    order.1.push(relative.as_os_str().as_bytes().to_vec());
                }
            }
        }
        // The kernel says where to write: appending here would ignore that.
        let others = libc::O_ACCMODE | libc::O_APPEND | libc::O_CREAT | libc::O_EXCL;
        let file = OpenOptions::new()
            .read(access != OpenAccMode::O_WRONLY)
            .write(access != OpenAccMode::O_RDONLY)
            .custom_flags(flags & !others | libc::O_NOFOLLOW)
            .open(&path)?;
        let cached = if self.is_order(ino) {
            FopenFlags::empty()
        } else {
            FopenFlags::FOPEN_KEEP_CACHE
        };
        Ok((self.keep(file), cached))
    }

    fn list(&self, ino: u64) -> Result<FileHandle, Errno> {
        let path = self.path(ino)?;
        let mut all = vec![
            (ino, FileType::Directory, OsString::from(".")),
            (ino, FileType::Directory, OsString::from("..")),
        ];
        for found in fs::read_dir(path)? {
            let found = found?;
            all.push((found.ino(), kind(found.file_type()?), found.file_name()));
        }
        let fh = self.next.fetch_add(1, Ordering::Relaxed);
        let mut folders = self.folders.lock().expect("folders");
        folders.insert(fh, Arc::new(all));
        Ok(FileHandle(fh))
    }

    fn remove(&self, parent: INodeNo, name: &OsStr, folder: bool) -> Result<(), Errno> {
        let path = self.child(parent, name)?;
        let ino = fs::symlink_metadata(&path)?.ino();
        if folder {
            fs::remove_dir(path)?;
        } else {
            fs::remove_file(path)?;
        }
        self.unname(ino, parent.0, name);
        Ok(())
    }

    fn move_to(
        &self,
        parent: INodeNo,
        name: &OsStr,
        newparent: INodeNo,
        newname: &OsStr,
    ) -> Result<(), Errno> {
        let (old, new) = (self.child(parent, name)?, self.child(newparent, newname)?);
        let ino = fs::symlink_metadata(&old)?.ino();
        let replaced = fs::symlink_metadata(&new).map(|m| m.ino()).ok();
        fs::rename(old, new)?;
        if replaced == Some(ino) {
            return Ok(()); // two names of one file: nothing moves
        }
        if let Some(other) = replaced {
            self.unname(other, newparent.0, newname);
        }
        self.unname(ino, parent.0, name);
        let mut names = self.names.write().expect("names");
        let all = names.entry(ino).or_default();
        all.insert(0, (newparent.0, newname.to_os_string()));
        Ok(())
    }
}

struct Folder(Arc<Shared>);

/// Run `work` here, or on a thread of its own if it may have to wait for the store.
fn run(wait: bool, work: impl FnOnce() + Send + 'static) {
    if wait {
        std::thread::spawn(work);
    } else {
        work();
    }
}

impl Folder {
    fn waits(&self, ino: INodeNo) -> bool {
        let Ok(path) = self.0.path(ino.0) else {
            return false;
        };
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path);
        file.is_ok_and(|f| pending(&f))
    }
}

fn done(result: Result<(), Errno>, reply: ReplyEmpty) {
    match result {
        Ok(()) => reply.ok(),
        Err(e) => reply.error(e),
    }
}

impl Filesystem for Folder {
    fn destroy(&self) {
        self.0.gone.store(true, Ordering::Relaxed);
    }

    fn lookup(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEntry) {
        self.0.touch();
        self.0.answer(parent, name, reply);
    }

    fn getattr(&self, _req: &Request, ino: INodeNo, fh: Option<FileHandle>, reply: ReplyAttr) {
        self.0.touch();
        match self.0.now(ino.0, fh) {
            Ok((ttl, attr)) => reply.attr(&ttl, &attr),
            Err(e) => reply.error(e),
        }
    }

    fn setattr(
        &self,
        _req: &Request,
        ino: INodeNo,
        changes: SetAttr,
        fh: Option<FileHandle>,
        _kill_suid_gid: bool,
        reply: ReplyAttr,
    ) {
        self.0.touch();
        let at = |t: TimeOrNow| match t {
            TimeOrNow::SpecificTime(t) => nanos(t),
            TimeOrNow::Now => nanos(SystemTime::now()),
        };
        let (atime, mtime) = (changes.atime.map(at), changes.mtime.map(at));
        let (mode, size) = (changes.mode.map(|m| u32::from(m.bits())), changes.size);
        let (uid, gid) = (changes.uid, changes.gid);
        let wait = size.is_some() && self.waits(ino);
        let shared = self.0.clone();
        run(wait, move || {
            let changed = shared.change(ino.0, mode, uid, gid, size, atime, mtime);
            match changed.and_then(|()| shared.now(ino.0, fh)) {
                Ok((ttl, attr)) => reply.attr(&ttl, &attr),
                Err(e) => reply.error(e),
            }
        });
    }

    fn readlink(&self, _req: &Request, ino: INodeNo, reply: ReplyData) {
        let target = self.0.path(ino.0).and_then(|p| Ok(fs::read_link(p)?));
        match target {
            Ok(target) => reply.data(&target.into_os_string().into_vec()),
            Err(e) => reply.error(e),
        }
    }

    fn mkdir(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        mode: Mode,
        _umask: Mode,
        _owner: Owner,
        _security: &[SecurityContext<'_>],
        reply: ReplyEntry,
    ) {
        let mode = u32::from(mode.bits());
        let made = self.0.child(parent, name).and_then(|path| {
            fs::DirBuilder::new().mode(mode).create(&path)?;
            Ok(fs::set_permissions(
                &path,
                Permissions::from_mode(mode & 0o7777),
            )?)
        });
        match made {
            Ok(()) => self.0.answer(parent, name, reply),
            Err(e) => reply.error(e),
        }
    }

    fn unlink(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEmpty) {
        done(self.0.remove(parent, name, false), reply);
    }

    fn rmdir(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEmpty) {
        done(self.0.remove(parent, name, true), reply);
    }

    fn symlink(
        &self,
        _req: &Request,
        parent: INodeNo,
        link_name: &OsStr,
        target: &Path,
        _owner: Owner,
        _security: &[SecurityContext<'_>],
        reply: ReplyEntry,
    ) {
        let made = self
            .0
            .child(parent, link_name)
            .and_then(|path| Ok(std::os::unix::fs::symlink(target, path)?));
        match made {
            Ok(()) => self.0.answer(parent, link_name, reply),
            Err(e) => reply.error(e),
        }
    }

    fn rename(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        newparent: INodeNo,
        newname: &OsStr,
        flags: RenameFlags,
        _owner: Option<Owner>,
        reply: ReplyEmpty,
    ) {
        // Swapping two names is refused; "do not replace" the kernel has checked itself.
        if !flags.difference(RenameFlags::RENAME_NOREPLACE).is_empty() {
            return reply.error(Errno::EINVAL);
        }
        done(self.0.move_to(parent, name, newparent, newname), reply);
    }

    fn link(
        &self,
        _req: &Request,
        ino: INodeNo,
        newparent: INodeNo,
        newname: &OsStr,
        reply: ReplyEntry,
    ) {
        let made = self
            .0
            .path(ino.0)
            .and_then(|old| Ok(fs::hard_link(old, self.0.child(newparent, newname)?)?));
        match made {
            Ok(()) => self.0.answer(newparent, newname, reply),
            Err(e) => reply.error(e),
        }
    }

    fn open(
        &self,
        _req: &Request,
        ino: INodeNo,
        flags: OpenFlags,
        _kill_suid_gid: bool,
        reply: ReplyOpen,
    ) {
        self.0.touch();
        let writes = flags.acc_mode() != OpenAccMode::O_RDONLY;
        let wait = writes && self.waits(ino);
        let shared = self.0.clone();
        run(wait, move || match shared.opened(ino.0, flags.0) {
            Ok((fh, cached)) => reply.opened(fh, cached),
            Err(e) => reply.error(e),
        });
    }

    fn create(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        mode: Mode,
        _umask: Mode,
        _flags: OpenFlags,
        _kill_suid_gid: bool,
        _owner: Owner,
        _security: &[SecurityContext<'_>],
        reply: ReplyCreate,
    ) {
        let mode = u32::from(mode.bits());
        let made = self.0.child(parent, name).and_then(|path| {
            let file = OpenOptions::new()
                .read(true)
                .write(true)
                .create_new(true)
                .mode(mode & 0o7777)
                .custom_flags(libc::O_NOFOLLOW)
                .open(path)?;
            file.set_permissions(Permissions::from_mode(mode & 0o7777))?;
            Ok((file, self.0.entry(parent.0, name)?))
        });
        match made {
            Ok((file, (ttl, attr))) => reply.created(
                &ttl,
                &attr,
                Generation(0),
                self.0.keep(file),
                FopenFlags::FOPEN_KEEP_CACHE,
            ),
            Err(e) => reply.error(e),
        }
    }

    fn read(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        size: u32,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        reply: ReplyData,
    ) {
        self.0.touch();
        let file = match self.0.file(fh) {
            Ok(file) => file,
            Err(e) => return reply.error(e),
        };
        let wait = pending(&file);
        let shared = self.0.clone();
        run(wait, move || {
            let brought = if wait {
                shared.bring(&file, offset, Some(size))
            } else {
                Ok(())
            };
            match brought.and_then(|()| Ok(read_full(&file, offset, size as usize)?)) {
                Ok(data) => reply.data(&data),
                Err(e) => reply.error(e),
            }
        });
    }

    fn write(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        data: &[u8],
        _write_flags: WriteFlags,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        reply: ReplyWrite,
    ) {
        self.0.touch();
        match self
            .0
            .file(fh)
            .and_then(|f| Ok(f.write_all_at(data, offset)?))
        {
            Ok(()) => reply.written(data.len() as u32),
            Err(e) => reply.error(e),
        }
    }

    fn flush(
        &self,
        _req: &Request,
        _ino: INodeNo,
        _fh: FileHandle,
        _lock_owner: LockOwner,
        reply: ReplyEmpty,
    ) {
        reply.ok();
    }

    fn release(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        _flush: bool,
        reply: ReplyEmpty,
    ) {
        self.0.files.lock().expect("files").remove(&fh.0);
        reply.ok();
    }

    fn fsync(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        datasync: bool,
        reply: ReplyEmpty,
    ) {
        let synced = self.0.file(fh).and_then(|f| {
            if datasync {
                f.sync_data()?;
            } else {
                f.sync_all()?;
            }
            Ok(())
        });
        done(synced, reply);
    }

    fn opendir(&self, _req: &Request, ino: INodeNo, _flags: OpenFlags, reply: ReplyOpen) {
        self.0.touch();
        match self.0.list(ino.0) {
            Ok(fh) => reply.opened(fh, FopenFlags::empty()),
            Err(e) => reply.error(e),
        }
    }

    fn readdir(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        mut reply: ReplyDirectory,
    ) {
        let listing = self.0.folders.lock().expect("folders").get(&fh.0).cloned();
        let Some(all) = listing else {
            return reply.error(Errno::EBADF);
        };
        for (n, (ino, kind, name)) in all.iter().enumerate().skip(offset as usize) {
            if reply.add(INodeNo(*ino), n as u64 + 1, *kind, name) {
                break;
            }
        }
        reply.ok();
    }

    fn releasedir(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        _flags: OpenFlags,
        reply: ReplyEmpty,
    ) {
        self.0.folders.lock().expect("folders").remove(&fh.0);
        reply.ok();
    }

    fn statfs(&self, _req: &Request, _ino: INodeNo, reply: ReplyStatfs) {
        let mut found = std::mem::MaybeUninit::<libc::statvfs>::uninit();
        let asked = c_path(&self.0.tree).and_then(|path| {
            // SAFETY: a NUL-terminated path and room for the answer.
            check(unsafe { libc::statvfs(path.as_ptr(), found.as_mut_ptr()) })
        });
        if let Err(e) = asked {
            return reply.error(e.into());
        }
        // SAFETY: statvfs succeeded and has filled it in.
        let s = unsafe { found.assume_init() };
        reply.statfs(
            s.f_blocks,
            s.f_bfree,
            s.f_bavail,
            s.f_files,
            s.f_ffree,
            s.f_bsize as u32,
            s.f_namemax as u32,
            s.f_frsize as u32,
        );
    }
}

/// A folder that is being served. It stays until `unmount`, or `fusermount3 -u`.
#[pyclass]
pub struct Mounted {
    shared: Arc<Shared>,
    session: Mutex<Option<BackgroundSession>>,
}

#[pymethods]
impl Mounted {
    fn running(&self) -> bool {
        !self.shared.gone.load(Ordering::Relaxed)
    }

    fn unmount(&self, py: Python<'_>) -> PyResult<()> {
        let session = self.session.lock().expect("session").take();
        if let Some(session) = session {
            if self.running() {
                py.allow_threads(|| session.umount_and_join())?;
            }
        }
        Ok(())
    }

    /// The files opened so far, first opened first.
    fn opened<'py>(&self, py: Python<'py>) -> Vec<Bound<'py, PyBytes>> {
        let order = self.shared.order.lock().expect("order");
        order.1.iter().map(|path| PyBytes::new(py, path)).collect()
    }

    /// Whether something is being fetched for a reader, or was asked for `within` seconds.
    fn busy(&self, within: f64) -> bool {
        let used = Duration::from_millis(self.shared.used.load(Ordering::Relaxed));
        self.shared.asked.load(Ordering::Relaxed) > 0
            || self
                .shared
                .started
                .elapsed()
                .saturating_sub(used)
                .as_secs_f64()
                < within
    }

    /// Filling a file in changed its ctime from what `shown` says: show that while it is `here`.
    fn keep_ctime(&self, ino: u64, here: i64, shown: i64) {
        let mut ctimes = self.shared.ctimes.lock().expect("ctimes");
        ctimes.insert(ino, (here, shown));
    }
}

/// Serve `tree` at `folder`, asking `cache` for what files miss.
#[pyfunction]
pub fn mount(py: Python<'_>, tree: PathBuf, folder: PathBuf, cache: PyObject) -> PyResult<Mounted> {
    let shared = Arc::new(Shared {
        tree,
        cache,
        names: RwLock::default(),
        files: Mutex::default(),
        folders: Mutex::default(),
        next: AtomicU64::new(1),
        ctimes: Mutex::default(),
        order: Mutex::default(),
        started: Instant::now(),
        used: AtomicU64::new(0),
        asked: AtomicUsize::new(0),
        gone: AtomicBool::new(false),
    });
    let mut config = Config::default();
    config.mount_options = vec![
        MountOption::FSName("carryon".into()),
        MountOption::DefaultPermissions,
    ];
    config.n_threads = Some(THREADS);
    config.clone_fd = true;
    let folder_shown = Folder(shared.clone());
    let session = py.allow_threads(|| fuser::spawn_mount(folder_shown, &folder, &config))?;
    Ok(Mounted {
        shared,
        session: Mutex::new(Some(session)),
    })
}

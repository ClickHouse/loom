use crate::Error;
use serde_json::json;
use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::mpsc,
    thread,
    time::{Duration, Instant, SystemTime},
};

const STALE: Duration = Duration::from_secs(60);

fn owner(path: &Path) -> String {
    fs::read_to_string(path.join("owner")).unwrap_or_default()
}
fn age(path: &Path) -> Duration {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| SystemTime::now().duration_since(t).ok())
        .unwrap_or_default()
}
fn touch(path: &Path) -> io::Result<()> {
    // Path-based directory timestamps must work on Windows and the minimum Rust version.
    #[allow(deprecated)]
    filetime::set_file_mtime(
        path,
        filetime::FileTime::from_system_time(SystemTime::now()),
    )
}
fn private_dir(path: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)?;
    if let Err(error) = touch(path) {
        let _ = fs::remove_dir(path);
        return Err(error);
    }
    Ok(())
}
fn publish(tmp: &Path, path: &Path) -> io::Result<()> {
    // Writing the owner restores the file server's mtime; publish our clock instead.
    touch(tmp)?;
    fs::rename(tmp, path)
}
fn stale(path: &Path, held: &str, host: &str) -> bool {
    let age = age(path);
    if age > STALE {
        return true;
    }
    if age <= Duration::from_secs(20) {
        return false;
    }
    #[cfg(unix)]
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(held) {
        if value["host"].as_str() == Some(host) {
            if let Some(pid) = value["pid"]
                .as_u64()
                .filter(|p| *p > 0 && *p <= i32::MAX as u64)
            {
                // Signal zero checks existence without signalling the process.
                return unsafe { libc::kill(pid as i32, 0) } == -1
                    && io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH);
            }
        }
    }
    let _ = (held, host);
    false
}
fn remove(path: &Path) -> io::Result<()> {
    let tomb = path.with_file_name(format!(
        ".credentials.lock.d.{}.stale",
        uuid::Uuid::new_v4()
    ));
    match fs::rename(path, &tomb) {
        Ok(()) => fs::remove_dir_all(tomb),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

/// Directory protocol shared with the Python and TypeScript SDKs.
pub(crate) struct CredentialLock {
    path: PathBuf,
    owner: String,
    stop: Option<mpsc::Sender<()>>,
    beat: Option<thread::JoinHandle<()>>,
}

pub(crate) struct WriteClaim(PathBuf);
impl Drop for WriteClaim {
    fn drop(&mut self) {
        let _ = fs::remove_dir(&self.0);
    }
}

impl CredentialLock {
    /// Fence writes against a stale-lock takeover, using the same claim as breakers.
    pub(crate) fn claim_write(&self) -> Result<WriteClaim, Error> {
        let claim = self.path.with_file_name(".credentials.lock.d.breaking");
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match private_dir(&claim) {
                Ok(()) => break,
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists && Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(_) => return Err(failure()),
            }
        }
        let claim = WriteClaim(claim);
        if owner(&self.path) != self.owner {
            return Err(Error::Configuration(
                "credentials lock ownership was lost; run `loom login` again".into(),
            ));
        }
        touch(&self.path).map_err(|_| failure())?;
        Ok(claim)
    }
    pub(crate) fn acquire(parent: &Path, deadline: Instant) -> Result<Self, Error> {
        let mut directories = fs::DirBuilder::new();
        directories.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            directories.mode(0o700);
        }
        directories.create(parent).map_err(|_| failure())?;
        let path = parent.join(".credentials.lock.d");
        let host = hostname::get()
            .map_err(|_| failure())?
            .to_string_lossy()
            .into_owned();
        let held = json!({"pid": std::process::id(), "host": host,
            "time": SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).unwrap_or_default().as_secs_f64(),
            "nonce": uuid::Uuid::new_v4().to_string()}).to_string();
        let mut busy_tries = 0;
        loop {
            if Instant::now() >= deadline {
                return Err(Error::Configuration("credentials lock timed out".into()));
            }
            let tmp = parent.join(format!(".credentials.lock.d.{}.tmp", uuid::Uuid::new_v4()));
            private_dir(&tmp).map_err(|_| failure())?;
            if fs::write(tmp.join("owner"), &held).is_err() {
                let _ = fs::remove_dir_all(&tmp);
                return Err(failure());
            }
            let result = publish(&tmp, &path);
            let _ = fs::remove_dir_all(&tmp);
            if result.is_ok() {
                break;
            }
            if !path.exists() {
                // A holder can release after rename refused its nonempty directory.
                let kind = result.as_ref().unwrap_err().kind();
                if matches!(
                    kind,
                    io::ErrorKind::AlreadyExists | io::ErrorKind::DirectoryNotEmpty
                ) {
                    continue;
                }
                // Windows scanners and a just-released directory can refuse rename.
                if matches!(
                    kind,
                    io::ErrorKind::PermissionDenied | io::ErrorKind::ResourceBusy
                ) {
                    busy_tries += 1;
                    if busy_tries < 5 {
                        thread::sleep(Duration::from_millis(20));
                        continue;
                    }
                }
                return Err(failure());
            }
            busy_tries = 0;
            let previous = owner(&path);
            if stale(&path, &previous, &host) {
                let claim = parent.join(".credentials.lock.d.breaking");
                if private_dir(&claim).is_ok() {
                    if owner(&path) == previous && stale(&path, &previous, &host) {
                        let result = remove(&path);
                        let _ = fs::remove_dir(&claim);
                        result.map_err(|_| failure())?;
                    } else {
                        let _ = fs::remove_dir(&claim);
                    }
                } else if age(&claim) > STALE {
                    // Rename a dead breaker's claim before removing it.
                    let tomb = parent.join(format!(
                        ".credentials.lock.d.{}.stale",
                        uuid::Uuid::new_v4()
                    ));
                    if fs::rename(&claim, &tomb).is_ok() {
                        let _ = fs::remove_dir_all(tomb);
                    }
                }
            }
            thread::sleep(Duration::from_millis(20));
        }
        let (stop, stopped) = mpsc::channel();
        let beat_path = path.clone();
        let beat_owner = held.clone();
        let mut lock = Self {
            path,
            owner: held,
            stop: Some(stop),
            beat: None,
        };
        lock.beat = Some(
            thread::Builder::new()
                .name("loom-credential-heartbeat".into())
                .spawn(move || {
                    while stopped.recv_timeout(Duration::from_secs(10))
                        == Err(mpsc::RecvTimeoutError::Timeout)
                    {
                        if owner(&beat_path) == beat_owner {
                            let _ = touch(&beat_path);
                        }
                    }
                })
                .map_err(|_| failure())?,
        );
        Ok(lock)
    }
}
impl Drop for CredentialLock {
    fn drop(&mut self) {
        self.stop.take();
        if let Some(beat) = self.beat.take() {
            let _ = beat.join();
        }
        let claim = self.path.with_file_name(".credentials.lock.d.breaking");
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match private_dir(&claim) {
                Ok(()) => break,
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists && Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(_) => return,
            }
        }
        if owner(&self.path) == self.owner {
            let _ = remove(&self.path);
        }
        let _ = fs::remove_dir(claim);
    }
}
fn failure() -> Error {
    Error::Configuration("cannot acquire or release credentials lock".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn publishing_uses_client_clock_instead_of_skewed_filesystem_clock() {
        let dir = tempfile::tempdir().unwrap();
        let tmp = dir.path().join("private");
        let path = dir.path().join(".credentials.lock.d");
        private_dir(&tmp).unwrap();
        let held = r#"{"pid":123,"host":"foreign","time":0}"#;
        fs::write(tmp.join("owner"), held).unwrap();
        #[allow(deprecated)]
        filetime::set_file_mtime(
            &tmp,
            filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(3600)),
        )
        .unwrap();
        publish(&tmp, &path).unwrap();
        assert!(!stale(&path, held, "foreign"));
        assert!(age(&path) < Duration::from_secs(5));
    }

    #[test]
    fn shared_directory_lock_serializes_contending_threads() {
        use std::sync::{
            atomic::{AtomicUsize, Ordering},
            Arc, Barrier,
        };
        let dir = tempfile::tempdir().unwrap();
        let path = Arc::new(dir.path().to_owned());
        let entrants = Arc::new(AtomicUsize::new(0));
        let barrier = Arc::new(Barrier::new(8));
        let workers: Vec<_> = (0..8)
            .map(|_| {
                let (path, entrants, barrier) = (path.clone(), entrants.clone(), barrier.clone());
                thread::spawn(move || {
                    barrier.wait();
                    for _ in 0..25 {
                        let _lock =
                            CredentialLock::acquire(&path, Instant::now() + Duration::from_secs(5))
                                .unwrap();
                        assert_eq!(entrants.fetch_add(1, Ordering::SeqCst), 0);
                        thread::yield_now();
                        assert_eq!(entrants.fetch_sub(1, Ordering::SeqCst), 1);
                    }
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
        assert_eq!(entrants.load(Ordering::SeqCst), 0);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn lock_wait_has_a_deadline_and_does_not_remove_live_owner() {
        let dir = tempfile::tempdir().unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let held = owner(&lock.path);
        let blocked = CredentialLock::acquire(dir.path(), Instant::now());
        assert!(blocked.is_err());
        assert_eq!(owner(&lock.path), held);
        drop(lock);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn lost_owner_cannot_write_or_release_a_successor() {
        let dir = tempfile::tempdir().unwrap();
        let first =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        remove(&first.path).unwrap();
        let second =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let held = owner(&second.path);
        assert!(first.claim_write().is_err());
        drop(first);
        assert_eq!(owner(&second.path), held);
        drop(second);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn stale_foreign_lock_is_removed_under_breaker_claim() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".credentials.lock.d");
        private_dir(&path).unwrap();
        fs::write(
            path.join("owner"),
            r#"{"pid":123,"host":"foreign","time":0}"#,
        )
        .unwrap();
        #[allow(deprecated)]
        filetime::set_file_mtime(
            &path,
            filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(61)),
        )
        .unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        assert_ne!(owner(&path), r#"{"pid":123,"host":"foreign","time":0}"#);
        drop(lock);
        assert!(!path.exists());
        assert!(!dir.path().join(".credentials.lock.d.breaking").exists());
    }
}

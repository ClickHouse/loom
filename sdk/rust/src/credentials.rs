use crate::{credentials_lock::CredentialLock, CredentialFuture, CredentialProvider, Error};
use reqwest::{blocking::Client, redirect::Policy, Url};
use serde_json::Value;
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime},
};

/// A login profile in the credentials file shared with the Python and TypeScript SDKs.
///
/// The server binding is checked again under the shared lock before every use.
/// Refreshing runs on a worker which finishes saving even if its caller is cancelled.
#[derive(Clone)]
pub struct StoredLogin {
    path: PathBuf,
    profile: String,
    server: String,
}
impl std::fmt::Debug for StoredLogin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StoredLogin").finish_non_exhaustive()
    }
}

impl StoredLogin {
    pub fn from_file(path: impl Into<PathBuf>, profile: impl Into<String>) -> Result<Self, Error> {
        let path = path.into();
        let profile = profile.into();
        let data = read(&path)?;
        let entry = entry(&data, &profile)?;
        let server = entry["server"].as_str().ok_or_else(login_required)?;
        let server = validate_server(server)?;
        Ok(Self {
            path,
            profile,
            server: server.as_str().trim_end_matches('/').to_owned(),
        })
    }

    pub fn profile(profile: impl Into<String>) -> Result<Self, Error> {
        Self::from_file(default_path()?, profile)
    }

    pub fn server(&self) -> &str {
        &self.server
    }

    pub(crate) fn discover(server: &str) -> Result<Option<Self>, Error> {
        let path = match default_path() {
            Ok(path) => path,
            Err(_) => return Ok(None),
        };
        if !path.exists() {
            return Ok(None);
        }
        let name = std::env::var("LOOM_PROFILE")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "default".into());
        let data = read(&path)?;
        let Some(entry) = data["profiles"].get(name.trim()) else {
            return Ok(None);
        };
        if !entry["server"]
            .as_str()
            .is_some_and(|stored| same_server(stored, server))
        {
            return Ok(None);
        }
        Self::from_file(path, name.trim()).map(Some)
    }

    fn obtain(&self, rejected: Option<&str>) -> Result<String, Error> {
        let deadline = Instant::now() + Duration::from_secs(90);
        let parent = self
            .path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let lock = CredentialLock::acquire(parent, deadline)?;
        let mut data = read(&self.path)?;
        let mut stored = entry(&data, &self.profile)?.clone();
        if !stored["server"]
            .as_str()
            .is_some_and(|stored| same_server(stored, &self.server))
        {
            return Err(Error::Configuration(
                "login profile belongs to another server".into(),
            ));
        }
        let access = stored["access_token"].as_str().unwrap_or_default();
        let expires = stored["expires_at"].as_f64().unwrap_or_default();
        if !access.is_empty()
            && expires.is_finite()
            && expires > now() + 60.0
            && rejected != Some(access)
        {
            return Ok(access.to_owned());
        }
        let refresh = stored["refresh_token"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(login_required)?
            .to_owned();
        let http = Client::builder()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            .build()
            .map_err(|_| refresh_failed())?;
        let timeout = match left(deadline, 30) {
            Ok(timeout) => timeout,
            Err(_) => return unavailable(&stored, rejected),
        };
        let meta = match http
            .get(format!(
                "{}/.well-known/oauth-authorization-server",
                self.server
            ))
            .timeout(timeout)
            .send()
        {
            Ok(meta) => meta,
            Err(_) => return unavailable(&stored, rejected),
        };
        if !meta.status().is_success() {
            if meta.status().as_u16() == 404
                || meta.status().as_u16() == 429
                || meta.status().is_server_error()
            {
                return unavailable(&stored, rejected);
            }
            return Err(login_required());
        }
        let meta: Value = match meta.json() {
            Ok(meta) => meta,
            Err(_) => return unavailable(&stored, rejected),
        };
        let base = validate_server(&self.server)?;
        for key in ["device_authorization_endpoint", "token_endpoint"] {
            let Some(endpoint) = meta[key].as_str() else {
                return unavailable(&stored, rejected);
            };
            let endpoint = validate_server(endpoint)?;
            if endpoint.origin() != base.origin() {
                return Err(Error::Configuration(
                    "OAuth endpoint belongs to another server".into(),
                ));
            }
        }
        let endpoint = meta["token_endpoint"].as_str().ok_or_else(refresh_failed)?;
        let timeout = match left(deadline, 60) {
            Ok(timeout) => timeout,
            Err(_) => return unavailable(&stored, rejected),
        };
        let response = http
            .post(endpoint)
            .timeout(timeout)
            .form(&[
                ("grant_type", "refresh_token"),
                ("refresh_token", &refresh),
                ("client_id", "loom-cli"),
            ])
            .send();
        let response = match response {
            Ok(response) => response,
            Err(_) => return unavailable(&stored, rejected),
        };
        let status = response.status();
        let marked = response.headers().contains_key("loom-sessions");
        // Old builds cannot know a session minted by a newer build.
        if stored["marked"].as_bool() == Some(true) && status.is_client_error() && !marked {
            return unavailable(&stored, rejected);
        }
        if status.as_u16() == 429 || status.is_server_error() {
            return unavailable(&stored, rejected);
        }
        let answer: Value = match response.json() {
            Ok(answer) => answer,
            Err(_) if status.as_u16() == 200 => return unavailable(&stored, rejected),
            Err(_) => Value::Null,
        };
        if status.as_u16() == 400 && answer["error"] == "invalid_grant" {
            if let Some(profiles) = data["profiles"].as_object_mut() {
                profiles.remove(&self.profile);
            }
            write(&self.path, &data, &lock)?;
            return Err(login_required());
        }
        if status.as_u16() != 200 {
            return Err(login_required());
        }
        if !answer.is_object() {
            return unavailable(&stored, rejected);
        }
        let access = answer["access_token"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(login_required)?;
        let refresh = answer["refresh_token"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(login_required)?;
        crate::auth::Auth::header(access)?;
        let expires = answer
            .get("expires_in")
            .map_or(Some(3600), Value::as_u64)
            .filter(|seconds| *seconds > 0 && *seconds <= i64::MAX as u64)
            .ok_or_else(login_required)?;
        stored["access_token"] = access.into();
        stored["refresh_token"] = refresh.into();
        stored["expires_at"] = serde_json::json!(now() + expires as f64);
        stored["marked"] = serde_json::json!(marked || stored["marked"].as_bool() == Some(true));
        data["profiles"][&self.profile] = stored;
        write(&self.path, &data, &lock)?;
        Ok(access.to_owned())
    }

    fn run(&self, rejected: Option<String>) -> CredentialFuture<'_> {
        let login = self.clone();
        Box::pin(async move {
            tokio::task::spawn_blocking(move || login.obtain(rejected.as_deref()))
                .await
                .map_err(|_| login_required())?
        })
    }
}
impl CredentialProvider for StoredLogin {
    fn server(&self) -> Option<&str> {
        Some(&self.server)
    }
    fn token(&self) -> CredentialFuture<'_> {
        self.run(None)
    }
    fn refresh<'a>(&'a self, rejected: &'a str) -> CredentialFuture<'a> {
        self.run(Some(rejected.to_owned()))
    }
}

pub(crate) fn default_path() -> Result<PathBuf, Error> {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(|home| PathBuf::from(home).join(".loom/credentials"))
        .ok_or_else(|| Error::Configuration("cannot locate login credentials directory".into()))
}
fn validate_server(server: &str) -> Result<Url, Error> {
    let url =
        Url::parse(server).map_err(|_| Error::Configuration("invalid login server URL".into()))?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(Error::Configuration("invalid login server URL".into()));
    }
    Ok(url)
}

pub(crate) fn same_server(a: &str, b: &str) -> bool {
    let (Ok(a), Ok(b)) = (validate_server(a), validate_server(b)) else {
        return false;
    };
    a.origin() == b.origin() && a.path().trim_end_matches('/') == b.path().trim_end_matches('/')
}
fn read(path: &Path) -> Result<Value, Error> {
    let data: Value = serde_json::from_slice(&fs::read(path).map_err(|_| login_required())?)
        .map_err(|_| login_required())?;
    if !data["profiles"].is_object() {
        return Err(login_required());
    }
    Ok(data)
}
fn entry<'a>(data: &'a Value, profile: &str) -> Result<&'a Value, Error> {
    data["profiles"]
        .get(profile)
        .filter(|e| e.is_object())
        .ok_or_else(login_required)
}
fn write(path: &Path, data: &Value, lock: &CredentialLock) -> Result<(), Error> {
    let _claim = lock.claim_write()?;
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut tmp = tempfile::NamedTempFile::new_in(parent).map_err(|_| save_failed())?;
    serde_json::to_writer(&mut tmp, data).map_err(|_| save_failed())?;
    tmp.flush().map_err(|_| save_failed())?;
    tmp.as_file().sync_all().map_err(|_| save_failed())?;
    tmp.persist(path).map_err(|_| save_failed())?;
    Ok(())
}
fn now() -> f64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn left(deadline: Instant, seconds: u64) -> Result<Duration, Error> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        Err(refresh_failed())
    } else {
        Ok(remaining.min(Duration::from_secs(seconds)))
    }
}
fn login_required() -> Error {
    Error::Credentials {
        message: "login session is unavailable; run `loom login` again".into(),
        retryable: false,
    }
}
fn refresh_failed() -> Error {
    Error::Credentials {
        message: "login refresh is unavailable; retry later".into(),
        retryable: true,
    }
}
fn unavailable(stored: &Value, rejected: Option<&str>) -> Result<String, Error> {
    let access = stored["access_token"].as_str().unwrap_or_default();
    let expires = stored["expires_at"].as_f64().unwrap_or_default();
    // Check after the failure: a token live before the refresh may have expired.
    if !access.is_empty() && expires.is_finite() && expires > now() && rejected != Some(access) {
        Ok(access.to_owned())
    } else {
        Err(refresh_failed())
    }
}
fn save_failed() -> Error {
    Error::Configuration("cannot save login credentials; run `loom login` again".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn server_identity_normalizes_origin_and_preserves_base_path() {
        for (a, b) in [
            ("https://example.test", "HTTPS://EXAMPLE.TEST:443/"),
            ("http://example.test:80/base/", "http://example.test/base"),
            ("https://éxample.test", "https://xn--xample-9ua.test"),
        ] {
            assert!(same_server(a, b), "{a}, {b}");
        }
        for other in [
            "http://example.test",
            "https://other.test",
            "https://example.test:8443",
            "https://example.test/base",
            "https://user@example.test",
            "https://example.test?secret=1",
        ] {
            assert!(!same_server("https://example.test", other), "{other}");
        }
    }
}

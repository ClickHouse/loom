use crate::{token::decode_token_claims, Error, TokenClaims};
use reqwest::header::HeaderValue;
use std::{
    future::Future,
    pin::Pin,
    sync::{Arc, RwLock},
};
use tokio::sync::Mutex;

/// An asynchronous credential result. Implementations must not print tokens in errors.
pub type CredentialFuture<'a> = Pin<Box<dyn Future<Output = Result<String, Error>> + Send + 'a>>;

/// Supplies the current bearer token and replaces a token rejected with HTTP 401.
///
/// An empty token sends no authorization header. `refresh` must return the latest
/// token, including when another caller has already replaced `rejected`.
/// Acquisition and replacement finish after caller cancellation while the
/// runtime remains alive. Providers must bound their own acquisition time.
pub trait CredentialProvider: Send + Sync + 'static {
    /// A server binding for credential sources which cannot be used elsewhere.
    fn server(&self) -> Option<&str> {
        None
    }

    fn token(&self) -> CredentialFuture<'_>;

    fn refresh<'a>(&'a self, _rejected: &'a str) -> CredentialFuture<'a> {
        self.token()
    }
}

impl<T: CredentialProvider + ?Sized> CredentialProvider for Arc<T> {
    fn server(&self) -> Option<&str> {
        (**self).server()
    }
    fn token(&self) -> CredentialFuture<'_> {
        (**self).token()
    }
    fn refresh<'a>(&'a self, rejected: &'a str) -> CredentialFuture<'a> {
        (**self).refresh(rejected)
    }
}

pub(crate) struct Auth {
    provider: Option<Arc<dyn CredentialProvider>>,
    state: RwLock<(u64, String)>,
    flight: Mutex<()>,
}

impl Auth {
    pub(crate) fn new(
        token: String,
        provider: Option<Arc<dyn CredentialProvider>>,
    ) -> Result<Arc<Self>, Error> {
        let token = token.trim().to_owned();
        Self::header(&token)?;
        Ok(Arc::new(Self {
            provider,
            state: RwLock::new((0, token)),
            flight: Mutex::new(()),
        }))
    }

    pub(crate) fn snapshot(&self) -> (u64, Option<TokenClaims>) {
        let state = self.state.read().unwrap_or_else(|e| e.into_inner());
        (state.0, decode_token_claims(Some(&state.1)))
    }

    fn save(&self, token: String) -> Result<String, Error> {
        Self::header(&token)?;
        let token = token.trim().to_owned();
        let mut state = self.state.write().unwrap_or_else(|e| e.into_inner());
        if state.1 != token {
            state.0 += 1;
            state.1.clone_from(&token);
        }
        Ok(token)
    }

    pub(crate) async fn token(self: &Arc<Self>) -> Result<String, Error> {
        self.acquire(None).await
    }

    async fn acquire(self: &Arc<Self>, rejected: Option<String>) -> Result<String, Error> {
        let Some(provider) = self.provider.clone() else {
            return Ok(self
                .state
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .1
                .clone());
        };
        let auth = self.clone();
        // Keep acquisition and persistence alive after the awaiting call is cancelled.
        tokio::spawn(async move {
            let _flight = auth.flight.lock().await;
            let token = match rejected {
                Some(rejected) => provider.refresh(&rejected).await?,
                None => provider.token().await?,
            };
            auth.save(token)
        })
        .await
        .map_err(|_| Error::Configuration("credential worker stopped".into()))?
    }

    pub(crate) async fn refresh(self: &Arc<Self>, rejected: &str) -> Result<Option<String>, Error> {
        if self.provider.is_none() {
            return Ok(None);
        }
        // A changed cache entry can itself have been invalidated outside this client.
        let token = self.acquire(Some(rejected.to_owned())).await?;
        Ok((token != rejected).then_some(token))
    }

    pub(crate) fn header(token: &str) -> Result<Option<HeaderValue>, Error> {
        if token.trim().is_empty() {
            return Ok(None);
        }
        let mut header = HeaderValue::from_str(&format!("Bearer {}", token.trim()))
            .map_err(|_| Error::Configuration("invalid bearer token".into()))?;
        header.set_sensitive(true);
        Ok(Some(header))
    }
}

use std::sync::atomic::{AtomicBool, Ordering};

use clickhouse_loom::{SessionProtectionState, SessionProtectionStore};

type StoreError = Box<dyn std::error::Error + Send + Sync>;

/// A session protection store whose state is held in memory, one for each client. A
/// deployment that holds a mirror refuses a session-content call of a client that declares
/// no session protection, so each client of the live tests binds a store and declares.
#[derive(Default)]
pub(super) struct LiveStore {
    protected: AtomicBool,
}

impl SessionProtectionStore for LiveStore {
    fn read(&self) -> Result<SessionProtectionState, StoreError> {
        Ok(if self.protected.load(Ordering::SeqCst) {
            SessionProtectionState::Protected
        } else {
            SessionProtectionState::Clean
        })
    }

    fn mark(&self) -> Result<(), StoreError> {
        self.protected.store(true, Ordering::SeqCst);
        Ok(())
    }
}

use std::{collections::HashSet, future::Future, pin::Pin};

use crate::call::ReplyCut;
use crate::{
    AuditListInput, AuditListOutput, CallFailure, CallOptions, CallResult, Client,
    ConversationListInput, ConversationListOutput, Error, KnowledgeListInput, KnowledgeListOutput,
};

type PageFuture<Page> = Pin<Box<dyn Future<Output = Result<CallResult<Page>, CallFailure>> + Send>>;
type PageFetcher<Page> = dyn Fn(Option<String>) -> PageFuture<Page> + Send + Sync;

/// A cursor-based read that fetches a full response page on demand.
#[must_use = "pages are only fetched when next_page is awaited"]
pub struct CursorPages<Page> {
    fetch: Box<PageFetcher<Page>>,
    next_cursor: fn(&Page) -> Option<&str>,
    pending: Option<Option<String>>,
    seen: HashSet<String>,
}

impl<Page> CursorPages<Page> {
    fn new<FetchFuture>(
        initial: Option<String>,
        fetch: impl Fn(Option<String>) -> FetchFuture + Send + Sync + 'static,
        next_cursor: fn(&Page) -> Option<&str>,
    ) -> Self
    where
        FetchFuture: Future<Output = Result<CallResult<Page>, CallFailure>> + Send + 'static,
    {
        Self {
            fetch: Box::new(move |cursor| Box::pin(fetch(cursor))),
            next_cursor,
            pending: Some(initial),
            seen: HashSet::new(),
        }
    }

    /// Fetch the next page without prefetching later pages.
    ///
    /// An empty page is still a page. Without a usable continuation cursor, a
    /// complete page ends the walk and a truncated page returns
    /// [`Error::TruncatedPage`]. An error leaves the cursor unchanged.
    pub async fn next_page(&mut self) -> Result<Option<Page>, Error> {
        let Some(cursor) = self.pending.as_ref() else {
            return Ok(None);
        };
        let CallResult {
            data: page,
            metadata,
        } = (self.fetch)(cursor.clone())
            .await
            .map_err(|failure| failure.error)?;
        let next = (self.next_cursor)(&page).filter(|next| {
            !next.is_empty() && cursor.as_deref() != Some(*next) && !self.seen.contains(*next)
        });
        match metadata.reply_cut {
            ReplyCut::Unresumable => return Err(Error::TruncatedPage),
            ReplyCut::Resumable if next.is_none() => return Err(Error::TruncatedPage),
            _ => {}
        }
        if let Some(Some(cursor)) = self.pending.take() {
            self.seen.insert(cursor);
        }
        self.pending = next.map(|next| Some(next.to_owned()));
        Ok(Some(page))
    }
}

impl Client {
    /// Walk `knowledge.list` pages, starting at the request's cursor if set.
    pub fn knowledge_list_pages(
        &self,
        request: KnowledgeListInput,
    ) -> CursorPages<KnowledgeListOutput> {
        let client = self.clone();
        CursorPages::new(
            request.cursor.clone().flatten(),
            move |cursor| {
                let client = client.clone();
                let mut request = request.clone();
                if let Some(cursor) = cursor {
                    request.cursor = Some(Some(cursor));
                }
                async move {
                    client
                        .knowledge_list_with_options(request, CallOptions::default())
                        .await
                }
            },
            |page| page.next_cursor.as_deref(),
        )
    }

    /// Walk `conversation.list` pages, starting at the request's cursor if set.
    pub fn conversation_list_pages(
        &self,
        request: ConversationListInput,
    ) -> CursorPages<ConversationListOutput> {
        let client = self.clone();
        CursorPages::new(
            request.cursor.clone().flatten(),
            move |cursor| {
                let client = client.clone();
                let mut request = request.clone();
                if let Some(cursor) = cursor {
                    request.cursor = Some(Some(cursor));
                }
                async move {
                    client
                        .conversation_list_with_options(request, CallOptions::default())
                        .await
                }
            },
            |page| page.next_cursor.as_deref(),
        )
    }

    /// Walk `audit.list` pages, starting at the request's cursor if set.
    pub fn audit_list_pages(&self, request: AuditListInput) -> CursorPages<AuditListOutput> {
        let client = self.clone();
        CursorPages::new(
            request.cursor.clone().flatten(),
            move |cursor| {
                let client = client.clone();
                let mut request = request.clone();
                if let Some(cursor) = cursor {
                    request.cursor = Some(Some(cursor));
                }
                async move {
                    client
                        .audit_list_with_options(request, CallOptions::default())
                        .await
                }
            },
            |page| page.next_cursor.as_deref(),
        )
    }
}

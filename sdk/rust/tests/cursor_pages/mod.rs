use super::*;
use clickhouse_loom::{
    AuditListInput, ConversationListInput, KnowledgeListInput, KnowledgeListInputDelimiter,
    KnowledgeListInputOrder,
};

#[tokio::test]
async fn knowledge_pages_are_lazy_and_keep_page_metadata() {
    let server = Server::new(vec![
        response(
            200,
            json!({
                "rows": [],
                "prefixes": [{"namespace": "ns", "prefix": "docs/guide/", "documents": 2}],
                "next_cursor": "page-two"
            }),
            "",
        ),
        response(200, json!({"rows": [], "next_cursor": null}), ""),
    ]);
    let mut pages = server.client().knowledge_list_pages(
        KnowledgeListInput::new()
            .uri_prefix(["docs/"])
            .delimiter(KnowledgeListInputDelimiter::Solidus)
            .limit(2),
    );
    assert!(server.requests.lock().await.try_recv().is_err());

    let page = pages.next_page().await.unwrap().unwrap();
    assert!(page.rows.is_empty());
    assert_eq!(page.prefixes[0].prefix, "docs/guide/");
    let first = server.request().await;
    assert_eq!(first.line, "POST /v1/knowledge.list HTTP/1.1");
    assert!(first.body.get("cursor").is_none());
    assert_eq!(first.body["uri_prefix"], json!(["docs/"]));
    assert_eq!(first.body["delimiter"], "/");

    assert!(pages.next_page().await.unwrap().is_some());
    let mut expected = first.body;
    expected["cursor"] = json!("page-two");
    assert_eq!(server.request().await.body, expected);
    assert!(pages.next_page().await.unwrap().is_none());
    assert!(pages.next_page().await.unwrap().is_none());
}

#[tokio::test]
async fn knowledge_pages_continue_after_a_resumable_cut() {
    let server = Server::new(vec![
        response(
            200,
            json!({
                "rows": [{"source_uri": "docs/first.md"}],
                "truncated": true,
                "cut": {
                    "reason": "reply_budget", "dropped": 2,
                    "next": {"op": "knowledge.list", "arguments": {"cursor": "after-first"}}
                },
                "ignored_args": null,
                "next_cursor": "after-first"
            }),
            "",
        ),
        response(200, json!({"rows": [], "next_cursor": null}), ""),
    ]);
    let mut pages = server
        .client()
        .knowledge_list_pages(KnowledgeListInput::new().limit(3).reply_chars(1500));

    let first = pages.next_page().await.unwrap().unwrap();
    assert_eq!(first.rows[0].source_uri.as_deref(), Some("docs/first.md"));
    let first = server.request().await;
    assert!(first.body.get("cursor").is_none());

    assert!(pages.next_page().await.unwrap().is_some());
    let mut expected = first.body;
    expected["cursor"] = json!("after-first");
    assert_eq!(server.request().await.body, expected);
    assert!(pages.next_page().await.unwrap().is_none());
}

#[tokio::test]
async fn knowledge_pages_report_a_cut_without_a_resume_cursor() {
    let server = Server::new(vec![
        response(
            200,
            json!({
                "rows": [{"source_uri": "docs/second.md"}],
                "truncated": true,
                "cut": {"reason": "reply_budget", "dropped": 2},
                "next_cursor": null
            }),
            "",
        ),
        response(200, json!({"rows": [], "next_cursor": null}), ""),
    ]);
    let mut pages = server.client().knowledge_list_pages(
        KnowledgeListInput::new()
            .order(KnowledgeListInputOrder::StaleSince)
            .limit(3)
            .reply_chars(1500)
            .cursor("after-first"),
    );

    assert!(matches!(pages.next_page().await, Err(Error::TruncatedPage)));
    let failed = server.request().await;
    assert_eq!(failed.body["cursor"], "after-first");
    assert!(pages.next_page().await.unwrap().is_some());
    assert_eq!(server.request().await.body, failed.body);
    assert!(pages.next_page().await.unwrap().is_none());
}

#[tokio::test]
async fn conversation_and_audit_pages_reject_cursors_past_dropped_rows() {
    let cut_page = json!({
        "rows": [], "next_cursor": "after-uncut-page", "truncated": true,
        "cut": {"reason": "reply_budget", "dropped": 6}
    });
    let mut audit_cut_page = cut_page.clone();
    audit_cut_page["ignored_args"] = Value::Null;
    let server = Server::new(vec![
        response(200, &cut_page, ""),
        response(200, &audit_cut_page, ""),
        response(200, json!({"rows": [], "next_cursor": null}), ""),
    ]);
    let client = server.client();
    let mut conversation =
        client.conversation_list_pages(ConversationListInput::new("thread").reply_chars(1500));
    let mut audit = client.audit_list_pages(AuditListInput::new().reply_chars(1500));

    let conversation_result = conversation.next_page().await;
    assert!(matches!(conversation_result, Err(Error::TruncatedPage)));
    assert_eq!(
        server.request().await.line,
        "POST /v1/conversation.list HTTP/1.1"
    );
    let audit_result = audit.next_page().await;
    assert!(matches!(audit_result, Err(Error::TruncatedPage)));
    let failed = server.request().await;
    assert_eq!(failed.line, "POST /v1/audit.list HTTP/1.1");
    assert!(audit.next_page().await.unwrap().is_some());
    assert_eq!(server.request().await.body, failed.body);
    assert!(audit.next_page().await.unwrap().is_none());
}

#[tokio::test]
async fn knowledge_pages_reject_a_continuation_for_a_different_op_or_cursor() {
    for (op, cursor) in [
        ("conversation.list", "after-first"),
        ("knowledge.list", "after-uncut-page"),
    ] {
        let server = Server::new(vec![response(
            200,
            json!({
                "rows": [{"source_uri": "docs/first.md"}],
                "truncated": true,
                "cut": {
                    "reason": "reply_budget", "dropped": 2,
                    "next": {"op": op, "arguments": {"cursor": cursor}}
                },
                "next_cursor": "after-first"
            }),
            "",
        )]);
        let mut pages = server
            .client()
            .knowledge_list_pages(KnowledgeListInput::new().reply_chars(1500));
        assert!(matches!(pages.next_page().await, Err(Error::TruncatedPage)));
    }
}

#[tokio::test]
async fn conversation_pages_start_at_the_requested_cursor_and_stop_at_a_cycle() {
    let server = Server::new(vec![
        response(200, json!({"rows": [], "next_cursor": "page-three"}), ""),
        response(200, json!({"rows": [], "next_cursor": "page-two"}), ""),
    ]);
    let mut pages = server.client().conversation_list_pages(
        ConversationListInput::new("thread")
            .agent("reviewer")
            .cursor("page-two"),
    );

    assert!(pages.next_page().await.unwrap().is_some());
    let first = server.request().await;
    assert_eq!(first.line, "POST /v1/conversation.list HTTP/1.1");
    assert_eq!(first.body["cursor"], "page-two");
    assert_eq!(first.body["thread_id"], "thread");
    assert_eq!(first.body["agent"], "reviewer");

    assert!(pages.next_page().await.unwrap().is_some());
    let mut expected = first.body;
    expected["cursor"] = json!("page-three");
    assert_eq!(server.request().await.body, expected);
    assert!(pages.next_page().await.unwrap().is_none());
}

#[tokio::test]
async fn audit_page_error_keeps_the_cursor_and_can_be_retried() {
    let server = Server::new(vec![
        response(200, json!({"rows": [], "next_cursor": "page-two"}), ""),
        response(
            400,
            json!({"detail": {"message": "invalid request", "code": "BAD_REQUEST"}}),
            "",
        ),
        response(200, json!({"rows": [], "next_cursor": ""}), ""),
    ]);
    let mut pages = server.client().audit_list_pages(
        AuditListInput::new()
            .event_type("memory.deleted")
            .cursor_null(),
    );

    assert!(pages.next_page().await.unwrap().is_some());
    let first = server.request().await;
    assert_eq!(first.line, "POST /v1/audit.list HTTP/1.1");
    assert_eq!(first.body.get("cursor"), Some(&Value::Null));
    assert_eq!(first.body["event_type"], "memory.deleted");

    assert!(matches!(
        pages.next_page().await,
        Err(Error::Api(error)) if error.status == 400 && error.code == "BAD_REQUEST"
    ));
    let mut expected = first.body;
    expected["cursor"] = json!("page-two");
    assert_eq!(server.request().await.body, expected);
    assert!(pages.next_page().await.unwrap().is_some());
    assert_eq!(server.request().await.body, expected);
    assert!(pages.next_page().await.unwrap().is_none());
}

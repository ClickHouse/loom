"""The Java chat memory window sends an op the registry marks session content only through
its automatic client, which sends nothing once the session protection store reads
protected."""

from __future__ import annotations

import re

WINDOW = "sdk/java/src/main/java/com/clickhouse/loom/ConversationWindow.java"

# The op each client method the window calls sends.
METHOD_OPS = {
    "conversationAppend": "conversation.append",
    "conversationCreate": "conversation.create",
    "conversationGet": "conversation.get",
    "conversationDelete": "conversation.delete",
    "conversationThreads": "conversation.threads",
}

# The constructor's two calls choose the automatic client and send nothing.
CONSTRUCTOR_CALLS = {"withAutomaticCapture", "holdsSessionProtection"}


def test_the_java_window_sends_session_content_only_through_its_automatic_client() -> None:
    """`ConversationWindow` holds the client as given in `client` and its automatic copy
    in `writer`. A window op that gains the `session_content` mark fails here until the
    window sends it through `writer`; a method this table lacks fails too."""
    from scripts.codegen.common import session_content_ops
    from server.core.paths import REPO_ROOT

    source = (REPO_ROOT / WINDOW).read_text()
    calls = [
        (field, method)
        for field, method in re.findall(r"\b(client|writer)\.(\w+)\(", source)
        if method not in CONSTRUCTOR_CALLS
    ]
    assert calls, "the window calls no client method"
    unknown = sorted({method for _, method in calls} - METHOD_OPS.keys())
    assert not unknown, f"METHOD_OPS names no op for {unknown}"

    marked = set(session_content_ops())
    by_client = {METHOD_OPS[method] for field, method in calls if field == "client"}
    by_writer = {METHOD_OPS[method] for field, method in calls if field == "writer"}
    assert not by_client & marked, f"sent outside the automatic client: {by_client & marked}"
    assert by_writer <= marked, f"not session content: {by_writer - marked}"
    assert by_writer == {"conversation.append", "conversation.create"}

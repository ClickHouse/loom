"""The message inventory: what `messages.yaml` may hold, and how an entry is rendered."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

import httpx
import pytest
import yaml
from adapters.second import SecondPlatform
from decision_lines import DECISIONS, HISTORY, decided, history_citations
from loom_chat_app import inventory, sources
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.slack import SlackAdapter
from loom_chat_app.adapters.slack.calls import WebApi
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import UiConfig
from loom_chat_app.inventory import InventoryError
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import ir

ENTRY = """
- id: greeting
  trigger: a test
  visibility: thread
  template:
    - text: "Hello {name}."
  example: {name: "Ada"}
"""
BUTTON = """
- id: working
  trigger: a test
  visibility: thread
  template:
    - text: "{label}"
  buttons:
    - {text: "Stop", action: stop, value: "{stop}", style: danger}
  example: {label: "Reading", stop: "turn-1"}
"""


@dataclass
class Recording(MemoryPlatform):
    """The in-memory platform, keeping each document it rendered and what it returned."""

    rendered: list[tuple[ir.Document, ir.Payload]] = field(default_factory=list)

    def render(self, doc: ir.Document) -> ir.Payload:
        payload = ir.Payload({"blocks": [repr(n) for n in doc.nodes]}, "fallback", omitted=3)
        self.rendered.append((doc, payload))
        return payload


def test_the_packaged_file_is_a_list_and_each_example_renders() -> None:
    text = resources.files("loom_chat_app").joinpath("messages.yaml").read_text(encoding="utf-8")
    assert isinstance(yaml.safe_load(text), list)
    assert {"answer", "lost_answer"} <= inventory.ids()
    for entry in inventory.load().values():
        if entry.composed:
            continue
        rendered = inventory.render(MemoryPlatform(), entry.id, entry.example)
        assert (rendered.entry, rendered.place, rendered.vars) == (
            entry.id,
            entry.visibility,
            entry.example,
        )


def test_an_entry_fills_its_vars_into_its_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = inventory.parse(
        """
- id: answered
  trigger: a test
  visibility: thread
  template:
    - text: "{answer}"
    - context: "Request {request_id}, {{literal}}"
    - text: "{empty}"
  example: {answer: "Deploys freeze on *Fridays*.", request_id: "req-1", empty: ""}
- id: fixed
  trigger: a test
  visibility: private
  template:
    - text: "Nothing to fill."
"""
    )
    assert entries["fixed"].example == {}
    monkeypatch.setattr(inventory, "load", lambda: entries)
    answered = {"answer": "Deploys freeze on *Fridays*.", "request_id": "req-1", "empty": ""}
    # A text is shown as written, never parsed, and a node that fills in empty is left out.
    assert inventory.document("answered", answered) == ir.Document(
        "answered",
        "thread",
        (
            ir.Paragraph((ir.Text("Deploys freeze on *Fridays*."),)),
            ir.Context((ir.Text("Request req-1, {literal}"),)),
        ),
        answered,
    )
    assert inventory.document("fixed", {}) == ir.Document(
        "fixed", "private", (ir.Paragraph((ir.Text("Nothing to fill."),)),), {}
    )
    assert inventory.text("answered", answered) == (
        "Deploys freeze on *Fridays*.\nRequest req-1, {literal}\n"
    )


@pytest.mark.parametrize(
    ("text", "fault"),
    [
        (ENTRY + ENTRY, "the id greeting appears twice"),
        (ENTRY.replace("text:", "image:"), "an image item names its image, alt and title"),
        (ENTRY.replace("text:", "title:"), "an image item names its image, alt and title"),
        (
            ENTRY.replace('- text: "Hello {name}."', '- {text: "Hello {name}.", context: "x"}'),
            "each template item is one node, or an image with alt and title",
        ),
        (ENTRY.replace("text:", "markdown:"), "a markdown node fills only the operator's text"),
        (ENTRY.replace("visibility: thread", "visibility: thread\n  composed: true"), "composed"),
        (
            ENTRY.replace('  template:\n    - text: "Hello {name}."\n', ""),
            "has a template or buttons",
        ),
        (ENTRY.replace('{name: "Ada"}', "{}"), "the example names exactly the template's vars"),
        (ENTRY.replace('"Ada"}', '"Ada", unused: "x"}'), "exactly the template's vars"),
        (ENTRY.replace("{name}", "{name!r}"), "{name} is not a plain var"),
        (ENTRY.replace("{name}", "{}"), "{} is not a plain var"),
        (ENTRY.replace("visibility: thread", "visibility: everyone"), "0.visibility"),
        (ENTRY.replace("id: greeting", "id: Greeting"), "0.id"),
        (ENTRY.replace("trigger: a test", "trigger: a test\n  colour: red"), "0.colour"),
        ("greeting: {}", "messages refused at the top"),
        (BUTTON.replace("style: danger", "style: loud"), "0.buttons.0.style"),
        (BUTTON.replace("action: stop", "action: Stop it"), "0.buttons.0.action"),
        (BUTTON.replace('value: "{stop}"', 'value: "{stop}", colour: red'), "0.buttons.0.colour"),
        (BUTTON.replace('value: "{stop}"', 'value: "x"'), "exactly the template's vars"),
        (BUTTON + '  words: {queued: "Queued {label}"}\n', "words fill no var"),
        (BUTTON.replace("style: danger", "style: danger, confirm: {title: x}"), "confirm.text"),
        (BUTTON.replace("style: danger", 'label: "{name}"'), "exactly the template's vars"),
        ("- [", "not valid YAML"),
    ],
)
def test_a_faulty_messages_file_is_refused(text: str, fault: str) -> None:
    with pytest.raises(InventoryError, match="^messages refused") as refused:
        inventory.parse(text)
    assert fault in str(refused.value)


def test_a_button_follows_the_nodes_and_an_empty_value_leaves_it_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = inventory.parse(BUTTON)
    monkeypatch.setattr(inventory, "load", lambda: entries)
    shown = inventory.document("working", {"label": "Reading", "stop": "turn-1"})
    reading = ir.Paragraph((ir.Text("Reading"),))
    assert shown.nodes == (reading, ir.Actions((ir.Button("stop", "Stop", "turn-1", "danger"),)))
    plain = inventory.document("working", {"label": "Reading", "stop": ""})
    assert plain.nodes == (reading,)
    assert inventory.render(MemoryPlatform(), "working", plain.vars).body == {"text": "Reading"}


def test_the_progress_words_cover_every_phase_a_step_names() -> None:
    words = inventory.words("progress")
    phases = {"searching", "reading", "querying", "counting", "charting", "answering"}
    assert phases | {"wrapping_up", "queued", "working"} == words.keys()


def test_an_unknown_entry_or_a_missing_var_is_refused() -> None:
    with pytest.raises(InventoryError, match="no message entry nope"):
        inventory.render(MemoryPlatform(), "nope", {})
    with pytest.raises(InventoryError, match="entry lost_answer needs request_id"):
        inventory.render(MemoryPlatform(), "lost_answer", {"answer": "x"})


def test_render_seals_the_payload_the_adapter_returned() -> None:
    adapter = Recording()
    rendered = inventory.render(adapter, "lost_answer", {"request_id": "req-1"})
    [(doc, payload)] = adapter.rendered
    said = "I lost this answer while posting it; please ask again. Request req-1."
    assert doc == ir.Document(
        "lost_answer", "thread", (ir.Paragraph((ir.Text(said),)),), {"request_id": "req-1"}
    )
    assert isinstance(rendered, ir.Rendered)
    assert (rendered.body, rendered.text, rendered.omitted) == (
        payload.body,
        payload.text,
        payload.omitted,
    )
    assert (rendered.entry, rendered.place, rendered.vars) == (doc.entry, doc.place, doc.vars)


PARTS = [
    (ir.Paragraph((ir.Text("Deploys freeze on Fridays [1]."),)),),
    (ir.Context((ir.Text("[1] Calendar"),)),),
]


def test_render_parts_seals_each_message_of_the_composed_answer_with_its_place() -> None:
    adapter = Recording()
    rendered = inventory.render_parts(adapter, "answer", PARTS, {"answer": "x"}, place="dm")
    assert [doc for doc, _ in adapter.rendered] == [
        ir.Document("answer", "dm", PARTS[0], {"answer": "x", "part": "1/2"}),
        ir.Document("answer", "dm", PARTS[1], {"answer": "x", "part": "2/2"}),
    ]
    assert all(isinstance(r, ir.Rendered) and r.entry == "answer" for r in rendered)
    assert [r.vars["part"] for r in rendered] == ["1/2", "2/2"]


def test_a_composed_entry_and_a_template_entry_each_refuse_the_other_s_path() -> None:
    with pytest.raises(InventoryError, match="entry lost_answer is not composed"):
        inventory.render_parts(MemoryPlatform(), "lost_answer", PARTS, {})
    with pytest.raises(InventoryError, match="entry answer has no message to post"):
        inventory.render_parts(MemoryPlatform(), "answer", [], {})
    with pytest.raises(InventoryError, match="entry answer is composed"):
        inventory.render(MemoryPlatform(), "answer", {})
    with pytest.raises(InventoryError, match="entry answer is composed"):
        inventory.text("answer", {})


def _adapters() -> list[Any]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    return [MemoryPlatform(), SecondPlatform(), SlackAdapter(WebApi("b", "a", client=client))]


@pytest.mark.parametrize("platform", _adapters(), ids=lambda a: str(a.name))
def test_every_entry_renders_its_example_as_its_preview_shows_it(platform: Any) -> None:
    for entry in inventory.load().values():
        if entry.composed:
            continue
        rendered = inventory.render(platform, entry.id, entry.example)
        assert isinstance(platform.render(inventory.document(entry.id, entry.example)), ir.Payload)
        assert inventory.preview(platform.name, entry.id) == dict(rendered.body)


def test_a_preview_takes_vars_in_place_of_the_example_and_refuses_unknown_ones() -> None:
    shown = inventory.preview("testing", "unmapped", {"help": ""})
    assert shown == {"text": "I can't tell who you are, so I can't answer."}
    with pytest.raises(InventoryError, match="has no var colour"):
        inventory.preview("testing", "unmapped", {"colour": "red"})


@pytest.mark.parametrize(
    ("pointer", "text"),
    [
        ("#help", "I can't tell who you are, so I can't answer. For help: #help."),
        ("", "I can't tell who you are, so I can't answer."),
    ],
)
def test_the_unmapped_note_names_the_help_pointer_only_when_set(pointer: str, text: str) -> None:
    rendered = inventory.render(
        MemoryPlatform(), "unmapped", {"help": inventory.help_text(pointer)}
    )
    assert (rendered.text, rendered.place) == (text, "private")


@pytest.mark.parametrize("platform", _adapters(), ids=lambda a: str(a.name))
async def test_a_post_of_an_entry_the_inventory_lacks_is_refused(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    stray = inventory.parse(ENTRY)["greeting"]
    monkeypatch.setattr(inventory, "_entry", lambda entry_id: stray)
    payload = inventory.render(platform, "greeting", {"name": "Ada"})
    metadata = {"type": "loom_answer", "run_id": "", "turn_id": "turn-1", "part": "note"}
    with pytest.raises(TypeError):
        await platform.post(Target("channel-1", ""), payload, metadata=metadata)


@pytest.mark.parametrize(
    ("entry", "vars", "text"),
    [
        ("question_empty", {}, "Write your question in the same message as the mention."),
        ("queued_note", {}, "I'll answer this after the current question."),
        ("dm_cap", {}, "This chat is long; start a new chat to ask more."),
        ("late_reply", {"n": "3"}, "3 messages were posted since you asked."),
        ("late_reply_one", {}, "1 message was posted since you asked."),
        ("late_reply_many", {}, "More than 100 messages were posted since you asked."),
        ("dm_header", {"question": "When?"}, "When?"),
        ("dm_header_link", {}, "Original message"),
    ],
)
def test_the_lines_a_question_and_its_thread_add_read_as_written(
    entry: str, vars: dict[str, str], text: str
) -> None:
    assert inventory.render(MemoryPlatform(), entry, vars).text == text


@pytest.mark.parametrize("platform", _adapters(), ids=lambda a: str(a.name))
def test_every_adapter_previews_the_composed_answer_as_its_messages(platform: Any) -> None:
    # test_renderer holds the preview to the messages a live answer posts.
    [part] = inventory.preview(platform.name, "answer")["parts"]
    assert "Release calendar" in json.dumps(part)


def _decision_blocks() -> dict[str, ir.Block]:
    """The blocks a live answer posts for the decision lines of the fixture the dashboard
    and the server read, by entry: its `full` decision's source line, and the heading and
    first line of the change history of an answer citing the history's versions in the
    order of its citations."""
    full = decided("decision:7a1b", DECISIONS["full"])
    [source] = sources.source_lines(
        sources.Numbered(1, full), ui=UiConfig(), run_id="run-1", home="handbook"
    )
    cited = tuple(history_citations())
    text = " ".join(c.text for c in cited)
    answer = AnswerResult(text, "run-1", "ok", cited, decision_history=(HISTORY,))
    heading, first, *_ = sources.history_blocks(answer, sources.number(text, cited)[1])
    return {
        "source_decision": source,
        "decision_history_header": heading,
        "decision_history_line": first,
    }


@pytest.mark.parametrize("platform", _adapters(), ids=lambda a: str(a.name))
def test_the_decision_entries_preview_as_a_live_answer_posts_them(platform: Any) -> None:
    for entry, block in _decision_blocks().items():
        live = platform.render(ir.Document(entry, "thread", (block,), {}))
        assert inventory.preview(platform.name, entry) == dict(live.body)


def test_a_lines_node_is_a_block_a_line_and_a_markdown_node_parses_the_operator_s_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = inventory.parse(
        """
- id: listed
  trigger: a test
  visibility: home
  template:
    - markdown: "{welcome}"
    - lines: "{sources}"
  example: {welcome: "Hi", sources: "a"}
"""
    )
    monkeypatch.setattr(inventory, "load", lambda: entries)
    vars = {
        "welcome": "Ask **me**. See [the guide](https://example.com).",
        "sources": "• *a*\n\n• b",
    }
    doc = inventory.document("listed", vars)
    assert doc.place == "home"
    welcome, *lines = doc.nodes
    # The operator's own text keeps its emphasis and its link.
    assert welcome == ir.Paragraph(
        (
            ir.Text("Ask "),
            ir.Text("me", bold=True),
            ir.Text(". See "),
            ir.Link("the guide", "https://example.com"),
            ir.Text("."),
        )
    )
    # A line of what Loom or a person wrote is shown as written, never parsed.
    assert lines == [ir.Paragraph((ir.Text("• *a*"),)), ir.Paragraph((ir.Text("• b"),))]


def test_a_home_entry_renders_as_a_home_view_on_the_first_platform() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    slack = SlackAdapter(WebApi("b", "a", client=client))
    for entry in ("home", "home_limited"):
        shown = inventory.preview(slack.name, entry)
        assert shown["type"] == "home"
        assert set(shown) == {"type", "blocks"}
    assert "type" not in inventory.preview(slack.name, "command_help")


@pytest.mark.parametrize(
    ("entry", "vars", "text"),
    [
        ("command_words", {"words": "help, status"}, "Commands: help, status."),
        ("command_sources_none", {"help": ""}, "You have no sources to search here yet."),
        ("status_answer_set", {"namespaces": "handbook"}, "I answer from: handbook."),
        (
            "status_answer_set_unread",
            {},
            "I answer from the sources set up for this workspace.",
        ),
        ("sources_more_nolink", {"n": "3"}, "And 3 more."),
        (
            "sources_waiting_channel",
            {"name": "design", "age": "3 days"},
            "• #design, waiting 3 days",
        ),
        ("sources_waiting_channel_undated", {"name": "design"}, "• #design, waiting"),
        ("sources_waiting_days", {"n": "3"}, "3 days"),
        (
            "welcome_default",
            {},
            "Ask me about your organisation's sources. I answer with dated citations.",
        ),
    ],
)
def test_the_command_lines_read_as_written(entry: str, vars: dict[str, str], text: str) -> None:
    assert inventory.text(entry, vars) == text


# The page of Loom where a person revokes a bot's reading as them.
REVOKE_PLACE = "Settings → Connected accounts → Bots that read as you"
CONSENT = "https://loom.example.com/consent?request=1"


@pytest.mark.parametrize(
    ("entry", "text"),
    [
        (
            "consent_line",
            "To include documents you can open but this app cannot, let it read as you here: "
            f'{CONSENT}. The link works for a short time; send "sources" here for a new '
            "one. The app reads as you only in this conversation, and you can revoke this "
            f"in Loom under {REVOKE_PLACE}.",
        ),
        (
            "renewal_line",
            f"Your permission for the app to read as you ends soon. Renew it: {CONSENT}",
        ),
    ],
)
def test_the_consent_and_renewal_lines_read_as_written(entry: str, text: str) -> None:
    assert inventory.text(entry, {"link": CONSENT, "sources_word": "sources"}) == text


def test_the_consent_line_names_the_sources_word_the_operator_set() -> None:
    shown = inventory.preview("testing", "consent_line", {"sources_word": "fuentes"})
    assert 'send "fuentes" here for a new one' in shown["text"]


CONNECT = "https://loom.example.com/settings/connected-accounts?kind=wiki"
TEAM_SPACES = {"name": "Team spaces", "kind": "wiki"}
CONNECT_TO = "Open Settings → Connected accounts in Loom."


@pytest.mark.parametrize(
    ("entry", "vars", "text"),
    [
        (
            "connect_line",
            {"source": "Team spaces", "link": CONNECT},
            "You can let Loom read Team spaces as you, so answers here include what you can "
            f"open there: {CONNECT}",
        ),
        (
            "connect_line_nolink",
            {"source": "Team spaces"},
            "You can let Loom read Team spaces as you, so answers here include what you can "
            f"open there. {CONNECT_TO}",
        ),
        (
            "sources_observed_heading",
            {"sources": "Team spaces (wiki): connected", "consent": "The app can read."},
            "Sources you can connect\nTeam spaces (wiki): connected\nThe app can read.",
        ),
        ("sources_observed_connected", TEAM_SPACES, "Team spaces (wiki): connected"),
        (
            "sources_observed_unconnected",
            TEAM_SPACES | {"link": CONNECT},
            f"Team spaces (wiki): not connected — {CONNECT}",
        ),
        (
            "sources_observed_unconnected_nolink",
            TEAM_SPACES,
            f"Team spaces (wiki): not connected. {CONNECT_TO}",
        ),
        (
            "sources_observed_unknown",
            TEAM_SPACES | {"link": CONNECT},
            f"Team spaces (wiki) — {CONNECT}",
        ),
        ("sources_observed_unknown_nolink", TEAM_SPACES, f"Team spaces (wiki). {CONNECT_TO}"),
        ("sources_observed_none", {}, "No sources to connect."),
        (
            "sources_consent_live",
            {"date": "2026-12-31"},
            "The app can read as you here until 2026-12-31.",
        ),
        ("sources_consent_none", {"link": CONSENT}, f"The app cannot read as you yet: {CONSENT}"),
        ("sources_consent_unavailable", {}, "The app cannot read as you in this deployment."),
        (
            "sources_consent_unreachable",
            {},
            "Your permission could not be checked right now; try again in a minute.",
        ),
        (
            "sources_unavailable_line",
            {},
            "Sources you can connect could not be listed right now; try again in a minute.",
        ),
    ],
)
def test_the_observed_source_lines_read_as_written(
    entry: str, vars: dict[str, str], text: str
) -> None:
    assert inventory.text(entry, vars) == text


IMAGE = """
- id: drawn
  trigger: a test
  visibility: thread
  template:
    - text: "{intro}"
    - {image: "{file}", alt: "{alt}", title: "{title}"}
    - table: "{rows}"
  buttons:
    - text: "🗑"
      label: "Delete"
      action: delete
      value: "{delete}"
      style: danger
      confirm:
        {title: "Delete {title}?", text: "It goes for everyone.", ok: "Delete", cancel: "Keep"}
  example:
    {intro: "", file: "F1", alt: "Bar chart", title: "Counts", rows: "a\\tb\\n1\\t2", delete: "d"}
"""


def test_an_image_a_table_and_a_button_s_label_and_confirmation_fill_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = inventory.parse(IMAGE)
    monkeypatch.setattr(inventory, "load", lambda: entries)
    example = dict(entries["drawn"].example)
    confirm = ir.Confirm("Delete Counts?", "It goes for everyone.", "Delete", "Keep")
    button = ir.Button("delete", "🗑", "d", "danger", "Delete", confirm)
    assert inventory.document("drawn", example).nodes == (
        ir.Image("F1", "Bar chart", "Counts"),
        ir.Table(("a", "b"), (("1", "2"),)),
        ir.Actions((button,)),
    )
    # An image whose file fills in empty is left out, like an empty text.
    shown = inventory.document("drawn", example | {"file": "", "delete": ""})
    assert shown.nodes == (ir.Table(("a", "b"), (("1", "2"),)),)
    assert ir.plain_blocks((ir.Image("F1", "Bar chart", "Counts"),)) == "Counts"
    with pytest.raises(InventoryError, match="is not a row of buttons"):
        inventory.actions("drawn", example)


def test_a_table_var_keeps_each_cell_on_its_row() -> None:
    table = ir.Table(("month", "count"), (("2026-01", "12"), ("a\tb\nc", "7")))
    assert inventory.table_var(table) == "month\tcount\n2026-01\t12\na b c\t7"


def test_a_dialog_takes_its_words_and_is_sealed() -> None:
    dialog = inventory.dialog(
        "feedback_dialog",
        {"owner": "Maintained by ada@example.com.", "help": ""},
        choices=("wrong", "partly_correct"),
        note_chars=500,
        private='{"t":"t1"}',
    )
    assert (dialog.title, dialog.submit, dialog.choice_label, dialog.note_label) == (
        "Feedback",
        "Send",
        "What was wrong?",
        "What should it have said? (optional)",
    )
    assert dialog.choices == (("wrong", "Wrong"), ("partly_correct", "Partly correct"))
    assert dialog.blocks == (ir.Context((ir.Text("Maintained by ada@example.com."),)),)
    assert (dialog.note_chars, dialog.private) == (500, '{"t":"t1"}')
    with pytest.raises(TypeError, match="open only inventory dialogs"):
        ir.Dialog("feedback_dialog", "t", "s", (), "c", (), "n", 0, "", _sealed=object())


@pytest.mark.parametrize(
    ("entry", "vars", "text"),
    [
        ("chart_more_rows", {"n": "4"}, "…and 4 more rows."),
        (
            "chart_dropped",
            {"reason": "its values were not numbers"},
            "A chart was left out: its values were not numbers.",
        ),
        (
            "feedback_refused",
            {"help": " For help: #help."},
            "I can't record feedback from your account. For help: #help.",
        ),
        ("feedback_thanks", {}, "Thanks; your feedback was recorded."),
        ("feedback_failed", {}, "I couldn't record your feedback; try again in a minute."),
        (
            "feedback_note_too_long",
            {"limit": "200"},
            "I couldn't record your feedback: the note is longer than the 200 characters "
            "allowed now. Shorten it and choose 👎 again.",
        ),
        ("delete_refused", {}, "Only the asker or a workspace admin can delete this answer."),
        ("delete_failed", {}, "I couldn't delete this answer; try again in a minute."),
    ],
)
def test_the_chart_feedback_and_delete_notes_read_as_written(
    entry: str, vars: dict[str, str], text: str
) -> None:
    assert inventory.render(MemoryPlatform(), entry, vars).text == text


def test_the_answer_s_buttons_name_their_symbols_and_confirm_the_delete() -> None:
    row = inventory.actions("answer_actions", {"up": "u", "down": "d", "delete": "x"})
    up, down, delete = row.buttons
    assert [(b.action, b.text, b.label) for b in row.buttons] == [
        ("fb_up", "👍", "Helpful"),
        ("fb_down", "👎", "Not helpful"),
        ("delete", "Delete", ""),
    ]
    assert (up.confirm, down.confirm) == (None, None)
    assert delete.style == "danger" and delete.confirm == ir.Confirm(
        "Delete this answer?",
        "This deletes the answer and its charts for everyone in this conversation.",
        "Delete",
        "Cancel",
    )
    only_delete = inventory.actions("answer_actions", {"up": "", "down": "", "delete": "x"})
    assert [b.action for b in only_delete.buttons] == ["delete"]

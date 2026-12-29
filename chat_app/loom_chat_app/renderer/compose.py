"""An answer as the blocks of its post: the body, then the tail that always posts.

The answer's text gets its markers numbered and its statements written out
(`sources.number`, `sources.statements`) on the raw text, then its platform mentions as
plain names, then it is parsed as Markdown (`markdown.parse`). A link it writes stays a
link only to a host one of its verified citations names, or the configured docs or
dashboard host. The body is the header (under delivery to the asker, the question and a
link to it; when it comes late, the late-reply line) and the answer. The tail is the
support lines, the numbered sources under one section, the change histories, the
attachments note, the caller's trailer, the cost footer and the buttons. `answer_parts`
splits them into messages (`split.parts`), never leaving out any of the tail; the runner
and the preview of the `answer` entry both compose through it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from urllib.parse import urlencode

from loom.assistant import AssistantCitation

from loom_chat_app import inventory, sources
from loom_chat_app.adapters.base import Adapter
from loom_chat_app.config import UiConfig
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import ir, markdown, split
from loom_chat_app.sources import Numbered


def marked(answer: AnswerResult, *, show_statements: bool) -> tuple[str, list[Numbered]]:
    """The answer's text with its markers numbered and its statements written out, and
    the sources it cites in number order."""
    text, numbered = sources.number(answer.text, answer.citations)
    return sources.statements(text, numbered, show=show_statements), numbered


async def answer_text(
    adapter: Adapter, answer: AnswerResult, *, show_statements: bool
) -> tuple[str, list[Numbered]]:
    """The answer's text as it is parsed, its platform mentions as plain names, and the
    sources it cites in number order."""
    text, numbered = marked(answer, show_statements=show_statements)
    return await adapter.plain_mentions(text), numbered


def cited(answer: AnswerResult, ui: UiConfig) -> list[str]:
    """The URLs whose hosts a link in the answer may go to."""
    links = [c.link for c in answer.citations if c.verified and c.link]
    return [*links, *(u for u in (ui.docs_base_url, ui.dashboard_url) if u)]


def parse(answer: AnswerResult, text: str, ui: UiConfig) -> list[ir.Block]:
    """The answer's blocks from its text as it is parsed (`answer_text`), its links vetted
    against what it cites; none for an answer with nothing to show."""
    return markdown.parse(text, cited(answer, ui))


def answer_document(
    answer: AnswerResult,
    blocks: Sequence[ir.Block],
    numbered: Sequence[Numbered],
    *,
    ui: UiConfig,
    home: str,
    header: Sequence[ir.Block] = (),
    owner: str | None = None,
    files: Sequence[str] = (),
    trailer: Sequence[ir.Block] = (),
    actions: ir.Actions | None = None,
) -> tuple[list[ir.Block], list[ir.Block]]:
    """The body and the tail of the answer whose parsed blocks are `blocks` (`parse`).
    `owner` is who maintains its sources, for an answer that found nothing ("" for none,
    None when not read); `files` are the question's attachments."""
    body: list[ir.Block] = [ir.Section(ir.HEADER_BLOCK, tuple(header))] if header else []
    body += blocks
    tail = sources.support_blocks(answer, numbered, ui=ui, owner=owner)
    lines = [
        line
        for n in numbered
        for line in sources.source_lines(n, ui=ui, run_id=answer.run_id, home=home)
    ]
    if lines:
        heading = ir.Context((ir.Text(inventory.text("sources_heading", {})),))
        tail.append(ir.Section(ir.SOURCES_BLOCK, (heading, *lines)))
    tail += sources.history_blocks(answer, numbered)
    if (note := sources.attachments_note(files)) is not None:
        tail.append(note)
    tail += trailer
    if ui.cost_footer and (footer := sources.cost_footer(answer)) is not None:
        tail.append(footer)
    if actions is not None:
        tail.append(actions)
    return body, tail


def omission(chars: int, *, ui: UiConfig, home: str, run_id: str) -> ir.Block:
    """The line in place of the end of an answer longer than chat allows: how many
    characters were left out, and with `dashboard_url` a link to the answer's run."""
    said = inventory.text("omitted", {"chars": f"{chars:,}"})
    if not ui.dashboard_url:
        return ir.Section(ir.OMITTED_BLOCK, (ir.Paragraph((ir.Text(said),)),))
    run = f"{ui.dashboard_url}/runs?{urlencode({'namespace': home, 'run': run_id})}"
    link = ir.Link(inventory.text("omitted_link", {}), run)
    return ir.Section(ir.OMITTED_BLOCK, (ir.Paragraph((ir.Text(said + " "), link)),))


def answer_parts(
    answer: AnswerResult,
    blocks: Sequence[ir.Block],
    numbered: Sequence[Numbered],
    limits: split.Limits,
    *,
    ui: UiConfig,
    home: str,
    header: Sequence[ir.Block] = (),
    owner: str | None = None,
    files: Sequence[str] = (),
    trailer: Sequence[ir.Block] = (),
    actions: ir.Actions | None = None,
) -> split.Parts:
    """The answer's messages within `limits` (`answer_document`, `split.parts`), and
    whether the end of its body was left out to fit."""
    body, tail = answer_document(
        answer,
        blocks,
        numbered,
        ui=ui,
        home=home,
        header=header,
        owner=owner,
        files=files,
        trailer=trailer,
        actions=actions,
    )
    return split.parts(
        body,
        tail,
        limits,
        omission=lambda chars: omission(chars, ui=ui, home=home, run_id=answer.run_id),
    )


def example_parts(example: Mapping[str, str], limits: split.Limits) -> list[tuple[ir.Block, ...]]:
    """The messages of a composed entry's example answer, the one verified document its
    marker cites, composed as a live answer is (`answer_parts`) under the default `ui`
    settings, with no header and no owner line."""
    citation = AssistantCitation(
        "doc",
        example["marker"],
        True,
        ref=example["marker"],
        title=example["title"],
        link=example["link"],
        date=example["date"],
    )
    answer = AnswerResult(example["answer"], "run-example", "ok", (citation,), support="supported")
    ui = UiConfig()
    text, numbered = marked(answer, show_statements=ui.show_statements)
    blocks = parse(answer, text, ui)
    return answer_parts(answer, blocks, numbered, limits, ui=ui, home="example").messages

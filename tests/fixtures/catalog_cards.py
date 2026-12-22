"""Fifty catalogue cards with generic names, for the ranking test of `search.query`'s
catalogue section (`tests/integration/test_catalog_ranking.py`): plain sources of each
native kind, and three chat sources whose channels are items. Each card's description
opens with the sentence its index line holds. `seed` writes them to a namespace as the
stores hold them, through the catalogue fixture (`tests/fixtures/catalog.py`); call it
inside the stores a server reads, then refresh the namespace's index.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from server.knowledge.app import catalog_admin
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as store
from server.knowledge.store import sources
from tests.fixtures.catalog import add_source, source_rows

# (name, kind, description) of each plain source.
SOURCES: tuple[tuple[str, str, str], ...] = (
    (
        "billing-faq",
        "slack",
        "Customer questions about invoices, refunds and failed card payments.",
    ),
    ("payroll-handbook", "gdrive", "How salaries, bonuses and expense reimbursements are paid."),
    ("incident-reviews", "notion", "Write-ups of production outages with timelines and actions."),
    ("onboarding-guides", "notion", "Checklists and first-week guides for new employees."),
    ("sales-calls", "recording", "Recorded discovery and demo calls with prospective customers."),
    (
        "mobile-app-bugs",
        "linear",
        "Crash reports and defects filed against the iOS and Android apps.",
    ),
    ("security-policies", "gdrive", "Password rules, laptop encryption and access review policy."),
    (
        "design-system",
        "notion",
        "Colour palette, typography and interface components of the web app.",
    ),
    (
        "legal-contracts",
        "gdrive",
        "Signed customer agreements, non-disclosure agreements and vendor contracts.",
    ),
    (
        "hiring-pipeline",
        "linear",
        "Open job requisitions and the status of each candidate's interview loop.",
    ),
    ("data-warehouse-docs", "notion", "Table definitions and lineage of the analytics warehouse."),
    (
        "marketing-campaigns",
        "gdrive",
        "Plans, budgets and results of email and paid advertising campaigns.",
    ),
    ("board-meetings", "recording", "Recordings of quarterly board meetings and investor updates."),
    (
        "api-reference",
        "notion",
        "Endpoints, request parameters and error codes of the public REST API.",
    ),
    ("release-notes", "notion", "What changed in each product version shipped to customers."),
    (
        "infrastructure-tickets",
        "linear",
        "Work items for servers, networking, DNS and cloud cost reduction.",
    ),
    ("finance-reports", "gdrive", "Monthly revenue, expenses and cash flow statements."),
    (
        "travel-policy",
        "gdrive",
        "Rules for booking flights and hotels and claiming daily meal allowances.",
    ),
    ("product-roadmap", "notion", "Planned features and priorities for the next four quarters."),
    ("qa-test-plans", "linear", "Manual and automated test cases run before each release."),
    (
        "team-standups",
        "recording",
        "Daily stand-up recordings where engineers share progress and blockers.",
    ),
    ("brand-guidelines", "gdrive", "Logo usage, tone of voice and approved imagery of the brand."),
    ("privacy-requests", "linear", "Requests from users to export or delete their personal data."),
    ("engineering-rfcs", "notion", "Proposals for technical designs open for review and comment."),
    (
        "training-webinars",
        "recording",
        "Recorded product training sessions for customers and resellers.",
    ),
    ("procurement", "gdrive", "Purchase orders, supplier quotes and approval limits for spending."),
    (
        "accessibility-audits",
        "linear",
        "Findings of screen reader and keyboard navigation audits of the website.",
    ),
    (
        "localization",
        "notion",
        "Translation glossary and the workflow for shipping the app in new languages.",
    ),
    (
        "user-research",
        "recording",
        "Usability test sessions where participants try new prototypes.",
    ),
    (
        "benefits-enrollment",
        "gdrive",
        "Health insurance, pension plans and parental leave enrollment forms.",
    ),
    (
        "churn-analysis",
        "gdrive",
        "Why customers cancel their subscriptions, with cohort retention charts.",
    ),
    (
        "tax-filings",
        "gdrive",
        "Corporate tax returns, sales tax filings and their deadlines by country.",
    ),
)

# Each chat source: its description, and (channel id, description) of each channel it
# reads. A channel's item is named by its id in lower case (`source_rows`).
CHATS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "support-chat": (
        "The support team's chat with customers and between agents.",
        (
            ("URGENT-ESCALATIONS", "Urgent tickets handed from first-line support to engineering."),
            (
                "REFUND-APPROVALS",
                "Requests for refunds above the amount an agent may approve alone.",
            ),
            ("OUTAGE-UPDATES", "Status messages posted to customers during a service outage."),
            ("MACROS", "Saved replies agents paste for common customer questions."),
            ("VIP-ACCOUNTS", "Questions from the largest enterprise customers, answered first."),
        ),
    ),
    "engineering-chat": (
        "The engineering team's chat about builds, deploys and code.",
        (
            ("DEPLOYS", "Announcements of each deploy to production and of its rollback."),
            (
                "ON-CALL-HANDOFFS",
                "Shift notes passed between on-call engineers after each rotation.",
            ),
            ("FLAKY-TESTS", "Reports of tests that fail at random in the integration pipeline."),
            ("CODE-REVIEW-REQUESTS", "Pull requests waiting for a reviewer."),
            (
                "DATABASE-MIGRATIONS",
                "Plans and timings of schema changes to the production database.",
            ),
        ),
    ),
    "company-chat": (
        "The whole company's chat for announcements and social talk.",
        (
            (
                "ANNOUNCEMENTS",
                "Company news from leadership, such as reorganisations and new offices.",
            ),
            ("OFFICE-FACILITIES", "Desk booking, building badges and office maintenance requests."),
            ("IT-HELPDESK", "Laptop setup, software licences and password reset help for staff."),
            ("EVENTS-PLANNING", "Logistics of conferences, booths and the annual company offsite."),
            ("KUDOS", "Thanks and shout-outs between colleagues for work well done."),
        ),
    ),
}


def card_names() -> list[str]:
    """The name a hit of each card carries: a source's name, a channel's id in lower case."""
    names = [name for name, _, _ in SOURCES]
    for chat, (_, channels) in CHATS.items():
        names += [chat, *(cid.lower() for cid, _ in channels)]
    return names


async def seed(org: str, namespace: str) -> None:
    """Every card in `namespace`: each plain source with its description, and each chat
    source with its description, its channels listed and each channel described."""
    for name, kind, description in SOURCES:
        src = KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind=kind,
            source_id=str(uuid.uuid4()),
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        await sources.insert_source(src)
        await catalog_admin.insert_add_card(src, {"description": description})
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    rows = []
    for chat, (description, channels) in CHATS.items():
        src = await add_source(
            org, namespace, chat, [{"type": "channel", "id": cid} for cid, _ in channels]
        )
        described = {f"channel:{cid}": text for cid, text in channels}
        await catalog_admin.insert_add_card(
            src, {"description": description, "item_descriptions": described}
        )
        rows += source_rows(src, at, [(cid, 3) for cid, _ in channels])
    await store.write_stats(rows)

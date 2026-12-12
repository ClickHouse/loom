"""`code.callers` on a C# method, from rows the ingest stored: the same-file caller at 1.0,
a caller in another file at the repository-unique 0.6, a top-level statement as the file,
and an answer that says it is a lower bound because only the parser read the seed's
file."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("tree_sitter_c_sharp")

from server.code.api.models_symbol import CodeCallersInput
from server.code.app.index.ingest import ingest_file
from server.code.app.symbol.graph import handle_code_callers
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._resources import unique_org

_INVOICE = b"""namespace Ledger.Billing;

public sealed class Invoice
{
    public decimal Total() => Subtotal() * 2;

    private decimal Subtotal() => 10m;
}
"""
_CONTROLLER = b"""using Ledger.Billing;

namespace Ledger.Api;

public class InvoicesController
{
    public decimal GetTotal(Invoice invoice) => invoice.Total();
}
"""
_PROGRAM = b"""var invoice = Ledger.Billing.Make();
System.Console.WriteLine(invoice.Total());
"""


@pytest.mark.asyncio
async def test_callers_of_a_csharp_method_carry_epistemic(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("csharp-callers"), "ledger"
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    await get_client().connect()
    repo = CodeRepo()

    async def ingest(path: str, source: bytes) -> None:
        await ingest_file(
            repo,
            org,
            ns,
            path=path,
            source=source,
            commit_sha="a" * 40,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )

    # the invoice again last, so each file's edges see the other's names
    for path, source in (
        ("Billing/Invoice.cs", _INVOICE),
        ("Api/InvoicesController.cs", _CONTROLLER),
        ("Program.cs", _PROGRAM),
        ("Billing/Invoice.cs", _INVOICE),
    ):
        await ingest(path, source)

    rows = await repo.symbols_by_name(org, ns, "Invoice::Total")
    assert [(r["qualified_name"], r["kind"]) for r in rows] == [
        ("Billing.Invoice::Invoice::Total", "function")
    ]

    same_file = await handle_code_callers(CodeCallersInput(org=org, namespace=ns, name="Subtotal"))
    assert [(e.from_symbol, e.path, e.line, round(e.confidence, 3)) for e in same_file.edges] == [
        ("Billing.Invoice::Invoice::Total", "Billing/Invoice.cs", 5, 1.0)
    ]

    out = await handle_code_callers(CodeCallersInput(org=org, namespace=ns, name="Total"))
    assert out.seed_symbols == ["Billing.Invoice::Invoice::Total"]
    # the store keeps a Float32 confidence
    got = sorted((e.from_symbol, e.path, round(e.confidence, 3), e.tier) for e in out.edges)
    assert got == [
        (
            "Api.InvoicesController::InvoicesController::GetTotal",
            "Api/InvoicesController.cs",
            0.6,
            "treesitter",
        ),
        ("Program.cs", "Program.cs", 0.6, "treesitter"),  # a top-level statement
    ]
    assert out.epistemic == "lower_bound"
    assert "treesitter_only_files" in out.causes

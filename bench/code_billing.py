"""Join independent provider and server statements to paired issue-fix receipts."""

from __future__ import annotations

import argparse
import json
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Annotated

from pydantic import Field, NonNegativeInt, PositiveInt, StrictBool

from bench.code_clients import Frozen, check_ranking
from bench.code_cost import ARMS, USAGE, Row

Money = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=16)]


class Charge(Frozen):
    """One provider request at the actual price epoch and tier."""

    request: str = Field(min_length=1)
    model: str = Field(min_length=1)
    tier: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    unit: PositiveInt
    tokens: dict[str, NonNegativeInt | None]
    rates: dict[str, Money | None]
    input_includes_reads: StrictBool
    input_includes_writes: StrictBool
    extra_usd: Money | None

    def calculated(self) -> Decimal | None:
        for values in (self.tokens, self.rates):
            if values.keys() - set(USAGE):
                raise ValueError("unexpected token category")
        if self.extra_usd is None or any(self.tokens.get(k) is None for k in USAGE):
            return None
        counts = {k: int(n) for k, n in self.tokens.items() if n is not None}
        if self.input_includes_reads:
            counts["input_tokens"] -= counts["cache_read_input_tokens"]
        if self.input_includes_writes:
            counts["input_tokens"] -= counts["cache_creation_input_tokens"]
        if counts["input_tokens"] < 0:
            raise ValueError("cache exceeds inclusive input")
        cost = self.extra_usd
        for key, n in counts.items():
            rate = self.rates.get(key)
            if n and rate is None:
                return None
            if rate is not None:
                cost += n * rate / self.unit
        return cost


class Invoice(Frozen):
    complete: StrictBool
    billed_usd: Money | None
    requests: list[Charge] | None = None

    def amount(self) -> Decimal | None:
        return self.billed_usd if self.complete else None

    def audit(self, seen: set[str]) -> Row:
        calculated: Decimal | None = Decimal(0) if self.requests is not None else None
        for charge in self.requests or ():
            if charge.request in seen:
                raise ValueError("duplicate provider request")
            seen.add(charge.request)
            price = charge.calculated()
            if price is None or calculated is None:
                calculated = None
            else:
                calculated += price
        return {
            "complete": self.complete,
            "billed_usd": number(self.billed_usd),
            "calculated_usd": number(calculated),
            "difference_usd": difference(self.amount(), calculated),
            "requests": len(self.requests) if self.requests is not None else None,
        }


class Statement(Frozen):
    attempt: str = Field(min_length=1)
    client: Invoice | None = None
    includes_children: StrictBool | None = None
    children: Invoice | None = None
    server: Invoice | None = None
    query_compute_usd: Money | None = None


class Allocation(Frozen):
    baseline: str
    fixed_usd: dict[str, Money]
    low_reuse: PositiveInt
    high_reuse: PositiveInt


def number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def difference(a: Decimal | None, b: Decimal | None) -> float | None:
    return None if a is None or b is None else float(a - b)


def reconcile(row: Row, bill: Statement, seen: set[str]) -> Row:
    """An amount from a cut invoice is evidence of spend, never the complete price."""
    if bill.includes_children is not False and bill.children is not None:
        raise ValueError("a separate child invoice needs explicit exclusion from the parent")
    native = None if row["dollars"] is None else Decimal(str(row["dollars"]))
    parent = bill.client.amount() if bill.client else None
    child = bill.children.amount() if bill.children else None
    server = bill.server.amount() if bill.server else Decimal(0) if row["arm"] == "A" else None
    if bill.includes_children:
        client = parent
    elif parent is not None and child is not None:
        client = parent + child
    else:
        client = None
    audit = {}
    for kind in ("client", "children", "server"):
        invoice = getattr(bill, kind)
        if invoice:
            audit[kind] = invoice.audit(seen)
    return {
        **row,
        "client_reported_dollars": number(native),
        "client_difference_usd": difference(client, native),
        "billing": audit,
        "includes_children": bill.includes_children,
        "dollars": number(client),
        "child_dollars": number(child),
        "server_dollars": number(server),
        "query_compute_dollars": number(bill.query_compute_usd),
        "task_dollars": number(client + server)
        if client is not None and server is not None
        else None,
    }


def join(receipts: list[Row], statements: list[Statement]) -> list[Row]:
    by_id = {bill.attempt: bill for bill in statements}
    ids = {r["attempt"] for r in receipts}
    if len(by_id) != len(statements) or len(ids) != len(receipts):
        raise ValueError("duplicate attempt")
    if by_id.keys() - ids:
        raise ValueError("unmatched charge")
    seen: set[str] = set()
    return [
        reconcile(row, by_id.get(row["attempt"]) or Statement(attempt=row["attempt"]), seen)
        for row in receipts
    ]


def attempts(run: Path) -> list[Row]:
    """Keep an assignment even if the runner was killed before it could flush the receipt."""
    data = (run / "receipts.jsonl").read_bytes()
    rows = []
    for line in data.splitlines(keepends=True):
        try:
            rows.append(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if line.endswith(b"\n"):
                raise
    by_id = {row["attempt"]: row for row in rows}
    if len(by_id) != len(rows):
        raise ValueError("duplicate attempt")
    ordered = []
    for assignment in json.loads((run / "plan.json").read_bytes())["cells"]:
        attempt = assignment["attempt"]
        started = run / attempt / "started.json"
        if attempt in by_id:
            row = by_id.pop(attempt)
        elif started.exists():
            row = {**json.loads(started.read_bytes()), "state": "interrupted"}
        else:
            continue
        check_ranking(assignment, row)
        if any(row.get(key) != value for key, value in assignment.items()):
            raise ValueError("receipt differs from assignment")
        ordered.append(row)
    if by_id:
        raise ValueError("receipt outside the plan")
    return ordered


def loaded_cost(rows: list[Row], plan: Allocation) -> Row:
    """Separate setup from marginal cost. A partial study cannot establish break-even."""
    arms = set(plan.fixed_usd)
    if (
        plan.baseline not in arms
        or arms - ARMS.keys()
        or plan.high_reuse <= plan.low_reuse
        or arms != {r["arm"] for r in rows}
    ):
        raise ValueError("supply fixed costs for all assigned arms and increasing reuse counts")
    totals: Row = {}
    means: dict[str, Decimal] = {}
    keys: dict[str, set[tuple[str, int]]] = {}
    for arm, fixed in plan.fixed_usd.items():
        assigned = [r for r in rows if r["arm"] == arm]
        keys[arm] = {(r["task"], r["repetition"]) for r in assigned}
        if len(assigned) != len(keys[arm]):
            raise ValueError("duplicate assignment")
        complete = all(
            r.get("resolved") is not None
            and r.get("task_dollars") is not None
            and r.get("query_compute_dollars") is not None
            for r in assigned
        )
        solved = sum(r.get("resolved") is True for r in assigned)
        summary = totals[arm] = {
            "fixed_usd": number(fixed),
            "assignments": len(assigned),
            "solved": solved,
            "marginal_usd": None,
            "loaded_per_solve": None,
            "break_even": None,
            "loaded_per_attempt": None,
        }
        if complete:
            marginal = sum(
                (
                    Decimal(str(r["task_dollars"])) + Decimal(str(r["query_compute_dollars"]))
                    for r in assigned
                ),
                Decimal(0),
            )
            means[arm] = marginal / len(assigned)
            summary.update(
                marginal_usd=number(marginal),
                loaded_per_solve=number((marginal + fixed) / solved) if solved else None,
                loaded_per_attempt={
                    "actual": number(means[arm] + fixed / len(assigned)),
                    "low_reuse": number(means[arm] + fixed / plan.low_reuse),
                    "high_reuse": number(means[arm] + fixed / plan.high_reuse),
                },
            )
    base = plan.baseline
    for arm, mean in means.items():
        if base in means and keys[arm] == keys[base] and mean < means[base]:
            extra = max(Decimal(0), plan.fixed_usd[arm] - plan.fixed_usd[base])
            volume = extra / (means[base] - mean)
            totals[arm]["break_even"] = int(volume.to_integral_value(rounding=ROUND_CEILING))
    return {
        "baseline": base,
        "low_reuse": plan.low_reuse,
        "high_reuse": plan.high_reuse,
        "arms": totals,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--allocation", type=Path)
    args = parser.parse_args()
    rows = attempts(args.run)
    ledger = [Statement.model_validate_json(line) for line in args.ledger.read_bytes().splitlines()]
    billed = join(rows, ledger)
    if args.allocation:
        plan = Allocation.model_validate_json(args.allocation.read_bytes())
        print(json.dumps(loaded_cost(billed, plan), allow_nan=False))
    else:
        for row in billed:
            print(json.dumps(row, allow_nan=False))


if __name__ == "__main__":
    main()

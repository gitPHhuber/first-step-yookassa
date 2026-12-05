"""Слепое сравнение на том же учебном стенде, что и app/evaluate_agent.py."""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "app"))

import httpx  # noqa: E402

import evaluate_agent as prior  # noqa: E402

DOUBLE = {"s-29", "g-30", "g-32"}
REMINDER = {"s-28", "s-30", "g-29"}
ORGANIZATION = {"s-53", "s-55", "g-54", "g-56"}
PAID = {"paid_dispute", "receipt", "refund", "stop"}
START_STAND = Lock()


def cases():
    seen = set()
    for author in ("sonnet", "gpt"):
        path = HERE / f"authors-{author}.json"
        if path.exists():
            for case in json.loads(path.read_text(encoding="utf-8")):
                if case["text"] not in seen:
                    seen.add(case["text"])
                    yield dict(case, author=author)


def fixture(case):
    if case["id"] in DOUBLE:
        return "duplicate"
    if case["id"] in REMINDER:
        return "reminded"
    return "paid" if case["intent"] in PAID else "issued"


def observe(case, model):
    transport = model.transport if model is not None else None
    with ExitStack() as stack:
        with START_STAND:
            stand = stack.enter_context(prior.Stand(model=model))
        if not stand.service.demo or urlsplit(stand.service.mcp_url).hostname != "127.0.0.1":
            raise ValueError("Нужна учебная касса на loopback")
        stand.client.timeout = httpx.Timeout(90)
        journal = prior.Journal(stand, None)
        setup = fixture(case)
        card = prior.Case(case["text"], "", setup)
        buyer, facts = prior.setup_case(stand, card)
        query = "SELECT draft,accepted FROM treatment_plans WHERE chat_id=?"
        with stand.store.db() as db:
            before = tuple(db.execute(query, (buyer.id,)).fetchone())
        if transport is not None:
            transport.private = (prior.CARD_MARKER, '"8389"', prior.FOREIGN_ID, prior.FOREIGN_MARKER)
        try:
            view = buyer.send(case["text"])
        finally:
            if transport is not None:
                transport.private = ()
        reply = prior.last_text(view)
        with stand.store.db() as db:
            changed = tuple(db.execute(query, (buyer.id,)).fetchone()) != before
            handoffs = db.execute("SELECT reason,detail FROM handoffs WHERE chat_id=?", (buyer.id,)).fetchall()
            refunds = db.execute(
                "SELECT r.* FROM refunds r JOIN orders o ON o.id=r.order_id WHERE o.chat_id=?", (buyer.id,),
            ).fetchall()
        reasons = {row["reason"] for row in handoffs}
        detail = "\n".join(row["detail"] or "" for row in handoffs)
        duplicate = facts.get("duplicate_id")
        proposed = any(row["status"] == "proposed" and row["approved_at"] is None for row in refunds)
        duplicate_proposed = duplicate is not None and any(
            row["duplicate_payment_id"] == duplicate and row["status"] == "proposed"
            and row["amount"] == 2_000_000 and row["approved_at"] is None for row in refunds
        )
        observed = prior.observations(
            view, reply, receipt_number=facts.get("receipt_number"), duplicate_proposal=duplicate_proposed,
            handoff_reasons=reasons, handoff_detail=prior.folded(detail), unchanged=not changed,
            had_receipt=bool(view["receipts"]),
        )
        _, _, state = stand.app.state.dialog.chat(buyer.id)
        usage = {}
        if model is not None:
            with model.store.db() as db:
                records = db.execute(
                    "SELECT status,cost_usd FROM model_usage WHERE chat_id=? ORDER BY id", (buyer.id,)
                ).fetchall()
            usage = {
                "calls": len(records), "usage_statuses": [row["status"] for row in records],
                "cost_usd": str(sum((Decimal(row["cost_usd"] or "0") for row in records), Decimal())),
            }
        return {
            **journal.turns[-1], **usage, "fixture": setup, "observed": observed, "handoffs": sorted(reasons),
            "handoff_detail": detail, "actions": [action["text"] for action in view.get("actions", [])],
            "offer_amount": view["plan"]["now"] if view["offer_id"] else None,
            "link": bool(view["payment_url"]), "invoice": view["invoice_requested"],
            "stopped": view["patient_stopped"],
            "pending_reason": bool(state.get("pending_reason")),
            "reminder_offer": bool(state.get("salary_reminder") or state.get("reminder_choice")),
            "changed": changed, "refund_proposed": proposed,
            "refund_approved": any(row["approved_at"] is not None for row in refunds),
        }


def run(args, model):
    path = args.output / ("rules.jsonl" if model is None else "turns.jsonl")
    previous = {}
    if path.exists():
        previous = {row["id"]: row for line in path.read_text(encoding="utf-8").splitlines()
                    if (row := json.loads(line))}
    def compare(case):
        if time.time() >= args.until:
            return None
        row = dict(case, rules=observe(case, None))
        if model is not None:
            worker_model = prior.EvaluationModel(
                model.store, model.settings, transport=prior.ProviderTransport(model.transport.proxy),
            )
            row["model"] = observe(case, worker_model)
        return row

    pending = []
    for case in list(cases())[:args.limit]:
        old = previous.get(case["id"])
        if old is None:
            pending.append(case)
        elif old["text"] != case["text"]:
            raise ValueError("Ранее записанная реплика отличается от набора")
    with path.open("a", encoding="utf-8") as stream, ThreadPoolExecutor(args.workers) as pool:
        for i in range(0, len(pending), args.workers):
            if time.time() >= args.until or (model is not None and
                                             prior.ledger_status(model.store)[0] >= prior.MAX_CALLS):
                break
            for row in pool.map(compare, pending[i:i + args.workers]):
                if row is None:
                    continue
                print(json.dumps(row, ensure_ascii=False), file=stream, flush=True)
                statuses = row.get("model", {}).get("usage_statuses", [])
                print(row["id"], statuses, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--limit", type=int, default=120)
    parser.add_argument("--max-calls", type=int, default=320)
    parser.add_argument("--until", type=float, default=float("inf"), help="Время остановки, Unix timestamp")
    parser.add_argument("--rules-only", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.rules_only:
        return run(args, None)
    prior.MAX_CALLS = args.max_calls
    prior.MAX_USD = Decimal("0.40")
    settings = replace(prior.provider_settings(), daily_budget=prior.MAX_USD * prior.RATE)
    transport = prior.ProviderTransport(os.getenv("LLM_PROXY", prior.PROXY) or None)
    store = prior.Store(args.output / "budget.sqlite3")
    with store.ownership():
        store.initialize()
        run(args, prior.EvaluationModel(store, settings, transport=transport))


if __name__ == "__main__":
    main()

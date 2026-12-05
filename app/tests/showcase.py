import json
import time

from demo import DropResponse
from tests.stand import AUTH, Stand, payment_args
from tests.test_workflow import open_chat, turn


def http(response):
    response.raise_for_status()
    return response.json()


def checkout(stand, link, card, save):
    assert link and link.startswith("/demo/checkout/")
    response = stand.client.post(link, data={"card": card, **({"save": "1"} if save else {})})
    assert response.status_code == 303
    assert http(stand.client.get(response.headers["location"], headers={"Accept": "application/json"}))["status"] == "succeeded"


def wait_for_receipts(stand, chat, count):
    for _ in range(25):
        view = turn(stand, chat, op="check")
        if sum(r["status"] == "succeeded" and bool(r["number"]) for r in view["receipts"]) == count:
            return view
        time.sleep(0.1)
    raise AssertionError(f"Не дождались {count} зарегистрированных чеков")


def prepare(stand, card):
    chat = open_chat(stand)
    turn(stand, chat, "Дорого, с чего могу начать?")
    view = turn(stand, chat, op="quote", stage="first", slot="2027-03-10")
    view = turn(stand, chat, op="confirm", offer_id=view["offer_id"], mode="auto", email="test@example.com")
    root_id = view["order_id"]
    checkout(stand, view["payment_url"], card, True)
    view = wait_for_receipts(stand, chat, 1)
    assert view["booking"] == "2027-03-10" and view["received"] == 20000, view["payment_status"]
    pending = [m["id"] for m in view["mandates"] if m["status"] == "pending"]
    assert len(pending) == 2, view["mandates"]
    view = turn(stand, chat, "Да", mandate_ids=pending)
    first_part = view["schedule"][0]["id"]
    http(stand.client.post(f"/api/seller/approvals/{first_part}", auth=AUTH, json={"kind": "stage"}))
    http(stand.client.post("/api/seller/time", auth=AUTH, json={"to": "reminder", "plan": root_id}))
    view = http(stand.client.get(f"/api/chats/{chat}"))
    large = next(m for m in view["mandates"] if m["part"] == first_part and m["reminded"])
    assert large["requires_reply"]
    view = turn(stand, chat, large["reconfirm_text"], op="reconfirm", mandate_ids=[large["id"]])
    assert not next(m for m in view["mandates"] if m["id"] == large["id"])["requires_reply"]
    return chat, root_id, first_part, large["id"]


def run_showcase():
    with Stand() as stand:
        chat, root_id, first_part, mandate = prepare(stand, "4642")
        http(stand.client.post("/api/seller/time", auth=AUTH, json={"to": "due", "plan": root_id}))
        view = http(stand.client.get(f"/api/chats/{chat}"))
        assert view["booking"] == "2027-03-10", view["handoffs"]
        assert view["payment_part"]["amount"] == 100000, view["payment_part"]
        checkout(stand, view["payment_url"], "4444", False)
        view = wait_for_receipts(stand, chat, 2)
        seller = http(stand.client.get("/api/seller", auth=AUTH))
        with stand.store.db() as db:
            ops = [(json.loads(r["args"])["amount"]["value"], r["status"])
                   for r in db.execute("SELECT args,status FROM demo_operations WHERE kind='payment' ORDER BY rowid")]
            auto = db.execute("SELECT mode,mandate_id FROM attempts WHERE order_id=? AND mode='auto'", (first_part,)).fetchall()
        assert ops == [("20000.00", "succeeded"), ("100000.00", "canceled"), ("100000.00", "succeeded")], ops
        assert [tuple(x) for x in auto] == [("auto", mandate)]
        assert seller["money"]["received"] == view["received"] == 120000
        assert seller["money"]["returned"] == 0
        return {"received": view["received"], "receipts": 2, "autodebits": len(auto), "operations": ops}


def run_disconnects(count=10):
    duplicates = unauthorized = 0
    for _ in range(count):
        with Stand() as stand:
            chat, root_id, part, expected_mandate = prepare(stand, "4444")
            stand.demo.page_size = 1
            original = stand.demo.call

            def drop_once(tool, args, tenant):
                try:
                    return original(tool, args, tenant)
                except DropResponse:
                    original("create_payment", payment_args(1, "ПШ:warm:посторонний-платёж"), tenant)
                    raise

            stand.demo.call = drop_once
            http(stand.client.post("/api/seller/demo/drop", auth=AUTH, json={"plan": root_id}))
            http(stand.client.post("/api/seller/time", auth=AUTH, json={"to": "due", "plan": root_id}))
            view = wait_for_receipts(stand, chat, 2)
            with stand.store.db() as db:
                attempt = db.execute("SELECT * FROM attempts WHERE order_id=? AND mode='auto'", (part,)).fetchone()
                operations = db.execute(
                    "SELECT status FROM demo_operations WHERE kind='payment' AND json_extract(args,'$.description')=?",
                    (attempt["description"],),
                ).fetchall()
                rows = db.execute("SELECT tool,result,arguments FROM mcp_log WHERE order_id=? ORDER BY id", (part,)).fetchall()
            writes = [r for r in rows if r["tool"] == "create_payment"]
            reads = [json.loads(r["result"])["count"] for r in rows
                     if r["tool"] == "get_payments_list" and r["result"].startswith("{")]
            duplicates += max(0, len(operations) - 1)
            unauthorized += sum(json.loads(r["arguments"])["mandate_id"] != expected_mandate for r in writes)
            assert len(operations) == 1 and operations[0]["status"] == "succeeded"
            assert len(writes) == 1 and writes[0]["result"] == "error"
            assert 0 in reads and 1 in reads
            assert view["received"] == 120000 and view["booking"] == "2027-03-10"
            assert not view["handoffs"], view["handoffs"]
    return {"runs": count, "duplicates": duplicates, "unauthorized": unauthorized}


if __name__ == "__main__":
    print(json.dumps({"showcase": run_showcase(), "disconnects": run_disconnects()}, ensure_ascii=False))

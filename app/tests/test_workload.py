import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from config import WorkloadMinutes
from seller import owner_digest
from service import Store
from tests.stand import AUTH, Stand
from workload import count_actions, estimate_minutes, monthly_projection


class WorkloadTests(unittest.TestCase):
    def test_counts_only_completed_actions_in_shop_time_and_chat_scope(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "workload.sqlite3")
            store.initialize()
            with store.db(write=True) as db:
                db.executemany("INSERT INTO chats VALUES(?,?,'{}')",
                               [("current", "quiet"), ("another", "quiet"), ("foreign", "warm")])
                db.execute(
                    "INSERT INTO treatment_plans(code,shop,draft,created,expires,chat_id,follow_at,follow_sent) "
                    "VALUES('plan','quiet','{}',1,1000,'current',5,10)"
                )
                db.executemany(
                    "INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,verified_at) "
                    "VALUES(?,'current','quiet','{}','2027-03-10',20000,'RUB',10,1000,?,?)",
                    [("first", "pending", None), ("part", "succeeded", 15), ("declined", "canceled", None)],
                )
                db.executemany(
                    "INSERT INTO attempts(id,order_id,mode,status,created,expires,url) VALUES(?,?,?,?,10,1000,?)",
                    [("a1", "first", "first", "pending", "https://payment.example.test/link"),
                     ("a2", "part", "auto", "succeeded", None),
                     ("a3", "declined", "auto", "canceled", None)],
                )
                db.executemany(
                    "INSERT INTO receipts(id,order_id,status,number,issued_at) VALUES(?,'part',?,?,?)",
                    [("receipt", "succeeded", "123", 16), ("legacy", "succeeded", "old", None),
                     ("unfinished", "pending", None, None)],
                )
                db.executemany(
                    "INSERT INTO handoffs(chat_id,reason,created) VALUES(?,'human',?)",
                    [("current", 42), ("another", 43), ("foreign", 44)],
                )
                db.execute(
                    "INSERT INTO mcp_log(chat_id,order_id,tool,arguments,result,created,repeats) "
                    "VALUES('current','part','get_payment','{}','{}',17,12)"
                )
                db.execute(
                    "INSERT INTO mcp_log(chat_id,tool,arguments,result,created) "
                    "VALUES('current','decision',?,'{}',19)",
                    (json.dumps({"label": "Напомнил об оплате"}),),
                )
                agent = {"source": "model", "money": True, "human": False, "fallback": False, "outcome": "check"}
                db.executemany(
                    "INSERT INTO mcp_log(chat_id,tool,arguments,result,created) "
                    "VALUES('current','agent_turn',?,'{}',?)",
                    [(json.dumps(agent | change), stamp) for change, stamp in [
                        ({}, 20), ({"money": False}, 21), ({"human": True}, 22), ({"fallback": True}, 23),
                        ({"outcome": "blocked"}, 24), ({"source": "program"}, 25), ({}, 9), ({}, 51),
                    ]],
                )
            with store.db() as db:
                counts = count_actions(db, "quiet", since=10, until=50, chat_id="current")
                self.assertEqual(counts, dict.fromkeys(counts, 1))
                self.assertEqual(estimate_minutes(counts), 22)
                self.assertEqual(count_actions(db, "quiet", since=10, until=50)["handoffs"], 2)
                self.assertEqual(count_actions(db, "quiet", chat_id="current")["receipts"], 2)
                self.assertEqual(count_actions(db, "warm", chat_id="current"), dict.fromkeys(counts, 0))
                self.assertEqual(estimate_minutes(counts, WorkloadMinutes(links=0)), 19)
                self.assertEqual(monthly_projection(22, 1, 60), {"hours": 22, "rub": 9_720})

    def test_payment_populates_cabinet_and_minutes_are_scoped(self):
        with Stand() as stand:
            store = stand.store
            client = stand.client
            chat = client.post("/api/chats", json={"shop": "warm"}).json()["id"]
            path = f"/api/chats/{chat}/messages"
            offer = client.post(path, json={"op": "quote", "stage": "short", "slot": "2027-07-10"}).json()
            pending = client.post(path, json={
                "op": "confirm", "offer_id": offer["offer_id"], "mode": "link", "email": "buyer@example.test",
            }).json()
            self.assertEqual(client.post(pending["payment_url"], data={"card": "4444"}).status_code, 303)
            for _ in range(2):
                client.post(path, json={"op": "check"}).raise_for_status()

            key = "test-workload-warm-owner-key"
            with store.db(write=True) as db:
                db.execute("INSERT INTO merchants VALUES('warm','{}','workload-test',?,1)", (owner_digest(key),))
                first_issued = db.execute("SELECT issued_at FROM receipts").fetchone()[0]
                db.execute("INSERT INTO objections VALUES(?, 'Нужно подумать')", (chat,))
                db.execute("INSERT INTO objections VALUES(?, 'Цена')", (chat,))
            self.assertIsNotNone(first_issued)
            headers = {"X-Seller-Key": key}
            before = client.get("/api/seller", headers=headers).json()["workload"]
            self.assertEqual(set(before), {"warm"})
            self.assertEqual(before["warm"]["estimated_minutes"], 8)
            self.assertEqual(before["warm"]["automatic_actions"], 3)
            self.assertEqual(before["warm"]["returned_patients"], 1)
            self.assertEqual(before["warm"]["returned_paid"], offer["plan"]["now"])
            self.assertEqual(tuple(before["warm"]["counts"][action] for action in
                                   ("links", "reconciliations", "receipts")), (1, 1, 1))

            settings = "/api/seller/workload/"
            self.assertEqual(client.post(settings + "quiet", headers=headers, json={"links": 10}).status_code, 404)
            self.assertEqual(client.post(settings + "warm", headers=headers, json={"links": -1}).status_code, 422)
            self.assertEqual(client.post(settings + "warm", headers=headers, json={"links": 10}).status_code, 200)
            after = client.get("/api/seller", auth=AUTH).json()["workload"]
            self.assertEqual(after["warm"]["estimated_minutes"], 15)
            self.assertEqual(after["quiet"]["minutes"]["links"], 3)

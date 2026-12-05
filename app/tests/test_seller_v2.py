import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from model import Model, ModelSettings
from recovery import RecoveryWorker
from refunds import Refunds
from seller import COOKIE, owner_digest, seller_router
from service import Service, Store

ADMIN = ("seller", "seller-local-test")
QUIET_KEY = "local-code-quiet-seller"
WARM_KEY = "local-code-warm-seller"


class RecordedWorkflow:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def stages_paid(self, plan_id):
        return {0: plan_id == "quiet-order"}

    def confirm_stage(self, id_):
        self.calls.append(("stage", id_))
        return True

    def request_payment(self, id_):
        with self.store.db() as db:
            approved = db.execute("SELECT kind FROM payment_approvals WHERE order_id=?", (id_,)).fetchone()
        self.calls.append((approved["kind"], id_))

    def tick(self, chat_id):
        with self.store.db() as db:
            rows = db.execute(
                """SELECT a.order_id,a.kind FROM payment_approvals a JOIN orders o ON o.id=a.order_id
                   WHERE a.kind='auto' AND o.chat_id=?""", (chat_id,),
            )
            self.calls.extend((row["kind"], row["order_id"]) for row in rows)


class SellerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "seller.sqlite3")
        with patch.dict("os.environ", {"YOOKASSA_MCP_TOKEN": "", "YOOKASSA_MCP_TOKENS": "{}"}):
            self.service = Service(self.store, True, "2027-03-01")
        self.service.initialize()
        self.service.refunds = Refunds(self.service, RecoveryWorker(self.service))
        self.worker = RecordedWorkflow(self.store)
        self.worker.service = self.service
        self.model = Model(self.store, ModelSettings())
        self.app = FastAPI()
        self.app.state.public_base_url = ""
        self.app.include_router(seller_router(self.service, self.worker, self.worker, self.model, ADMIN[1]))
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        now = self.service.now()
        real_now = self.model.clock()
        self.service.showroom = SimpleNamespace(chat_id="scene-chat", worker=self.worker)

        with self.store.db(write=True) as db:
            for shop, key in [("quiet", QUIET_KEY), ("warm", WARM_KEY)]:
                db.execute(
                    "INSERT INTO merchants VALUES(?,?,?,?,1)",
                    (shop, "{}", "training-" + shop, owner_digest(key)),
                )
            for shop, chat in [("quiet", "quiet-chat"), ("warm", "warm-chat"), ("show-room", "scene-chat")]:
                db.execute("INSERT INTO chats VALUES(?,?,?)", (chat, shop, "{}"))
            for id_, shop, chat, amount, paid, gate in [
                ("quiet-order", "quiet", "quiet-chat", 20000, now, None),
                ("quiet-part", "quiet", "quiet-chat", 100000, None, "auto"),
                ("warm-order", "warm", "warm-chat", 5000, None, "link"),
                ("scene-order", "show-room", "scene-chat", 30000, now, None),
            ]:
                db.execute(
                    """INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,
                                          verified_at,approval_needed)
                       VALUES(?,?,?,?,?,?,'RUB',?,?,?,?,?)""",
                    (id_, chat, shop, json.dumps({"name": "Услуга"}), "2027-03-10", amount,
                     now, now + 1800, "succeeded" if paid else "new", paid, gate),
                )
            for id_ in ["quiet-order", "warm-order", "scene-order"]:
                db.execute(
                    "INSERT INTO plans(id,email,automatic,consent,agreed,terms) VALUES(?, 'buyer@example.test',1,'',?,'{}')",
                    (id_, now),
                )
            db.execute("INSERT INTO bookings VALUES('quiet-order','quiet','2027-03-10',?)", (now,))
            db.execute(
                """INSERT INTO installments(id,plan_id,seq,name,due,service_day,stage_index)
                   VALUES('quiet-part','quiet-order',1,'Остаток',?,'2027-03-10',1)""", (now + 3600,)
            )
            db.execute(
                """INSERT INTO handoffs(id,chat_id,order_id,reason,created)
                   VALUES(1,'quiet-chat','quiet-order','mismatch',?),(2,'warm-chat','warm-order','human',?)""",
                (now, now),
            )
            db.execute(
                """INSERT INTO mcp_log(chat_id,order_id,tool,arguments,result,created,repeats,last_at)
                   VALUES('quiet-chat','quiet-order','get_payment',?,'{"status":"succeeded","email":"hidden"}',?,3,?)""",
                (json.dumps({"why": "Сверка", "token": "hidden", "email": "hidden"}), now, now),
            )

            db.executemany(
                """INSERT INTO model_usage(shop,status,input,output,cached,created,cost_usd,cost_rub)
                   VALUES(?,'ok',10,20,5,?,?,?)""",
                [("quiet", real_now, "0.001", "0.1"), ("show-room", real_now, "0.1", "10")],
            )

    def test_scopes_and_cookies(self):
        denied = self.client.get("/api/seller")
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied.headers["WWW-Authenticate"], 'Basic realm="Seller"')
        self.assertEqual(self.client.get("/seller/login").status_code, 200)
        self.assertEqual(self.client.get("/seller", auth=ADMIN).status_code, 200)
        admin = self.client.get("/api/seller", auth=ADMIN).json()
        self.assertEqual(admin["money"], {"received": 20000, "returned": 0.0, "waiting": 0})
        self.assertTrue(admin["demo"] and admin["training_data"])
        self.assertEqual({row["shop"] for row in admin["orders"]}, {"warm", "quiet"})
        self.assertEqual(admin["mcp_log"][0]["repeats"], 3)
        self.assertNotIn("hidden", json.dumps(admin))
        self.assertTrue(next(plan for plan in admin["plans"] if plan["id"] == "quiet-order")["confirmed_service"])
        self.assertEqual((admin["usage"]["calls"], admin["economics"]["model_rub"]), (1, "0.1"))
        scene = self.client.get("/api/seller?chat=scene-chat", auth=ADMIN).json()
        self.assertEqual({row["shop"] for row in scene["orders"]}, {"show-room"})
        self.assertFalse(scene["demo"])
        self.assertEqual(scene["economics"]["model_rub"], "10")
        self.assertEqual(self.client.get("/api/seller?chat=quiet-chat", auth=ADMIN).status_code, 404)
        self.assertEqual(self.client.get("/api/seller?chat=scene-chat", headers={"X-Seller-Key": QUIET_KEY}).status_code, 404)

        self.app.state.public_base_url = "https://seller.example.test"
        with TestClient(self.app, base_url="https://seller.example.test") as https:
            response = https.post("/api/seller/session", json={"key": WARM_KEY})
            self.assertEqual(response.status_code, 200)
            cookie = response.headers["Set-Cookie"]
            self.assertIn(COOKIE + "=", cookie)
            for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
                self.assertIn(attr, cookie)
            view = https.get("/api/seller", auth=ADMIN).json()
            self.assertEqual(set(view["shops"]), {"warm"})
            self.assertFalse(view["demo"])
            bad = https.get("/api/seller", auth=ADMIN, headers={"X-Seller-Key": "x" * 24})
            self.assertEqual((bad.status_code, bad.json()["detail"]), (401, "Проверьте код кабинета"))
            https.post("/api/seller/session/clear")
            self.assertEqual(https.get("/api/seller").status_code, 401)

    def test_model_conversations_show_measured_usage_and_outcomes_in_seller_scope(self):
        rows = [
            ("quiet-chat", "quiet", "ok", 100, 10, "0.015"),
            ("quiet-chat", "quiet", "ok", 80, 5, "0.01"),
            ("warm-chat", "warm", "ok", 70, 5, "0.035"),
            ("scene-chat", "show-room", "ok", 1000, 100, "2"),
        ]
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO chats(id,shop,state) VALUES('left-chat','quiet',?)", ('{"closed":true}',))
            db.execute("INSERT INTO chats(id,shop,state) VALUES('zero-chat','quiet',?)",
                       (json.dumps({"created": 1, "history": [{"role": "user", "text": "Я подумаю"}]}),))
            db.execute("INSERT INTO chats(id,shop,state) VALUES('empty-chat','quiet',?)",
                       (json.dumps({"history": [{"role": "assistant", "text": "Здравствуйте"}]}),))
            db.execute("INSERT INTO objections(chat_id,reason) VALUES('zero-chat','Нужно подумать')")
            rows.append(("left-chat", "quiet", "no_usage", 0, 0, None))
            db.executemany(
                "INSERT INTO model_usage(chat_id,shop,status,input,output,cost_rub,created) VALUES(?,?,?,?,?,?,?)",
                [(*row, self.model.clock() + i) for i, row in enumerate(rows)],
            )
        report = self.client.get("/api/seller", auth=ADMIN).json()["model_conversations"]
        self.assertEqual((report["conversations"], report["average_tokens"], report["average_kopeks"]), (4, 67.5, 2))
        latest = report["latest"]
        self.assertEqual([row["outcome"] for row in latest], ["left", "handoff", "paid", "active"])
        self.assertEqual((latest[2]["calls"], latest[2]["input"], latest[2]["output"], latest[2]["kopeks"]),
                         (2, 180, 15, 2.5))
        self.assertEqual((latest[-1]["calls"], latest[-1]["kopeks"]), (0, 0))
        self.assertIsNone(latest[0]["kopeks"])
        quiet = self.client.get("/api/seller", headers={"X-Seller-Key": QUIET_KEY}).json()["model_conversations"]
        self.assertEqual({row["chat_id"] for row in quiet["latest"]}, {"quiet-chat", "left-chat", "zero-chat"})
        scene = self.client.get("/api/seller?chat=scene-chat", auth=ADMIN).json()["model_conversations"]
        self.assertEqual([row["chat_id"] for row in scene["latest"]], ["scene-chat"])

    def test_cabinet_metrics_and_issued_plans_stay_in_shop_scope(self):
        now = self.service.now()
        with self.store.db(write=True) as db:
            db.execute("DELETE FROM handoffs WHERE chat_id='quiet-chat'")
            db.executemany("INSERT INTO objections VALUES(?, 'Нужно подумать')",
                           [("quiet-chat",), ("warm-chat",), ("scene-chat",)])
            db.executemany(
                """INSERT INTO treatment_plans(code,shop,draft,created,expires,chat_id,follow_at)
                   VALUES(?,?,?,?,?,?,?)""",
                [(f"sample-{shop}", shop, json.dumps({"patient": patient, "doctor": "Врач",
                  "service": "Лечение", "total": 120000, "stages": [{}], "phone": "+1234567890"}),
                  now, now + 1000, chat, now + 100)
                 for shop, patient, chat in [("quiet", "Анна", None), ("warm", "Олег", "warm-chat")]],
            )
            db.executemany(
                "INSERT INTO receipts(id,order_id,status,number,issued_at) VALUES(?,?,'succeeded',?,?)",
                [(f"receipt-{shop}", f"{shop}-order", shop, now) for shop in ("quiet", "warm", "scene")],
            )
            db.execute(
                """INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,verified_at)
                   VALUES('older','quiet-chat','quiet','{}','2027-03-10',2000,'RUB',?,?,'succeeded',?)""",
                [now - 31 * 86400] * 3,
            )
        response = self.client.get("/api/seller?shop=quiet", auth=ADMIN)
        self.assertEqual(response.status_code, 200)
        view = response.json()
        self.assertTrue(view["demo"])
        self.assertEqual(set(view["shops"]), {"quiet"})
        self.assertEqual(view["journal"], {"payments": 2, "refunds": 0, "receipts": 1})
        self.assertEqual(view["money"]["received"], 22000)
        e = view["economics"]
        self.assertEqual((e["payments"], e["paid_plans"], e["received"]), (1, 1, 20000))
        self.assertEqual((e["deferred"], e["returned_after_deferral"], e["waiting"]), (1, 1, 100000))
        self.assertEqual(view["workload"]["quiet"]["waiting_patients"], 1)
        self.assertEqual(view["plans"][0]["stage_payments"], [True, False])
        self.assertEqual([plan["patient"] for plan in view["issued_plans"]], ["Анна"])
        self.assertNotIn("phone", view["issued_plans"][0])
        self.assertNotIn("code", view["issued_plans"][0])
        self.assertEqual(self.client.get("/api/seller?shop=show-room", auth=ADMIN).status_code, 404)
        owner = self.client.get("/api/seller?shop=quiet", headers={"X-Seller-Key": WARM_KEY}).json()
        self.assertEqual(set(owner["shops"]), {"warm"})
        self.assertEqual([plan["patient"] for plan in owner["issued_plans"]], ["Олег"])
        empty = self.client.get("/api/seller?shop=showcase", auth=ADMIN).json()
        self.assertEqual(empty["journal"], {"payments": 0, "refunds": 0, "receipts": 0})
        self.assertEqual(empty["economics"]["payments"], 0)
        self.assertEqual(empty["workload"]["showcase"]["waiting_patients"], 0)

    def test_manager_can_gate_both_link_and_autocharge(self):
        data = self.client.get("/api/seller", auth=ADMIN).json()
        self.assertEqual({(item["id"], item["kind"]) for item in data["approvals"]},
                         {("warm-order", "link"), ("quiet-part", "stage"), ("quiet-part", "auto")})
        self.assertEqual(self.worker.calls, [])
        path = "/api/seller/approvals/"
        quiet = {"X-Seller-Key": QUIET_KEY}
        warm = {"X-Seller-Key": WARM_KEY}
        self.assertEqual(self.client.post(path + "warm-order", headers=quiet, json={"kind": "link"}).status_code, 404)
        self.assertEqual(self.client.post(path + "quiet-part", headers=quiet, json={"kind": "link"}).status_code, 409)
        self.assertEqual(self.client.post(path + "warm-order", headers=warm, json={"kind": "link"}).json(), {"ok": True})
        self.assertEqual(self.worker.calls, [("link", "warm-order")])
        self.assertEqual(self.client.post(path + "quiet-part", headers=quiet, json={"kind": "auto"}).json(), {"ok": True})
        self.assertEqual(self.worker.calls, [("link", "warm-order"), ("auto", "quiet-part")])
        with self.store.db() as db:
            got = {(row["order_id"], row["kind"]) for row in db.execute("SELECT * FROM payment_approvals")}
        self.assertEqual(got, {("warm-order", "link"), ("quiet-part", "auto")})

    def test_handoff_review_cannot_cross_shop_or_review_human_request(self):
        path = "/api/seller/handoffs/"
        warm = {"X-Seller-Key": WARM_KEY}
        quiet = {"X-Seller-Key": QUIET_KEY}
        self.assertEqual(self.client.post(path + "1/review", headers=warm).status_code, 404)
        self.assertEqual(self.client.post(path + "2/review", auth=ADMIN).status_code, 404)
        self.assertEqual(self.client.post(path + "1/review", headers=quiet).json(), {"ok": True})
        reviewed = self.client.get("/api/seller", headers=quiet).json()["handoffs"][0]
        self.assertTrue(reviewed["reviewed_at"])
        self.client.post(path + "1/review", headers=quiet)
        self.assertEqual(
            self.client.get("/api/seller", headers=quiet).json()["handoffs"][0]["reviewed_at"],
            reviewed["reviewed_at"],
        )

from decimal import ROUND_HALF_UP, Decimal

from config import WorkloadMinutes

SALARY_RUB = 70_690
MONTH_HOURS = 160
ACTION_COUNTS = (*WorkloadMinutes.model_fields, "charges", "handoffs")

ACTION_COUNTS_SQL = """
WITH scoped_chats AS (
    SELECT id FROM chats WHERE shop=:shop AND (:chat_id IS NULL OR id=:chat_id)
), scoped_orders AS (
    SELECT o.id, o.verified_at FROM orders o JOIN scoped_chats c ON c.id=o.chat_id
    WHERE o.shop=:shop
), actions(kind, happened_at) AS (
    SELECT 'followup', p.follow_sent FROM treatment_plans p JOIN scoped_chats c ON c.id=p.chat_id
    WHERE p.shop=:shop AND p.follow_sent IS NOT NULL
    UNION ALL
    SELECT 'links', a.created FROM attempts a JOIN scoped_orders o ON o.id=a.order_id
    WHERE a.url<>'' AND a.mode NOT IN ('auto','retry')
    UNION ALL
    SELECT 'reconciliations', verified_at FROM scoped_orders WHERE verified_at IS NOT NULL
    UNION ALL
    SELECT 'receipts', r.issued_at FROM receipts r JOIN scoped_orders o ON o.id=r.order_id
    WHERE r.status='succeeded' AND r.number<>''
    UNION ALL
    SELECT 'reminders', l.created FROM mcp_log l JOIN scoped_chats c ON c.id=l.chat_id
    WHERE l.tool='decision' AND json_extract(l.arguments,'$.label')='Напомнил об оплате'
    UNION ALL
    SELECT 'charges', o.verified_at FROM attempts a JOIN scoped_orders o ON o.id=a.order_id
    WHERE a.mode IN ('auto','retry') AND a.status='succeeded' AND o.verified_at IS NOT NULL
    UNION ALL
    SELECT 'money_questions', l.created FROM mcp_log l JOIN scoped_chats c ON c.id=l.chat_id
    WHERE l.tool='agent_turn'
      AND json_extract(l.arguments,'$.source')='model'
      AND json_extract(l.arguments,'$.money')=1
      AND COALESCE(json_extract(l.arguments,'$.fallback'),0)=0
      AND COALESCE(json_extract(l.arguments,'$.human'),0)=0
      AND COALESCE(json_extract(l.arguments,'$.outcome'),'') NOT IN ('blocked','fallback')
    UNION ALL
    SELECT 'handoffs', h.created FROM handoffs h JOIN scoped_chats c ON c.id=h.chat_id
)
SELECT kind, COUNT(*) FROM actions
WHERE (:since IS NULL OR happened_at>=:since) AND (:until IS NULL OR happened_at<=:until)
GROUP BY kind
"""


def count_actions(db, shop, *, since=None, until=None, chat_id=None) -> dict[str, int]:
    totals = dict.fromkeys(ACTION_COUNTS, 0)
    totals.update(db.execute(ACTION_COUNTS_SQL, dict(shop=shop, chat_id=chat_id, since=since, until=until)))
    return totals


def estimate_minutes(counts: dict[str, int], minutes: WorkloadMinutes | None = None) -> int:
    return sum(counts.get(kind, 0) * value for kind, value in (minutes or WorkloadMinutes()).model_dump().items())


def read_minutes(db, shop, settings_shop=None) -> WorkloadMinutes:
    row = db.execute("SELECT minutes FROM workload_settings WHERE shop=?", (settings_shop or shop.id,)).fetchone()
    return WorkloadMinutes.model_validate_json(row["minutes"]) if row else shop.workload_minutes


def save_minutes(db, shop_id, minutes: WorkloadMinutes):
    db.execute(
        "INSERT INTO workload_settings(shop,minutes) VALUES(?,?) ON CONFLICT(shop) DO UPDATE SET minutes=excluded.minutes",
        (shop_id, minutes.model_dump_json()),
    )


def workload_report(db, shop, *, since=None, until=None, chat_id=None, settings_shop=None) -> dict:
    counts = count_actions(db, shop.id, since=since, until=until, chat_id=chat_id)
    minutes = read_minutes(db, shop, settings_shop)
    return {"counts": counts, "minutes": minutes.model_dump(), "estimated_minutes": estimate_minutes(counts, minutes)}


def monthly_projection(estimated_minutes: int, measured_plans: int, monthly_plans: int) -> dict:
    hours = Decimal(estimated_minutes * monthly_plans) / (60 * measured_plans)
    rub = (hours * SALARY_RUB / MONTH_HOURS).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return {"hours": hours.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP), "rub": int(rub)}

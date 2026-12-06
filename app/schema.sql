CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS treatment_plans (
    code TEXT PRIMARY KEY, shop TEXT NOT NULL, draft TEXT NOT NULL, usage_ref TEXT,
    created REAL NOT NULL, expires REAL NOT NULL, chat_id TEXT UNIQUE REFERENCES chats(id), telegram_chat TEXT,
    follow_at REAL NOT NULL, follow_sent REAL, offer_at REAL, offer_sent REAL, offer_until REAL,
    offer_rule TEXT, accepted REAL, stopped INTEGER NOT NULL DEFAULT 0, telegram_queued REAL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS clinic_plan_requests (
    shop TEXT NOT NULL, digest TEXT NOT NULL, code TEXT NOT NULL REFERENCES treatment_plans(code) ON DELETE CASCADE,
    PRIMARY KEY (shop, digest)
);
CREATE TABLE IF NOT EXISTS clinic_notification_deliveries (
    event_id TEXT PRIMARY KEY, plan_code TEXT NOT NULL REFERENCES treatment_plans(code) ON DELETE CASCADE,
    telegram_chat TEXT NOT NULL, delivered_at REAL NOT NULL,
    telegram_message_id INTEGER NOT NULL CHECK(telegram_message_id>0)
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id), shop TEXT NOT NULL,
    offer TEXT NOT NULL, slot TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL,
    payment_id TEXT UNIQUE, url TEXT, verified_at REAL, approval_needed TEXT, payment_test INTEGER
);
CREATE INDEX IF NOT EXISTS order_chat ON orders(chat_id, created);
CREATE TABLE IF NOT EXISTS bookings (
    order_id TEXT PRIMARY KEY REFERENCES orders(id), shop TEXT NOT NULL, slot TEXT NOT NULL,
    created REAL NOT NULL, UNIQUE(shop, slot)
);
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id), order_id TEXT REFERENCES orders(id),
    reason TEXT NOT NULL, created REAL NOT NULL, reviewed_at REAL, detail TEXT, UNIQUE(chat_id, reason)
);
CREATE TABLE IF NOT EXISTS mcp_log (
    id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id), order_id TEXT REFERENCES orders(id),
    tool TEXT NOT NULL, arguments TEXT NOT NULL, result TEXT NOT NULL, created REAL NOT NULL,
    repeats INTEGER NOT NULL DEFAULT 1, last_at REAL
);
CREATE INDEX IF NOT EXISTS mcp_log_chat ON mcp_log(chat_id, id);
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY REFERENCES orders(id), email TEXT NOT NULL, automatic INTEGER NOT NULL,
    consent TEXT NOT NULL, agreed REAL NOT NULL, terms TEXT NOT NULL, method_id TEXT,
    status TEXT NOT NULL DEFAULT 'active', first_mode TEXT NOT NULL DEFAULT 'first',
    card_last4 TEXT, auto_disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS installments (
    id TEXT PRIMARY KEY REFERENCES orders(id), plan_id TEXT NOT NULL REFERENCES plans(id), seq INTEGER NOT NULL,
    name TEXT NOT NULL, due REAL NOT NULL, service_day TEXT NOT NULL, reminded INTEGER NOT NULL DEFAULT 0,
    moved INTEGER NOT NULL DEFAULT 0, stage_confirmed INTEGER NOT NULL DEFAULT 0, stage_confirmed_at REAL,
    stage_index INTEGER, reminded_at REAL, UNIQUE(plan_id, seq)
);
CREATE TABLE IF NOT EXISTS fulfilled_stages (
    plan_id TEXT NOT NULL REFERENCES plans(id), stage_index INTEGER NOT NULL, fulfilled_at REAL NOT NULL,
    PRIMARY KEY(plan_id, stage_index)
);
CREATE TABLE IF NOT EXISTS mandates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, part_id TEXT NOT NULL REFERENCES installments(id), status TEXT NOT NULL,
    amount INTEGER NOT NULL, due REAL NOT NULL, retry_due REAL, service_day TEXT NOT NULL, name TEXT NOT NULL,
    method_id TEXT NOT NULL, card_last4 TEXT NOT NULL, agreed REAL, reconfirmed REAL, consent_text TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS mandate_current ON mandates(part_id) WHERE status IN ('pending', 'active');
CREATE TABLE IF NOT EXISTS payment_approvals (
    order_id TEXT NOT NULL REFERENCES orders(id), kind TEXT NOT NULL, PRIMARY KEY(order_id, kind)
);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'creating', created REAL NOT NULL, expires REAL NOT NULL, remote_id TEXT UNIQUE,
    url TEXT, description TEXT, mandate_id INTEGER REFERENCES mandates(id), UNIQUE(order_id, mode)
);
CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), amount INTEGER NOT NULL,
    explanation TEXT NOT NULL, status TEXT NOT NULL, remote_id TEXT UNIQUE, approved_at REAL, calculation TEXT,
    duplicate_payment_id TEXT
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), refund_id TEXT, status TEXT NOT NULL, number TEXT,
    issued_at REAL
);
CREATE TABLE IF NOT EXISTS receipt_documents (
    receipt_id TEXT PRIMARY KEY REFERENCES receipts(id) ON DELETE CASCADE,
    source_shop TEXT NOT NULL, payment_id TEXT NOT NULL, payload TEXT NOT NULL,
    token TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS reminder (
    chat_id TEXT PRIMARY KEY REFERENCES chats(id), due REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS objections (
    chat_id TEXT NOT NULL REFERENCES chats(id), reason TEXT NOT NULL, UNIQUE(chat_id, reason)
);
CREATE TABLE IF NOT EXISTS merchants (
    id TEXT PRIMARY KEY, settings TEXT NOT NULL, token TEXT NOT NULL, owner_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS model_usage (
    id INTEGER PRIMARY KEY, shop TEXT NOT NULL, status TEXT NOT NULL, input INTEGER NOT NULL DEFAULT 0,
    output INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0, created REAL,
    reserved_microrub INTEGER NOT NULL DEFAULT 0, cost_usd TEXT, cost_rub TEXT, chat_id TEXT, operation TEXT
);
CREATE TABLE IF NOT EXISTS clock (
    id INTEGER PRIMARY KEY CHECK(id=1), stamp REAL NOT NULL, origin REAL
);
CREATE TABLE IF NOT EXISTS demo_operations (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL,
    args TEXT NOT NULL, related TEXT, saved TEXT, tenant TEXT NOT NULL DEFAULT '', card_last4 TEXT, decline_reason TEXT
);
CREATE TABLE IF NOT EXISTS demo_card (
    id INTEGER PRIMARY KEY CHECK(id=1), declines INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS buyer_tg_bots (
    shop TEXT PRIMARY KEY REFERENCES merchants(id), token TEXT NOT NULL, username TEXT NOT NULL,
    origin TEXT
);

CREATE TABLE IF NOT EXISTS buyer_tg_chats (
    shop TEXT NOT NULL, telegram_chat INTEGER NOT NULL,
    chat_id TEXT NOT NULL UNIQUE REFERENCES chats(id), email TEXT,
    PRIMARY KEY (shop, telegram_chat)
);
CREATE TABLE IF NOT EXISTS buyer_tg_callbacks (
    code TEXT PRIMARY KEY, shop TEXT NOT NULL, telegram_chat INTEGER NOT NULL,
    message_id INTEGER, turn TEXT NOT NULL, chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE, notice_id TEXT,
    FOREIGN KEY (shop, telegram_chat) REFERENCES buyer_tg_chats(shop, telegram_chat)
);
CREATE INDEX IF NOT EXISTS buyer_tg_callback_scope ON buyer_tg_callbacks (shop, telegram_chat);
CREATE TABLE IF NOT EXISTS buyer_tg_offsets (
    shop TEXT PRIMARY KEY, offset INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS buyer_tg_outbox (
    shop TEXT NOT NULL, update_id INTEGER NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (shop, update_id, seq)
);
CREATE TABLE IF NOT EXISTS buyer_tg_events (
    chat_id TEXT NOT NULL REFERENCES chats(id), event TEXT NOT NULL,
    PRIMARY KEY (chat_id, event)
);
CREATE TABLE IF NOT EXISTS buyer_tg_reminder_deliveries (
    event_id TEXT PRIMARY KEY, shop TEXT NOT NULL,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    telegram_chat INTEGER NOT NULL, delivered_at REAL NOT NULL,
    telegram_message_id INTEGER NOT NULL CHECK (telegram_message_id > 0)
);
CREATE TABLE IF NOT EXISTS buyer_tg_clock (
    chat_id TEXT PRIMARY KEY REFERENCES chats(id), stamp REAL NOT NULL, origin REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_keys (
    shop TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
    window INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS workload_settings (
    shop TEXT PRIMARY KEY, minutes TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seller_assistant_refunds (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL, proposal TEXT NOT NULL, expires REAL NOT NULL,
    telegram_chat INTEGER, telegram_message INTEGER
);

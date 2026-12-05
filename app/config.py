import json
import os
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

Money = Annotated[int, Field(strict=True, ge=1, le=1_000_000_000)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Description = Annotated[str, StringConstraints(min_length=1, max_length=500)]
ReceiptMode = Literal["partial_prepayment", "full_prepayment", "advance"]
SCHEDULE_ERROR = "Проверьте даты, этапы и сроки доплаты: перенос и повтор должны укладываться до услуги"
STAGE_ERROR = "Минимум должен укладываться в цену, этапы должны идти по порядку"


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)


class Later(Rules):
    name: Description
    price: Money
    months: Annotated[int, Field(ge=1, le=24)]


class Stage(Rules):
    id: Slug
    name: Description
    price: Money
    minimum: Money
    remainder_due: Name
    aliases: list[Name] = Field(default_factory=list, max_length=10)
    later: list[Later] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def check_order(self):
        months = [item.months for item in self.later]
        if self.minimum > self.price or months != sorted(set(months)):
            raise ValueError(STAGE_ERROR)
        return self


class Expense(Rules):
    name: Name
    max_rub: Money


class FollowupOffer(Rules):
    kind: Literal["none", "lock", "gift", "discount"] = "none"
    text: str = Field(default="", max_length=400)
    percent: int = Field(default=5, ge=1, le=99)
    days: int = Field(default=3, ge=1, le=365)

    @model_validator(mode="after")
    def require_gift(self):
        if self.kind == "gift" and not self.text:
            raise ValueError("Укажите подарок")
        return self


Minutes = Annotated[int, Field(strict=True, ge=0, le=1440)]


class WorkloadMinutes(Rules):
    followup: Minutes = 5
    links: Minutes = 3
    reconciliations: Minutes = 3
    receipts: Minutes = 2
    reminders: Minutes = 2
    money_questions: Minutes = 7


class Shop(Rules):
    id: Slug
    name: Name
    kind: Name
    default_stage: Slug
    slots: list[date] = Field(min_length=1, max_length=60)
    regulated_plan: bool
    link_minutes: Annotated[int, Field(ge=1, le=120)]
    refund_days: Annotated[int, Field(ge=1, le=30)]
    lead_days: Annotated[int, Field(ge=2, le=30)]
    retry_days: Annotated[int, Field(ge=1, le=14)]
    move_days: Annotated[int, Field(ge=0, le=14)]
    stages: list[Stage] = Field(min_length=1, max_length=12)
    refund_expenses: list[Expense] = Field(default_factory=list, max_length=12)
    vat_code: Annotated[int, Field(ge=1, le=12)]
    tax_system_code: Annotated[int, Field(ge=1, le=6)]
    payment_subject: Literal["service"] = "service"
    receipt_payment_mode: ReceiptMode = "partial_prepayment"
    require_link_approval: bool = False
    require_auto_approval: bool = False
    large_payment_rub: Money = 100_000
    demo_minutes: bool = False
    consultation_required: bool = False
    public_demo: bool = False
    consultation_stage: Slug | None = None
    consultation_price_range: tuple[Money, Money] | None = None
    followup_hour: int = Field(default=11, ge=0, le=23)
    followup_offer: FollowupOffer = Field(default_factory=FollowupOffer)
    workload_minutes: WorkloadMinutes = Field(default_factory=WorkloadMinutes)
    telegram_chat_id: Annotated[str, StringConstraints(pattern=r"^-?[1-9][0-9]{0,15}$")] | None = None

    @model_validator(mode="before")
    @classmethod
    def remove_legacy_refunds(cls, data):
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k not in {"full_refund_days", "late_refund_percent"}}
        return data

    @model_validator(mode="after")
    def check_rules(self):
        ids = {stage.id for stage in self.stages}
        names = {stage.name.casefold() for stage in self.stages}
        if (
            len(set(self.slots)) != len(self.slots)
            or len(ids) != len(self.stages)
            or len(names) != len(self.stages)
            or self.default_stage not in ids
            or self.consultation_stage is not None and self.consultation_stage not in ids
            or self.consultation_price_range is not None
            and self.consultation_price_range[0] > self.consultation_price_range[1]
            or max(self.retry_days, self.move_days) >= self.lead_days
        ):
            raise ValueError(SCHEDULE_ERROR)
        if len({item.name.casefold() for item in self.refund_expenses}) != len(self.refund_expenses):
            raise ValueError("Названия видов расходов должны различаться")
        return self


def shop_rules(data: dict) -> Shop:
    mode = os.getenv("YOOKASSA_RECEIPT_PAYMENT_MODE")
    return Shop.model_validate(dict(data, receipt_payment_mode=mode) if mode else data)


def env_dict(name: str, *, value_type: type = str) -> dict:
    try:
        values = json.loads(os.getenv(name) or "{}")
        if not isinstance(values, dict) or any(type(value) is not value_type for value in values.values()):
            raise ValueError
        return values
    except ValueError:
        raise ValueError(f"Укажите {name} как JSON со значениями по кодам магазинов") from None


def load_shops(directory: Path) -> dict[str, Shop]:
    shops = {}
    for path in sorted(directory.glob("*.json")):
        try:
            shop = shop_rules(json.loads(path.read_text(encoding="utf-8")))
        except (ValidationError, ValueError):
            raise ValueError(f"Не удалось прочитать правила продавца в {path.name}") from None
        if shop.id in shops:
            raise ValueError(f"Повторяется идентификатор в {path.name}")
        shops[shop.id] = shop
    return shops


def shop_tokens(demo: bool) -> dict[str, str]:
    tokens = env_dict("YOOKASSA_MCP_TOKENS")
    single = os.getenv("YOOKASSA_MCP_TOKEN", "").strip()
    if single:
        tokens.setdefault(os.getenv("YOOKASSA_MCP_SHOP") or "quiet", single)
    tokens = {shop: token.strip() for shop, token in tokens.items() if token.strip()}
    if demo and tokens:
        raise ValueError("Для учебного MCP оставьте настоящие MCP-токены пустыми")
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("У каждого исходного магазина должен быть отдельный MCP-токен")
    return tokens

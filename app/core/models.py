from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Money = Annotated[Decimal, Field(ge=0)]
Positive = Annotated[Decimal, Field(gt=0)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Evidence(Model):
    quote: str = Field(min_length=1, max_length=4000)
    document: str
    url: AnyHttpUrl | None = None
    section: str | None = None
    observed_at: AwareDatetime = Field(default_factory=utcnow)


class Regime(StrEnum):
    ADVANTAGE = "advantage"
    RESTRICTION = "restriction"
    PROHIBITION = "prohibition"
    COMBINED = "combined"
    NONE = "none"
    UNKNOWN = "unknown"


class Requirement(Model):
    name: str
    operator: Literal["eq", "ge", "gt", "le", "lt", "range", "in"]
    value: str
    upper: str | None = None
    unit: str | None = None
    alternatives: list[str] = []
    mandatory: bool = True
    evidence: Evidence | None = None

    @model_validator(mode="after")
    def validate_operator(self):
        if self.operator == "range" and self.upper is None:
            raise ValueError("У диапазона нужна верхняя граница")
        if self.operator == "in" and not self.alternatives:
            raise ValueError("У альтернативного требования нужен список")
        return self


class Position(Model):
    key: str = Field(min_length=1, max_length=80)
    name: str
    quantity: Positive
    unit: str
    category: str | None = None
    okpd2: str | None = None
    ktru: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    sku: str | None = None
    gost: str | None = None
    tu: str | None = None
    certificate_types: list[str] = []
    packaging: str | None = None
    origin_requirement: str | None = None
    warranty: str | None = None
    installation: bool | None = None
    assembly: bool | None = None
    unloading: bool | None = None
    equivalents: bool | None = None
    requirements: list[Requirement] = []
    evidence: Evidence | None = None


class DocumentRef(Model):
    name: str
    url: AnyHttpUrl | None = None
    blob: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")
    revision: str | None = None

    @model_validator(mode="after")
    def address(self):
        if not (self.url or self.blob):
            raise ValueError("У документа нужна ссылка или хеш загруженного файла")
        return self


class Costs(Model):
    unloading: Money | None = None
    packaging: Money | None = None
    marking: Money | None = None
    installation: Money | None = None
    platform_fee: Money | None = None
    bank_guarantee_fee: Money | None = None
    financing: Money | None = None
    other: Money | None = None
    refundable_bid: Money | None = None
    refundable_contract: Money | None = None
    refundable_warranty: Money | None = None
    buyer_advance_percent: Annotated[Decimal, Field(ge=0, le=100)] | None = None
    supplier_prepayment_percent: Annotated[Decimal, Field(ge=0, le=100)] | None = None
    supplier_balance_after_customer_payment: bool | None = None


class Notice(Model):
    number: str = Field(pattern=r"^[0-9]{10,25}$")
    title: str
    url: AnyHttpUrl
    platform_url: AnyHttpUrl | None = None
    law: str | None = None
    nmck: Positive | None = None
    customer: str | None = None
    customer_inn: str | None = None
    published_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    deadline: AwareDatetime | None = None
    status: Literal["open", "closed", "cancelled", "unknown"] = "unknown"
    method: str | None = None
    price_only: bool | None = None
    delivery_region: int | None = None
    delivery_address: str | None = None
    delivery_term: str | None = None
    max_delivery_days: int | None = Field(None, ge=0)
    payment_terms: str | None = None
    advance_terms: str | None = None
    bid_security: str | None = None
    contract_security: str | None = None
    warranty_security: str | None = None
    goods_only: bool | None = None
    requires_license: bool | None = None
    requires_sro: bool | None = None
    requires_experience: bool | None = None
    smp_sonko: bool | None = None
    participation_notes: str | None = None
    regime: Regime = Regime.UNKNOWN
    regime_evidence: list[Evidence] = []
    position_regimes_reviewed: bool | None = None
    origin_confirmation_rules: str | None = None
    warranty: str | None = None
    acceptance: str | None = None
    penalties: str | None = None
    obligations: str | None = None
    positions: list[Position] = []
    positions_complete: bool = False
    position_count_hint: int | None = Field(None, ge=0)
    documents: list[DocumentRef] = []
    evidence: dict[str, Evidence] = {}
    costs: Costs = Field(default_factory=Costs)
    checked_at: AwareDatetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def unique_positions(self):
        if len({item.key for item in self.positions}) != len(self.positions):
            raise ValueError("Идентификаторы товарных позиций должны быть уникальны")
        return self


class Offer(Model):
    supplier: str
    url: AnyHttpUrl
    name: str
    site: AnyHttpUrl | None = None
    inn: str | None = None
    entity_verified: bool | None = None
    supplier_type: Literal["manufacturer", "importer", "distributor", "wholesaler", "retailer", "marketplace", "unknown"] = "unknown"
    position_key: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    sku: str | None = None
    country: str | None = None
    origin_eligible: bool | None = None
    origin_evidence: Evidence | None = None
    registry_number: str | None = None
    price: Positive | None = None
    wholesale_price: Positive | None = None
    wholesale_min_packs: int | None = Field(None, ge=1)
    order_min: Money | None = None
    pack_size: Positive | None = None
    unit: str | None = None
    currency: str | None = None
    vat_included: bool | None = None
    availability: Literal["in_stock", "out_of_stock", "quote", "unknown"] = "unknown"
    stock_packs: int | None = Field(None, ge=0)
    delivery_days: int | None = Field(None, ge=0)
    delivery_destination: str | None = None
    delivery_cost: Money | None = None
    delivery_group: str | None = None
    international_direct: bool | None = None
    import_extra_cost: Money | None = None
    phone: str | None = None
    email: str | None = None
    attributes: dict[str, str] = {}
    certificates: dict[str, Evidence] = {}
    evidence: dict[str, Evidence] = {}
    checked_at: AwareDatetime = Field(default_factory=utcnow)


class HistoricalContract(Model):
    number: str
    title: str
    url: AnyHttpUrl
    ended_at: AwareDatetime
    nmck: Positive
    price: Money
    customer_inn: str | None = None
    supplier: str | None = None
    participants: int | None = Field(None, ge=1)
    accepted: int | None = Field(None, ge=0)
    okpd2: list[str] = []
    ktru: list[str] = []
    quantities: dict[str, Positive] = {}
    specification: dict[str, str] = {}
    evidence: Evidence


class ImportBundle(Model):
    notices: list[Notice] = []
    offers: dict[str, list[Offer]] = {}
    contracts: list[HistoricalContract] = []

from pathlib import Path
from decimal import Decimal
from zoneinfo import ZoneInfo
import os

import yaml
from dotenv import load_dotenv
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
DATA = Path(os.getenv("TENDER_DATA_DIR", str(ROOT / "data"))).resolve()
CONFIG_FILE = Path(os.getenv("TENDER_CONFIG", str(ROOT / "config.yaml"))).resolve()


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)
    procurement_law: str = "44-FZ"
    regions: list[int] = [78]
    delivery_city: str = "Санкт-Петербург"
    min_nmck: Decimal = Field(Decimal(1), gt=0)
    max_nmck: Decimal = Field(Decimal(500000), gt=0)
    national_regime: str = "advantage"
    allow_restrictions: bool = False
    allow_prohibitions: bool = False
    allow_combined_national_regime: bool = False
    allowed_origins: str = "all"
    allow_foreign_goods: bool = True
    allow_mixed_origin: bool = True
    require_national_advantage_eligibility: bool = False
    exclude_license_required: bool = True
    exclude_sro_required: bool = True
    exclude_special_experience_required: bool = True
    smp_sonko_eligible: bool | None = None
    goods_only: bool = True
    max_positions: int | None = Field(None, ge=1)
    exclude_medical: bool = False
    exclude_fuel: bool = False
    active_only: bool = True
    purchase_cost_min_percent: Decimal = Field(20, ge=0, le=100)
    purchase_cost_max_percent: Decimal = Field(40, ge=0, le=100)
    show_below_minimum_cost: bool = True
    working_capital_limit_enabled: bool = False
    max_working_capital: Decimal = Field(70000, ge=0)
    preferred_suppliers_count: int = Field(3, ge=1)
    min_hours_until_deadline: int | None = Field(24, ge=0)
    scan_interval_minutes: int = 60
    timezone: str = "Europe/Moscow"
    telegram_enabled: bool = False
    excluded_keywords: list[str] = []
    excluded_okpd2_codes: list[str] = []
    eis_enabled: bool = True
    eis_browser_fallback: bool = False
    eis_listing_urls: list[AnyHttpUrl] = ["https://zakupki.gov.ru/epz/order/extendedsearch/results.html"]
    feed_urls: list[AnyHttpUrl] = []
    competition_feed_urls: list[AnyHttpUrl] = []
    supplier_feed_urls: list[AnyHttpUrl] = []
    max_notices_per_scan: int | None = Field(None, ge=1)
    notice_workers: int = Field(4, ge=1, le=12)
    document_workers: int = Field(4, ge=1, le=12)
    supplier_workers: int = Field(6, ge=1, le=16)
    supplier_pages_per_position: int = Field(50, ge=1, le=200)
    eis_lookback_days: int = Field(7, ge=1, le=30)
    procurement_rss_urls: list[AnyHttpUrl] = []
    procurement_search_queries: list[str] = []
    llm_rpm: int | None = Field(None, ge=1)
    llm_tpm: int | None = Field(None, ge=1)
    llm_complex_model: str | None = None
    eis_listing_page_limit: int | None = Field(None, ge=1)
    max_listing_pages: int = Field(3, ge=1, le=25)
    timeout_seconds: float = Field(12, gt=0, le=120)
    min_request_interval_seconds: float = Field(0.75, ge=0, le=60)
    network_retries: int = Field(2, ge=0, le=5)
    document_cache_hours: int = Field(48, ge=0)
    offer_max_age_hours: int = Field(48, ge=1)
    tavily_plan_only: bool = True
    search_daily_request_limit: int | None = Field(None, ge=1)
    search_cache_hours: int = Field(24, ge=0)
    automatic_supplier_search: bool = True
    search_queries_per_position: int = Field(5, ge=1, le=12)
    search_seconds_per_position: int = Field(45, ge=0, le=300)
    search_results_per_query: int = Field(4, ge=1, le=20)
    margin_tax_percent: Decimal = Field(6, ge=0, lt=100)
    margin_import_discount_percent: Decimal = Field(0, ge=0, le=15)
    margin_inspector_cost: Decimal | None = Field(None, ge=0)
    target_profit: Decimal = Field(10000, ge=0)
    projection_discount: int = Field(15, ge=0, le=90)
    tax_mode: str = "manual"
    tax_rate_percent: Decimal | None = Field(None, ge=0, lt=100)
    vat_percent: Decimal | None = Field(None, ge=0, lt=100)
    vat_input_credit: Decimal = Field(0, ge=0)
    reserve_percent: Decimal = Field(5, ge=0, le=100)
    unknown_extra_cost_min: Decimal = Field(0, ge=0)
    unknown_extra_cost_max: Decimal | None = Field(None, ge=0)
    llm_daily_limit_usd: Decimal = Field(0, ge=0)
    llm_daily_token_limit: int = Field(50000, ge=0)
    llm_input_usd_per_million: Decimal | None = Field(None, ge=0)
    llm_output_usd_per_million: Decimal | None = Field(None, ge=0)
    llm_max_input_chars: int = Field(12000, ge=1000, le=60000)
    llm_output_tokens: int = Field(2500, ge=256, le=8000)
    llm_parallel_requests: int = Field(1, ge=1, le=8)
    weights: dict[str, int] = {
        "profit": 25, "match": 20, "reliability": 15, "competition": 15,
        "capital": 10, "simplicity": 10, "timing": 5,
    }

    @model_validator(mode="after")
    def consistent(self):
        ZoneInfo(self.timezone)
        if self.min_nmck > self.max_nmck or self.purchase_cost_min_percent > self.purchase_cost_max_percent:
            raise ValueError("Минимум должен быть меньше максимума или равен ему")
        if self.scan_interval_minutes not in {0, 30, 60, 180, 360, 1440}:
            raise ValueError("Интервал должен быть 0, 30, 60, 180, 360 или 1440 минут")
        if self.national_regime not in {"advantage", "restriction", "prohibition", "combined", "none", "any"}:
            raise ValueError("Неизвестный национальный режим")
        if self.tax_mode not in {"manual", "usn_income", "usn_profit", "osno_ip", "company", "npd"}:
            raise ValueError("Неизвестный налоговый режим")
        if self.unknown_extra_cost_max is not None and self.unknown_extra_cost_max < self.unknown_extra_cost_min:
            raise ValueError("Максимум неизвестных расходов меньше минимума")
        if set(self.weights) != set(type(self).model_fields["weights"].default) or any(
            x < 0 for x in self.weights.values()
        ) or not sum(self.weights.values()):
            raise ValueError("Укажите семь неотрицательных весов и хотя бы один положительный")
        return self


def load_settings() -> Settings:
    data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    return Settings.model_validate(data or {})


def save_settings(settings: Settings) -> None:
    temporary = CONFIG_FILE.with_suffix(".tmp")
    temporary.write_text(yaml.safe_dump(settings.model_dump(mode="json"), allow_unicode=True, sort_keys=False), encoding="utf-8")
    temporary.replace(CONFIG_FILE)

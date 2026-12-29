"""Британский фунт (GBP) — валюта источника цен (парсер myvitamins.com).

Цена в фунтах пересчитывается в валюты витрины так же, как цена в лирах: курс из
тех же источников, наценка валютной пары из «Настроек маржи».
"""

import importlib
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.apps import apps as django_apps
from django.core.cache import cache
from django.core.management import call_command
from rest_framework.test import APIRequestFactory

from apps.catalog.currency_models import (
    CurrencyRate,
    GlobalCurrencySettings,
    MarginSettings,
    MarkupScale,
    ProductPrice,
)
from apps.catalog.listing_filters import apply_price_filter
from apps.catalog.management.commands import update_currency_rates as rates_command
from apps.catalog.models import Product
from apps.catalog.serializers import ProductSerializer
from apps.catalog.services import currency_service as legacy_service_module
from apps.catalog.utils.currency_converter import currency_converter
from apps.catalog.utils.currency_service import (
    CurrencyRateService,
    _normalize_currency_for_rate,
    clear_rate_memo,
)
from apps.scrapers.base.utils import extract_currency

# 1 GBP = 100 RUB, 1 USD = 80 RUB, 1 TRY = 2 RUB, 1 KZT = 0.16 RUB
CBR_RESPONSE = {
    "Valute": {
        "USD": {"CharCode": "USD", "Nominal": 1, "Value": 80.0},
        "EUR": {"CharCode": "EUR", "Nominal": 1, "Value": 90.0},
        "TRY": {"CharCode": "TRY", "Nominal": 10, "Value": 20.0},
        "KZT": {"CharCode": "KZT", "Nominal": 100, "Value": 16.0},
        "GBP": {"CharCode": "GBP", "Nominal": 1, "Value": 100.0},
    }
}


@pytest.fixture(autouse=True)
def _clean_rate_caches():
    clear_rate_memo()
    cache.clear()
    currency_converter.clear_margin_cache()
    yield
    clear_rate_memo()
    cache.clear()
    currency_converter.clear_margin_cache()


@pytest.fixture
def cbr_with_gbp(monkeypatch):
    """ЦБ РФ отдаёт и фунт — как в жизни."""

    def rates(self, source):
        if source == "centralbank_rf":
            return self._parse_cbr_response(CBR_RESPONSE)
        raise ConnectionError(f"network is disabled in tests: {source}")

    monkeypatch.setattr(CurrencyRateService, "get_rates_from_source", rates)


@pytest.fixture
def gbp_rates(db, cbr_with_gbp):
    success, _message = CurrencyRateService().update_rates()
    assert success
    clear_rate_memo()
    cache.clear()


# --- загрузка курса ---------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("service_class", [CurrencyRateService, legacy_service_module.CurrencyRateService])
def test_cbr_response_gives_gbp_rate(service_class):
    rates = service_class()._parse_cbr_response(CBR_RESPONSE)

    assert rates["GBP-RUB"] == Decimal("100")
    assert rates["RUB-GBP"] == Decimal("0.01")


@pytest.mark.django_db
def test_other_sources_give_gbp_rate():
    service = CurrencyRateService()

    open_rates = service._parse_openexchangerates_response(
        {"base": "USD", "rates": {"RUB": 80, "GBP": 0.8}}
    )
    assert open_rates["GBP-USD"] == Decimal("1.25")

    nbk_rates = service._parse_nbk_response(
        "<rss><channel>"
        "<item><title>USD</title><description>500</description></item>"
        "<item><title>GBP</title><description>625</description></item>"
        "</channel></rss>"
    )
    assert nbk_rates["GBP-KZT"] == Decimal("625")

    tcmb_rates = service._parse_tcmb_response(
        "<Tarih_Date>"
        '<Currency CurrencyCode="USD"><ForexBuying>40</ForexBuying></Currency>'
        '<Currency CurrencyCode="GBP"><ForexBuying>50</ForexBuying></Currency>'
        "</Tarih_Date>"
    )
    assert tcmb_rates["GBP-TRY"] == Decimal("50")


@pytest.mark.django_db
def test_update_rates_task_saves_gbp(gbp_rates):
    assert CurrencyRate.objects.get(from_currency="GBP", to_currency="RUB").rate == Decimal("100")
    assert CurrencyRate.objects.get(from_currency="RUB", to_currency="GBP").rate == Decimal("0.01")


@pytest.mark.django_db
def test_update_currency_rates_command_saves_gbp(monkeypatch):
    """Кнопка «Обновить выбранные курсы» в админке вызывает эту команду."""

    def fake_get(url, timeout=None):
        if "cbr-xml-daily" not in url:
            raise ConnectionError("network is disabled in tests")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: CBR_RESPONSE)

    monkeypatch.setattr(rates_command.requests, "get", fake_get)

    call_command("update_currency_rates")

    assert CurrencyRate.objects.get(from_currency="GBP", to_currency="RUB").rate == Decimal("100")


# --- пересчёт ---------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "target, converted, with_margin",
    [
        ("RUB", "800.00", "880.00"),
        ("KZT", "5000.00", "5500.00"),
        ("USD", "10.00", "11.00"),
        ("TRY", "400.00", "440.00"),
    ],
)
def test_gbp_price_converts_with_pair_margin(gbp_rates, target, converted, with_margin):
    MarginSettings.objects.create(currency_pair=f"GBP-{target}", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()

    original, converted_price, price_with_margin = currency_converter.convert_price(
        Decimal("8.00"), "GBP", target
    )

    assert original == Decimal("8.00")
    assert converted_price == Decimal(converted)
    assert price_with_margin == Decimal(with_margin)


@pytest.mark.django_db
def test_gbp_pair_without_margin_setting_uses_zero(gbp_rates):
    _original, converted, with_margin = currency_converter.convert_price(Decimal("8.00"), "GBP", "RUB")

    assert converted == with_margin == Decimal("800.00")


def test_gbp_is_known_source_currency():
    # валюта источника, но не валюта витрины: покупателю фунт не предлагается
    assert "GBP" not in currency_converter.get_supported_currencies()
    assert _normalize_currency_for_rate("£") == "GBP"
    Product._meta.get_field("currency").clean("GBP", None)
    ProductPrice._meta.get_field("base_currency").clean("GBP", None)
    CurrencyRate._meta.get_field("from_currency").clean("GBP", None)


@pytest.mark.parametrize("price", ["£8.00", "8.00 GBP", "8,00 gbp"])
def test_extract_currency_recognises_pound(price):
    assert extract_currency(price) == "GBP"


# --- товар с ценой в фунтах -------------------------------------------------


def _gbp_product():
    return Product.objects.create(
        name="Vitamin D3",
        slug="vitamin-d3-gbp",
        product_type="supplements",
        price=Decimal("8.00"),
        currency="GBP",
        is_active=True,
        is_available=True,
    )


@pytest.fixture
def no_product_markup(db):
    settings = GlobalCurrencySettings.load()
    settings.default_margin_percentage = Decimal("0")
    settings.markup_scale = None
    settings.save()
    return settings


@pytest.mark.django_db
def test_gbp_product_is_served_in_shop_currencies(gbp_rates, no_product_markup):
    MarginSettings.objects.create(currency_pair="GBP-RUB", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()
    product = _gbp_product()

    request = APIRequestFactory().get("/", HTTP_X_CURRENCY="RUB")
    data = ProductSerializer(product, context={"request": request}).data

    assert data["price"] == Decimal("880.00")
    assert data["currency"] == "RUB"
    assert set(data["prices_in_currencies"]) == {"RUB", "USD", "KZT", "EUR", "TRY", "USDT"}

    price_info = ProductPrice.objects.get(product=product)
    assert price_info.base_currency == "GBP"
    assert price_info.rub_price_with_margin == Decimal("880.00")
    assert price_info.kzt_price == Decimal("5000.00")
    assert price_info.try_price == Decimal("400.00")


@pytest.mark.django_db
def test_gbp_product_without_loaded_rate_does_not_break_api(no_product_markup):
    """Сразу после выкатки курса GBP в базе ещё нет: карточка отдаётся, а не падает."""
    product = _gbp_product()

    request = APIRequestFactory().get("/", HTTP_X_CURRENCY="RUB")
    data = ProductSerializer(product, context={"request": request}).data

    assert data["price"] == Decimal("8.00")
    assert data["currency"] == "GBP"


@pytest.mark.django_db
def test_markup_scale_sees_gbp_price_in_lira(gbp_rates, monkeypatch):
    """Шкала наценки выбирает ступень по цене в лирах — фунт тоже переводится."""
    monkeypatch.setattr(Product, "update_currency_prices", lambda *args, **kwargs: None)
    scale = MarkupScale.objects.create(name="GBP")
    scale.steps.create(price_from=0, percent=100)
    scale.steps.create(price_from=5000, percent=50)
    settings = GlobalCurrencySettings.load()
    settings.default_margin_percentage = Decimal("15")
    settings.markup_scale = scale
    settings.save()
    Product.objects.create(
        name="cheap", slug="gbp-cheap", product_type="accessories", currency="GBP",
        price=Decimal("8"), is_active=True,
    )  # 400 лир → +100 % → 16
    Product.objects.create(
        name="dear", slug="gbp-dear", product_type="accessories", currency="GBP",
        price=Decimal("200"), is_active=True,
    )  # 10 000 лир → +50 % → 300

    def found(query):
        from django.http import QueryDict

        request = SimpleNamespace(query_params=QueryDict(query), headers={})
        return set(apply_price_filter(Product.objects.all(), request).values_list("slug", flat=True))

    assert found("min_price=15&max_price=17") == {"gbp-cheap"}
    assert found("min_price=290&max_price=310") == {"gbp-dear"}


# --- наценка пар GBP по умолчанию ------------------------------------------


@pytest.mark.django_db
def test_migration_copies_try_pair_margins_to_gbp():
    migration = importlib.import_module("apps.catalog.migrations.0252_gbp_pair_margins")
    MarginSettings.objects.create(currency_pair="TRY-RUB", margin_percentage=Decimal("12"))
    MarginSettings.objects.create(currency_pair="TRY-KZT", margin_percentage=Decimal("7"), is_active=False)
    MarginSettings.objects.create(currency_pair="USD-RUB", margin_percentage=Decimal("3"))
    MarginSettings.objects.create(currency_pair="GBP-USD", margin_percentage=Decimal("1"))

    migration.copy_try_margins_to_gbp(django_apps, None)
    migration.copy_try_margins_to_gbp(django_apps, None)  # повторный запуск ничего не меняет

    margins = dict(
        MarginSettings.objects.filter(currency_pair__startswith="GBP-").values_list(
            "currency_pair", "margin_percentage"
        )
    )
    assert margins == {
        "GBP-RUB": Decimal("12.00"),
        "GBP-KZT": Decimal("7.00"),
        "GBP-USD": Decimal("1.00"),
    }
    assert MarginSettings.objects.get(currency_pair="GBP-KZT").is_active is False

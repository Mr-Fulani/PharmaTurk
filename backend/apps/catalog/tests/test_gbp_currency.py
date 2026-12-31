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
from django.http import QueryDict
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
from apps.catalog.models import Category, Product, Service
from apps.catalog.serializers import ProductCardSerializer, ProductSerializer
from apps.catalog.services import currency_service as legacy_service_module
from apps.catalog.utils.currency_converter import currency_converter
from apps.orders.cart_reminders import format_money
from apps.orders.models import Cart, CartItem
from apps.orders.serializers import CartSerializer
from apps.catalog.utils.currency_service import (
    CurrencyRateService,
    _normalize_currency_for_rate,
    clear_rate_memo,
)
from apps.scrapers.base.utils import extract_currency
from apps.users.models import User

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
    assert "GBP" in currency_converter.get_supported_currencies()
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


@pytest.mark.django_db
def test_migration_gives_buyer_pound_the_rouble_margins():
    """Решение владельца 31.12.2026: в фунтах наценка пары — как в рублях."""
    migration = importlib.import_module("apps.catalog.migrations.0255_gbp_buyer_pair_margins")
    MarginSettings.objects.create(currency_pair="TRY-RUB", margin_percentage=Decimal("12"))
    MarginSettings.objects.create(currency_pair="GBP-RUB", margin_percentage=Decimal("10"))
    MarginSettings.objects.create(currency_pair="USD-RUB", margin_percentage=Decimal("3"))

    migration.copy_rouble_margins_to_pound(django_apps, None)
    migration.copy_rouble_margins_to_pound(django_apps, None)  # повторный запуск ничего не меняет

    margins = dict(
        MarginSettings.objects.filter(currency_pair__endswith="-GBP").values_list(
            "currency_pair", "margin_percentage"
        )
    )
    assert margins == {"TRY-GBP": Decimal("12.00"), "GBP-GBP": Decimal("10.00")}


@pytest.mark.django_db
def test_migration_keeps_existing_pound_pair_and_skips_missing_source():
    migration = importlib.import_module("apps.catalog.migrations.0255_gbp_buyer_pair_margins")
    MarginSettings.objects.create(currency_pair="TRY-RUB", margin_percentage=Decimal("12"))
    MarginSettings.objects.create(currency_pair="TRY-GBP", margin_percentage=Decimal("5"))

    migration.copy_rouble_margins_to_pound(django_apps, None)

    assert MarginSettings.objects.get(currency_pair="TRY-GBP").margin_percentage == Decimal("5.00")
    assert not MarginSettings.objects.filter(currency_pair="GBP-GBP").exists()  # пары GBP-RUB нет


# --- фунт как валюта покупателя --------------------------------------------


@pytest.fixture
def shop(gbp_rates, no_product_markup):
    """Товар в лирах и товар в фунтах, наценки пар как на проде для RUB."""
    MarginSettings.objects.create(currency_pair="TRY-RUB", margin_percentage=Decimal("10"))
    MarginSettings.objects.create(currency_pair="GBP-RUB", margin_percentage=Decimal("10"))
    MarginSettings.objects.create(currency_pair="TRY-USD", margin_percentage=Decimal("5"))
    currency_converter.clear_margin_cache()
    turkish = Product.objects.create(
        name="Turkish", slug="buyer-try", product_type="accessories", currency="TRY",
        price=Decimal("100"), old_price=Decimal("150"), is_active=True, is_available=True,
    )
    british = Product.objects.create(
        name="British", slug="buyer-gbp", product_type="accessories", currency="GBP",
        price=Decimal("8"), old_price=Decimal("10"), is_active=True, is_available=True,
    )
    return SimpleNamespace(turkish=turkish, british=british)


def _public(product, currency):
    """(цена, зачёркнутая цена, валюта) — как их получают карточка и список."""
    request = APIRequestFactory().get("/", HTTP_X_CURRENCY=currency)
    data = ProductSerializer(product, context={"request": request}).data
    card = ProductCardSerializer(product, context={"request": request}).data
    for field in ("price", "old_price_formatted", "currency"):
        assert card[field] == data[field]
    old_amount, old_currency = data["old_price_formatted"].split()
    assert old_currency == data["currency"]
    return (
        str(Decimal(str(data["price"])).quantize(Decimal("0.01"))),
        str(Decimal(old_amount).quantize(Decimal("0.01"))),
        data["currency"],
    )


def _cart(products, currency):
    cart = Cart.objects.create(session_key=f"buyer-{currency}", currency=currency)
    for product in products:
        CartItem.objects.create(
            cart=cart, product=product, quantity=2, price=product.price, currency=product.currency,
        )
    request = APIRequestFactory().get("/", HTTP_X_CURRENCY=currency)
    data = CartSerializer(cart, context={"request": request}).data
    return {
        "items": [(str(item["price"]), str(item["total"]), item["currency"]) for item in data["items"]],
        "total": str(Decimal(str(data["total_amount"])).quantize(Decimal("0.01"))),
        "model_total": str(Decimal(str(cart.total_amount)).quantize(Decimal("0.01"))),
    }


# Цены в валютах, которые были у покупателя до фунта. Числа сняты до правки и не должны
# измениться ни на копейку: (цена, зачёркнутая цена, валюта).
EXISTING_CURRENCY_PRICES = {
    "RUB": {"turkish": ("220.00", "330.00", "RUB"), "british": ("880.00", "1100.00", "RUB")},
    "USD": {"turkish": ("2.63", "3.94", "USD"), "british": ("10.00", "12.50", "USD")},
    "EUR": {"turkish": ("2.22", "3.33", "EUR"), "british": ("8.89", "11.11", "EUR")},
    "TRY": {"turkish": ("100.00", "150.00", "TRY"), "british": ("400.00", "500.00", "TRY")},
    "KZT": {"turkish": ("1250.00", "1875.00", "KZT"), "british": ("5000.00", "6250.00", "KZT")},
    "USDT": {"turkish": ("2.58", "3.86", "USDT"), "british": ("10.30", "12.88", "USDT")},
}


@pytest.mark.django_db
@pytest.mark.parametrize("currency", sorted(EXISTING_CURRENCY_PRICES))
def test_existing_buyer_currencies_keep_their_prices(shop, currency):
    expected = EXISTING_CURRENCY_PRICES[currency]

    assert _public(shop.turkish, currency) == expected["turkish"]
    assert _public(shop.british, currency) == expected["british"]


@pytest.mark.django_db
def test_existing_buyer_currencies_keep_cart_totals(shop):
    assert _cart([shop.turkish, shop.british], "RUB") == {
        "items": [("220.00", "440.00", "RUB"), ("880.00", "1760.00", "RUB")],
        "total": "2200.00",
        "model_total": "2200.00",
    }


@pytest.mark.django_db
def test_existing_buyer_currency_price_filter_is_unchanged(shop):
    def found(query, currency):
        request = SimpleNamespace(query_params=QueryDict(query), headers={"X-Currency": currency})
        return set(apply_price_filter(Product.objects.all(), request).values_list("slug", flat=True))

    assert found("min_price=200&max_price=250", "RUB") == {"buyer-try"}
    assert found("min_price=800&max_price=900", "RUB") == {"buyer-gbp"}
    assert found("min_price=9&max_price=11", "USD") == {"buyer-gbp"}


@pytest.mark.django_db
def test_buyer_sees_turkish_and_british_prices_in_pounds(shop):
    MarginSettings.objects.create(currency_pair="TRY-GBP", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()

    # 100 лир = 2 фунта, +10 % пары TRY-GBP
    assert _public(shop.turkish, "GBP") == ("2.20", "3.30", "GBP")
    # британский товар в своей валюте: пары GBP-GBP нет — цена источника
    assert _public(shop.british, "GBP") == ("8.00", "10.00", "GBP")


@pytest.mark.django_db
def test_british_price_in_pounds_follows_gbp_gbp_margin(shop):
    MarginSettings.objects.create(currency_pair="GBP-GBP", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()

    assert _public(shop.british, "GBP") == ("8.80", "11.00", "GBP")


@pytest.mark.django_db
def test_pound_price_without_pair_margin_is_plain_conversion(shop):
    """Пары TRY-GBP нет — наценка пары 0 %: цена дешевле, но не ошибка."""
    assert _public(shop.turkish, "GBP") == ("2.00", "3.00", "GBP")


@pytest.mark.django_db
def test_cart_in_pounds(shop):
    MarginSettings.objects.create(currency_pair="TRY-GBP", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()

    assert _cart([shop.turkish, shop.british], "GBP") == {
        "items": [("2.20", "4.40", "GBP"), ("8.00", "16.00", "GBP")],
        "total": "20.40",
        "model_total": "20.40",  # от неё считаются промокоды
    }


@pytest.mark.django_db
def test_price_filter_in_pounds(shop):
    MarginSettings.objects.create(currency_pair="TRY-GBP", margin_percentage=Decimal("10"))
    currency_converter.clear_margin_cache()
    category = Category.objects.create(name="Fifty", slug="gbp-fifty", margin_percent=Decimal("50"))
    Product.objects.create(
        name="Marked", slug="buyer-try-marked", product_type="accessories", currency="TRY",
        price=Decimal("100"), category=category, is_active=True,
    )  # 2,20 фунта × 1,5 наценки раздела = 3,30
    Product.objects.create(
        name="Sale", slug="buyer-gbp-sale", product_type="accessories", currency="GBP",
        price=Decimal("30"), old_price=Decimal("20"), is_active=True,
    )  # действует меньшая из двух цен — 20

    def found(query):
        request = SimpleNamespace(query_params=QueryDict(query), headers={"X-Currency": "GBP"})
        return set(apply_price_filter(Product.objects.all(), request).values_list("slug", flat=True))

    assert found("min_price=2&max_price=2.5") == {"buyer-try"}
    assert found("min_price=3&max_price=3.5") == {"buyer-try-marked"}
    assert found("min_price=7&max_price=9") == {"buyer-gbp"}
    assert found("min_price=19&max_price=21") == {"buyer-gbp-sale"}
    assert found("max_price=1") == set()


@pytest.mark.django_db
def test_service_price_in_pounds(gbp_rates):
    service = Service.objects.create(
        name="Consult", slug="gbp-service", price=Decimal("100"), currency="TRY", is_active=True,
    )

    assert service.get_price("GBP") == Decimal("2.00")


def test_pound_is_buyer_currency():
    User._meta.get_field("currency").clean("GBP", None)
    assert format_money(Decimal("8.5"), "GBP", "en") == "8.50\xa0£"

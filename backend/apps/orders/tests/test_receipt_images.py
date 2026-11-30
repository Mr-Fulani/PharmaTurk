"""Чек: иконки соцсетей и логотип — PNG по адресу сайта (почта вырезает SVG), в PDF — с диска; длинные суммы не рвутся."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings

from apps.orders.services import (
    _deny_receipt_external_resource,
    _receipt_local_image,
    receipt_image_urls,
    render_receipt_html,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
PAYLOAD = {
    "number": "R-1",
    "meta": {"receipt_number": "R-1", "issued_at": NOW, "created_at": NOW},
    "customer": {"name": "Клиент", "phone": "+7", "email": "c@example.test"},
    "seller": {"name": "Mudaroba", "email": "info@example.test", "telegram_url": "https://t.me/x"},
    "items": [{
        "product_name": "Товар", "quantity": 12, "price": "1 234 567.00", "total": "14 814 804.00",
        "currency": "RUB", "price_on_request": False,
    }],
    "shipping": {"method": "Курьер"},
    "payment": {"method": "Менеджер", "status": "Ожидает"},
    "totals": {"items": "14 814 804.00", "shipping": "0.00", "discount": "0.00", "total": "14 814 804.00",
               "currency": "RUB"},
}


@override_settings(FRONTEND_SITE_URL="https://mudaroba.example")
def test_receipt_uses_png_by_absolute_site_url_not_svg():
    html = render_receipt_html(None, PAYLOAD)

    assert "<svg" not in html
    for name in ("logo", "telegram", "whatsapp", "instagram"):
        assert f'src="https://mudaroba.example/static/orders/emails/{name}.png"' in html
        assert _receipt_local_image(f"https://mudaroba.example/static/orders/emails/{name}.png").startswith(b"\x89PNG")


@override_settings(FRONTEND_SITE_URL="https://mudaroba.example")
@pytest.mark.parametrize("url", [
    "https://example.com/static/orders/emails/logo.png",
    "https://mudaroba.example/static/orders/emails/../../../settings.py",
    "file:///etc/passwd",
])
def test_pdf_reads_only_receipt_images_from_disk(url):
    assert _receipt_local_image(url) is None


def test_receipt_header_shows_site_seal_logo():
    """В шапке — печать сайта (docs/images/logo-seal), а не прежний полумесяц."""
    from django.contrib.staticfiles import finders
    from PIL import Image

    with Image.open(finders.find("orders/emails/logo.png")) as logo:
        assert logo.size == (112, 112)
        red, green, blue, _alpha = logo.convert("RGBA").getpixel((56, 20))
        assert red > 2 * green and red > 2 * blue  # красный сургуч у верхнего края, не золото
    assert 'width="56" height="56" alt="Mudaroba"' in render_receipt_html(None, PAYLOAD)


def test_long_amounts_do_not_break_inside_number():
    html = render_receipt_html(None, PAYLOAD)

    assert '<span\n                        style="white-space:nowrap;">1 234 567.00</span> RUB' in html
    assert '<span\n                        style="white-space:nowrap;">14 814 804.00</span> RUB' in html
    assert html.count("white-space:nowrap") == 5  # два числа позиции и три строки итогов (скидки нет)


@pytest.mark.parametrize("locale", ["ru", "en"])
@override_settings(
    FRONTEND_SITE_URL="https://mudaroba.example",
    R2_CONFIG={"endpoint_url": "https://storage.example", "bucket_name": "receipts"},
)
def test_pdf_embeds_receipt_images_without_network(locale):
    """В PDF иконки и логотип есть (с диска), а посторонние адреса по-прежнему запрещены."""
    from apps.orders.services import generate_and_save_receipt

    order = SimpleNamespace(id=7, number="R-1", contact_name="Test", created_at=NOW, save=Mock())
    html = render_receipt_html(None, PAYLOAD, locale) + '<img src="https://example.com/tracker.png">'
    blocked = []

    def deny(url, *args, **kwargs):
        blocked.append(url)
        return _deny_receipt_external_resource(url, *args, **kwargs)

    with (
        patch("apps.orders.services.render_receipt_html", return_value=html),
        patch("apps.orders.services.get_r2_client"),
        patch("apps.orders.services._deny_receipt_external_resource", new=deny),
        patch("apps.orders.services._receipt_local_image", wraps=_receipt_local_image) as local,
    ):
        _, pdf = generate_and_save_receipt(order, locale=locale)

    assert pdf is not None and pdf.startswith(b"%PDF-")
    served = {call.args[0] for call in local.call_args_list}
    assert set(receipt_image_urls().values()) <= served
    assert blocked == ["https://example.com/tracker.png"]

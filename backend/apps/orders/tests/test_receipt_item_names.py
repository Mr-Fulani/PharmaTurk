"""Чек: английское название товара из записи раздела, номер в шапке, разметка PDF; способ доставки в админке."""

from types import SimpleNamespace

import pytest

from apps.orders.services import (
    _receipt_item_name,
    _serialize_product_translations,
    render_receipt_html,
)
from apps.orders.tests.test_receipt_images import PAYLOAD


def _translations(*pairs):
    items = [SimpleNamespace(locale=locale, name=name, description="") for locale, name in pairs]
    return SimpleNamespace(all=lambda: items)


def test_medicine_translations_come_from_domain_record():
    """У лекарств переводы лежат в записи раздела, а общая карточка — без переводов."""
    medicine = SimpleNamespace(translations=_translations(("en", "ATARAX (hydroxyzine), 30 pcs"), ("ru", "АТАРАКС, 30 шт.")))
    product = SimpleNamespace(translations=_translations(), domain_item=medicine, product_type="medicines")

    translations = _serialize_product_translations(product)

    assert _receipt_item_name("АТАРАКС, 30 шт.", translations, "en") == "ATARAX (hydroxyzine), 30 pcs"


def test_russian_receipt_and_missing_translation_keep_order_name():
    translations = [{"locale": "en", "name": "ATARAX"}, {"locale": "ru", "name": "АТАРАКС (каталог)"}]

    assert _receipt_item_name("АТАРАКС (заявка)", translations, "ru") == "АТАРАКС (заявка)"
    assert _receipt_item_name("АТАРАКС (заявка)", [{"locale": "en", "name": ""}], "en") == "АТАРАКС (заявка)"


def test_header_shows_receipt_number_and_pdf_layout_rules():
    html = render_receipt_html(None, PAYLOAD, print_styles=True)

    assert 'letter-spacing:0.5px;">Чек заказа № R-1</div>' in html
    # WeasyPrint не читает width/valign из атрибутов — ширина и выравнивание дублируются стилями
    assert 'table[width="100%"] { width: 100%; }' in html
    assert 'td[valign="top"] { vertical-align: top; }' in html


def test_admin_codes_are_russian_lists_keeping_codes():
    from django import forms

    from apps.orders.admin import _code_choice_field
    from apps.orders.services import PAYMENT_STATUS_TRANSLATIONS, SHIPPING_METHOD_TRANSLATIONS

    field = _code_choice_field(forms.CharField(required=False), "ground", SHIPPING_METHOD_TRANSLATIONS["ru"])
    choices = dict(field.choices)
    assert choices["ground"] == "Наземная доставка" and choices["air"] == "Авиадоставка"
    assert field.clean("air") == "air" and field.clean("") == ""
    # Старое незнакомое значение не теряется при сохранении
    odd = _code_choice_field(forms.CharField(required=False), "Курьер", SHIPPING_METHOD_TRANSLATIONS["ru"])
    assert dict(odd.choices)["Курьер"] == "Курьер"
    # Обязательное поле (статус оплаты) — без пустого варианта
    status = _code_choice_field(forms.CharField(), "unpaid", PAYMENT_STATUS_TRANSLATIONS["ru"])
    assert "" not in dict(status.choices) and dict(status.choices)["unpaid"] == "Не оплачено"


def test_admin_shows_payment_method_language_and_supplier_flag_in_russian():
    from django.contrib.admin.sites import AdminSite

    from apps.orders.admin import OrderAdmin, OrderItemInline
    from apps.orders.models import Order

    admin = OrderAdmin(Order, AdminSite())
    order = SimpleNamespace(payment_method="manager", locale="en")
    assert admin.payment_method_text(order) == "Согласуется с менеджером"
    assert admin.payment_method_text(SimpleNamespace(payment_method="")) == "—"
    assert admin.locale_text(order) == "Английский"
    assert admin.locale_text(SimpleNamespace(locale="ru")) == "Русский"

    inline = OrderItemInline(Order, AdminSite())
    assert str(inline.supplier_confirmation_text(SimpleNamespace(supplier_confirmation_required=False))) == "Нет"
    assert str(inline.supplier_confirmation_text(SimpleNamespace(supplier_confirmation_required=True))) == "Да"


@pytest.mark.django_db
def test_receipt_page_in_english_shows_domain_names():
    """Страница чека на сайте (format=html, Accept-Language: en) — английские названия из записи раздела."""
    from decimal import Decimal
    from unittest.mock import patch
    from uuid import uuid4

    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.catalog.models import MedicineProduct, MedicineProductTranslation
    from apps.orders.models import Order, OrderItem
    from apps.orders.views import OrderViewSet
    from apps.users.models import User

    user = User.objects.create_user(username=f"u{uuid4().hex[:8]}", email=f"{uuid4().hex[:8]}@test.local", password="x" * 20)
    medicine = MedicineProduct.objects.create(name="АТАРАКС", slug=f"atarax-{uuid4().hex}")
    medicine.refresh_from_db()
    MedicineProductTranslation.objects.create(product=medicine, locale="en", name="ATARAX (hydroxyzine)")
    order = Order.objects.create(
        user=user, number=f"RC{uuid4().hex[:8]}", subtotal_amount=Decimal("10"), total_amount=Decimal("10"),
        currency="USD", contact_name="Ali", contact_phone="+971501234567",
    )
    OrderItem.objects.create(order=order, product=medicine.base_product, product_name="АТАРАКС", quantity=1,
                             price=Decimal("10"), total=Decimal("10"))
    # Как в роутере: настройки action (рендереры) передаются во view
    view = OrderViewSet.as_view({"get": "receipt"}, **OrderViewSet.receipt.kwargs)

    def call(lang):
        request = APIRequestFactory().get(f"/receipt/{order.number}", {"format": "html"}, HTTP_ACCEPT_LANGUAGE=lang)
        force_authenticate(request, user=user)
        with patch("apps.orders.views.render_receipt_html", return_value="ok") as render:
            response = view(request, number=order.number)
        assert response.status_code == 200
        return render.call_args.args[1]["items"][0]["product_name"]

    assert call("en-US,en;q=0.9") == "ATARAX (hydroxyzine)"
    assert call("ru") == "АТАРАКС"

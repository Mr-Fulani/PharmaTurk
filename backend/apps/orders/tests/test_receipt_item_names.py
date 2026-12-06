"""Чек: английское название товара из записи раздела, номер в шапке, разметка PDF; способ доставки в админке."""

from types import SimpleNamespace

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
    html = render_receipt_html(None, PAYLOAD)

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

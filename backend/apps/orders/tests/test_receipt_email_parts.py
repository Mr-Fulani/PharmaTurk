"""Письмо с чеком: текстовая часть из своего шаблона, в HTML письма нет правил печати и комментариев.

До 28.12.2026 текстовая часть получалась вырезанием тегов из HTML: в ответе клиента на письмо
вместо чека цитировались правила CSS, комментарий про WeasyPrint, «&nbsp;» и сотни пустых строк.
"""

import re
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core import mail
from django.test import override_settings

from apps.orders.services import render_receipt_html, render_receipt_text
from apps.orders.tasks import _send_email_via_resend, send_order_receipt_task
from apps.orders.tests.test_receipt_images import NOW, PAYLOAD

RECEIPT = {
    **PAYLOAD,
    "customer": {"name": "<b>Test</b> & Co", "phone": "+7 900", "email": "c@example.test"},
    "items": [
        *PAYLOAD["items"],
        {"product_name": "Крем «Роза & Мёд»", "quantity": 1, "price": "0.00", "total": "0.00",
         "currency": "RUB", "price_on_request": True},
    ],
    "shipping": {"method": "Курьер", "address": "Алматы, ул. Абая, 1"},
    "totals": {**PAYLOAD["totals"], "discount": "500.00"},
}
PDF = b"%PDF-1.7 test"


def _sent_message(locale="ru"):
    """Письмо, собранное задачей отправки, — без базы, сети и настоящего PDF."""
    order = SimpleNamespace(id=7, number="R-1", contact_name="Test", created_at=NOW, user=None)
    orders = Mock()
    orders.select_related.return_value.prefetch_related.return_value.get.return_value = order
    with (
        patch("apps.orders.tasks.Order.objects", orders),
        patch("apps.orders.tasks.build_order_receipt_payload", return_value=RECEIPT),
        patch("apps.orders.tasks.generate_and_save_receipt", return_value=("https://cdn.example/r.pdf", PDF)),
    ):
        assert send_order_receipt_task(order_id=7, email="c@example.test", locale=locale) is True
    assert len(mail.outbox) == 1
    return mail.outbox[0]


def _parts(message):
    """(текст, HTML, вложения) из готового MIME-сообщения и проверка порядка частей."""
    mime = message.message()
    assert mime.get_content_type() == "multipart/mixed"
    alternative, attachment = mime.get_payload()
    assert alternative.get_content_type() == "multipart/alternative"
    assert [part.get_content_type() for part in alternative.get_payload()] == ["text/plain", "text/html"]
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_payload(decode=True) == PDF
    text, html = (part.get_payload(decode=True).decode("utf-8") for part in alternative.get_payload())
    return text, html


def test_email_is_plain_then_html_with_pdf_attached():
    message = _sent_message()

    text, html = _parts(message)

    assert message.subject == "Чек по заказу R-1"
    assert text == render_receipt_text(None, RECEIPT)
    assert html == render_receipt_html(None, RECEIPT)


def test_plain_part_is_text_without_markup_styles_and_entities():
    receipt = {**RECEIPT, "customer": PAYLOAD["customer"]}

    for locale in ("ru", "en"):
        text = render_receipt_text(None, receipt, locale)

        for forbidden in ("<", "{", "}", "@page", "@media", "&nbsp;", "&amp;", "WeasyPrint", "\xa0"):
            assert forbidden not in text, forbidden
        assert "\n\n\n" not in text and not text.startswith("\n")
        assert all(line == line.rstrip() for line in text.splitlines())
        assert len(text.splitlines()) < 40


def test_plain_part_keeps_user_text_as_typed():
    """Это не HTML: «&» и «<» остаются как есть, а не превращаются в «&amp;» и «&lt;»."""
    text = render_receipt_text(None, RECEIPT)

    assert "Покупатель: <b>Test</b> & Co\n+7 900\nc@example.test\n" in text
    assert "2. Крем «Роза & Мёд»\n   Кол-во: 1, Цена: по запросу, Сумма: по запросу\n" in text


def test_html_part_has_no_print_rules_comments_or_double_escaping():
    text, html = _parts(_sent_message())

    for forbidden in ("@page", "@media print", "WeasyPrint", "print-spacer", "page-break", "&amp;nbsp;",
                      "&nbsp;", "<!--", "/*", "{#", "{%"):
        assert forbidden not in html, forbidden
    # Из стилей в письме остаётся одно правило для телефона, остальное — в атрибутах style
    assert re.findall(r"<style>(.*?)</style>", html, re.S) == [
        "@media only screen and (max-width:480px){.receipt-amount{font-size:12px !important}}"
    ]
    assert "</strong> \xa0·\xa0 Заказ создан:" in html
    assert "\n\n" not in html


def test_html_part_escapes_user_text():
    _, html = _parts(_sent_message())

    assert "&lt;b&gt;Test&lt;/b&gt; &amp; Co" in html
    assert "<b>Test</b>" not in html
    assert "Крем «Роза &amp; Мёд»" in html


def test_both_parts_show_same_number_items_and_total():
    text, html = _parts(_sent_message())
    plain_html = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace("\xa0", " ")

    for value in ("Чек заказа № R-1", "Товар", "12", "1 234 567.00", "14 814 804.00 RUB", "по запросу",
                  "Курьер", "Алматы, ул. Абая, 1", "Менеджер", "Ожидает", "500.00 RUB", "info@example.test",
                  "30.11.2026"):
        assert value in text, value
        assert value in plain_html, value
    assert "Итого: 14 814 804.00 RUB\n" in text
    assert "Итого 14 814 804.00 RUB" in plain_html


def test_english_receipt_plain_part_uses_english_labels():
    text, _ = _parts(_sent_message("en"))

    assert text.startswith("Mudaroba\nOrder receipt # R-1\nIssued: ")
    assert "Total: 14 814 804.00 RUB\n" in text and "Итого" not in text


def test_pdf_and_receipt_page_keep_print_rules():
    """Правила печати остались там, где нужны: в PDF и на странице чека."""
    html = render_receipt_html(None, RECEIPT, print_styles=True)

    for rule in ("@page {", "@media print {", 'table[width="100%"] { width: 100%; }', '<tr class="print-spacer">',
                 # Подвал PDF по центру, как в письме
                 'tr.avoid-break td[align="center"] { text-align: center; }',
                 'tr.avoid-break td[align="center"] > table { margin-left: auto; margin-right: auto; }'):
        assert rule in html, rule
    for forbidden in ("<!--", "/*", "WeasyPrint", "{#"):
        assert forbidden not in html, forbidden


@override_settings(RESEND_API_KEY="test-key", EMAIL_API_PROVIDER="resend", EMAIL_API_FROM="support@example.test")
def test_resend_gets_text_html_and_pdf():
    message = _sent_message()

    with patch("apps.orders.tasks.requests.post", return_value=Mock(status_code=200)) as post:
        assert _send_email_via_resend(message) is True

    payload = post.call_args.kwargs["json"]
    assert payload["text"] == render_receipt_text(None, RECEIPT)
    assert payload["html"] == render_receipt_html(None, RECEIPT)
    assert [item["content_type"] for item in payload["attachments"]] == ["application/pdf"]

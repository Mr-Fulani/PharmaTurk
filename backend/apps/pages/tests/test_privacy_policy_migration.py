"""Миграция 0013: «Конфиденциальность» — кто управляет сайтом и какие данные он получает (решение владельца 31.12.2026)."""
import importlib

import pytest
from django.apps import apps as django_apps

from apps.pages.models import Page

migration = importlib.import_module('apps.pages.migrations.0013_privacy_policy_text')
FIELDS = tuple(migration.PRIVACY)


def _page(**overrides):
    Page.objects.filter(slug='privacy').delete()
    values = {field: old for field, (old, _new) in migration.PRIVACY.items()}
    values.update(overrides)
    return Page.objects.create(slug='privacy', **values)


@pytest.mark.django_db
def test_template_is_replaced_and_restored():
    page = _page()

    migration.forwards(django_apps, None)
    page.refresh_from_db()
    for field, (_old, new) in migration.PRIVACY.items():
        assert getattr(page, field) == new
    ru, en = page.content_ru, page.content_en
    for text in ('Сайтом mudaroba.com управляет Mudaroba', 'Beyazıt, Fatih, Стамбул 34126, Турция',
                 'support@mudaroba.com', 'только после вашего согласия', 'не запрашиваются и не хранятся'):
        assert text in ru, text
    for text in ('operated by Mudaroba', 'Beyazıt, Fatih, Istanbul 34126, Türkiye', 'support@mudaroba.com',
                 'only after your consent'):
        assert text in en, text
    # Не обещаем того, чего сайт не делает
    for text in ('третьим лицам', 'действующим законодательством', 'данные для оплаты'):
        assert text not in ru + page.meta_description_ru, text
    for text in ('third parties', 'applicable laws', 'payment details'):
        assert text not in en + page.meta_description_en, text
    assert len(page.meta_description_ru) <= 200 and len(page.meta_description_en) <= 200

    migration.forwards(django_apps, None)  # повторный запуск ничего не меняет
    again = Page.objects.get(slug='privacy')
    assert [getattr(again, f) for f in FIELDS] == [getattr(page, f) for f in FIELDS]

    migration.backwards(django_apps, None)
    page.refresh_from_db()
    for field, (old, _new) in migration.PRIVACY.items():
        assert getattr(page, field) == old


@pytest.mark.django_db
def test_text_edited_in_admin_is_not_touched():
    edited = '<p>Свой текст владельца.</p>'
    page = _page(content_ru=edited)

    migration.forwards(django_apps, None)
    page.refresh_from_db()
    assert page.content_ru == edited
    assert page.content_en == migration.PRIVACY['content_en'][1]

"""Миграция 0012: на «О нас» о лекарствах сказано только «сведения справочные» (решение владельца 31.12.2026)."""
import importlib
import json
from pathlib import Path

import pytest
from django.apps import apps as django_apps

from apps.pages.models import Page

trust = importlib.import_module('apps.pages.migrations.0011_trust_texts')
migration = importlib.import_module('apps.pages.migrations.0012_about_medicines_reference')
BEFORE = json.loads((Path(__file__).parent / 'data' / 'pages_before_0011.json').read_text(encoding='utf-8'))
OLD_RU, NEW_RU = migration.ABOUT_MEDICINES['content_ru']
OLD_EN, NEW_EN = migration.ABOUT_MEDICINES['content_en']


def _about_after_0011():
    Page.objects.filter(slug__in=BEFORE).delete()
    page = Page.objects.create(slug='about-us', **BEFORE['about-us'])
    trust.forwards(django_apps, None)
    page.refresh_from_db()
    return page


@pytest.mark.django_db
def test_medicines_line_is_replaced_after_0011_and_restored():
    page = _about_after_0011()
    assert OLD_RU in page.content_ru and OLD_EN in page.content_en
    after_0011 = (page.content_ru, page.content_en)

    migration.forwards(django_apps, None)
    page.refresh_from_db()
    assert NEW_RU in page.content_ru and NEW_EN in page.content_en
    assert page.content_ru.count('справочные') == 2  # пункт об оплате (0010) и новая строка
    for words in ('не продаются', 'подбирает менеджер'):
        assert words not in page.content_ru
    for words in ('not sold', 'selects a medicine'):
        assert words not in page.content_en
    # Остальное, что поставила 0011, на месте
    assert 'не является официальным представителем брендов' in page.content_ru
    assert trust.ADDRESS_RU in page.content_ru and trust.ADDRESS_EN in page.content_en

    migration.forwards(django_apps, None)  # повторный запуск ничего не меняет
    again = Page.objects.get(slug='about-us')
    assert (again.content_ru, again.content_en) == (page.content_ru, page.content_en)

    migration.backwards(django_apps, None)
    page.refresh_from_db()
    assert (page.content_ru, page.content_en) == after_0011


@pytest.mark.django_db
def test_line_edited_in_admin_is_not_touched():
    Page.objects.filter(slug='about-us').delete()
    edited = '<p>Лекарства: свой текст владельца.</p>'
    page = Page.objects.create(slug='about-us', content_ru=edited, content_en='')

    migration.forwards(django_apps, None)
    page.refresh_from_db()
    assert page.content_ru == edited and page.content_en == ''

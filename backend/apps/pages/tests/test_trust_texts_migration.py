"""Миграция 0011: «О нас», «Возврат», «Доставка» без неподтверждаемых обещаний (решение владельца 31.12.2026)."""
import importlib
import json
from pathlib import Path

import pytest
from django.apps import apps as django_apps

from apps.pages.models import Page

migration = importlib.import_module('apps.pages.migrations.0011_trust_texts')
# Тексты страниц, как они стояли на сайте 31.12.2026 до правки.
BEFORE = json.loads((Path(__file__).parent / 'data' / 'pages_before_0011.json').read_text(encoding='utf-8'))
FIELDS = ('content_ru', 'content_en', 'meta_description_ru', 'meta_description_en')


def _create_pages():
    Page.objects.filter(slug__in=BEFORE).delete()
    return {slug: Page.objects.create(slug=slug, **fields) for slug, fields in BEFORE.items()}


@pytest.mark.django_db
def test_every_fragment_matches_live_text_and_is_replaced():
    pages = _create_pages()
    for slug, fields in migration.REPLACEMENTS.items():
        for field, pairs in fields.items():
            for old, _new in pairs:
                assert old in BEFORE[slug][field], f'{slug}.{field}: фрагмент не найден — {old[:50]}'

    migration.forwards(django_apps, None)

    for slug, fields in migration.REPLACEMENTS.items():
        pages[slug].refresh_from_db()
        for field, pairs in fields.items():
            for _old, new in pairs:
                assert new in getattr(pages[slug], field)

    about, returns, delivery = pages['about-us'], pages['returns'], pages['delivery']
    for word in ('100%', 'оригинальн', 'Оригинальн', 'подлинн', 'официальных дистрибьюторов', 'дефицитн',
                 'медикамент', 'ниже рынка'):
        assert word not in about.content_ru, word
    for word in ('100%', 'riginal', 'authentic', 'official distributors', 'medication', 'hard-to-find'):
        assert word not in about.content_en, word
    assert 'не является официальным представителем брендов' in about.content_ru
    assert 'Лекарства на сайте не продаются' in about.content_ru
    assert migration.ADDRESS_RU in about.content_ru and migration.ADDRESS_EN in about.content_en
    # Пункт об оплате (миграция 0010) и остальная вёрстка на месте
    assert 'Оплата по согласованию.' in about.content_ru and about.content_ru.count('<li>') == 7
    assert 'Лекарства,' not in about.meta_description_ru and 'Medicines,' not in about.meta_description_en

    assert 'На лекарства эти правила не распространяются' in returns.content_ru
    assert 'do not apply to medicines' in returns.content_en
    assert '5–10 рабочих дней' in returns.content_ru and '5–10 рабочих дней' in returns.meta_description_ru
    assert 'гарантируем' not in returns.meta_description_ru and 'guarantee' not in returns.meta_description_en

    assert 'бесплатн' not in delivery.content_ru and 'Free shipping' not in delivery.content_en
    assert 'Оплата на сайте не требуется' in delivery.content_ru


@pytest.mark.django_db
def test_second_run_changes_nothing_and_backwards_restores():
    pages = _create_pages()
    migration.forwards(django_apps, None)
    after = {slug: {f: getattr(Page.objects.get(slug=slug), f) for f in FIELDS} for slug in pages}

    migration.forwards(django_apps, None)
    assert after == {slug: {f: getattr(Page.objects.get(slug=slug), f) for f in FIELDS} for slug in pages}

    migration.backwards(django_apps, None)
    for slug in pages:
        page = Page.objects.get(slug=slug)
        for field in FIELDS:
            assert getattr(page, field) == BEFORE[slug][field], f'{slug}.{field}'


@pytest.mark.django_db
def test_text_edited_in_admin_is_not_touched():
    Page.objects.filter(slug__in=BEFORE).delete()
    edited = '<p>Свой текст владельца о компании.</p>'
    page = Page.objects.create(slug='about-us', content_ru=edited, content_en='')

    migration.forwards(django_apps, None)
    page.refresh_from_db()
    assert page.content_ru == edited and page.content_en == ''

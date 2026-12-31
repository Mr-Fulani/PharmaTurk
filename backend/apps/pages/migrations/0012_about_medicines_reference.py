"""
Страница «О нас»: строка о лекарствах — только «сведения справочные» (решение владельца 31.12.2026).

Миграция 0011 поставила «Лекарства на сайте не продаются: сведения о них справочные, препарат
подбирает менеджер по заявке» — «не продаются» рядом с подбором по заявке читается как противоречие.

Меняется только дословно совпадающая строка: правленное в админке миграция не трогает.
Без сети и R2.
"""
from django.db import migrations

ABOUT_MEDICINES = {
    'content_ru': (
        '<p>Лекарства на сайте не продаются: сведения о них справочные, препарат подбирает '
        'менеджер по заявке.</p>',
        '<p>Сведения о лекарствах на сайте справочные.</p>',
    ),
    'content_en': (
        '<p>Medicines are not sold on the site: medicine pages are for reference only, and a '
        'manager selects a medicine on request.</p>',
        '<p>Medicine pages on the site are for reference only.</p>',
    ),
}


def _replace(apps, forward):
    Page = apps.get_model('pages', 'Page')
    page = Page.objects.filter(slug='about-us').first()
    if page is None:
        return
    changed = []
    for field, (old, new) in ABOUT_MEDICINES.items():
        source, target = (old, new) if forward else (new, old)
        value = getattr(page, field) or ''
        if source in value:
            setattr(page, field, value.replace(source, target))
            changed.append(field)
    if changed:
        page.save(update_fields=changed)


def forwards(apps, schema_editor):
    _replace(apps, forward=True)


def backwards(apps, schema_editor):
    _replace(apps, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('pages', '0011_trust_texts'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]

from django.db import migrations

MYVITAMINS_BRAND_SLUG = "myvitamins"


def exclude_myvitamins(apps, schema_editor):
    """Решение владельца 31.12.2026: Myvitamins — вне товарных площадок.

    Только запись своей таблицы: без сети. Бренда ещё нет (каталог не собирали) — ничего
    не делает, галочку ставят в админке бренда.
    """
    Brand = apps.get_model("catalog", "Brand")
    Brand.objects.filter(slug=MYVITAMINS_BRAND_SLUG).update(exclude_from_marketplaces=True)


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0253_brand_exclude_from_marketplaces"),
    ]

    operations = [
        migrations.RunPython(exclude_myvitamins, migrations.RunPython.noop),
    ]

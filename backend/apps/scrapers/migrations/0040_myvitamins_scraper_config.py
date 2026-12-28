"""Настройка парсера Myvitamins в «Конфигурациях парсеров» (решение владельца 28.12.2026).

Без сети и R2: только строка ScraperConfig, как у Aloparça (0038). Автосинхронизация выключена
до пилота, «Включен» — да, иначе задачу из админки не запустить. Бренд — со страницы товара
(почти всё — Myvitamins, несколько товаров магазин подписывает Myprotein), поэтому включён
«Мультибрендовый магазин»; если бренд Myvitamins уже есть в каталоге — он и «Бренд по
умолчанию». Категория по умолчанию — «БАДы». Без прокси, пауза не меньше 2,5 с.
Уже существующую запись миграция не трогает.
"""

from django.db import migrations

CONFIG = {
    "name": "myvitamins",
    "parser_class": "myvitamins",
    "base_url": "https://www.myvitamins.com",
    "description": (
        "БАДы Myvitamins (Великобритания), цены в фунтах (GBP). Каждая фасовка и вкус — отдельная "
        "карточка; наборы, подписки и цифровые гиды не загружаются. Один поток, без прокси, не чаще "
        "запроса в 2,5 с. Автосинхронизация выключена до пилота."
    ),
    "status": "active",
    "is_enabled": True,
    "is_multibrand": True,
    "priority": 100,
    "delay_min": 2.5,
    "delay_max": 4.0,
    "timeout": 30,
    "max_retries": 3,
    # Страница раздела — 28 товаров (~60 карточек, ~3 минуты запросов); весь каталог — 4 страницы.
    "max_pages_per_run": 2,
    "max_products_per_run": 300,
    "max_images_per_product": 8,
    "sync_enabled": False,
    "sync_interval_hours": 24,
    "use_proxy": False,
}


def create_config(apps, schema_editor):
    ScraperConfig = apps.get_model("scrapers", "ScraperConfig")
    Category = apps.get_model("catalog", "Category")
    Brand = apps.get_model("catalog", "Brand")
    if ScraperConfig.objects.filter(parser_class__iexact="myvitamins").exists():
        return
    if ScraperConfig.objects.filter(name=CONFIG["name"]).exists():
        return
    supplements = Category.objects.filter(slug="supplements").first()
    if supplements is None:
        return  # пустая база (тесты, новый стенд): настройку заведут в админке
    ScraperConfig.objects.create(
        default_category=supplements,
        default_brand=Brand.objects.filter(name__iexact="Myvitamins").first(),
        **CONFIG,
    )


def delete_config(apps, schema_editor):
    ScraperConfig = apps.get_model("scrapers", "ScraperConfig")
    ScraperConfig.objects.filter(name=CONFIG["name"], parser_class="myvitamins", total_runs=0).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("scrapers", "0039_scraped_product_log_long_url"),
        ("catalog", "0248_auto_part_numbers_fitments"),
    ]

    operations = [
        migrations.RunPython(create_config, delete_config),
    ]

# PharmaTurk — Полное руководство по парсерам

> Цель этого документа: дать AI-агенту или разработчику достаточно контекста,
> чтобы создать, настроить и запустить парсер для любого нового сайта или
> соцсети без дополнительных вопросов.

---

## Содержание

1. [Архитектура системы](#1-архитектура-системы)
2. [Полный путь данных](#2-полный-путь-данных)
3. [ScrapedProduct — единая структура данных](#3-scrapedproduct--единая-структура-данных)
4. [BaseScraper — базовый класс парсера](#4-basescraper--базовый-класс-парсера)
5. [Создание нового парсера — пошаговый чеклист](#5-создание-нового-парсера--пошаговый-чеклист)
6. [Регистрация парсера](#6-регистрация-парсера)
7. [Модели данных (ScraperConfig, SiteScraperTask)](#7-модели-данных)
8. [Настройка через Django Admin](#8-настройка-через-django-admin)
9. [Категории: как правильно назначить](#9-категории-как-правильно-назначить)
10. [AI-обработка после парсинга](#10-ai-обработка-после-парсинга)
11. [Медиа: загрузка в R2](#11-медиа-загрузка-в-r2)
12. [Полный пример нового парсера](#12-полный-пример-нового-парсера)
13. [Справочник: Ummaland парсер](#13-справочник-ummaland-парсер)
14. [Справочник: Instagram парсер](#14-справочник-instagram-парсер)
15. [Важные ограничения и антипаттерны](#15-важные-ограничения-и-антипаттерны)
16. [Устранение неполадок](#16-устранение-неполадок)
17. [Эксплуатационный контракт парсеров для AI-агента](#17-эксплуатационный-контракт-парсеров-для-ai-агента)
18. [Проверка supplier offer для корзины](#18-проверка-supplier-offer-для-корзины)

---

## 1. Архитектура системы

```
Сайт / Instagram
       │
       ▼
  [ParserClass]           ← наследует BaseScraper
  parse_product_list()    ← возвращает List[ScrapedProduct]
  parse_product_detail()  ← возвращает ScrapedProduct
       │
       ▼
  ScraperIntegrationService   (backend/apps/scrapers/services.py)
  ├── _create_new_product()   ← новый товар
  └── _update_existing_product() ← обновить существующий
       │
       ▼
  CatalogNormalizer            (backend/apps/catalog/services.py)
  normalize_product()
       │
       ├─ создаёт/обновляет  Product  (базовая модель)
       └─ domain_sync сигнал → BookProduct / ClothingProduct / ...
       │
       ▼
  Медиа: download_and_optimize_parsed_media()  → Cloudflare R2
       │
       ▼
  [Ручная AI-обработка через Admin]
  ├── "Полная AI обработка" → лог COMPLETED → вручную "Применить"
  └── "Полная AI обработка + авто-применение" → лог APPROVED → товар уже обновлён
```

**Ключевые принципы:**
- Парсер ТОЛЬКО собирает данные и возвращает `ScrapedProduct`. Он НЕ сохраняет в БД.
- Сохранение в БД — задача `ScraperIntegrationService`.
- AI-обработка запускается ТОЛЬКО вручную из админки (не автоматически при парсинге).
- Медиа хранятся в Cloudflare R2; в БД только URL.

---

## 2. Полный путь данных

### 2.1. Скрапинг → Product + BookProduct

```
ScrapedProduct
  │
  │ ScraperIntegrationService._create_new_product()
  │
  ▼
ProductData (dataclass-посредник)
  │
  │ CatalogNormalizer.normalize_product()
  │
  ▼
Product (базовая запись)   ←  table: catalog_product
  │ post_save signal
  │ ensure_domain_product_for_base()
  ▼
BookProduct / ClothingProduct / ...  ←  table: catalog_bookproduct / ...
  │ _sync_to_base_product() при каждом save BookProduct
  │ (синхронизирует name, price, slug и т.д. обратно в Product)
  ▼
BookProductImage / ProductImage (изображения)
```

### 2.2. Поля: кто что заполняет

| Поле | Заполняет | Примечание |
|------|-----------|------------|
| `name` | Парсер | оригинальное название |
| `description` | Парсер | исходный текст, AI потом его переводит/очищает |
| `price`, `currency` | Парсер | |
| `isbn`, `publisher`, `pages`, `cover_type`, `language` | Парсер (attributes) | для книг |
| `publication_date` | Парсер (attributes.publication_year) | AI тоже может заполнить |
| `stock_quantity` | Парсер, legacy normalizer/AI | `3`/`1000` могут быть только compatibility-значениями и не доказывают точный остаток поставщика |
| `is_new` | ScraperIntegrationService | `True` для только что спарсенных |
| `meta_title`, `meta_description`, `meta_keywords` | AI (EN) | ПУСТЫЕ после парсинга |
| `og_title`, `og_description`, `og_image_url` | AI (EN) | ПУСТЫЕ после парсинга |
| Переводы (ru/en) | AI | текст на двух языках |
| SEO slug | Автоматически из name | |

> **Важно:** SEO/OG поля НИКОГДА не заполняются при парсинге — только AI.
> Если они заполнены не по-английски — это баг.

### 2.3. Разделение ответственности: парсеры, каталог, AI

Парсеры отдают **сырые и разнородные** данные (разные типы товаров — разные поля в `attributes`). Важно понимать, кто что делает:

| Этап | Кто | Что делает |
|------|-----|------------|
| **Сбор** | Парсер | Возвращает `ScrapedProduct`: название, описание, цена, картинки, `attributes` (словарь; у книг — isbn, publisher, у одежды — color, sizes и т.д.). Данные «как есть» с сайта/соцсети. |
| **Структурирование и сохранение** | CatalogNormalizer + ScraperIntegrationService | Преобразуют сырые данные в модели БД: создают/обновляют `Product`, по `product_type` — доменную модель (BookProduct, JewelryProduct и т.д.), **маппят** `attributes` в поля (isbn → BookProduct.isbn, publisher → BookProduct.publisher). То есть «порядок» — какой ключ куда класть — задаёт код каталога и скраперов, не AI. |
| **Обогащение контента и SEO** | AI (вручную из админки) | Работает с **уже сохранённым** товаром. Генерирует/нормализует EN-название и описание, SEO (meta_title, meta_description), переводы, OG-теги. Не решает «это книга, сохрани isbn» и не участвует в первичном маппинге атрибутов в структуру каталога. |

Итого: парсеры дают сырое и разнообразное; **приведение в структуру и первое сохранение** делают каталог и ScraperIntegrationService; AI потом наводит порядок в **текстах и SEO**, а не в маппинге атрибутов.

---

## 3. ScrapedProduct — единая структура данных

Файл: `backend/apps/scrapers/base/scraper.py`

```python
@dataclass
class ScrapedProduct:
    # Обязательно
    name: str                           # Название товара
    
    # Описание и контент
    description: str = ""              # HTML или plain text описание
    
    # Цена
    price: Optional[float] = None      # Числовое значение
    currency: str = "RUB"              # "RUB", "USD", "EUR", "TRY", "KZT"
    
    # Идентификация
    url: str = ""                      # URL страницы товара
    external_id: str = ""              # Уникальный ID товара на сайте-источнике
    sku: str = ""                      # Артикул (если есть)
    barcode: str = ""                  # Штрих-код (если есть)
    
    # Медиа
    images: List[str] = []             # Список URL изображений (главное — первое)
    
    # Категоризация (НЕ ИСПОЛЬЗУЕТСЯ для определения категории в системе)
    category: str = ""                 # Название категории на сайте-источнике
    brand: str = ""                    # Бренд
    
    # Наличие
    is_available: bool = True
    stock_quantity: Optional[int] = None  # None → точный остаток источника неизвестен
    
    # Дополнительные атрибуты (зависят от типа товара)
    attributes: Dict[str, Any] = {}    # Смотри раздел 3.1
    
    # Метаданные парсера
    source: str = ""                   # Имя парсера (заполняется автоматически)
    scraped_at: Optional[str] = None   # ISO datetime (заполняется автоматически)
```

### 3.1. attributes для разных типов товаров

#### Книги (product_type = "books")
```python
attributes = {
    "author": "Мансур Ладанов",         # str — один автор или несколько через запятую
    "publisher": "UMMA LAND",           # str — издательство
    "pages": 208,                       # int — количество страниц
    "isbn": "978-5-6052179-0-9",        # str — ISBN
    "cover_type": "твердый",            # str — твердый/мягкий/суперобложка
    "publication_year": 2023,           # int — год издания
    "language": "rus",                  # str — язык книги
    "age_limit": "12+",                 # str — возрастное ограничение
    "circulation": "3000",              # str — тираж
    # Медиа-атрибуты
    "video_url": "https://...",         # str — URL видео (если есть)
    "og_image": "https://...",          # str — OG изображение (сохраняется в external_data)
    "og_title": "...",                  # str — OG title (сохраняется в external_data)
}
```

#### Одежда (product_type = "clothing")
```python
attributes = {
    "color": "красный",
    "sizes": ["S", "M", "L", "XL"],
    "material": "100% хлопок",
    "gender": "женский",                # мужской / женский / унисекс
    "brand": "Zara",
}
```

#### Украшения (product_type = "jewelry")
```python
attributes = {
    "jewelry_type": "ring",             # str — ring, bracelet, necklace, earrings, pendant
    "material": "золото 585",           # str — материал
    "metal_purity": "585",              # str — проба металла
    "stone_type": "фианит",             # str — тип камня (если есть)
    "carat_weight": 0.5,                # float/Decimal — вес камней в каратах
    "gender": "женский",                # str — мужская, женская, унисекс, детская
}
```

#### Instagram-посты
```python
attributes = {
    "video_url": "https://...",         # URL видео из поста (если есть)
    "is_video": True,                   # флаг — это видео
    "likes_count": 1250,
    "comments_count": 43,
    "hashtags": ["#books", "#islam"],
    "username": "ummaland_books",
    "post_date": "2024-01-15T10:30:00",
}
```

> **Медиа в attributes:** Если есть `video_url` или `og_image` — сервис интеграции
> загружает их в R2 и сохраняет в `product.external_data["seo_data"]`.
> OG-поля (`og_title`, `og_description`) НЕ копируются напрямую на модель товара —
> только в `external_data` для последующего использования AI.

---

## 4. BaseScraper — базовый класс парсера

Файл: `backend/apps/scrapers/base/scraper.py`

### 4.1. Обязательные методы

```python
class MyParser(BaseScraper):

    def get_name(self) -> str:
        """
        Уникальное имя парсера — используется как ключ в реестре и в ScraperConfig.
        Должно быть в нижнем регистре, без пробелов.
        Примеры: "ummaland", "instagram", "zara", "myshop"
        """
        return "myshop"

    def get_supported_domains(self) -> List[str]:
        """
        Список доменов сайта (без протокола, с www и без).
        Используется для автоматического определения парсера по URL.
        """
        return ["myshop.com", "www.myshop.com"]

    def parse_product_list(
        self,
        category_url: str,
        max_pages: int = 10
    ) -> List[ScrapedProduct]:
        """
        Парсит список товаров из категории.
        
        - category_url: URL категории (из SiteScraperTask.url)
        - max_pages: лимит страниц пагинации
        - Должен возвращать пустой список [] при ошибке, не поднимать исключение
        """
        ...

    def parse_product_detail(
        self,
        product_url: str
    ) -> Optional[ScrapedProduct]:
        """
        Парсит страницу одного товара.
        
        - Вызывается для каждого URL из parse_product_list()
        - Возвращает None если страница недоступна или невалидна
        - Должен подробно заполнять все доступные attributes
        """
        ...
```

### 4.2. Вспомогательные методы BaseScraper

```python
# Выполнить HTTP GET с повторными попытками и exponential backoff
html: str = self._make_request(url)

# Получить BeautifulSoup-подобный DataSelector
page = self._parse_page(html, url)

# Логирование
self.logger.info("Парсинг страницы %s", url)
self.logger.warning("Товар без цены: %s", product_name)
self.logger.error("Ошибка запроса: %s", error)

# Задержка между запросами (настраивается в ScraperConfig)
# self.delay_range = (min, max) в секундах — уже встроено в _make_request

# HTTP клиент (httpx.Client с настроенными заголовками)
response = self.client.get(url)
response = self.client.post(url, json=data)
```

### 4.3. Утилиты для обработки данных

```python
from ..base.utils import clean_text, normalize_price, extract_currency

clean_text("<b>Название</b> товара\n\n ")  # → "Название товара"
normalize_price("1 290 руб.")             # → 1290.0
extract_currency("1 290 руб.")            # → "RUB"
extract_currency("$19.99")               # → "USD"
extract_currency("£8.00")                # → "GBP"
```

### 4.4. Авточепочка задач и флаг `SUPPORTS_PAGE_CHUNKING`

Для больших каталогов `run_scraper_task` обходит сайт по чанкам: каждый запуск
парсит `max_pages` страниц и сам ставит следующую задачу (`apply_async`) со
сдвигом `start_page += max_pages`, пока не достигнут `max_products` или каталог
не исчерпан.

**Чепочка работает только для парсеров с настоящей постраничной пагинацией.**
Признак — класс-атрибут на парсере:

```python
class MyParser(BaseScraper):
    SUPPORTS_PAGE_CHUNKING = True   # по умолчанию False (см. BaseScraper)

    def parse_product_list(self, category_url, max_pages=10, start_page=1):
        # обязан стартовать пагинацию именно с start_page
        ...
```

Правила:
- `SUPPORTS_PAGE_CHUNKING = True` ставить **только** если `parse_product_list`
  принимает `start_page` и реально начинает обход с этой страницы. Сейчас флаг
  у ilacfiyati (`?pg=`), lcw (`?sayfa=`), zara, flo, ikea (страница API — 40
  товаров) и ummaland (вся категория одним ответом API, «страница» — 20 товаров).
  Classmethod `supports_page_chunking_for_url(url)` сужает его до ссылок
  категорий: у карточки товара цепочки нет.
- Если парсер не начинает обход с `start_page`, флаг **оставить `False`**
  (сейчас `False` у Bershka, Pull&Bear, Massimo Dutti и Instagram). Иначе чепочка
  будет повторно открывать те же товары: счётчики раздуются (напр. «510
  обновлено» при 104 реальных карточках), а `start_page` уронит парсер без
  такого аргумента (`TypeError`).
- `start_page` передаётся в `parse_product_list` только когда флаг `True`.

### 4.5. Лимиты времени и мягкая остановка

Скрейпинг-задачи в Celery имеют `soft_time_limit = 1ч` и `time_limit = 2ч`
(см. `config/settings.py`). По мягкому лимиту Celery поднимает
`SoftTimeLimitExceeded` — его **нельзя глушить** в `except Exception` парсера
(иначе задача доедет до жёсткого лимита и будет убита `SIGKILL`, оборвав
чепочку). `BaseScraper._make_request` уже пробрасывает это исключение; в своих
широких `except` добавляйте `except SoftTimeLimitExceeded: raise` перед
`except Exception`. Категорийный цикл сервиса ловит его и завершает чанк штатно —
следующий чанк встаёт автоматически.

### 4.6. Состояние обхода каталога (`SUPPORTS_CATALOG_STATE`)

Парсеры с флагом `SUPPORTS_CATALOG_STATE = True` (сейчас `FloParser` и
`IlacFiyatiParser`) получают от сервиса `parser.catalog_state` —
`CatalogTraversalState` из `apps/scrapers/base/catalog_state.py`. Это короткие
контрольные точки в Django cache (TTL 7 дней), общие для всех чанков одного прохода:

- **Пространство ключей** — `site_task_id:run_token`. Resume продолжает тот же
  проход; новый запуск из админки получает новый `run_token` и может заново
  обновить те же товары. Без `site_task_id` состояние живёт только в памяти.
- **Уже сохранённые карточки** (`mark_catalog_product`) отсеиваются до загрузки
  детальной страницы и учитываются как `skipped`. Карточка отмечается только
  после успешного сохранения (`errors == 0`), поэтому упавшее сохранение будет
  повторено. FLO отмечает и все цвета модели из `fashion_variants`.
- **Повтор выдачи.** Набор товаров страницы запоминается после её завершения;
  если та же выдача встретилась на другом номере страницы, каталог закончился.
  Незавершённую страницу (пауза, soft timeout) можно дочитать.
- **Три страницы подряд без новых товаров** останавливают обход.
- **Остаток лимита** `max_products` считается по `catalog_result_count()` —
  числу товаров, уже принятых сервисом, а не по числу отданных парсером.
- `stop_reason` объясняет остановку: лимит, последняя страница, повтор, застой.

**IlacFiyati.** Каталогами считаются `/ilaclar`, `/takviye-edici-gida` и разделы
БАДов `/takviye-edici-gida/<slug>` из `SUPPLEMENT_CATEGORY_SLUGS`. У раздела и
товара одинаковая форма URL, поэтому при появлении у источника новых разделов
список нужно дополнить. Товары берутся только из карточек `div.card.h-100` внутри
блока «Arama Sonuçları»; без этого блока ссылки не извлекаются (меню и фильтры
не должны стать товарами). Если на странице есть `.pagination` без ссылки на
следующую `?pg=`, обход завершается без лишнего запроса.

Карточка БАДа (шаблон источника с 2026-08) кроме таблицы «İlaç Bilgileri» несёт
в аккордеоне `#medicineAccordion` три раздела без отдельных URL
(`SUPPLEMENT_TABS`): «Ürün Bilgisi» (`content-urun-bilgisi` — описание, суточная
порция, хранение, предупреждения, «Sağlık Beyanları»), «Kullanım Alanı»
(`content-kullanim-alani-endikasyon`) и «Ürün İçeriği» (`content-icerik` — таблица
состава с дозами). Парсер кладёт их в `attributes.source_tabs` под ключами
`product_info`, `supplement_indications`, `ingredients` и дописывает в описание
источника; их читает AI-обработка БАДов (`apps/ai/services/supplement_content.py`).
До 25.10.2026 они не сохранялись: у всех 7 883 БАДов каталога есть только строки
«İlaç Bilgileri». Чтобы получить разделы, нужен один полный проход БАДов —
режим «Только изменения» карточку без изменений в строке списка не открывает.
25.10.2026 источник отдавал вместо любой карточки БАДа ошибку PHP
(«Call to undefined function GetDescription()», HTTP 200, 375 байт); парсер такую
страницу не принимает («название препарата не найдено»), данные товара не меняются.

Две страницы одного препарата с общим штрихкодом (импорт `1111111…`: страница фирмы
с ценой и страница TEB с «0,00 TL») — один товар: страница без цены не создаётся, а
сомнительные пары идут на проверку — [docs/ILACFIYATI_TWIN_PAGES.md](docs/ILACFIYATI_TWIN_PAGES.md).
Страница, которую источник переименовал (старый адрес отдаёт 301), узнаётся по настоящему
штрихкоду и названию — адрес переносится на тот же товар; новая карточка «Pasif» товаром
не заводится — [docs/ILACFIYATI_DUPLICATES.md](docs/ILACFIYATI_DUPLICATES.md).

### 4.7. Категории всего сайта (`parse_categories`)

Три режима запуска (товар, категория, весь сайт) и как их выбрать в админке —
[docs/PARSER_MODES.md](docs/PARSER_MODES.md).

Для обхода всего сайта парсер отдаёт список категорий
`{"name", "url", "external_id", "source"}`; каждый `url` открывается
категорийным режимом этого же парсера (все страницы до конца; у Bershka,
Pull&Bear и Massimo Dutti — одним запуском без чанков, см. 6.5.0). Хвост общий —
`BaseScraper._site_categories`: повторы по URL убираются, длина ограничена
`MAX_SITE_CATEGORIES` (500, у Inditex 800 — там категория стоит один запрос),
пустой список — `SiteCategoriesError`, а не «успех с нулём». Товар, лежащий в
нескольких категориях, отсеивается уже прогоном.

| Парсер | Откуда список | Что берётся | 21.10.2026 |
| --- | --- | --- | --- |
| FLO | фильтр «kategori» листинга `/tum-kategoriler` | разделы 2-го уровня (включают подразделы) и корни без подразделов | 129 |
| IKEA | API меню `frontendapi…/menuproduct?showOnWeb=true` | 22 раздела меню; «Tüm Mobilyalar» и кампании — нет: поиск API отдаёт ≤ 10 000 товаров на категорию | 22 |
| Zara | `/tr/tr/categories?ajax=true` (AJAX-транспорт) | узлы с листингом; узел со скрытыми детьми-фильтрами — целиком (через `redirectCategoryId`) | 338 |
| Bershka, Pull&Bear, Massimo Dutti | `/itxrest/2/catalog/store/{STORE_ID}/{catalog}/category?typeCatalog=1` | каждый узел с `categoryUrl` (адрес `…-n<seo>.html?celement=<id>`); безымянные скрытые контейнеры пропускаются | 257 / 350 / 493 |
| LCW | `CategoryTree` страниц корней `LcwParser.SITE_ROOT_PATHS` | подразделы корня; если среди них есть адреса `-u-` — корень целиком | 53 |
| IlacFiyati | список в коде (`IlacFiyatiParser.parse_categories`) | два корневых каталога с полной пагинацией: `/ilaclar` (лекарства) и `/takviye-edici-gida` (БАДы) | 2 |
| SuperStep | фильтр «Kategoriler» (`facets` → `category_ids`) JSON списка `/erkek/?format=json` | корни каталога (`depth = 0`): Erkek, Kadın, Çocuk, Heartbeat — подразделы корня пересекаются, а корень отдаёт все свои товары | 4 (04.11) |
| UmmaLand | WooCommerce API `/wp-json/wc/store/products/categories?per_page=100` | корневые разделы (`parent = 0`) с товарами; витринные подборки `SHOWCASE_CATEGORY_SLUGS` («Новинки», «Популярное»…) — нет | — |

Ограничения:

- **LCW** не отдаёт общего дерева, корни перечислены в коде. Новый отдел на
  сайте нужно дописать в `SITE_ROOT_PATHS`; недоступный корень пропускается с
  предупреждением, страница корня без его `CategoryTree` — ошибка.
- **IKEA**: товар у источника состоит в нескольких категориях, и не всегда в
  разделе меню. По выборке из sitemap товаров в разделы попадают ~95 %
  (вне разделов были чехол SÖDERHAMN — только «kanepeler», нож VÖRDA — только
  «bıçaklar»).
- **FLO** со `SUPPORTS_CATALOG_STATE`: три страницы подряд без новых товаров
  останавливают обход категории. Если прогон всего сайта даёт категориям общее
  пространство состояния, сильно пересекающиеся категории могут остановиться
  раньше — поэтому FLO отдаёт разделы без вложенных повторов.
- **IlacFiyati и UmmaLand** собирают список сами, без `_site_categories`: пустой
  ответ API UmmaLand — `RuntimeError` парсера, страховка от пустого списка —
  `tasks._discover_site_categories`.

---

## 5. Создание нового парсера — пошаговый чеклист

### Шаг 1: Создать файл парсера

Путь: `backend/apps/scrapers/parsers/{имя_сайта}.py`

Минимальный шаблон:

```python
"""Парсер для MySite.com."""

import logging
from typing import Dict, List, Optional, Any
from bs4 import BeautifulSoup

from ..base.scraper import BaseScraper, ScrapedProduct
from ..base.utils import clean_text, normalize_price, extract_currency


class MySiteParser(BaseScraper):
    """Парсер для сайта MySite.com."""

    def get_name(self) -> str:
        return "mysite"

    def get_supported_domains(self) -> List[str]:
        return ["mysite.com", "www.mysite.com"]

    def parse_product_list(
        self, category_url: str, max_pages: int = 10
    ) -> List[ScrapedProduct]:
        products = []
        page = 1

        while page <= max_pages:
            # Формируем URL страницы пагинации
            url = f"{category_url}?page={page}"
            html = self._make_request(url)
            if not html:
                break

            soup = BeautifulSoup(html, "html.parser")
            items = soup.select(".product-card")
            if not items:
                break

            for item in items:
                try:
                    product_url = item.select_one("a")["href"]
                    detail = self.parse_product_detail(product_url)
                    if detail:
                        products.append(detail)
                except Exception as e:
                    self.logger.warning("Пропуск товара: %s", e)

            page += 1

        return products

    def parse_product_detail(self, product_url: str) -> Optional[ScrapedProduct]:
        html = self._make_request(product_url)
        if not html:
            return None

        soup = BeautifulSoup(html, "html.parser")

        try:
            name = clean_text(soup.select_one("h1.product-title").text)
            description = clean_text(soup.select_one(".product-description").text)
            price_text = soup.select_one(".price").text
            images = [
                img["src"]
                for img in soup.select(".product-gallery img")
                if img.get("src")
            ]

            # Извлекаем external_id из URL (уникальный идентификатор)
            external_id = product_url.rstrip("/").split("/")[-1]

            return ScrapedProduct(
                name=name,
                description=description,
                price=normalize_price(price_text),
                currency=extract_currency(price_text),
                url=product_url,
                images=images,
                external_id=external_id,
                is_available=True,
                stock_quantity=None,  # система подставит 3
                source=self.get_name(),
                attributes={
                    # Специфичные поля — для книг:
                    # "author": ...,
                    # "publisher": ...,
                    # "pages": ...,
                    # "isbn": ...,
                    # "cover_type": ...,
                    # "publication_year": ...,
                },
            )
        except Exception as e:
            self.logger.error("Ошибка парсинга %s: %s", product_url, e)
            return None
```

### Шаг 2: Регистрация — ничего делать не нужно

Регистрация **автоматическая**. `register_default_parsers()` сканирует пакет
`backend/apps/scrapers/parsers/`, импортирует все модули и регистрирует каждый
конкретный подкласс `BaseScraper`, определённый в модуле. Достаточно положить
файл с парсером в пакет — он появится в реестре сам, центральный список вести
не нужно.

Требования, чтобы авто-обнаружение подхватило парсер:
- класс наследует `BaseScraper` и реализует все абстрактные методы
  (`get_name`, `get_supported_domains`, `parse_product_list`,
  `parse_product_detail`) — иначе `inspect.isabstract` его отсеет;
- конструктор принимает `base_url` первым позиционным аргументом
  (реестр создаёт временный экземпляр `Parser("http://example.com")`);
- **общий (родительский) парсер для нескольких сайтов делайте абстрактным** —
  не реализуйте в нём `get_name`/`get_supported_domains`, тогда регистрируются
  только конкретные наследники. Так сделан `InditexSiblingParser` (общая база
  Bershka, Pull&Bear и Massimo Dutti). Годится и любой другой абстрактный метод:
  у `AkinonParser` (общая база SuperStep) это раскладка `subgroup_route`.

### Шаг 3: Создать ScraperConfig в Admin

Перейти в `/admin/scrapers/scraperconfig/` → Добавить:

| Поле | Значение |
|------|----------|
| **Name** | `mysite` ← точно как `get_name()` |
| **Base URL** | `https://mysite.com` |
| **Parser class** | `mysite` |
| **Is enabled** | ✅ |
| **Delay min** | `1.0` (секунды между запросами) |
| **Delay max** | `3.0` |
| **Max pages per run** | `50` (или нужное число) |
| **Max products per page** | `100` |

### Шаг 4: Создать SiteScraperTask в Admin

Перейти в `/admin/scrapers/sitescrapertask/` → Добавить:

| Поле | Значение |
|------|----------|
| **Scraper config** | `mysite` (выбрать из списка) |
| **URL** | `https://mysite.com/category/books` ← URL категории |
| **Target category** | Выбрать категорию из каталога (например: "Книги") |
| **Max pages** | `10` |
| **Max products** | `100` |
| **Is active** | ✅ |

> **Важно: Target category** — обязательное поле! Без него товары не попадут
> в нужный раздел. Категория должна уже существовать в каталоге.

### Шаг 5: Запустить парсинг

Через Admin: `/admin/scrapers/sitescrapertask/` → выбрать задачу → Action: "Запустить выбранные задачи".

Или вручную из Django shell:
```python
from apps.scrapers.tasks import run_scraper_task
run_scraper_task.delay(task_id=1)
```

### Соглашения при добавлении источников (чтобы не было конфликтов)

Источников планируется много (разные сайты под разные категории каталога).
Чтобы это не превратилось в кашу, при добавлении парсера соблюдаем правила:

1. **`external_id` всегда с префиксом источника:** `external_id = "<source>-<id>"`
   (как `zara-03897114`). Сырые числовые id разных сайтов пересекаются —
   префикс снимает коллизии и помогает дедупликации.
2. **Контракт не протекает наружу:** парсер реализует только `parse_*` и
   возвращает `ScrapedProduct`. Никакой источник-специфичной логики в каталоге,
   AI или медиа — downstream не должен знать, откуда товар.
3. **Категория и бренд обязательны:** у `ScraperConfig` задаём `default_category`
   и `default_brand`, иначе непомеченные товары утекают в «никуда». Узкие
   соответствия — через `CategoryMapping`/`BrandMapping`, а не хардкодом в парсере.
4. **Общая логика похожих сайтов — в абстрактный базовый класс**, а не
   копипастой. Пример: Bershka, Pull&Bear и Massimo Dutti работают на одном
   API Inditex (`/itxrest` + Akamai), поэтому общее вынесено в абстрактный
   `InditexSiblingParser`, а наследники задают только магазин, домен и формат URL.
   Так же устроены магазины платформы Akinon: общее — в `AkinonParser`
   (`parsers/akinon.py`), у наследника (SuperStep, Intersport, SPX) — ключ источника, сайт,
   раскладка и (у SPX) свои имена полей.
5. **Прокси:** сейчас один глобальный `SCRAPER_PROXY_URL` + флаг `use_proxy` в
   конфиге (см. 6.5). Когда разным источникам понадобятся разные прокси/страны —
   выносим `proxy_url` в `ScraperConfig` (поле на уровне источника).
6. **Тяжёлые/блокируемые источники изолируем по очередям Celery** по мере роста,
   чтобы один источник, ждущий анти-бот (Akamai), не «съедал» воркеры у быстрых
   API-источников. Расширяем существующий сплит `celery` / `celery_ai`.
7. **Магазин продаёт те же модели, что уже есть у другого источника** (Nike, adidas и
   т. п. у мультибрендовых магазинов) — подключаем его к поиску дублей, иначе товар
   будет на сайте дважды. Что нужно от парсера (штрихкоды размеров, `mpn` с цветом,
   префикс `external_id` цветов) и какие тесты добавить —
   [docs/CROSS_SOURCE_DUPLICATES.md, «Как подключить новый источник к поиску дублей»](docs/CROSS_SOURCE_DUPLICATES.md#как-подключить-новый-источник-к-поиску-дублей).

---

## 6. Регистрация парсера

### 6.1. Файл реестра

`backend/apps/scrapers/parsers/registry.py`

Реестр хранит маппинг: `{имя_парсера: КлассПарсера}` и `{домен: имя_парсера}`.
Заполняется **автоматически** при старте Django (`ScrapersConfig.ready()` →
`register_default_parsers()`): сканируется пакет `parsers/`, и каждый конкретный
подкласс `BaseScraper` регистрируется без ручного списка. Тест:
`backend/apps/scrapers/test_parser_registry.py`.

При запуске задачи `ScraperIntegrationService` ищет парсер:
1. По имени из `ScraperConfig.name`
2. По домену из URL задачи

### 6.2. Как происходит поиск парсера

```python
# В services.py:
parser_class = get_parser(config.name)  # → по имени из ScraperConfig
# или
parser_class = get_parser(task.url)    # → по домену из URL
```

Если парсер не найден — задача завершится с ошибкой.

### 6.3. Доступные парсеры

| Имя | Класс | Домены |
|-----|-------|--------|
| `ummaland` | `UmmalandParser` | ummaland.com, umma-land.com |
| `instagram` | `InstagramParser` | instagram.com, www.instagram.com |
| `zara` | `ZaraParser` | zara.com, www.zara.com, tr.zara.com |
| `ilacfiyati` | `IlacFiyatiParser` | ilacfiyati.com, www.ilacfiyati.com |
| `ikea` | `IkeaParser` | ikea.com.tr, www.ikea.com.tr |
| `lcw` | `LcwParser` | lcw.com, www.lcw.com |
| `flo` | `FloParser` | flo.com.tr, www.flo.com.tr |
| `superstep` | `SuperstepParser` | superstep.com.tr, www.superstep.com.tr |
| `intersport` | `IntersportParser` | intersport.com.tr, www.intersport.com.tr |
| `spx` | `SpxParser` | spx.com.tr, www.spx.com.tr |
| `aloparca` | `AloparcaParser` | aloparca.com, www.aloparca.com |
| `myvitamins` | `MyvitaminsParser` | myvitamins.com, www.myvitamins.com |
| `bershka` | `BershkaParser` | bershka.com, www.bershka.com |
| `pullandbear` | `PullAndBearParser` | pullandbear.com, www.pullandbear.com |
| `massimodutti` | `MassimoDuttiParser` | massimodutti.com, www.massimodutti.com |
| `akakce` | `AkakceParser` | akakce.com, www.akakce.com |

### 6.4. IKEA Turkey (`ikea.com.tr`)

Парсер `IkeaParser` ходит во внутренний API (`IkeaService`).

**Начальный URL в задаче (`SiteScraperTask.start_url`):**

| Режим | Примеры URL |
|-------|-------------|
| Категория (листинг) | `https://www.ikea.com.tr/en/category/four-seats`, `https://www.ikea.com.tr/kategori/...` |
| Одна карточка товара | `https://www.ikea.com.tr/urun/slug-80275887` **или** `https://www.ikea.com.tr/en/product/slug-39440475` |

Артикул для API — **8 цифр** в конце слага (поддерживаются и `/urun/`, и английский `/en/product/`).

**Категория и подкатегория в задаче:** в админке у `SiteScraperTask` можно задать **целевую категорию** и **подкатегорию**. При запуске через Celery в сессию подставляется категория с **наивысшим приоритетом: `target_subcategory`, если заполнена, иначе `target_category`**. Товары сохраняются в выбранную запись каталога (slug подкатегории уходит в маппинг как у обычной категории).

**Мебель и цветовые варианты:** при парсинге **листинга** и **одной ссылки** собираются все цвета из `colorOptions` API; в `attributes` передаётся `furniture_variants`, по ним создаются записи `FurnitureVariant` и галереи вариантов. В листинге несколько `sprCode` одной модели не порождают дубликаты карточек — учитывается одно «семейство» вариантов.

**Бренд:** в `ScraperConfig` доступно поле **`default_brand`** (миграция `scrapers.0012_scraperconfig_default_brand`). Если задано, оно имеет приоритет над строкой бренда из парсера; для IKEA без поля в конфиге по-прежнему подставляется `IKEA` из кода парсера.

---

### 6.5. Zara: категории, карточки и варианты

`ZaraParser` запрашивает серверный JSON через `?ajax=true`, а HTML
`window.zara.viewPayload` использует как fallback. AJAX-режим не требует исполнения
браузерной JavaScript-проверки Akamai. CSS-классы и видимые блоки могут меняться,
но в payload уже находятся идентификаторы, цены, галереи и остатки.

Поддерживаемые URL:

- товарная категория: `https://www.zara.com/tr/tr/kadin-elbiseler-l1066.html`;
- карточка товара: `https://www.zara.com/tr/tr/...-p03897114.html`;
- маркетинговый раздел: `https://www.zara.com/tr/tr/kadin-mkt1000.html`.

Для `-l<ID>.html` включена безопасная авточепочка через `?page=N`. Парсер учитывает
`paginationInfo.isLastPage` и фильтрует накопленные товары по `serverPage`, потому что
Zara может вернуть на второй странице также элементы первой страницы.

Для `-mkt<ID>.html` авточепочка отключена: такой лендинг не имеет общей нумерации
страниц и AJAX payload может содержать только текущий featured-раздел. Этот режим
вспомогательный; для полного обхода нужно передавать товарную категорию `-l<ID>.html`.

Карточка Zara возвращается как одно семейство товаров. Цвета сохраняются в
`attributes["fashion_variants"]`, а размеры — внутри соответствующего варианта.
Статусы `in_stock` и `low_on_stock` считаются доступными; `coming_soon` и
`out_of_stock` сохраняются, но получают нулевой остаток. Основные идентификаторы:

- `ScrapedProduct.external_id = zara-<seoProductId>`;
- `attributes["variant_group_id"]` совпадает с external ID товара;
- `variant.external_id = zara-variant-<color productId/reference>`.

Цена в Zara хранится в минимальных единицах (`249000` означает `2490.00 TRY`).
Галерея берётся из `pdpMedia` и `xmedia`, дедупликация выполняется по `assetId`.
Если detail-страница временно недоступна, листинг создаёт минимальный fallback-товар
с `attributes["is_list_fallback"] = True`, чтобы категория не теряла найденную позицию.

Частота запросов ограничивается настройками `delay_min` / `delay_max`, но Zara в любом
случае выдерживает не менее 2.5 секунд после предыдущего ответа. Каждые 20 HTTP-попыток
добавляется пауза 15–30 секунд. Для ответов 429/5xx учитывается `Retry-After`, а при его
отсутствии используется экспоненциальный backoff с jitter.

**Akamai BotManager.** Zara закрыта Akamai. Перед первым AJAX-запросом сессия
«прогревается» одним GET на `https://www.zara.com/tr/tr/`, чтобы получить cookies
`ak_bmsc`/`_abck`/`bm_sz`; прогрев и AJAX используют один реалистичный User-Agent.
Защитная страница Akamai (HTTP 200 с маркером `bm-verify`) распознаётся и
поднимает ту же `ExternalAccessBlockedError`, что и явный 403 — админ видит
«Zara запретил доступ», а не пустую категорию.

**Жёсткая блокировка по IP.** Прогрев и заголовки не снимают репутационный бан
дата-центрового IP: Akamai стабильно отдаёт 403. Лечение — турецкий
residential/mobile прокси. Включается без правок кода: задать `SCRAPER_PROXY_URL`
в `.env` и поставить флаг **«Использовать прокси»** (`use_proxy`) в `ScraperConfig`.
Прокси применяется на уровне `BaseScraper` (httpx-клиент) и к requests-сессиям
парсеров — то есть доступен всем парсерам, не только Zara. Проверка TLS через
прокси не отключается (`verify=False` нет). Провайдер с 02.12.2026 — Decodo
(`http://user-ЛОГИН-country-tr:ПАРОЛЬ@gate.decodo.com:7000`), TLS он не инспектирует,
`SCRAPER_PROXY_CA_BUNDLE` пустой. Если CA задан, но файл не читается — парсер не стартует
(`BaseScraper._validate_proxy_tls_configuration`). До 02.12.2026 был Bright Data
(порт `44445` и его CA) — аккаунт закрыт, см. `docs/PAID_WEB_ACCESS_SERVICES.md`.

Тесты контракта: `backend/apps/scrapers/test_zara_parser.py`.

### 6.5.0. Bershka, Pull&Bear, Massimo Dutti (`/itxrest` API Inditex)

`BershkaParser`, `PullAndBearParser`, `MassimoDuttiParser` наследуют
`InditexSiblingParser` (`parsers/inditex.py`). В отличие от Zara, эти витрины не
встраивают `viewPayload` в HTML: данные берутся из JSON API витрины `/itxrest`,
которым пользуется их собственный фронтенд. До октября 2026 парсеры ждали
`viewPayload`, поэтому ни разу не сохранили товар, а с июля получали 403.

**Akamai `bm-verify`.** Первый запрос сессии получает промежуточную страницу
(HTTP 200, `<meta http-equiv="refresh" content="5; URL='...?bm-verify=...'">`).
Парсер ждёт указанную паузу (не более 10 с) и открывает ссылку из refresh —
после этого cookies сессии (`_abck`, `bm_sz`, `ak_bmsc`) действуют и для API.
Транспорт — `curl_cffi` с отпечатком Chrome через тот же прокси
(`use_proxy` + `SCRAPER_PROXY_URL`). Если проверка не пройдена дважды подряд,
сессия падает с ошибкой «Akamai не пропустил проверку bm-verify»; 401/402/403 —
«… запретил доступ (HTTP …)».

**Идентификаторы.** У каждого бренда зашит турецкий магазин (`STORE_ID`:
Bershka 44109521, Pull&Bear 25009521, Massimo Dutti 34009471), каталог
магазина берётся из `GET /itxrest/2/catalog/store/{store}`.

| Что | Откуда |
|-----|--------|
| id товара | `pelement` в query (Pull&Bear, Massimo Dutti) или `-c0p<id>.html` (Bershka); иначе `iProductId` из HTML карточки |
| id категории | `celement` в query (Bershka); иначе `iCategoryId` из HTML категории или `celement` из canonical |

Поддерживаемые URL: категории `…-n<номер>` (Bershka — `…-n3294.html?celement=…`),
карточки `…-c0p<id>.html` (Bershka) и `…-l<ref>?pelement=<id>`.

**Запросы.** Карточка — `…/category/0/product/{id}/detail`. Категория —
`…/category/{id}/product?showProducts=false` (список id), затем карточки пачками
по 12 через `…/productsArray?productIds=…`; одна пачка = одна «страница».
Цепочки чанков нет (`SUPPORTS_PAGE_CHUNKING = False`): категория идёт одним
запуском, не больше «Страниц за один запуск» пачек и «Макс. товаров» — для
категории целиком «Страниц за один запуск» ставить ≥ числа товаров / 12.

**Разбор.** Цвета — `bundleProductSummaries[0].detail.colors`, варианты
`<prefix>-variant-<id товара>-<id цвета>`, `external_id = <prefix>-<id товара>`.
Цена в минимальных единицах (`95000` = `950.00 TRY`). Размер доступен, только
если `visibilityValue == "SHOW"`; `SOLD_OUT`, `COMING_SOON`, `BACK_SOON` — нулевой
остаток. Галерея цвета — медиа из `xmediaLocations` с `location == 1` (основная
галерея карточки, порядок как на сайте); ховер-кадры и миниатюры листинга не
берутся, дубли отсекаются по `assetId`. URL картинок сохраняются как в API
(с `ts`), поэтому повторный парсинг узнаёт уже скачанные файлы.

Тесты и фикстуры реальных ответов: `test_inditex_parsers.py`,
`test_fixtures/inditex/`.

### 6.5.1. FLO (`flo.com.tr`) — обувь

`FloParser` — турецкий обувной ретейл. Серверный HTML; все данные карточки лежат
в одном JS-объекте `window.productDetail = {...}`, который парсер читает как Zara
читает `viewPayload` (без исполнения JavaScript).

**Анти-бот по репутации IP.** С «чистого» (резидентного) IP FLO отдаёт реальный
HTML. Но «грязному» IP (дата-центр, как прод) FLO вместо данных подсовывает
**Google reCAPTCHA** (`recaptcha/challengepage`). Парсер это распознаёт
(`CHALLENGE_MARKERS`) и поднимает `ExternalAccessBlockedError` — админ видит
«FLO запретил доступ», а не пустую категорию. Native residential transport доступен
через `SCRAPER_PROXY_URL` + `use_proxy`, но на production FLO продолжал отдавать
CAPTCHA. До 02.12.2026 интерактивную проверку (карточка, корзина) вёл Bright Data
Web Unlocker; аккаунт Bright Data закрыт, `FLO_WEB_UNLOCKER_ENABLED=false`, и FLO с
галочкой «Использовать прокси» идёт через турецкий residential-прокси Decodo. Если FLO
и с ним отдаёт CAPTCHA — парсер, как и раньше, поднимает `ExternalAccessBlockedError`,
покупатель видит последние сохранённые данные. Тарифы, лимиты и правила повторного использования —
в [`docs/PAID_WEB_ACCESS_SERVICES.md`](docs/PAID_WEB_ACCESS_SERVICES.md).

Поддерживаемые URL:
- товар: `https://www.flo.com.tr/urun/<slug>-<id>` (например `...-101792825`);
- категория/листинг: `https://www.flo.com.tr/ayakkabi?cinsiyet=erkek`
  (фильтры — query-параметры: `cinsiyet`, `kategori`, `beden` и т.д.).

Пагинация листинга — `?page=N`; авточепочка разрешена только для category URL и
останавливается, когда в HTML нет `rel="next"`, выдача повторяет уже обработанную
страницу или три страницы подряд не дали новых товаров (см. §4.6).
Product URL никогда не считается следующим chunk: иначе одна карточка повторно
открывалась бы до лимита страниц и создавала десятки одинаковых обновлений.

Что берётся из `window.productDetail`:
- `manufacturer` → бренд, `sku` → артикул, `external_id = flo-<sku>`;
- `price` → цена (TRY), `is_in_stock` + `options[].is_in_stock` → наличие;
- `options[]` → размеры: каждый с `option_value` (размер), `barcode` (EAN),
  `sku`, `is_in_stock` — кладутся в `fashion_variants[0]["sizes"]`; штрихкод
  сохраняется в `gtin` размера, `model_kodu` (артикул производителя с цветом,
  `DV5456-106`) — в `mpn` цвета: по ним находятся те же товары у SuperStep
  ([docs/CROSS_SOURCE_DUPLICATES.md](docs/CROSS_SOURCE_DUPLICATES.md));
- `media_gallery[]` → изображения (CDN `floimages.mncdn.com`, дедуп по URL);
- `breadcrumb[]` → категория (последний уровень), `cinsiyet` → пол;
- обувные turkish-поля смаплены на ключи `attribute_specs`: `materyal`→`material`,
  `taban`→`sole_material`, `ic_astar_1`→`lining`.

**Группировка цветов.** Карточка модели объединяет все цвета: парсер берёт
`color_options`, дозагружает страницу каждого цвета и собирает один товар с
несколькими `fashion_variants` (цвет + его размеры), как Zara. Стабильный
`external_id = flo-<минимальный sku среди цветов>` — не зависит от того, с какого
цвета начали. В листинге другие цвета той же модели пропускаются (дедуп по sku
через состояние обхода, общее для чанков прохода — §4.6), чтобы не плодить дубли. Предохранитель — `MAX_COLOR_VARIANTS` цветов на карточку.

Тесты контракта: `backend/apps/scrapers/test_flo_parser.py`.

### 6.5.2. SuperStep (`superstep.com.tr`) — обувь, одежда, аксессуары

`SuperstepParser` — мультибрендовый магазин на платформе Akinon (~15 тыс.
моделей, 90 брендов). Общая для магазинов Akinon часть — обход раздела, карточка,
цвета и размеры, цены, проверка наличия — в абстрактном `AkinonParser`
(`parsers/akinon.py`); наследник задаёт ключ источника (`SOURCE` — имя парсера,
приставка `external_id` и атрибутов `<source>_subgroup`, `<source>_category_slugs`,
`<source>_color_ids`), адрес сайта и раскладку по нашим разделам (`subgroup_route`).
В `superstep.py` — только таблица раскладки SuperStep и поправки по названию и бренду. Защиты нет, прокси не нужен: любая страница с
`?format=json` отдаёт данные JSON-ом. Пауза между запросами 1,5–3 с. План и
исследование сайта — `reports/superstep-parser-plan-2026-11-04.md`.

Поддерживаемые URL:
- товар: `https://www.superstep.com.tr/urun/<slug>/<код>/` и `/product/<pk>/`;
- раздел: любой другой путь сайта (`/erkek-spor-ayakkabi/`, `/kadin/`); пагинация
  `?page=N`, 48 строк на страницу, конец — по `pagination.num_pages`.

**Как устроены данные.** Размер у Akinon — отдельный «товар» со своим `sku` и
ссылкой; модель объединяет `base_code`. Строка списка — один цвет модели
(`integration_model_renk`, например `396464.01`): в `extra_data.variants` цвета
модели и размеры этого цвета «есть/нет». Карточка (`variants[].options[].product`)
даёт размеры со SKU и штрихкодом. В список размеров карточки Akinon кладёт и
размеры, которые есть только у других цветов, — парсер отсекает их по коду цвета.

- `external_id = superstep-<base_code>`, вариант цвета —
  `superstep-variant-<model_renk>` (`sku` варианта = код цвета модели);
- цвета внутри модели (Nautica `K35052T` — 4 цвета) — `fashion_variants`, по
  запросу карточки на цвет; распроданный цвет не открывается (его вариант
  выключится как исчезнувший); у adidas/Nike цвет = отдельный артикул (`-`) —
  отдельная карточка. Код цвета — по атрибуту, по которому сайт группирует
  цвета (`integration_renk` или `mp_color`, `_color_key`);
- вариантами цвета собираются только обувь, одежда, бельё и головные уборы
  (`VARIANT_ROOTS` = типы `_fashion_model_config`). У аксессуаров, посуды и
  спорттоваров каждый цвет — своя карточка `superstep-<model_renk>` (термос
  Stanley `13424` — 3 товара): соседние цвета не открываются, их фото не
  качаются;
- два набора полей: свои товары (`integration_*`) и маркетплейс (код `34-…`,
  `mp_size`, `mp_color`, `mp_yurtdisi_barkod`, `mp_description`);
- размеры: полуразмеры «42,5» → `42.5` (как у FLO); детские «10K…13.5K» —
  первыми, затем числовые («1,5», «28,5», «32-33») по значению, затем возрастные
  по возрасту (месяцы раньше лет), буквенные (XS…XXL) — по полю `order` сайта (у
  детской обуви `order` из разных систем: 2850, 3500, 200180…). Возраст — по-русски,
  без турецкого слова: «13-14 Yaş» → «13-14 лет», «2 Yaş» → «2 года», «18-24 Ay» →
  «18-24 мес.» (размер — одна строка и для RU, и для EN-витрины);
  штрихкод размера — только EAN из цифр (внутренние коды вида `1K35052T0HFXS`
  не берутся), сохраняется в `gtin` размера; артикул производителя — код цвета
  модели без приставки продавца маркетплейса (`34-IH9166.-` → `IH9166`) в `mpn`
  цвета: по ним находятся те же товары у FLO
  ([docs/CROSS_SOURCE_DUPLICATES.md](docs/CROSS_SOURCE_DUPLICATES.md));
- цена = `price` (витрина); `old_price` — то, что сайт зачёркивает: «прежняя
  цена» `price_extra_field.previous_price` (турецкое правило о самой низкой цене
  за последние дни), а без неё — `retail_price`; только если выше цены. Сверено
  на сайте 04.11: Nautica 999,60 — зачёркнуто 1 249,50, а не `retail_price`
  2 499; Puma 401744 4 799 при `previous_price` 3 599 — не зачёркнуто ничего;
  скидка «в корзине» (`basket_offers`, «SEPETTE %40 İNDİRİM») — в атрибуты
  `superstep_basket_offers` для менеджера, на витрину не идёт;
- наличие — «есть/нет» по размеру (как FLO), точный остаток `stock` не хранится;
- главный цвет (цена, ссылка, фото товара) — первый по порядку сайта цвет в наличии, с какого бы цвета ни начали разбор; то же правило у сервиса (`default_fashion_variant`), цена и зачёркнутая — одного цвета;
- название модели с несколькими цветами — без цвета варианта: из названия
  убираются цвета словаря (и «Açık/Koyu/Çok» перед ними, «Rengi» после) —
  «Nautica Erkek Gri Slim Fit … T-Shirt» → «Nautica Erkek Slim Fit … T-Shirt»,
  «Çok Renkli Çorap» → «Çorap». Иначе карточка называлась бы по цвету, с которого
  начался обход. Не трогаются слова вроде «Baskılı», узор («Kamuflaj Desenli») и
  бренд, совпадающий с цветом («Mavi» в начале названия); у модели одного цвета
  название не меняется. Название меняется только у новых товаров: у сохранённого
  товара повторный парсинг название не перезаписывает;
- одинаковые названия цветов внутри модели (Puma 399025 — два «Beyaz», UGG —
  три «Kahverengi») получают уточнение через « · ». Группы считаются по всем
  цветам модели, а не только по открытым, — уточнение не «прыгает», когда
  соседний цвет распродан. Название и расцветка — из карточки открытого цвета,
  а для неоткрытого — из его варианта в карточке (у собственных товаров
  `integration_*` там полные атрибуты; у маркетплейса `mp_*` названий в вариантах
  нет, но цвета группирует `mp_color`, и одинаковых названий не бывает).
  Уточнение — расцветка производителя `integration_erp_renk_aciklama` без
  турецких слов: убираются цвета словаря и модификаторы (`TR_COLOR_MODIFIERS`:
  koyu, açık, rengi, tonu, baskılı…) — «BEYAZ-Velvet Moss» → «Velvet Moss»,
  «KOYU GRI-Black» → «Black», «Kum Rengi-Sand» → «Sand»; слова из названий цветов
  модели (Palermo, Lth, PUMA) тоже убираются — «Palermo Lth PUMA White-Vapor
  Gray-Gum» → «White-Vapor Gray-Gum»;
  английские цвета, совпадающие со словарём («INDIGO-White»), остаются. Берётся,
  только если она латиницей и в ней есть английский цвет (`EN_COLOR_WORDS`;
  оттенок `EN_SHADE_WORDS` — dark, light… — цветом не считается): «TOZLU KAKAO»,
  «Light Kakao», «Siyah/Gümüş» не берутся. Если у группы такой расцветки нет или
  она совпадает — код цвета («Kahverengi · CHE»). Турецких слов на витрине и в
  фиде ВК нет; `translate_turkish_color` переводит цвет до « · » и сохраняет
  уточнение («Белый · Velvet Moss»), поиск дублей FLO ↔ SuperStep
  (`cross_source_duplicates.color_key`) сравнивает только часть до « · »;
- бренд капсом («STANLEY», «NIKE», «LEVI'S», «KİNETİX») — в обычный регистр без
  турецкой замены I→ı («Stanley», «Nike», «Levi's», «Kinetix», а не «Nıke»); аббревиатуры (DKNY, UGG,
  ASICS, EA7 — список `BRAND_ABBREVIATIONS` и короткие без гласных) не меняются.
  Существующий бренд каталог находит без учёта регистра и пишет как в базе;
- пол: `integration_cinsiyet` (Erkek/Kadın/Unisex/Çocuk → men/women/unisex/kids);
- характеристики: состав → `material`, страна, сезон, вырез, совет по размеру
  («Yarım beden büyük…») → `size_advice`; пустое описание собирается из них.

**Раскладка по категориям.** По подгруппе `integration_alt_grup` (подпись из
`attributes_kwargs`): таблица `SUPERSTEP_SUBGROUP_CATEGORIES` в парсере — список
наших slug от точного к корню; у сумок раздел зависит от пола, детские кепки,
шапки и бельё идут в детские разделы (`hw-childrens-caps`, `hw-childrens-beanies`,
`uw-children-underwear`; детских носков в каталоге нет — они в `uw-socks` с полом
«детский»); тип кепки — по названию (у сайта одна подгруппа «Şapka»): Trucker →
`hw-trucker-caps`, Snapback → `hw-snapbacks`, Bucket/Balıkçı → `hw-bucket-hats`
(детям — `hw-childrens-panamas`), Visor → `hw-visors`; если подгруппа «Bere», а в
названии «Şapka» (New Era Sun Shield) или наоборот — верим названию. В «Sweatshirt»,
«Polar» и «Hoodie» сайт кладёт и флисовые куртки, и футболки: если название кончается
на «Ceket», «Mont», «Yelek», «T-Shirt» или «Polar», раздел — по названию («Napapijri … Polar
Ceket» → `jackets`, «Nike Impossiblysoft … T-Shirt» → `t-shirts`, «… Outdoor Polar» →
`fleece`). Разделы по спросу в рунете (SEO-ядро 05.11, разделы — PR #318): «Polar» →
«Флиски» (`fleece`), «Sweatshirt» → «Толстовки и худи» (`hoodies`), «Termos» и «Suluk» →
«Термосы и термокружки» (`thermoses`), UGG в «Bot»/«Bot & Çizme» → «Угги» (`ugg-boots`),
«Terlik» с «Clog» в названии (Crocs) → «Сабо» (`clogs`); пока нового раздела нет,
товар идёт в следующий slug маршрута (`knitwear`, `drinkware`, `boots`…). Уже загруженный
товар переезжает в новый раздел при повторном обходе, только когда меняется его строка
списка (`_apply_category_mapping` ставит `_category_override`): постепенно и не все. Разом —
командой `move_superstep_to_demand_categories` (показ по умолчанию, `--apply --backup
/backups/….json`, без сети; раздел — тот же `SuperstepParser.subgroup_route`, переносит
только в новые разделы и только при той же наценке и типе; переведённое название там, где
раздел решает турецкое слово, — пропуск). Откат: из бэкапа `product_id → category_id`
вернуть раздел и в `Product`, и в доменной записи (`product.domain_item`) через `update()`.
Детское
бельё — по `integration_erp_cinsiyet`: BOYS —
`uw-boys-briefs`/`uw-boys-underwear`, GIRLS — `uw-girls-panties`/`uw-girls-underwear`.
Рюкзаки «Unisex» и детские — в «Рюкзаки» (`backpacks`), мужские и женские — в свои
разделы. Подгруппы без точного раздела (спортивные сумки) план (§5.1) велит класть в
ближайший родительский раздел и показывать это в отчёте прогона: в «Причине
остановки» чанка — «В родительском разделе (точного нет): N товаров — Spor Çantası →
bags-wallets 12, …»
(`SUPERSTEP_PARENT_PLACEMENTS`: корни и `bags-wallets`). У части
товаров маркетплейса нет `integration_alt_grup` (Nike 265-FN2713, зелёный цвет):
тогда подгруппа берётся у другого цвета той же модели (из вариантов карточки,
без запросов), а если её нет и там — по окончанию названия
(`superstep_subgroup_from_name`: «… Kadın Yeşil T-Shirt» → «T-Shirt»).
`superstep_subgroup` всегда подпись, как у сайта («Atlet», «T-Shirt», «Sneaker»). Сервис
(`_apply_category_mapping`) берёт первый существующий активный раздел того же типа, что
корень маршрута (`route_categories`): раздел с тем же slug под чужим корнем пропускается.
До 11.11.2026 проверки не было, а «Спортивные костюмы» (`tracksuits`) лежали под
«Спорттоварами» — «Eşofman Takımı» с маршрутом `tracksuits → suits → clothing` сохранялся
спорттоваром, без цветов и размеров. «Спорттовары» — только снаряды и предметы (решение
владельца 11.11.2026): в корень `sports` ведут мячи, щитки, наколенники, очки и аксессуары
для плавания, фитнес-аксессуары и полотенца (тест `test_only_equipment_subgroups_route_to_sports`);
лыжные перчатки («Kayak Eldiveni») идут в «Перчатки» (`acc-gloves`). Уже загруженную одежду
переносит `move_clothing_out_of_sports`
([docs/CATALOG_MAINTENANCE_COMMANDS.md](docs/CATALOG_MAINTENANCE_COMMANDS.md)). Корень в
задаче и «Категория по умолчанию» эту раскладку не перебивают, явно выбранная в
задаче подкатегория — перебивает. Если в каталоге нет ни одного раздела из
маршрута, товар не загружается и не уходит в раздел задачи или «по умолчанию»:
в журнале товаров — «Пропущен» с причиной «Не разложено (не загружен): нет
активного раздела каталога для подгруппы …». Подгруппа без строки в таблице, фигурки
(Figür), шахматы (Satranç Takımı) и служебная «281» не загружаются (решение
владельца 04.11.2026): карточка не открывается, а в «Причине остановки» чанка
пишется «Не разложено (не загружены): N строк — Figür 12, …». Одиночная ссылка
на такой товар не сохраняется, причина — warning в логе парсера.

**Точечный обход.** `SUPPORTS_LISTING_GUARD`: отпечаток строки — цена,
`retail_price` и `previous_price`, наличие, размеры цвета с наличием, цвета с наличием и ценой,
число фото, скидки в корзине. Не изменилась — карточка не открывается. Другие
цвета модели в списке, уже загруженные вместе с ней, пропускаются.

**Настройка в админке** (после деплоя, миграции нет — сокращённый релиз
возможен): «Конфигурации парсеров» → добавить: имя и класс парсера `superstep`,
базовый URL `https://www.superstep.com.tr`, категория по умолчанию «Обувь»,
**«Мультибрендовый магазин» — включить**, прокси — выключить,
«Автосинхронизация» — выключить, задержка 1,5–3 с, «Макс. медиа на товар» — 8.

**Проверка наличия** (`check_offer`, с 04.11.2026). Один запрос
`<ссылка цвета>?format=json` без прокси, соседние цвета не открываются; наличие —
«есть/нет» по размеру, цена — цена витрины цвета. «Не найден» закрепляется надолго,
поэтому ставится только при уверенности. Ссылка цвета — это ссылка одного из
размеров (у Samba `b75806-1` — размер 42), и её 404 (или `{"detail": "Bulunamadı."}`
у `/product/<pk>/`) ещё не значит, что снят весь цвет: цвет ищется в поиске сайта
`/list/?search_text=<код модели>&format=json`. Нашёлся по другой ссылке —
проверяется по ней; нет в поиске (одна страница результатов) — «не найден»; есть по
той же ссылке, результатов больше страницы или поиск не ответил — сбой источника.
Редирект не на товар (например, главная на техработах) — сбой источника, не «снят».
Другой цвет или модель по сохранённой ссылке — «не найден», чужой товар не
подставляется. HTML вместо JSON — «доступ закрыт», JSON без `product`/`variants` —
«неполный ответ»: ни то ни другое не ставит «нет в наличии». Обновление карточки
при открытии, как у FLO, — только один цвет (`include_sibling_variants=False`): до
12 соседних карточек с паузами парсера держали бы слот проверки. Открывается цвет в
наличии, а не распроданный; наличие и цена карточки считаются по всем цветам —
непроверенные с сохранёнными данными (`_fashion_card_summary`). Карточка цвета не открылась
(404) — «не найден» решает `check_offer` (поиск по коду модели), нашёлся по другой
ссылке — обновление идёт по ней. Включение — `superstep` в
`SOURCE_OFFER_VERIFICATION_SOURCES` (Список заявки) и
`PRODUCT_CARD_SOURCE_REFRESH_SOURCES` (карточка); окно 24 ч, как у платного FLO,
не нужно — действуют общие кэши (карточка 5 мин, Список 2 мин, ошибка 15–30 с).

Чего пока нет (следующие PR плана): ночная сверка, дубли с FLO.

Тесты контракта: `backend/apps/scrapers/test_superstep_parser.py` (ответы —
`test_fixtures/superstep/`).

### 6.5.2a. Intersport Турция (`intersport.com.tr`) — спортивный инвентарь

`IntersportParser` — наследник `AkinonParser`: тот же владелец и те же поля товара, что у
SuperStep (`integration_*`, `previous_price`, скидка «в корзине»), защиты нет, прокси не
нужен, пауза 1,5–3 с. Исследование и решение владельца 12.11.2026 —
`reports/empty-sections-and-decathlon-2026-11-12.md`.

- **Только инвентарь.** Обувь и одежда Intersport — те же модели, что уже приходят из
  SuperStep и FLO; они не загружаются. Товар берётся, если его подгруппа сайта
  (`integration_alt_grup`) есть в `INTERSPORT_SUBGROUP_ROUTES`. Раздел у нас — по виду
  товара в названии (`INTERSPORT_NAME_ROUTES`, самая длинная фраза побеждает): подгруппы
  сайта смешаны — в «Top» лежат волейбольные, теннисные и гимнастические мячи, в «Spor
  Aksesuarları» — щитки, палатки, лыжные маски, наушники и свистки. Вид не распознан —
  раздел подгруппы; у смешанных подгрупп («Eldiven», «Kolluk», «Korumalık», «Spor
  Aksesuarları», «Antrenman Aksesuarı») раздела по умолчанию нет: беговые перчатки и
  наушники не берутся. Всё остальное — в отчёте прогона «не разложено». Таблицы сверены
  на 480 настоящих строках сайта 12.11.2026: без раздела остаются ~10 (наушники,
  беговые перчатки, поясные сумки).
- **Вид спорта уточняет общий раздел** (`refine_by_activity`, `integration_aktivite`): товар,
  попавший в корень «Спорттовары», «Командные» или «Ракеточные», переносится в раздел своего
  вида спорта; шлем («Kask») с видом спорта «зимние» — в «Шлемы» зимних видов, даже если в
  названии нет слова «лыжный» («Bolle Atmos Pure»). Шлем для скейта (вид спорта
  «SPORTSTYLE», Firefly Prostyle) и скейтборды («Kaykay») — в «Скейтбординг и ролики»
  (`skateboarding-roller`, миграция `catalog/0240`, решение владельца 13.11.2026).
- **Бренд — как пишет производитель** (`AkinonParser.BRAND_ALIASES`, общий с SuperStep):
  подпись магазина «Mc Kinley» → «McKinley». Запись каталога «Mc Kinley» переименована
  миграцией `scrapers/0036`. Новый псевдоним добавлять вместе с переименованием записи
  каталога, иначе появится второй бренд.
- **Все маршруты — в «Спорттовары»** (тесты `test_every_route_ends_in_sports_root`,
  `test_route_slugs_are_declared_under_sports_only`). Спорттовары — без вариантов цвета:
  каждый цвет — своя карточка `intersport-<код цвета модели>`, размеры — в `attributes.sizes`.
- **Обход без `?page=`.** robots.txt магазина закрывает страницы `?page=` и `?page_size=`.
  `FOLLOW_PAGINATION = False`: раздел читается одной страницей (72 строки). Раздел
  инвентаря режется фильтром подгруппы — `…/erkek-spor-ekipmanlari/?attributes_integration_alt_grup=257`;
  «Весь сайт» (`parse_categories`) сам строит такие ссылки для трёх разделов (мужской,
  женский, детский) по фильтру «Kategori» страницы. Раздел, который не поместился, останавливается с
  причиной «не поместился на одну страницу» — нужна более узкая ссылка.
- **Двойники SuperStep и SPX — на сайте более дорогой** (решение владельца 13.11.2026,
  `apps/scrapers/store_twins.py`). Код цвета модели (`integration_model_renk`) у Intersport и
  SuperStep общий, у SPX артикул и цвет производителя совпадают с ним же
  (`intersport-EQYTG03218.6459` ↔ `spx-EQYTG03218.6459`), цены — разные. Новый товар не
  создаётся, если у соседа (`SIBLING_STORE_SOURCES` в `services.py`) уже есть активный такой же
  и он не дешевле (строка лога — «Уже есть из другого магазина, не дешевле»); если новый дороже —
  он создаётся, а соседний скрывается (`hide_store_twin`: `is_active=False`, пометка
  `store_twin_of`, его адреса — 308 на оставленный; ничего не удаляется). Сравнивается цена
  магазина в лирах; без цены у одного из них остаётся то, что уже на сайте. Свой, уже
  загруженный товар обновляется как обычно (скрытый на сайт не возвращается).
- **Настройка** — миграция `scrapers/0035` (строка «intersport», мультибрендовый магазин,
  раздел по умолчанию «Спорттовары», автосинхронизация выключена). В списки проверки
  цены при открытии карточки и ночной сверки источник не добавлен — после пилота.
- Адрес нового товара — русское название транслитом и код (`RU_TITLE_SLUG_SOURCES`).

Тесты: `backend/apps/scrapers/test_intersport_parser.py` (ответы — `test_fixtures/intersport/`).

### 6.5.2b. SPX — Sport Point Extreme (`spx.com.tr`) — спортивное снаряжение

`SpxParser` — наследник `AkinonParser` (решение владельца 12.11.2026, тот же отчёт). Защиты нет,
прокси не нужен, пауза 1,5–3 с. Поля товара — не как у SuperStep, поэтому у `AkinonParser`
имена полей вынесены в атрибуты класса (`SUBGROUP_KEY`, `BRAND_KEY`, `DESCRIPTION_KEYS`,
`COLOR_NAME_KEYS`, `COLOR_KEYS`, `SIZE_KEYS`, `GENDER_KEYS`):

| Что | SuperStep / Intersport | SPX |
| --- | --- | --- |
| Подгруппа | `integration_alt_grup` | `integration_product_sub_group` (+ группа `integration_product_group`) |
| Бренд | `integration_alt_marka` | `integration_brand` |
| Описание | `integration_kalem_icerik` | `description_sol` |
| Цвет / размер | `integration_renk` / `integration_beden` | `integration_color_code` / `integration_first_size` |
| Штрихкод | `integration_yurt_disi_barkod` | `sku` товара |
| Пол | «Erkek», «Unisex» | код: `UNI`, `ERK`, `KDN`, `U-CCK` |
| Карточка (`spx-…`) | код цвета модели `integration_model_renk` | артикул `integration_item_code` + код цвета: `spx-465-S1.19764` |

- **Только раздел «Ekipman»** (мужской, женский, детский: ~1 640 строк, ~780 разных товаров).
  Раздел у нас — по подгруппе (`SPX_SUBGROUP_ROUTES`), а группа магазина её уточняет
  (`SPX_GROUP_ROUTES`): «Kask» в группе «Tekerlekli Sporlar» — велосипедный шлем, а не
  горнолыжный. Термосы, кружки и фляги — в «Посуда → Термосы», как у SuperStep (раздел `thermoses`
  на проде создан миграцией `catalog/0242` 13.11.2026; до неё термосы падали в родителя «Стаканы и бокалы»). Смешанная
  подгруппа «Çeşitli Aksesuar» берётся только по виду в названии (`SPX_NAME_ROUTES`: фонарь,
  лопата, надувное кресло).
- **Не загружаются**: одежда и обувь, наушники, складные ножи («çakı»), баллоны со сжатым газом
  («cartridge»), экзоскелеты с аккумулятором (`SPX_SKIPPED_NAME_WORDS`) и Stanley
  (`SPX_SKIPPED_BRANDS`: он уже есть из SuperStep, а штрихкодов у товаров SuperStep в базе нет —
  одинаковые термосы не склеить). На выгрузке 13.11.2026: разложено 643 из 771, не берутся 128.
- **Обход по страницам.** robots.txt закрывает фильтры (`*integration_*`, `category_ids`), но
  не `?page=`: три раздела читаются по страницам (`FOLLOW_PAGINATION` — как у SuperStep).
- **Различитель одинаковых названий** — из данных магазина. Объём из поля размера («0,47 LT»,
  «21 OZ»; только у посуды и только дробь без единицы — у ракетки размер ручки «2» не литры) — в название («… 470 ml») и не в размеры: кружки Stanley на 0,35 и 0,47 л иначе
  назывались бы одинаково. Название без модели («Salice Unisex Goggle» — у восьми разных масок)
  получает артикул после бренда: «Salice 105DARWF Unisex Goggle».
- **Настройка** — миграция `scrapers/0037` (строка «spx», раздел по умолчанию «Спорттовары»,
  автосинхронизация выключена). Адрес нового товара — русское название транслитом
  (`RU_TITLE_SLUG_SOURCES`).

Тесты: `backend/apps/scrapers/test_spx_parser.py` (ответы — `test_fixtures/spx/`).

### 6.5.3. Seniorah (`seniorah.com`) — женская обувь

`SeniorahParser` — магазин одной марки на Shopify (~255 товаров, 90 моделей), открытый
JSON без прокси и без защиты: `/products.json` (весь каталог, 250 на страницу),
`/collections/<раздел>/products.json`, `/products/<handle>.json`, `/collections.json`.
Пауза 1–2 с. Исследование, решения владельца и пилот —
`reports/seniorah-feasibility-2026-11-07.md`.

- У Shopify цвет — отдельный товар. Модель — артикул без слов цвета с конца
  (`SeniorahParser.split_sku`: `P-057-09-C-D-RED` → `P-057-09-C`, `D-RED`;
  `BEIGE-BROWN`, `PLATINUM-BLACK`, `İ` → `I`). Цвета модели берутся из всего каталога
  (2 запроса на прогон), поэтому модель собирается целиком с любого цвета или раздела,
  карточки по отдельности не открываются.
- `external_id = seniorah-<модель>`, цвет — `seniorah-variant-<id товара Shopify>`.
  Цвет — слово цвета из названия («Siyah», «Bej-Kahve»), без него — из артикула турецким словом
  словаря (`GOLDEN` → «Altın», `D-RED` → «Bordo»). Цвета модели, которые на сайте переводятся
  одинаково («Siyah», «Siyah-Bej» — оба «Черный»), получают уточнение через « · », как у
  SuperStep: «Siyah · Black-Beige». Турецкие буквы кода модели — латиницей (`TAŞ` → `TAS`).
  Название модели — без цвета.
- Наличие — «есть/нет» по размеру; цена — цена размера в наличии; `compare_at_price`
  на сайте почти всегда равна цене, зачёркнутая — только если она выше.
- Описание — строки характеристик (обхваты для 37 размера ещё и в `attributes["measurements"]`:
  calf/ankle/height — русскую карточку пересобирают из них; материал верха и подкладки, каблук, обхват,
  «Kalıp bilgisi»), рекламные абзацы не берутся; русское описание карточки собирает код
  (`build_seniorah_description`, docs/SEO_NONMEDICAL_PRODUCTS.md), Claude его не пишет; `material`, `lining`, `heel_height`,
  `size_advice` — в атрибуты.
- Раздел — по виду обуви в названии (`SENIORAH_CATEGORY_ROUTES`): туфли на каблуке
  (`heels`), балетки (`ballet-flats`), лоферы, ботильоны (`ankle-boots`), сапоги,
  шлёпанцы, сабо, тапочки, сандалии, кроссовки; незнакомый вид не загружается
  («Не разложено» в «Причине остановки»). Сервис раскладывает как у SuperStep.
- Клиент просит `Accept-Encoding: gzip, deflate`: на `br` Shopify отвечает brotli, и без
  пакета brotli ответ не читается.
- **Частота запросов.** Shopify отвечает 429 уже на четвёртый лёгкий запрос за 10 минут с IP
  прода (проба 08.11.2026). Поэтому между любыми запросами процесса к магазину — не меньше
  2,5 с (или «Минимальной задержки» настроек, если она больше; миграция 0034 ставит 2,5–4 с),
  в том числе у проверки наличия. На 429 и 503 — повтор с ожиданием: `Retry-After` (не больше
  300 с) или 30, 60, 120 с; после трёх повторов — `SourceRateLimitedError` «магазин ограничил
  запросы»: сессия — «Ошибка» с этой причиной, задача — «failed» с тем же текстом (без
  Traceback), настройка парсера в «Ошибку» не переходит (временное состояние магазина).

**Настройка в админке** — запись «seniorah» в «Конфигурациях парсеров» создаёт миграция
`scrapers/0033_seniorah_scraper_config` (без сети; если записи с классом `seniorah` ещё нет и в
каталоге есть «Обувь»): класс и имя `seniorah`, `https://seniorah.com`, категория по умолчанию
«Обувь», «Мультибрендовый магазин» выключен (бренд Seniorah — со страницы), «Включен» — да,
**«Автосинхронизация» — выключена** (расписание не запускает), прокси выключен, задержка
1–2 с, 10 страниц и 300 товаров за запуск, 8 медиа на товар. Задачи — как у всех парсеров:
товар по ссылке, раздел, «Весь сайт».

**Проверка наличия** (`check_offer`) — один запрос `/products/<handle>.json` сохранённого
цвета, каталог не грузится. 404 — «не найден»; Shopify перевёл адрес на другой товар
(другой id) — «не найден», чужой товар не подставляется; редирект не на товар — сбой
источника; HTML вместо JSON — «доступ закрыт». Обновление карточки при открытии — только
сохранённый цвет (`include_sibling_variants=False`, `SINGLE_COLOR_REFRESH_SOURCES`).
**Выключено до пилота:** `seniorah` не добавлен в `SOURCE_OFFER_VERIFICATION_SOURCES`,
`PRODUCT_CARD_SOURCE_REFRESH_SOURCES` и `NIGHTLY_STOCK_CHECK_SOURCES` — после пилота дописать
в `.env` прода и пересоздать `backend`, `celeryworker`, `celerybeat`.

Тесты: `backend/apps/scrapers/test_seniorah_parser.py` (ответы — `test_fixtures/seniorah/`).

### 6.5.4. Aloparça (`aloparca.com`) — автозапчасти

`AloparcaParser` — первый источник раздела «Автозапчасти» (решение владельца 24.11.2026; условия
сайта запрещают копирование, риск принят — `reports/auto-parts-sources-audit-2026-11-24.md`).
Сайт на PHP/Livewire, готового API нет. Данные карточки берутся из двух мест:

- **снимок компонента `product-detail`** (`wire:snapshot` в HTML): характеристики (`criteria`),
  применимость (`compatibleVehicles`: марка → строки «модель, кузов с годами, двигатель с кВт/л. с.
  и годами») и OEM-номера с маркой (`oems`); составные значения Livewire (`[данные, {"s": …}]`)
  разворачивает `unwrap_livewire`;
- **вёрстка блока товара**: бренд («Marka:»), артикул («Stok Kodu:»), вид детали (`<h1>`), название
  продавца, цена (`text-3xl font-bold text-gray-900`, только в блоке «Masaüstü için fiyat alanı» —
  внизу страницы те же классы), «Stokta var» / «Stokta yok», фото (массив Alpine `images: […]`, база
  `https://googlecdn.aloparca.com/yedek-parca-resimleri/`); раздел — из снимка компонента `breadcrumb`.

Что сохраняется:

- `name` — «<вид детали> <бренд> <артикул>» («Ateşleme Bujisi BOSCH 0242236596»), название продавца —
  `attributes["source_title"]` и первая строка описания; описание собирается из характеристик, OEM и
  марок применимости (пустым не бывает). Русские названия — следующий шаг (словари, `AUTO_PARTS_AI_DESIGN.md`).
- `external_id = aloparca-<номер товара у источника>`, `sku` — артикул, бренд — со страницы
  («Мультибрендовый магазин» включён), цена в лирах; «Stokta yok» — «нет в наличии», цена остаётся.
- Характеристики — `attributes["specs"]` (в `external_data`), там же сводка: `oem_count`,
  `fitment_count`, `fitment_unparsed`, `fitment_makes`, `aloparca_breadcrumbs`.
- **Артикул, OEM-номера и применимость — в свои таблицы**, не в `external_data`: парсер кладёт их в
  `ScrapedProduct.auto_part` (`part_number`, `numbers`, `fitments`), сервис пишет
  `apps/scrapers/auto_parts.py::sync_auto_part_data` → `AutoPartProduct.part_number(_normalized)`,
  `AutoPartNumber`, `AutoPartFitment`. До ~900 строк применимости на деталь в `external_data` и в
  журнале товаров (`ScrapedProductLog`) не попадают. Повторный проход заменяет только строки своего
  источника (`source = "aloparca"`); добавленные вручную в админке (поле «Откуда» пустое) остаются.
- Русская и английская карточка (название, описание, SEO) ставится в обработку сразу при сборе —
  `enqueue_auto_part_card` после `sync_auto_part_data`, с авто-применением. Модель не вызывается
  (`rules/auto_parts.py`), стоимость 0. Уже обработанная карточка пропускается; неудачная (вида детали нет
  в словаре) пробуется снова при следующем сборе. Кнопка в админке остаётся для ручного повтора.
- Строка применимости, у которой двигатель не разобрался по шаблону «… (N kW / M PS) (мм.гггг - мм.гггг)»,
  не теряется: марка, модель и кузов заполнены, сама строка — в «Примечании», годы — от кузова; число
  таких строк — в «Причине остановки» чанка и в `fitment_unparsed`.
- Раздел — по адресу раздела источника в хлебных крошках (`ALOPARCA_SECTION_ROUTES`,
  `ALOPARCA_SUBSECTION_ROUTES`): «Fren → Fren Disk» → «Тормозные диски»; подраздела у нас нет — раздел
  второго уровня, нет и его (масла и жидкости) — корень «Автозапчасти». `aloparca` в `SELF_ROUTED_SOURCES`:
  корень в задаче раскладку не перебивает, явно выбранная подкатегория — да.

**Обход — по карте сайта.** `/sitemap.xml` → 17 файлов `/sitemaps/products-N.xml` по 20 000 адресов
`/product/<бренд>-<артикул>-<название>` с датой изменения (всего ~340 тыс.). «Раздел» парсера — файл
карты сайта; выборку сужают параметры ссылки, карточки при этом не открываются:

| Ссылка задачи | Что обходится |
|---|---|
| `https://aloparca.com/product/<адрес>` | одна карточка |
| `https://aloparca.com/sitemaps/products-1.xml` | карточки файла подряд |
| `…/products-1.xml?brand=bosch` | только бренд (адрес карточки начинается с `bosch-`) |
| `…/products-1.xml?q=fren-balatasi` | карточки, в адресе которых есть эти слова (несколько — через запятую) |
| `…/products-1.xml?brand=bosch&q=fren-diski` | бренд и слова вместе |

Фильтр `q` смотрит на адрес карточки, а в нём название продавца: обычно вид детали там есть
(«fren-diski», «yag-filtresi»), но не всегда — часть карточек раздела фильтр не увидит.
«Страница» обхода — 20 адресов (≈ 1 минута), чанки и «Продолжить» работают; «Весь сайт» — файлы по
очереди, **весь каталог не обходить** (≈ 10 суток): объём задаёт «Макс. товаров».
Точечный обход: отпечаток строки — дата изменения карточки в карте сайта (`ListingGuard`), карточка с
той же датой повторно не открывается. Снятая карточка (404/410) пропускается.

**Вежливый режим** (`_make_request` парсера): один поток, не чаще запроса в 2,5 с на процесс
(`MIN_REQUEST_INTERVAL`, больше — «Минимальной задержкой» настроек), честное имя робота `MudarobaBot/1.0` (сайт отвечает ему так же, как
браузеру — проверено 24.11.2026; `robots.txt` разрешает всем, кроме роботов обучения ИИ).
403 или страница проверки Cloudflare (`cf-mitigated: challenge`, «Just a moment…») —
`ScraperAccessBlockedError` сразу, без повторов: защиту не обходим. 429/503 — ожидание 60 и 180 с,
затем `SourceRateLimitedError`. Пять карточек подряд без блока данных — `AloparcaFormatError`
(вёрстка сменилась), обход останавливается; одиночная — в счётчик ошибок.

**Настройка в админке** — запись «aloparca» создаёт миграция `scrapers/0038_aloparca_scraper_config`
(без сети; если записи ещё нет и в каталоге есть «Автозапчасти»): задержка 2,5–4 с, 5 страниц и
50 товаров за запуск, 8 медиа на товар, автосинхронизация выключена, прокси выключен.

Фото идут через общий конвейер медиа; галерея автозапчастей сохраняется в папку раздела и товара
(`AutoPartProductImage.image_file` → `get_domain_gallery_upload_path`, миграция `catalog/0249`; до неё —
в `products/other/…`). Пилот 50 карточек — `reports/aloparca-parser-2026-11-24.md`.

**Серверу прода источник закрыт** (24.11.2026): на запросы с адреса сервера (дата-центр Hetzner)
aloparca.com и сервер фото `googlecdn.aloparca.com` отвечают 403 `cf-mitigated: challenge` — и карте
сайта, и карточкам, с тем же честным именем робота; с домашнего адреса те же запросы проходят. Задача
парсера в админке прода без прокси сразу останавливается с причиной «проверка Cloudflare». Первая партия
(51 карточка) собрана на компьютере разработки и загружена на прод обычным путём сохранения
(`_process_scraped_products` внутри `collect_parsed_originals`, фото — файлами вместо сети).

**Через прокси (решение владельца 25.11.2026).** С галочкой **«Использовать прокси»** в настройке
«aloparca» парсер ходит через общий `SCRAPER_PROXY_URL` (турецкие домашние адреса; с 02.12.2026 — Decodo вместо Bright Data): сайт и
фото отвечают 200 (проверено 25.11.2026 одной карточкой и одним фото). Имя робота, паузы и остановка на
проверке Cloudflare — те же; Web Unlocker (решает проверки) для этого источника не используется. Фото
качает общий конвейер медиа: прокси и имя робота он берёт, только если у парсера есть
`MEDIA_PROXY_USER_AGENT` и галочка включена (`download_and_optimize_parsed_media(use_proxy=True)`).
Расход — по объёму: карточка ≈ 70 КБ, фото ≈ 35 КБ.

**Цена и наличие при открытии карточки** — общий механизм `ProductCardSourceRefreshService`: одна
страница сохранённой карточки (`parse_product_detail`), в товар и запись автозапчасти пишутся только цена
и «есть/нет»; название, описание, номера и применимость не трогаются. 404/410 — «у продавца снято».
Одна и та же карточка проверяется не чаще раза в сутки (`PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS`,
`aloparca: 86400` — источник платный). Для Списка заявки — `AloparcaParser.check_offer`: тот же один
запрос; чужой номер товара — «не найден», смена вёрстки — сбой формата (не «нет в наличии»), 429 — без
ожиданий. На проде включается переменными окружения: `aloparca` в `PRODUCT_CARD_SOURCE_REFRESH_SOURCES`
и в `SOURCE_OFFER_VERIFICATION_SOURCES` (предел — `SOURCE_OFFER_SOURCE_RATE_PER_MINUTE`).
**Ночной сверки нет** (решение владельца 25.11.2026): источник платный, стоит в
`NIGHTLY_STOCK_CHECK_PAID_SOURCES`.

Адреса карточек Aloparça бывают длиннее 200 знаков (в адресе перечень машин): журнал парсинга
`ScrapedProductLog.external_url` принимает до 2000, как `Product.external_url` (миграция `scrapers/0039`;
25.11.2026 первый сбор с сервера остановился на такой карточке).

**Русская карточка** собирается кодом при обработке товара («Запустить AI»): название, описание, SEO —
из вида детали, бренда, артикула, OEM и применимости, модель не вызывается
(`apps/ai/services/rules/auto_parts.py`, [docs/AUTO_PARTS_AI_DESIGN.md](docs/AUTO_PARTS_AI_DESIGN.md)).

**На карточке сайта** — блоки «Номера детали» и «Подходит к автомобилям» (строки марки подгружаются
по раскрытию; `docs/AUTO_PARTS_AI_DESIGN.md`).

**Не сделано (следующие шаги):** фильтр по автомобилю, поиск по номеру детали.

Тесты: `backend/apps/scrapers/test_aloparca_parser.py` (фрагменты настоящих страниц —
`test_fixtures/aloparca/`), `backend/apps/catalog/tests/test_auto_part_numbers.py`.

### 6.5.5. Myvitamins (`myvitamins.com`) — БАДы из Великобритании, цены в фунтах

`MyvitaminsParser` — магазин БАДов одной марки (решение владельца 28.12.2026): ~110 товаров,
цены в **GBP**. Платформа THG (Astro), без защиты для честного имени робота
`MudarobaBot/1.0 (+https://mudaroba.com)` — и с сервера прода (проверено 28.12.2026). Без прокси,
один поток, не чаще запроса в 2,5 с. Устройство сайта, robots.txt и условия сайта —
`reports/myvitamins-parser-2026-12-28.md`.

- **Список** — `/c/<раздел>/` и `?pageNumber=N`, по 28 товаров. Строки берутся из
  `<script type="application/ld+json">` (`ItemList`: номер товара, адрес, цена); «всего» и «на
  странице» — из `<view-more-pagination data-total data-limit>`. Весь каталог — `/c/product-a-z/`
  (4 страницы). Страница за концом списка приходит без `ItemList` — это конец раздела, а первая
  страница без товаров и страница без обоих блоков — ошибка формата.
- **Карточка** `/p/<…>/<номер товара>/`. Предложения — во встроенном блоке
  `const masterData = {…}`: `variants` — все фасовки и вкусы (номер, название с фасовкой,
  штрихкод, цена, зачёркнутая `rrp`, `inStock`, опции «Amount» и «Flavour»). Тексты — раскрывающиеся
  блоки страницы `<accordion-item>` (Description, Key Benefits, Suggested Use, Nutritional
  Information, Ingredients, Product Details): в `masterData` части этих текстов нет. Фото — свои фото
  открытой фасовки (`activeVariant.images`), нет — общие фото товара; фото из блока «с этим покупают»
  не попадают.
- **Каждая фасовка и вкус — отдельная карточка** (у БАДов нет вариантов):
  `external_id = myvitamins-<номер фасовки>`, адрес — `…/<номер товара>/?variation=<номер фасовки>`,
  название — «бренд, товар, вкус, фасовка»: «Myvitamins Collagen Capsules 90Capsules»,
  «Myvitamins Multivitamin Gummies Strawberry 60gummies» (магазин бренд в названии обычно не
  пишет; если он там уже есть — «Myprotein Creapure®…» — второй раз не добавляется). Бренд в
  начале и фасовка в конце — как у остальных БАДов каталога: так их разбирает обработка БАДов
  (`parse_pack`, бренд — начало названия). Из строки «Amount» в название идёт вес или число штук, без
  числа порций («90G - 20servings» → «90G», `main_pack`); полная строка — в `attributes["pack"]`,
  название фасовки у магазина — в `attributes["myvitamins_variant_title"]`.
  Состав и фото у фасовок разные (желатиновая и веганская капсула, вкусы), поэтому каждая фасовка
  открывается своим адресом: запросов на товар — по числу фасовок. Ссылка с `?variation=` в задаче
  «товар по ссылке» загружает одну фасовку, без него — все.
- **Цена** — `price.price.amount`; валюта задаётся явно (`GBP`), а если сайт показал цены другой
  страны (в `masterData` не фунты) — это ошибка формата, не запись «евро как фунты». `old_price` —
  только `rrp`, когда он выше цены (магазин сам размечает его как `StrikethroughPrice`). Цена
  подписки («Auto-Replenish») не берётся. Цена 0 — «не опубликована».
- **Текст магазина на витрину не попадает** (решение владельца 29.12.2026: «тексты свои, фото
  магазина»). Карточка видна сразу после сбора (решение 12.11.2026 — до русского текста не скрывать),
  поэтому `description` до обработки — короткий текст, собранный кодом из фактов
  (`facts_description`): название, вариант (вкус), фасовка, вещества и количество на порцию из
  таблицы — «Myvitamins Collagen Capsules — пищевая добавка. Фасовка: 90 Capsules. В порции
  (1 Capsule): Collagen — 400.0mg.» Колонка порции определяется по заголовкам таблицы
  (`nutrition_facts`): «на 100 г» за порцию не выдаётся, без заголовков фактов нет; если есть
  вещества, строки пищевой ценности не перечисляются. Описание, польза, применение и состав
  магазина лежат только в `attributes["source_tabs"]`: публичный API БАДа (`/supplements/products`,
  `/products`, `/products/resolve/<slug>`) не отдаёт ни `external_data`, ни атрибуты парсера —
  проверено тестом `test_public_api_shows_facts_not_store_text_before_processing`. После обработки
  описание пишет обработка БАДов; текст с применённым AI парсер не перезаписывает (общее правило).
- **Тексты** идут в `attributes["source_tabs"]` теми же ключами, что читает обработка БАДов
  (`apps/ai/services/supplement_content.py`): `product_info` (описание, применение, таблица «на
  порцию», Product Details), `supplement_indications` (Key Benefits, Why Choose), `ingredients`.
  Строка таблицы — одной строкой, ячейки через « — ». Штрихкод — ещё и в `attributes["barcode"]`
  (как у IlacFiyati: поиск по штрихкоду читает его оттуда). Фасовка и вкус — `attributes["pack"]`,
  `["flavour"]`, `["options"]`.
- **Не загружаются** (решение владельца): наборы (слово «Bundle» в названии или адресе), «собери
  свой набор» (`isAdvancedBYOB`), подписки, товары без выбора фасовки «Amount» (цифровые гиды со
  штрихкодом «PRERELEASE»). Это пропуск, а не ошибка: число по причинам — в «Причине остановки».
- **Раздел** — парсер отдаёт «БАДы» (`supplements`); подкатегорию и вещество ставит сервис при
  сборе по названию, тем же правилом, что у IlacFiyati (`SUPPLEMENT_SOURCES` в
  `apps/scrapers/medicine_categories.py`): «Collagen Capsules» → «Коллаген», «Vitamin D3 Softgels» →
  «Витамин D»; без узнаваемого вещества — корень. Подкатегория, выбранная в задаче, сильнее.
  Название источника хранится в `external_data["source_name"]` (`SOURCE_NAME_SOURCES`), а
  `attributes["origin_country_code"] = "GB"` говорит обработке БАДов не писать в SEO «из Турции»,
  а странице товара — не дописывать страну к заголовку и строке доставки
  (`docs/SUPPLEMENTS_AI.md`, «Английский источник»). Бренд — со страницы (почти всё —
  Myvitamins, несколько товаров магазин подписывает Myprotein), поэтому включён «Мультибрендовый
  магазин».
- **Точечный обход**: отпечаток строки списка — цена товара в списке (цена фасовки по умолчанию).
  Смену цены или наличия другой фасовки строка не показывает — её ловит полное открытие раз в
  ~30 дней и, после включения, проверка при открытии карточки.
- **Ошибки**: 404/410 карточки или страницы фасовки — пропуск; нет `masterData`, блоков описания,
  цены или отметки наличия — ошибка формата (5 подряд останавливают обход); 403 и проверка
  Cloudflare — остановка без повторов; 429/503 — ожидание 60 и 180 с, затем «магазин ограничил
  запросы». Адреса, закрытые robots.txt (`search=`, `sortBy=`, `facetFilters=`, корзина), не
  запрашиваются.

**Настройка в админке** — запись «myvitamins» создаёт миграция `scrapers/0040_myvitamins_scraper_config`
(без сети; если записи ещё нет и в каталоге есть «БАДы»): «Включен» — да, **«Автосинхронизация» —
выключена**, прокси выключен, задержка 2,5–4 с, 2 страницы и 300 товаров за запуск, категория по
умолчанию «БАДы», «Мультибрендовый магазин» включён.

**Проверка наличия** (`check_offer`) — один запрос страницы сохранённой фасовки, без ожиданий:
цена и `inStock` из строки `variants`. Фасовки больше нет или 404 — «не найден»; нет блока данных —
сбой формата; таймаут, 403, проверка Cloudflare — «источник недоступен», не «нет в наличии».
**Обновление при открытии карточки включено на проде 30.12.2026** (после пилота 10 товаров,
`reports/myvitamins-pilot-2026-12-30/`): `myvitamins` в `PRODUCT_CARD_SOURCE_REFRESH_SOURCES`, предел
`"myvitamins": 20` в `SOURCE_OFFER_SOURCE_RATE_PER_MINUTE`; кода не потребовалось. Карточку открывает
`parse_product_detail` по ссылке фасовки (`?variation=`) — один запрос; строка статуса у БАДов не
показывается, цена обновляется молча.
**Ещё выключено:** `myvitamins` не добавлен в `SOURCE_OFFER_VERIFICATION_SOURCES` и
`SUPPLEMENT_STOCK_ADAPTER_SOURCES` (проверка в Списке заявки) и в `NIGHTLY_STOCK_CHECK_SOURCES`
(ночная сверка; пересоздать `celeryworker`, `celerybeat`) — по отдельному «да» владельца.

**Зависимость:** курс фунта, наценка и показ цен в других валютах — отдельный PR «фунт как валюта»
(`apps/catalog`). Без него товар сохраняется с `currency = GBP`, но пересчёта в рубли и другие
валюты нет.

Тесты: `backend/apps/scrapers/test_myvitamins_parser.py` (фрагменты настоящих страниц —
`test_fixtures/myvitamins/`).

### 6.6. LC Waikiki (`lcw.com`)

Парсер `LcwParser` уже встроен в проект и зарегистрирован в реестре. Для команды это **эталонный parser blueprint**: если мы делаем новый парсер для fashion / accessories / shoes / headwear / underwear / похожего e-commerce сайта, сначала ориентируемся именно на LCW и повторяем его паттерны, а не пишем упрощённую версию “на коленке”.

#### Почему именно LCW считаем прототипом

LCW покрывает почти весь “боевой” функционал, который нам нужен от современных товарных парсеров:
- работа и по листингу, и по одной карточке, и по поиску
- надёжное различение URL категории и URL товара
- сбор **семейства вариантов** (цвета/модификации) в одну карточку товара
- размеры и остатки по вариантам
- качественное описание с очисткой от навигационного мусора
- фильтрация галереи и борьба с ложными preview-изображениями
- fallback-логика: сначала богатый разбор DOM, потом regex fallback
- стабильные `external_id` для base product и для variant rows
- тесты на реальные edge cases, а не только happy path

Если новый сайт похож на LCW по структуре, новый парсер должен повторять эту архитектуру максимально близко.

#### Начальный URL в задаче (`SiteScraperTask.url`)

| Режим | Примеры URL |
|-------|-------------|
| Категория (листинг) | `https://www.lcw.com/t-shirt-t-590`, `https://www.lcw.com/erkek-polo-yaka-tisort-t-8` |
| Одна карточка товара | `https://www.lcw.com/polo-yaka-erkek-triko-tisort-siyah-o-4823160` |
| Поиск | `https://www.lcw.com/arama?q=polo%20yaka%20tisort` |

#### Как LCW определяется технически

- карточка товара: URL содержит шаблон `-o-<id>`
- категория/листинг: URL содержит шаблон `-t-<id>`
- магазин/навигационные страницы исключаются отдельно (`/magaza/`)

Это важный принцип и для других сайтов: **сперва формализуем типы URL регулярками / детекторами**, и только потом пишем парсинг. Не наоборот.

#### Архитектура LCW-парсера

Файл: `backend/apps/scrapers/parsers/lcw.py`

Ключевые публичные методы:
- `get_name()` → имя парсера (`lcw`)
- `get_supported_domains()` → домены
- `parse_categories()` → сбор категорий по сайту
- `parse_product_list()` → листинг / категория / поиск. **Постранично** обходит
  категорию через `?sayfa=N` (page 1 — без параметра; `?page/pg/PageNumber` сайт
  игнорирует). Генератор: отдаёт товар сразу; стоп на пустой странице или когда новых
  товаров нет (LCW за последней страницей повторяет последнюю). Поддерживает `start_page`
  и `SUPPORTS_PAGE_CHUNKING=True` → авточепочка по чанкам.
- `parse_product_detail()` → одна карточка товара
- `search_products()` → частный случай листинга по поисковому URL

Ключевые внутренние блоки:
- `_is_product_url()` / `_is_category_url()` — типизация URL
- `_parse_single_variant()` — разбор **одной** страницы варианта
- `_parse_product_group()` — сбор нескольких цветовых вариантов в один `ScrapedProduct`
- `_variant_payload_from_parsed()` — канонический payload варианта
- `_extract_description_from_soup()` / `_build_rich_description()` — многоступенчатая сборка описания
- `_extract_images()` — очистка и валидация галереи
- `_extract_sizes()` — размеры и остатки
- `_build_group_external_id()` / `_build_family_key()` — дедупликация и стабилизация family/group identity

#### Какой data contract LCW формирует

LCW возвращает **один** `ScrapedProduct` на семейство вариантов, а не по одной записи на цвет. Это критично.

Обязательные поля:
- `name`
- `price`
- `currency`
- `url`
- `external_id` — base/group id (`lcw-...`)
- `category`
- `brand`
- `description`
- `images`
- `source`

Ключевые `attributes`:
- `fashion_variants` — список вариантов
- `variant_group_id` — стабильный family id
- `group_sku`
- `color`
- `og_image_url`
- сырые характеристики из блока `Ürün İçeriği ve Özellikleri`

> **Спеки в описании (важно для парфюма и не только).** Блок `Ürün İçeriği ve
> Özellikleri` LCW отдаёт парами `Метка:` / `Значение` на отдельных строках.
> `_build_rich_description` собирает их в описание по списку меток `direct_labels`
> (+ они же — границы в `next_labels_pattern`). Список включает и одёжные
> (`Ana Kumaş`, `Kumaş`, `Desen`…), и общие/перфюмные: `Cinsiyet`, `Paket İçeriği`,
> `Hacim`, `Koku Tipi`, `Form`, `Konsantrasyon`, `Net Miktar`. Описание держим
> «сырым» (одёжные секции не режем — их дочищает AI-агент). Из этого текста
> энричмент `_enrich_perfumery_attrs` программно проставляет поля
> `PerfumeryProduct`: `volume` (из `Hacim: 75 ml`), `fragrance_family` (из
> `Koku Tipi: Odunsu→woody`, `Fresh→fresh`, `Vanilya→gourmand`), `fragrance_type`
> (из EDP/EDT в названии/тексте). Добавляя новый тип товара с парсингом через LCW —
> убедись, что его метки есть в `direct_labels`, иначе они выпадут из описания.

Типичный payload варианта:

```python
{
    "external_id": "lcw-var-5044153",
    "sort_order": 0,
    "color": "Lacivert",
    "display_name": "LCW ACCESSORIES Lacivert LA Nakışlı Erkek Kep Şapka - S6CT56Z8-CRP",
    "price": 299.99,
    "currency": "TRY",
    "external_url": "https://www.lcw.com/...",
    "images": [...],
    "stock_quantity": 1000,
    "is_available": True,
    "sizes": [
        {"size": "S", "stock_quantity": 1000, "is_available": True},
        {"size": "M", "stock_quantity": 0, "is_available": False},
    ],
    "sku": "S6CT56Z8-CRP",
}
```

#### Поток выполнения: как LCW работает end-to-end

1. `parse_product_list()` обходит ссылки листинга.
2. Для каждой ссылки сначала быстро определяет, является ли она карточкой товара.
3. Для первого найденного URL товара тянет detail HTML и пытается построить `family_key`.
4. Если это уже виденное семейство, запись пропускается.
5. Иначе вызывает `_parse_product_group()`.
6. `_parse_product_group()`:
   - парсит текущий вариант,
   - вытаскивает ссылки на sibling color variants,
   - ограничивает их `MAX_VARIANTS_PER_PRODUCT`,
   - собирает payload каждого варианта,
   - вычисляет `variant_group_id`,
   - формирует единый `ScrapedProduct`.
7. Дальше `ScraperIntegrationService` уже превращает `fashion_variants` в доменные записи каталога.

Это главный принцип для будущих парсеров одежды/обуви/аксессуаров:
**если сайт хранит товар как семейство вариантов, парсер должен возвращать семейство, а не случайный одиночный вариант**.

#### Какие edge cases LCW уже закрывает

1. **Одинаковое семейство встречается в листинге несколько раз**  
   Парсер дедуплицирует по `family_key`, `variant_group_id`, variant URLs.

2. **Варианты не видны в DOM как ссылки, но лежат в embedded JSON**  
   Парсер умеет подхватывать и такой сценарий.

3. **Некоторые размеры disabled / out of stock**  
   Они сохраняются с `stock_quantity=0`, а не теряются.

4. **На странице много навигационного мусора**  
   `_looks_like_navigation_dump()` отсекает “текст”, который на самом деле является menu dump.

5. **OG preview и реальная галерея конфликтуют**  
   Парсер не берёт любую картинку подряд, а фильтрует по шаблонам реальной product gallery.

6. **Ложные preview чужих вариантов**  
   Галерея очищается от изображений, относящихся к другим sibling-variant SKU.

7. **Описание разбросано по нескольким блокам**  
   Сначала пробуем rich DOM parse, если не вышло — идём в regex fallback.

8. **Карточка не загрузилась, на листинге только урезанные данные**  
   Товар из текста плитки не собирается (`_build_list_product()` убран в PR #131: такие товары без фото и размеров, с другой схемой id, потом становились дублями). Ссылка пропускается, `item_errors` увеличивается.

#### Что обязательно повторять в новых парсерах

Если новый сайт похож на fashion e-commerce, новый парсер должен брать у LCW следующие обязательные паттерны:

1. **Разделять parse одного варианта и parse семейства вариантов**  
   То есть аналог `_parse_single_variant()` и `_parse_product_group()`.

2. **Иметь строгие детекторы URL**  
   Аналоги `is_lcw_product_url()` и `is_lcw_category_url()`.

3. **Иметь стабильную схему identity**  
   Отдельно:
   - `external_id` base product
   - `external_id` варианта
   - `family_key` / `variant_group_id`

4. **Собирать варианты в `attributes["fashion_variants"]`**  
   Это текущий контракт со слоем интеграции каталога.

5. **Описывать fallback-стратегии прямо в коде**  
   Не надеяться, что сайт всегда отдаёт идеальный DOM.

6. **Фильтровать галерею и шум**  
   Картинки, текст и размеры должны проходить валидацию, а не сохраняться “как попало”.

7. **Использовать централизованный турецкий vocabulary**  
   Цвета, оттенки и базовые товарные термины (`beyaz`, `lacivert`, `spor ayakkabi`, `çanta`, `gömlek`) должны нормализоваться через единый словарь, а не через локальные таблицы в каждом новом парсере.

8. **Не тратить LLM на простые variant titles**  
   Если вариант отличается только цветом или объёмом, имя варианта должно собираться rule-based от базовой модели (`parent title + color/volume`), а не через отдельный AI вызов.

7. **Покрывать edge cases тестами**  
   Для каждого нового парсера нужны не только happy path тесты, но и минимум:
   - дубликаты семейства
   - пропавшие DOM links
   - disabled sizes
   - preview/foreign gallery contamination
   - navigation dump в description

#### Что НЕ надо копировать слепо из LCW

LCW — это прототип по архитектуре, но не по строковым эвристикам один-в-один.

Не надо бездумно переносить:
- турецкие маркеры текста (`Ürün Açıklaması`, `Ürün İçeriği ve Özellikleri`)
- regex под конкретный HTML LCW
- URL-шаблоны CDN LCW
- логику цветов/размеров без адаптации к новому сайту

Нужно копировать:
- разбиение ответственности
- структуру pipeline
- подход к variant families
- fallback design
- валидацию noisy data
- использование общего словаря `tr -> ru/en` для цветов и товарных терминов

#### Минимальный чеклист “новый парсер как LCW”

Перед merge нового парсера проверь:
- умеет ли он парсить и list, и detail
- умеет ли он возвращать family variants в одном `ScrapedProduct`
- стабилен ли `external_id`
- не создаёт ли дубли по sibling variants
- умеет ли сохранять disabled / out-of-stock размеры
- умеет ли чистить галерею
- умеет ли чистить description от навигации/шума
- не дублирует ли локально словари цветов / товарных терминов, если это уже есть в `backend/apps/catalog/utils/tr_vocab.py`
- не запускает ли variant AI там, где достаточно `base product + color`
- есть ли отдельные тесты на edge cases
- задокументирован ли его contract в этом гайде

#### Общий vocabulary для TR -> RU/EN

Для fashion/accessories/shoes/headwear/underwear парсерный слой должен использовать единый словарь:

- файл: `backend/apps/catalog/utils/tr_vocab.py`
- цвета и оттенки: `translate_turkish_color(...)`
- базовые товарные термины: `translate_turkish_product_term(...)`
- общий normalize helper: `normalize_ascii_text(...)`

Это нужно, чтобы:

- `beyaz` всегда становился `Белый / White`, а не в одном месте `Белый`, а в другом `Светлый`
- `spor ayakkabi` всегда нормализовался как `Кроссовки / Sneakers`
- category inference, variant titles, parser normalization и dynamic attributes говорили на одном языке

Если новому сайту нужны новые TR-токены, их добавляют в `tr_vocab.py`, а не в ad-hoc словарь внутри парсера.

#### Стратегия названий вариантов

По умолчанию variant names не требуют отдельного LLM-вызова.

Текущее правило проекта:

- если вариант отличается только цветом, имя строится как `base product + color`
- если вариант отличается цветом и/или объёмом, используется дешёвая rule-based нормализация
- отдельный variant AI нужен только если у варианта есть собственные содержательные данные:
  - отдельное описание
  - отдельные материалы / dimensions / cover_type / format_type
  - variant-specific snapshot из парсера

Практически это означает:

- парсер должен стараться сохранить `color` и другие variant-axis поля как структурированные данные
- не нужно плодить токены на `Beyaz`, `Siyah`, `Lacivert` и другие простые варианты
- quality bar для variant payload выше, чем для variant prose: сначала структура, потом уже AI

#### Практическая настройка в админке

1. Создать `ScraperConfig` с именем `lcw`
2. Указать `Base URL` = `https://www.lcw.com`
3. Включить конфиг (`Is enabled`)
4. В `SiteScraperTask` указать ссылку на категорию, поиск или карточку товара
5. Обязательно выбрать `target_category` или ещё лучше `target_subcategory`

**Важно по категории:** LCW сам может вернуть строку внешней категории, но надёжнее задавать целевую категорию руками в `SiteScraperTask`, чтобы товары сразу сохранялись в нужный домен каталога.

#### Тесты LCW — обязательная часть прототипа

Файл: `backend/apps/scrapers/test_lcw_parser.py`

LCW считается эталоном ещё и потому, что его тесты фиксируют реальное поведение:
- URL detection
- parse product detail
- parse product list
- дедупликация семейства
- disabled sizes
- embedded variants JSON
- navigation dump detection
- очистка галереи от мусора / foreign previews

Для каждого нового “эталонного” парсера уровень покрытия должен быть не ниже, чем у LCW.

---

## 7. Модели данных

### 7.1. ScraperConfig — конфигурация парсера

Файл: `backend/apps/scrapers/models.py`

```python
class ScraperConfig(models.Model):
    name = CharField(max_length=100)          # имя парсера = get_name()
    base_url = URLField()                      # базовый URL сайта
    is_enabled = BooleanField(default=True)
    delay_min = FloatField(default=1.0)        # мин. задержка между запросами (сек)
    delay_max = FloatField(default=3.0)        # макс. задержка
    max_pages_per_run = IntegerField(default=50)
    max_products_per_page = IntegerField(default=100)
    username = CharField(...)                  # логин (для сайтов с авторизацией)
    password = CharField(...)                  # пароль
    default_category = ForeignKey(Category)   # категория по умолчанию (резерв)
    category_mapping = JSONField(default=dict) # маппинг URL-категорий → категории
    extra_settings = JSONField(default=dict)   # любые доп. настройки
```

### 7.2. ScrapingSession — сессия парсинга

```python
class ScrapingSession(models.Model):
    config = ForeignKey(ScraperConfig)
    target_category = ForeignKey(Category, null=True)  # категория для ВСЕЙ сессии
    status = CharField(...)   # pending / running / completed / failed
    started_at = DateTimeField()
    completed_at = DateTimeField(null=True)
    products_found = IntegerField(default=0)
    products_created = IntegerField(default=0)
    products_updated = IntegerField(default=0)
```

### 7.3. SiteScraperTask — задача парсинга URL

```python
class SiteScraperTask(models.Model):
    scraper_config = ForeignKey(ScraperConfig, related_name="site_tasks")
    task_type = CharField(default="catalog")  # catalog (товар/категория по ссылке) / site (весь сайт) / stub_refresh
    start_url = URLField(blank=True)  # карточка → один товар, категория → вся категория; для site не нужна
    target_category = ForeignKey(Category, null=True)     # ← ГЛАВНОЕ ПОЛЕ для категории
    target_subcategory = ForeignKey(Category, null=True)  # если задана — главнее target_category
    target_brand = ForeignKey(Brand, null=True)  # бренд всем товарам задачи
    gender = CharField(blank=True)   # men / women / unisex; пусто = автоопределение
    max_pages = PositiveIntegerField(default=1)       # «Страниц за один запуск» (размер чанка)
    max_products = PositiveIntegerField(default=50)   # лимит на всю цепочку чанков
    max_images_per_product = PositiveIntegerField(default=20)
    status = CharField(...)  # pending / running / paused / cancelled / completed / failed
    task_id = CharField(blank=True)      # текущий Celery task
    run_token = UUIDField(null=True)     # ID прохода: новый при запуске/перезапуске, не при паузе
    session = ForeignKey(ScrapingSession, null=True)
    resume_page = PositiveIntegerField(default=1)  # страница для «Продолжить»
    site_categories = JSONField(default=list)      # «Весь сайт»: категории из parse_categories()
    site_category_index = PositiveIntegerField(default=0)  # «Весь сайт»: текущая категория
    stub_cursor_id = PositiveBigIntegerField(default=0)    # курсор stub_refresh
    # + счётчики (products_found/created/updated/skipped, pages_processed,
    #   analog_*, errors_count), log_output, error_message,
    #   created_at, started_at, finished_at
```

> **target_category** — основной способ назначить категорию. Если задан,
> все товары из этой задачи попадут именно в эту категорию.
> Приоритет категорий: `task.target_subcategory` > `task.target_category` >
> `session.target_category` > `config.category_mapping` > `config.default_category`.

> **gender** — необязательный override пола для всех товаров задачи
> (`men` / `women` / `unisex`). Если задан, проставляется в
> `attributes['gender']` каждого товара перед сохранением (применимо к одежде,
> обуви, парфюмерии, аксессуарам, украшениям). Пусто — пол определяется
> автоматически из текста/категории, как раньше.

#### Пауза и продолжение (большие каталоги)

Статусы задачи: `pending / running / paused / cancelled / completed / failed`.
Поле `resume_page` хранит страницу, с которой продолжить.

Кнопки в админке у задачи:
- **Пауза** (во время выполнения) — мягкая остановка: статус `paused` ловится
  опросом внутри чанка, чанк завершается штатно (товары сохранены),
  `resume_page` стоит на текущей странице. Счётчики **не** сбрасываются.
- **Продолжить (стр. N)** (у `paused`) — возобновляет с `resume_page`, передавая
  накопленные счётчики как базу (без сброса). С места — только для парсеров с
  постраничными чанками (`SUPPORTS_PAGE_CHUNKING` + `supports_page_chunking_for_url`
  для ссылки категории: ilacfiyati, lcw, zara, flo, ikea, ummaland). У Bershka,
  Pull&Bear и Massimo Dutti чанков нет — категория начнётся сначала.
- **Перезапустить** — как и раньше, полный сброс счётчиков и `resume_page=1`,
  старт с 1-й страницы.
- **Остановить** — жёсткая остановка (`cancelled`), без возобновления.

`resume_page` пишется на старте каждого чанка (= его стартовая страница) и
сбрасывается в 1 при полном завершении — поэтому даже при падении воркера
«Продолжить» возьмёт начало недообработанного чанка. Дубли исключены
дедупликацией; цена повторного прохода чанка — повторная сетевая загрузка уже
собранных карточек (они идут как «пропущено»). Булк-действия: «Поставить на
паузу» / «Продолжить (с места остановки)». Для `stub_refresh` возобновление с
места пока не поддержано — используйте «Перезапустить».

### 7.4. ScrapedProductLog — лог спарсенного товара

```python
class ScrapedProductLog(models.Model):
    session = ForeignKey(ScrapingSession)
    task = ForeignKey(SiteScraperTask, null=True)
    product = ForeignKey(Product, null=True)   # созданный/обновлённый товар
    url = URLField()
    status = CharField(...)  # created / updated / skipped / error
    created_at = DateTimeField()
    error_message = TextField(null=True)
```

---

## 8. Настройка через Django Admin

### 8.1. Полный процесс настройки нового парсера

1. **ScraperConfig** (`/admin/scrapers/scraperconfig/add/`)
   - `Name` = имя парсера (совпадает с `get_name()`)
   - `Base URL` = базовый URL
   - `Is enabled` = ✅
   - Задержки, лимиты страниц/товаров
   - Логин/пароль если сайт требует авторизацию

2. **Категория** — убедиться что в каталоге существует нужная категория
   (`/admin/catalog/category/`)

3. **SiteScraperTask** (`/admin/scrapers/sitescrapertask/add/`)
   - Привязать к конфигу
   - Указать URL категории
   - **Обязательно выбрать `Target category`**
   - При необходимости выбрать `Пол` (men/women/unisex) — проставится всем товарам задачи; пусто = автоопределение
   - Задать лимиты

4. **Запуск** — из списка задач выбрать нужные → Action → "Запустить выбранные задачи"

### 8.2. Просмотр результатов

- Сессии: `/admin/scrapers/scrapingsession/` — статус, количество товаров
- Логи товаров: `/admin/scrapers/scrapedproductlog/` — что создано/обновлено/ошибки
- Логи AI: `/admin/ai/aiprocessinglog/` — статус обработки

### 8.3. Category mapping (альтернатива target_category)

Если на сайте несколько категорий, можно задать маппинг в `ScraperConfig.category_mapping`:

```json
{
    "https://mysite.com/category/books": "Книги",
    "https://mysite.com/category/clothing": "Одежда",
    "https://mysite.com/category/electronics": "Электроника"
}
```

Ключ — URL категории сайта, значение — название категории в нашей системе.

> Если при этом у `SiteScraperTask` заданы категории, приоритет такой:
> **`target_subcategory` → `target_category`** — выше, чем `category_mapping`
> и `default_category` у конфига (см. также раздел 6.4 про IKEA).

---

## 9. Категории: как правильно назначить

### 9.1. Важные правила

1. **Категория определяет тип товара (product_type)**. Книги в категории "Книги"
   получат `product_type="books"` и будут сохранены в таблицу `BookProduct`.
   Одежда → `ClothingProduct`. Электроника → `ElectronicsProduct`.

2. **Категория НЕ определяется автоматически** при парсинге. Её должен выбрать
   администратор через `target_category` в `SiteScraperTask`.

3. `ScrapedProduct.category` (строка с названием категории на сайте-источнике)
   используется только для поиска совпадения с `category_mapping`. Это вторичный
   механизм — полагайтесь на `target_category`.

### 9.2. Маппинг category → product_type

| Slug категории | product_type | Доменная модель |
|----------------|--------------|-----------------|
| `books` | `books` | `BookProduct` |
| `clothing` | `clothing` | `ClothingProduct` |
| `shoes` | `shoes` | `ShoeProduct` |
| `electronics` | `electronics` | `ElectronicsProduct` |
| `jewelry` | `jewelry` | `JewelryProduct` |
| `furniture` | `furniture` | `FurnitureProduct` |
| `medicines` | `medicines` | `MedicineProduct` |

### 9.3. Поля специфичные для книг (BookProduct)

Для корректного заполнения книжных полей парсер должен вернуть в `attributes`:

```python
attributes = {
    "author": "Имя Автора",         # → ProductAuthor (связь с Author)
    "publisher": "Издательство",    # → BookProduct.publisher
    "pages": 208,                   # → BookProduct.pages
    "isbn": "978-...",              # → BookProduct.isbn
    "cover_type": "твердый",        # → BookProduct.cover_type
    "publication_year": 2023,       # → BookProduct.publication_date (1 января года)
    "language": "rus",              # → BookProduct.language
}
```

### 9.4. Расширение: добавление новой категории товаров

Чтобы парсить новый тип товаров (одежда, обувь, украшения и т.д.) и корректно сохранять их в доменные модели (ClothingProduct, ShoeProduct, JewelryProduct), делают по шагам ниже. Подход в коде — **расширяемый через реестры** (один маппинг категория→product_type, реестр sync-обработчиков в каталоге, реестры getter/attribute-handler в скраперах). Так можно добавлять типы без правок старых `if/elif`.

**Чеклист добавления новой категории (например, jewelry, clothing, shoes):**

1. **Документация (этот гайд)**  
   В разделе 3.1 «attributes для разных типов товаров» описать формат `attributes` для нового типа (какие ключи → какие поля доменной модели).

2. **Маппинг категория → product_type**  
   В коде каталога (константы или `resolve_category_and_product_type`) добавить slug категории и при необходимости алиасы названий (например `"украшения"` → `jewelry`). Тогда при выборе `target_category` с этим slug товарам будет выставляться нужный `product_type` и создаваться правильная доменная модель.

3. **CatalogNormalizer (sync из metadata)**  
   Реализовать метод `CatalogNormalizer` «сырые attributes → поля доменной модели» (например `_sync_jewelry_metadata(product, attrs)`) и добавить его имя в реестр `SYNC_METADATA_HANDLER_NAMES` (`backend/apps/catalog/services.py`, `product_type` → имя метода). Вызов идёт из `_sync_product_fields_from_metadata` при любом нормалайзе (в т.ч. не только из скраперов).

4. **ScraperIntegrationService**  
   Реестры — словари `product_type` → имя метода в `backend/apps/scrapers/services.py`.
   - Реализовать «найти или создать доменный объект» (например `_get_jewelry_product(product)`) и добавить имя в `_DOMAIN_GETTER_NAMES`. Сейчас этот реестр нигде не читается: getter вызывается напрямую из обработчика атрибутов.  
   - Реализовать обновление атрибутов из парсера (например `_update_jewelry_attributes(product, attrs, *, session=None) -> bool`) и добавить имя в `_ATTRIBUTE_UPDATE_HANDLER_NAMES`; его вызывает `_update_product_attributes`.  
   - Если для типа нужно особое правило (например, обнулять бренд только у книг) — добавить тип в соответствующий набор (например `BRAND_CLEAR_PRODUCT_TYPES`).

5. **Проверка AI и domain_sync**  
   В `domain_sync` и в админке AI маппинг `product_type` → доменная модель обычно уже есть для всех типов из `Product.PRODUCT_TYPE_CHOICES`. При необходимости убедиться, что новый тип там присутствует и AI-обработка открывается для этой доменной модели.

**Как расширять дальше: по плану с реестрами или по «чистой архитектуре»?**

- **Сейчас и в ближайшей перспективе** — расширять **по плану с реестрами**: один маппинг категория→product_type, два слоя реестров (каталог: sync-handlers; скраперы: domain-getters и attribute-handlers). Это не костыль: добавление типа = новые handler’ы и регистрация, без размазывания `if/elif` по коду.
- **Опционально позже** — можно эволюционно перейти к **чистой архитектуре**: ввести один интерфейс (например `ProductTypeHandler` с методами sync_metadata, get_or_create_domain, update_attributes) и один реестр таких обработчиков; каталог и скраперы будут только вызывать этот интерфейс. Тогда «два реестра» сольются в один контракт. Реализовывать это имеет смысл, когда типов станет много или появятся новые источники данных (не только скраперы), которым нужна та же логика по типам.

---

## 10. AI-обработка после парсинга

### 10.1. Принцип: AI запускается ТОЛЬКО вручную

После парсинга товары находятся в состоянии:
- Описание: оригинальный текст (может быть на любом языке)
- SEO поля: **пустые** (meta_title, meta_description и т.д.)
- Переводы: **нет**
- OG поля: **пустые**

AI-обработка запускается вручную из `/admin/catalog/bookproduct/` (или другой
доменной модели).

### 10.2. Два режима запуска AI

**Вариант А: "Полная AI обработка" (без авто-применения)**
- Создаёт лог со статусом `Завершено`
- Результаты доступны в `/admin/ai/aiprocessinglog/`
- Нужно вручную нажать "Применить" для обновления товара
- Используется для ревью перед применением

**Вариант Б: "Полная AI обработка + авто-применение"**
- Применяет результаты сразу автоматически
- Лог получает статус `Одобрено`
- Товар обновляется без ручного вмешательства
- Удобно для пакетной обработки проверенных товаров

### 10.3. Что заполняет AI

AI анализирует изображения товара и имеющийся текст, затем заполняет:

| Поле | Описание |
|------|----------|
| `BookProduct.meta_title` | SEO заголовок на английском |
| `BookProduct.meta_description` | SEO описание на английском |
| `BookProduct.meta_keywords` | Ключевые слова на английском |
| `BookProduct.og_title` | OpenGraph заголовок (EN) |
| `BookProduct.og_description` | OpenGraph описание (EN) |
| `BookProduct.og_image_url` | URL главного изображения |
| `BookProduct.cover_type` | Тип обложки (если не было) |
| `BookProduct.language` | Язык книги (если не было) |
| `BookProduct.publication_date` | Дата публикации (если не было) |
| `BookProduct.stock_quantity` | Устанавливает 3 если пустое |
| Перевод RU | Очищенное описание на русском |
| Перевод EN | Перевод на английский |

### 10.4. Просмотр логов AI

`/admin/ai/aiprocessinglog/` — таблица с логами:
- **Завершено** — ждёт ручного "Применить"
- **Одобрено** — уже применено (через авто-применение или вручную)
- **Провалено** — ошибка при обработке или применении
- **Модерация** — требует ревью (низкое качество результата)

---

## 11. Медиа: загрузка в R2

### 11.1. Как медиа обрабатываются

Парсер возвращает URLs изображений → `ScraperIntegrationService` скачивает их
через `download_and_optimize_parsed_media()` и сохраняет в Cloudflare R2.

В БД хранится только URL в R2.

### 11.2. Путь хранения медиа

```
R2 bucket → products/parsed/{parser_name}/images/{external_id}-{index}-{hash}.{ext}
```

Пример: `products/parsed/ummaland/images/ummaland-2592-0-bbd79f519d59.png`

`{hash}` = `md5(исходный_URL)[:12]` — **детерминированный**: повторный парсинг той же
картинки даёт тот же путь, поэтому ре-скрейп не плодит дубли (дедуп по `image_url`).

**parsed → читаемый путь (обязательно для всех доменных галерей).** `products/parsed/`
— это промежуточный «накопитель». При сохранении строки доменной галереи pre_save
сигнал переносит файл в читаемый доменный `upload_to` (`image_file`) и переписывает
`image_url`. Реализация — `_auto_download_impl`. ВАЖНО: подключая новую `*Image`-модель,
убедись, что её pre_save сигнал идёт через `_auto_download_impl` (или
`_auto_download_image_url_to_file`, который теперь делегирует туда же). Если домен
обрабатывает только внешние URL и не переносит parsed — его картинки застрянут в
`products/parsed/` без читаемого `image_file` и станут 404 при чистке parsed
(так было с Accessory/Headwear/Underwear/Tableware/Incense/Sports/AutoPart, а также
Perfumery/Medicine/Supplement/MedicalEquipment/IslamicClothing/Furniture — все они
подключены к `auto_download_domain_image_from_url`). Разовый перенос застрявших
строк: `manage.py heal_parsed_gallery_media`.

**Оригинал в `products/parsed/` удаляется в конце прогона** (с 09.11.2026,
`apps/catalog/utils/parsed_originals.py`). Раньше он оставался в R2 до еженедельной
`cleanup_orphaned_media` (вс 03:30), и та отменяла удаление по лимиту (08.11: 15 856 оригиналов
SuperStep — его прогоны идут без «задачи сайта», и чистка `products/parsed/` после
задачи для них не запускалась). Теперь `run_scraper` и `run_stub_refresh_task` обёрнуты
в `collect_parsed_originals()`: пара «оригинал → копия» попадает в сбор после записи
строки и фиксации транзакции, а в конце прогона оригинал удаляется, если копия есть в
хранилище и ни одно поле БД на оригинал не ссылается (та же проверка, что у чистки
`products/parsed/`; сбой проверки — ничего не удаляется). Пока идёт другая сессия того же
парсера, оригиналы не удаляются: имена parsed-файлов постоянны, и параллельный прогон
мог взять тот же файл. Повторный прогон берёт свои файлы прошлого прохода из
`parser_media_manifest` по старому parsed-URL (по нему галерея узнаёт строки), поэтому в
пустые `main_image` и `video_url` товара пишется их читаемая копия
(`ScraperIntegrationService._reused_copy`), а не parsed-URL удалённого оригинала. Оригиналы
видео (папка `videos/` или расширение видео) не удаляются вовсе — запас на случай, если
старый parsed-URL видео всё же попадёт в поле товара. Ошибка удаления — только
предупреждение в лог, сохранение товара не ломается. Скрипт, который вызывает методы
`ScraperIntegrationService` напрямую (`_process_scraped_products`,
`_update_existing_product`), оборачивать так же: `with collect_parsed_originals(): …`.
Файлы без копии (товар пропущен или упал) остаются: после «задачи сайта» их подчищает
`_sweep_parsed_orphans` (`CELERY_TASKS.md`), у прогонов без неё (SuperStep, Seniorah) —
еженедельная `cleanup_orphaned_media` в пределах своего лимита.

> **Дубль главной картинки.** `main_image` хранится отдельным файлом (через
> `_auto_download_main_image` → `…/main/…`), а галерейная копия того же кадра — в
> `…/gallery/…` или `parsed/`. URL-пути разные, поэтому дедуп галереи по URL не
> склеивает их. Фронтенд (`product/[[...slug]].tsx`, флаг `skipSyntheticMain`) при
> непустой галерее НЕ добавляет main отдельным кадром — hero берётся из галереи. Это
> убирает визуальный дубль для всех парсерных типов (раньше — только для мебели).

### 11.3. Лимит изображений

По умолчанию AI обрабатывает до **5 изображений** за раз.
Парсер может вернуть сколько угодно изображений — все они сохраняются в
`BookProductImage`.

### 11.4. Видео

Если у товара есть видео (Instagram Reels, YouTube и т.д.):
- URL видео помещается в `attributes["video_url"]`
- Для Instagram видео скачивается в R2 через `main_video_file`

### 11.5. Предотвращение дублирования

Если URL уже указывает на R2 (`r2.dev`, CDN URL из settings), файл **не скачивается**
повторно — используется существующий путь.

---

## 12. Полный пример нового парсера

Пример реального парсера для книжного магазина на WooCommerce:

```python
"""Парсер для IslamBooks.ru."""

import re
from typing import Dict, List, Optional, Any
from bs4 import BeautifulSoup

from ..base.scraper import BaseScraper, ScrapedProduct
from ..base.utils import clean_text, normalize_price, extract_currency


class IslamBooksParser(BaseScraper):
    """Парсер для сайта IslamBooks.ru (WooCommerce)."""

    def get_name(self) -> str:
        return "islambooks"

    def get_supported_domains(self) -> List[str]:
        return ["islambooks.ru", "www.islambooks.ru"]

    def parse_product_list(
        self, category_url: str, max_pages: int = 10
    ) -> List[ScrapedProduct]:
        products = []
        page = 1

        while page <= max_pages:
            url = category_url if page == 1 else f"{category_url}page/{page}/"
            html = self._make_request(url)
            if not html:
                break

            soup = BeautifulSoup(html, "html.parser")
            cards = soup.select("ul.products li.product")

            if not cards:
                self.logger.info("Нет товаров на странице %d, завершаем", page)
                break

            for card in cards:
                link = card.select_one("a.woocommerce-LoopProduct-link")
                if not link:
                    continue
                product_url = link.get("href", "")
                if not product_url:
                    continue

                detail = self.parse_product_detail(product_url)
                if detail:
                    products.append(detail)
                    self.logger.info("Спарсен: %s", detail.name)

            page += 1

        return products

    def parse_product_detail(self, product_url: str) -> Optional[ScrapedProduct]:
        html = self._make_request(product_url)
        if not html:
            return None

        soup = BeautifulSoup(html, "html.parser")

        try:
            # Название
            name = clean_text(
                soup.select_one("h1.product_title").text
            )

            # Описание
            desc_el = soup.select_one("div.woocommerce-product-details__short-description")
            description = clean_text(desc_el.text) if desc_el else ""

            # Полное описание
            full_desc_el = soup.select_one("#tab-description")
            if full_desc_el and len(full_desc_el.text) > len(description):
                description = clean_text(full_desc_el.text)

            # Цена
            price_el = soup.select_one("p.price .woocommerce-Price-amount")
            price = normalize_price(price_el.text) if price_el else None
            currency = extract_currency(price_el.text) if price_el else "RUB"

            # Изображения
            images = []
            gallery = soup.select("figure.woocommerce-product-gallery__image a")
            for img_link in gallery:
                href = img_link.get("href")
                if href and href.startswith("http"):
                    images.append(href)
            # Если нет галереи — основное изображение
            if not images:
                main_img = soup.select_one(".woocommerce-product-gallery__image img")
                if main_img:
                    src = main_img.get("data-large_image") or main_img.get("src")
                    if src:
                        images.append(src)

            # external_id из URL (WooCommerce использует ЧПУ slugs)
            slug = product_url.rstrip("/").split("/")[-1]

            # Характеристики из таблицы
            attributes = {}
            table = soup.select("table.woocommerce-product-attributes tr")
            attr_map = {
                "автор": "author",
                "издательство": "publisher",
                "количество страниц": "pages",
                "isbn": "isbn",
                "переплет": "cover_type",
                "год издания": "publication_year",
                "язык": "language",
            }
            for row in table:
                label_el = row.select_one("th")
                value_el = row.select_one("td")
                if not label_el or not value_el:
                    continue
                label = label_el.text.strip().lower()
                value = clean_text(value_el.text)
                for ru_key, en_key in attr_map.items():
                    if ru_key in label:
                        if en_key == "pages":
                            try:
                                attributes[en_key] = int(re.sub(r"\D", "", value))
                            except ValueError:
                                pass
                        elif en_key == "publication_year":
                            try:
                                attributes[en_key] = int(re.sub(r"\D", "", value))
                            except ValueError:
                                pass
                        else:
                            attributes[en_key] = value
                        break

            return ScrapedProduct(
                name=name,
                description=description,
                price=price,
                currency=currency,
                url=product_url,
                images=images,
                external_id=slug,
                is_available=bool(soup.select_one(".in-stock")),
                stock_quantity=None,  # система подставит 3
                attributes=attributes,
            )

        except Exception as e:
            self.logger.error("Ошибка парсинга %s: %s", product_url, e)
            return None
```

---

## 13. Справочник: Ummaland парсер

**Файл:** `backend/apps/scrapers/parsers/ummaland.py`
**Имя:** `ummaland`
**Домены:** `ummaland.com`, `umma-land.com`

### Особенности

- Использует внутренний WordPress REST API: `GET /wp-json/filters/products/?category=<id>`
- Сначала получает список товаров из API (быстро, без пагинации),
  затем для каждого парсит детальную страницу
- Извлекает все галерейные изображения и видео
- Берёт характеристики из HTML-таблицы на странице товара

### Извлекаемые поля

| attributes-ключ | Источник на странице |
|-----------------|----------------------|
| `author` | Таблица характеристик "Автор" |
| `publisher` | Таблица "Издательство" |
| `pages` | Таблица "Количество страниц" |
| `isbn` | Таблица "ISBN" |
| `cover_type` | Таблица "Переплёт" |
| `publication_year` | Таблица "Год издания" |
| `language` | Таблица "Язык" |
| `og_image` | `<meta property="og:image">` |
| `og_title` | `<meta property="og:title">` |

### Конфигурация в Admin

```
ScraperConfig:
  Name: ummaland
  Base URL: https://umma-land.com
  Delay min: 0.5
  Delay max: 2.0

SiteScraperTask:
  URL: https://umma-land.com/product-category/books
  Target category: Книги
  Max pages: 50
```

---

## 14. Справочник: Instagram парсер

**Файл:** `backend/apps/scrapers/parsers/instagram.py`
**Имя:** `instagram`
**Домены:** `instagram.com`, `www.instagram.com`
**Зависимость:** `instaloader`

### Особенности Instagram-парсера

- Парсит публичные профили по username или URL профиля
- Каждый пост → один `ScrapedProduct`
- Название товара: первое предложение из caption
- Описание: полный caption
- Медиа: все изображения/видео из поста (включая карусели)

### Как передать username для парсинга

В `SiteScraperTask.url` указывается URL профиля Instagram:
```
https://www.instagram.com/ummaland_books/
```

### Конфигурация в Admin

```
ScraperConfig:
  Name: instagram
  Base URL: https://www.instagram.com
  Username: (бот-аккаунт, если требуется авторизация)
  Password: (пароль бот-аккаунта)
  Delay min: 5.0    ← Instagram агрессивно блокирует при частых запросах
  Delay max: 15.0

SiteScraperTask:
  URL: https://www.instagram.com/ummaland_books/
  Target category: Книги
  Max pages: 10    ← примерно = max_posts / 12
```

### attributes для Instagram поста

```python
attributes = {
    "video_url": "https://...",     # URL видео (если Reels/видео)
    "is_video": True,               # флаг видео
    "likes_count": 1250,
    "comments_count": 43,
    "hashtags": ["#books", "#islam"],
    "username": "ummaland_books",
    "post_date": "2024-01-15T10:30:00",
}
```

### Ограничения Instagram

- Instagram блокирует IP при частых запросах (используй задержки 5–15 сек)
- Публичные профили парсятся без авторизации
- Для закрытых профилей нужна авторизация через бот-аккаунт
- Не используй личные аккаунты — риск блокировки

---

## 15. Важные ограничения и антипаттерны

### ❌ Не делать

- **Не запускать AI при парсинге** — AI только вручную из Admin
- **Не заполнять SEO поля при парсинге** — `meta_title`, `og_title` и т.д.
  должны оставаться пустыми после скрапинга
- **Не определять категорию в парсере** — только через `target_category`
- **Не вызывать `product.save()` напрямую** в парсере — только возвращать
  `ScrapedProduct`, сохранение — задача сервиса
- **Не ставить `brand`** для книг — при парсинге книг `brand` очищается
  автоматически

### ✅ Правильные паттерны

- Парсер возвращает `ScrapedProduct` с `stock_quantity=None` → система поставит 3
- `external_id` — уникальный ID товара на сайте-источнике (slug, ID из URL и т.д.)
- Максимально заполнять `attributes` — AI использует их для анализа
- При ошибке `parse_product_detail` — возвращать `None`, не поднимать исключение
- Для OG/HTML мета-тегов — сохранять в `attributes["og_image"]`, `attributes["og_title"]`
  (сервис интеграции сам разберётся куда положить)

### Порядок приоритетов для категории

При старте из **SiteScraperTask** в `ScrapingSession.target_category` попадает
уже **разрешённая** категория: сначала подкатегория задачи, если указана.

```
1. SiteScraperTask.target_subcategory  ← если задана (узкая категория)
2. SiteScraperTask.target_category
   → записывается в ScrapingSession.target_category при запуске Celery
3. ScraperConfig.category_mapping (не используется, если п.1–2 задали категорию)
4. ScraperConfig.default_category     ← низший приоритет
```

**Исключение — аксессуары Zara/Inditex.** У Zara, Bershka, Pull&Bear и Massimo Dutti
категория конфигурации — «Одежда», но в тех же листингах есть сумки, кошельки,
ремни, украшения и шапки. Парсер узнаёт их по последнему слову турецкого названия
(«… makyaj çantası», «… kemer», «… küpe») и по семейству товара из API (Zara:
`familyName` «CANTA», «TAKLIT MUCEVHER»; Massimo Dutti: `familyNameEN` «BAGS AND
BACKPACKS», отдел закупки «COMPLEMENTOS») и кладёт в
`attributes["inditex_category_slugs"]` категории от точной к корню типа
(`mens-bags` → `bags-wallets` → `accessories`; украшения → `jewelry`, шапки →
`headwear`). Если категория задачи или конфигурации из ветки «Одежда», новый товар
получает первую существующую из них; явно выбранная категория другого типа
(например «Сумки») остаётся главной. Существующему товару категория и тип при
перепарсинге не меняются — их меняют в админке (фото переедут в новую доменную
запись) или командой `retire_stale_domain_records`. Английское название
(`nameEn`) не используется: «Midi dress with belt» кончается словом «belt», но это
платье. Код — `apps/scrapers/parsers/inditex_categories.py`, тесты —
`test_inditex_accessory_categories.py` (фрагменты настоящих ответов 21.10).

**Исключение — эфирные масла IlacFiyati.** Источник держит линейку PHYTOIL (эфирные масла,
гидролаты, цветочные воды) в разделе БАДов. Новый такой товар со ссылкой
`/takviye-edici-gida/…` получает раздел «Эфирные масла» (`essential-oils` и подразделы, тип
`incense`) по правилу `apps/catalog/essential_oils.py`; масло в капсулах остаётся БАДом.
Существующему товару категория задачи **другого типа** не ставится (`_category_changes_domain`
в `services.py`; кроме лекарств — у них тип по категории уточняет сигнал): тип от категории
задачи не меняется, и задача с разделом «Витамины» сделала бы масло «благовонием в разделе
БАДов». Перенос уже сохранённых — команда `move_essential_oils_from_supplements`
([docs/CATALOG_MAINTENANCE_COMMANDS.md](docs/CATALOG_MAINTENANCE_COMMANDS.md)).

---

## 16. Устранение неполадок

### Товары не создаются

1. Проверить что `ScraperConfig` существует и `is_enabled=True`
2. Проверить что имя конфига совпадает с `get_name()` парсера
3. Проверить что парсер зарегистрирован в `registry.py`
4. Посмотреть логи в `/admin/scrapers/scrapingsession/` и `ScrapedProductLog`

### Парсер в статусе «Ошибка»

Причина видна в списке `/admin/scrapers/scraperconfig/` (колонка «Последняя
ошибка», полный текст — в подсказке и в группе «Статистика» карточки парсера).
Статус переключается на «Активен» первым успешным запуском.

- «… запретил доступ (HTTP 403/402)» или «Akamai не пропустил проверку
  bm-verify» — антибот; проверить флаг `use_proxy` и `SCRAPER_PROXY_URL`,
  повторить позже.
- Страница снята у источника (HTTP 404/410) статус **не** меняет: сессия
  получает «Страница снята у источника (HTTP 404/410), парсер исправен», а
  конфигурация остаётся «Активен». Так бывает при перескрейпе старых ссылок
  (`repair_broken_media --rescrape`, обновление карточки).

### Товары попадают не в ту категорию

1. Проверить **`target_subcategory`** и **`target_category`** у `SiteScraperTask`
   (подкатегория важнее; для Celery-запуска обе учитываются в `run_scraper_task`)
2. Проверить что категория существует в `/admin/catalog/category/`
3. Проверить `category_mapping` в `ScraperConfig`

### Фото не загружаются

1. Проверить что URLs изображений корректные (http/https)
2. Убедиться что первый элемент `images[]` — это URL главного изображения
3. Проверить доступность R2 в настройках Django (`.env`)
4. В логах django backend искать `Auto-downloaded ... URL`

### SEO поля заполняются при парсинге (баг)

Это нарушение принципа: SEO = только AI. Убедиться что:
- Парсер не заполняет `og_title`, `og_description` напрямую — только в `attributes`
- `CatalogNormalizer` не копирует SEO поля из `Product` в `BookProduct`
  (проверить `domain_sync.py`)

### AI-обработка не применяется

- После "Полная AI обработка" — нужно вручную нажать "Применить" в логах AI
- После "Полная AI обработка + авто-применение" — применяется автоматически
- Статус лога должен быть "Одобрено" (не "Завершено") при авто-применении
- Если "Завершено" при авто-применении — перезапустить `celery_ai` воркер:
  ```bash
  docker compose restart celery_ai
  ```

### stock_quantity пустое после AI-обработки

- AI устанавливает stock_quantity=3 только если поле пустое (None или 0)
- Если значение уже есть — AI не перезаписывает
- Проверить `domain_sync.py` — `stock_quantity` из базового Product не должен
  перезаписывать доменный product если базовый = None

---

## 17. Эксплуатационный контракт парсеров для AI-агента

Этот раздел — обязательная спецификация при диагностике и исправлении парсеров.
Нельзя считать задачу исправленной только потому, что парсер вернул товары один раз.

### 17.1. Два режима запуска обязаны быть эквивалентны

Каждый site-парсер должен корректно поддерживать:

1. URL категории/листинга — `parse_product_list()` находит карточки, а детали
   обрабатываются ограниченными Celery-чанками.
2. URL конкретного товара — ровно одна карточка проходит тот же путь нормализации,
   категоризации, бренда, медиа и сохранения.

Нельзя реализовывать отдельную урезанную модель данных для single-URL. При одинаковом
товаре оба режима должны сформировать совместимые `external_id`, `product_type`,
`attributes`, варианты, размеры и изображения.

### 17.2. Приоритет настроек задачи

Явно заданные значения в `SiteScraperTask`/`ScrapingSession` сильнее данных источника:

1. `target_subcategory` задачи;
2. `target_category` задачи;
3. mapping/default категории парсера.

Аналогично явно заданный `default_brand` задачи/конфига должен назначаться товару,
если это разрешено типом товара. Парсер не должен позднее затереть выбранные оператором
бренд или подкатегорию значением со страницы. Для книг бренд намеренно очищается.

### 17.3. Дедупликация между Celery-чанками

Идентичность карточки строится по `source + external_id`, а при отсутствии ID — по
каноническому URL без query string. Одна карточка не должна повторно попадать в соседние
чанки одной задачи. Проверять нужно не только дубликаты внутри списка, но и переходы
между чанками, паузу/продолжение и повторную доставку Celery-задачи.

`found` может отражать найденные ссылки, но суммы `created + updated + skipped` должны
соответствовать реально обработанным уникальным карточкам.

### 17.4. Мультиязычные URL и URL конкретной карточки

Нельзя определять тип страницы только по одному локализованному сегменту (`/urun/`,
`/product/`, `/kategori/`, `/category/`). Сначала использовать стабильный ID товара,
API/structured data/canonical URL; локализованные сегменты — только fallback.
Турецкие символы, ASCII-варианты slug и языковые префиксы `tr/en` должны приводиться
к одному каноническому маршруту, если источник обозначает ими один ресурс.

### 17.5. Идемпотентность обновления

Повторный запуск неизменившейся карточки обязан завершаться:

```text
found=1, created=0, updated=0, skipped=1
```

`updated` означает изменение бизнес-данных товара или состава связанных сущностей,
а не технический вызов `.save()`, обновление `updated_at`, повторную нормализацию файла
или удаление/создание тех же строк.

Запрещено без сравнения выполнять для вариантов и галерей:

```python
variant.images.all().delete()
variant.sizes.all().delete()
changed = True
```

Сначала сравнивается упорядоченный снимок полей. Строки пересоздаются только при
реальном изменении состава или порядка.

### 17.6. Медиа: `parsed` и читаемый путь — один логический файл

Обычный pipeline (кроме явно direct-readable парсеров):

```text
внешний URL
  -> products/parsed/<parser>/...       (скачивание и оптимизация)
  -> products/<category>/<product>/... (доменный readable upload_to)
```

Во время `pre_save` сигнал может скопировать файл в readable-путь и заменить
`image_url`. Поэтому входной parsed-URL и сохранённый readable-URL текстово различны,
хотя содержимое одинаково. Нельзя считать это изменением картинки по сравнению строк.
Для parser-owned внутренних файлов используется стабильная идентичность источника или
сравнение содержимого; одинаковые строки БД и конечные файлы должны сохранять прежние ID
и пути. Оригинал в `products/parsed` удаляется в конце прогона, когда копия сохранена
(§11.2); sweep `products/parsed` удаляет только файлы, на которые больше нет ссылок.

### 17.7. Обязательный порядок диагностики поломки

1. Зафиксировать `SiteScraperTask.id`, Celery task ID, исходный URL и время запуска.
2. Сопоставить счётчики задачи с логом конкретного task ID, а не со всем потоком worker.
3. Проверить HTTP-коды list/detail/API и количество элементов до/после нормализации.
4. Проверить `external_id`, канонический URL и dedup-key на границе чанков.
5. Проверить итоговые `target_category`, `target_subcategory`, `default_brand` в сессии.
6. Для ложного `updated` перечислить конкретные отличавшиеся поля. Если отличий нет —
   искать безусловные `.save()`, delete/recreate, timestamps и перенос медиа.
7. Проверить код внутри запущенного production-контейнера. `git pull` и
   `docker compose restart` не обновляют код в образе без bind mount.

### 17.8. Минимальные регрессионные тесты

Для исправленного или нового парсера обязательны:

- категория источника: несколько страниц/чанков без повторной обработки карточек;
- URL одного товара: создаётся одна карточка с теми же атрибутами;
- второй идентичный запуск: `updated=0`, `skipped=1`;
- изменение цены/остатка/варианта: `updated=1` и меняется только нужное поле;
- одинаковое parsed/readable изображение не пересоздаёт строку и файл;
- изменение состава/порядка изображений действительно обновляет галерею;
- заданные в задаче бренд и подкатегория имеют правильный приоритет;
- понятная ошибка сохраняется в `error_message`/`log_output`, а не превращается в
  успешный результат с нулём без объяснения.

После изменений общей интеграции прогонять не только тест конкретного источника, но и
регрессии всех потребителей общей ветки (например FLO, LCW, Zara/Inditex для fashion).

---

## 18. Проверка supplier offer для корзины

Полный импорт и проверка одной покупаемой опции — разные контракты. HTTP-запрос
корзины не должен запускать `parse_product_list`, media download, AI, дедупликацию или
создание товара. Для live-проверки используется только read-only `check_offer`.

### 18.1. Данные и ответственность

`ProductSourceOffer` хранит server-owned идентичность конкретного предложения:
parser key, trusted canonical URL/domain, supplier product/SKU, variant, size, цену,
валюту, availability, точность остатка и диагностику. Клиент не передаёт source URL,
parser key или supplier SKU — корзина выбирает сохранённый offer сама.

Полный scrape может записать offer при
`SOURCE_OFFER_RECORDING_ENABLED=true`, но не меняет поведение корзины. Live-проверка,
background refresh, cart enforcement и catalog projection включаются отдельными
флагами. Безопасный порядок приведён в
`docs/SOURCE_OFFER_OPERATIONS_RUNBOOK.md`.

### 18.2. Контракт `check_offer`

Новый или изменённый parser adapter обязан:

- принять `OfferCheckContext` только из сохранённого `ProductSourceOffer`;
- проверить ровно один buyable SKU/variant/size без обхода каталога и соседних цветов;
- вернуть `OfferCheckResult` с `Decimal` price, currency, availability,
  `stock_precision`, nullable quantity, canonical URL и `checked_at`;
- использовать `stock_precision=exact` только когда supplier действительно вернул
  число; boolean availability всегда имеет `stock_quantity=None`;
- различать `out_of_stock`/`discontinued`, `not_found`/`gone`, `access_blocked`,
  timeout/transport failure и `UnsupportedOfferVerification`;
- не превращать timeout, challenge/403 или malformed payload в «нет в наличии»;
- проходить contract fixtures и regression tests полного импорта того же parser.

Поддержанные live adapters: Zara и общая Inditex-база (включая Bershka,
Pull&Bear, Massimo Dutti), FLO, LCW, IKEA, Ummaland и SuperStep в пределах данных
источника.
Instagram и медицинские источники без надёжного supplier API остаются
manual/unsupported.

### 18.3. Диагностика и rollout gate

Перед включением source выполните read-only отчёт:

```bash
docker compose exec backend poetry run python manage.py \
  audit_source_offer_rollout --format json --fail-on-blockers
```

Команда не пишет в БД и не вызывает parser. Она проверяет миграции, coverage,
freshness/errors, fake stock, cart/order readiness и опасные сочетания feature flags.
Сначала включается ровно один parser key в `SOURCE_OFFER_VERIFICATION_SOURCES`; пустой
allowlist при включённой verification означает все adapters и не допускается для
первого rollout.

---

## Продакшен и обновление кода

Файл `docker-compose.yml` задаёт проект **`mudaroba`** (`name: mudaroba`); на проде команды compose и деплой — только с **`-p mudaroba`**. Сервисы бэкенда: **`backend`**, **`celeryworker`**, **`celery_ai`**, **`celery_recsys`**, **`celerybeat`** и one-shot **`migrate`** (профиль `ops`) — у всех подключается корневой **`.env`** (`env_file`).

Выкат на прод — только скриптами `scripts/release/` (`predeploy.sh` → бэкап → `deploy.sh --project-name mudaroba`): процедура в [DEPLOY.md](DEPLOY.md) (раздел «Обновление приложения») и [scripts/release/README.md](scripts/release/README.md). Ручные `git pull` + `docker compose build/up/restart` ниже — для локальной разработки.

### Entrypoint бэкенда (`docker-entrypoint.sh`)

У контейнера **`backend`** точка входа — `backend/docker-entrypoint.sh`. В локальной разработке при `RUN_MIGRATIONS=1` он выполняет `migrate --noinput`, затем `collectstatic` и gunicorn/runserver. В staging/production release-процессе используется `RUN_MIGRATIONS=0`, а миграции применяются один раз отдельным `migrate` service из профиля `ops`; не рассчитывайте на обычный restart как на способ изменить схему.

Если нужно применить миграции **без** пересоздания backend (только команда внутри работающего контейнера), из **корня репозитория**:

```bash
docker compose exec backend poetry run python manage.py migrate
```

Без Docker — из каталога `backend` с настроенным окружением:

```bash
cd backend && poetry run python manage.py migrate
```

### Celery после обновления кода

Локально (`docker-compose.override.yml` монтирует `./backend` в воркеры) достаточно перезапуска:

```bash
docker compose restart celeryworker celery_ai celery_recsys celerybeat
```

(достаточно только `celeryworker`, если менялись обычные парсеры, без очереди `ai`.)

На проде код запечён в образ `mudaroba-backend:<SHA>`: `restart` оставит старый код. Правки парсеров/задач попадают в воркеры только новым образом и пересозданием контейнеров — это делает `scripts/release/deploy.sh`.

### Sentry

В **`.env`** в корне репозитория задайте **`SENTRY_DSN`** (DSN проекта в Sentry). Пустое значение — мониторинг ошибок **выключен**.

Переменная подхватывается сервисами с `env_file: .env` (**`backend`**, **`celeryworker`**, **`celery_ai`**, **`celerybeat`**): в `config/settings.py` вызывается `sentry_sdk.init(...)` только если `SENTRY_DSN` непустой. После смены DSN перезапустите соответствующие контейнеры.

### Миграции, затронувшие парсеры

Пример: **`scrapers.0012`** — поле `ScraperConfig.default_brand`. После выката убедитесь, что `migrate` прошёл (в релизе — шагом `migrate` в `deploy.sh`; локально — при старте `backend` или вручную командой выше).

### Если `service "backend" is not running` или `No such image: mudaroba-backend`

Образ **`mudaroba-backend:${IMAGE_TAG:-local}`** в `docker-compose.yml` собирается локально (`build`), в реестр публично не выкладывается. Режим **`./restart.sh --fast` / `--quick`** **не** вызывает `docker compose build` и передаёт **`--no-build`**: на чистом сервере или после `prune` SHA-образа не будет — контейнеры не поднимутся.

**Что сделать локально (из корня репозитория):**

```bash
# Один раз после clone / потери образов — со сборкой (без --fast):
./restart.sh --logs

# Или только сборка backend, затем up:
docker compose build backend
docker compose up -d
```

Дальше, когда образ уже есть на машине, для быстрого рестарта можно снова использовать **`--fast`**.

На проде образы не собираются вручную: SHA-образы готовит `predeploy.sh`, ставит `deploy.sh`, откат — `rollback.sh` (см. [scripts/release/README.md](scripts/release/README.md)).

Команда **`docker compose exec backend ...`** работает только при **запущенном** контейнере `backend`; сначала нужен успешный **`up`**.

---

## Краткая справка по файлам

| Задача | Файл |
|--------|------|
| Базовый класс парсера | `backend/apps/scrapers/base/scraper.py` |
| ScrapedProduct dataclass | `backend/apps/scrapers/base/scraper.py` |
| Typed offer-check contract | `backend/apps/scrapers/base/offers.py` |
| Source offer writer | `backend/apps/scrapers/source_offers.py` |
| Verification service | `backend/apps/catalog/services/source_offer_verification.py` |
| Rollout audit | `backend/apps/catalog/management/commands/audit_source_offer_rollout.py` |
| Утилиты (clean_text, normalize_price) | `backend/apps/scrapers/base/utils.py` |
| Реестр парсеров | `backend/apps/scrapers/parsers/registry.py` |
| Парсер Ummaland | `backend/apps/scrapers/parsers/ummaland.py` |
| Парсер Instagram | `backend/apps/scrapers/parsers/instagram.py` |
| Парсер Zara | `backend/apps/scrapers/parsers/zara.py` |
| Парсер Akakçe | `backend/apps/scrapers/parsers/akakce.py` |
| Парсер LC Waikiki | `backend/apps/scrapers/parsers/lcw.py` |
| Общий парсер магазинов Akinon | `backend/apps/scrapers/parsers/akinon.py` |
| Парсер SuperStep (раскладка) | `backend/apps/scrapers/parsers/superstep.py` |
| Парсер Intersport (инвентарь, раскладка) | `backend/apps/scrapers/parsers/intersport.py` |
| Парсер SPX (снаряжение, раскладка) | `backend/apps/scrapers/parsers/spx.py` |
| Парсер Myvitamins (БАДы, GBP) | `backend/apps/scrapers/parsers/myvitamins.py` |
| Сервис интеграции | `backend/apps/scrapers/services.py` |
| Модели ScraperConfig/Task | `backend/apps/scrapers/models.py` |
| Admin парсеров | `backend/apps/scrapers/admin.py` |
| Нормализация товара | `backend/apps/catalog/services.py` |
| Синхронизация доменных моделей | `backend/apps/catalog/domain_sync.py` |
| Загрузка медиа в R2 | `backend/apps/catalog/utils/parser_media_handler.py` |
| AI генерация контента | `backend/apps/ai/services/content_generator.py` |
| AI применение результатов | `backend/apps/ai/services/result_applier.py` |
| Celery задачи | `backend/apps/scrapers/tasks.py` |

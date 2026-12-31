# Бренды и правообладатели — проверка 31.12.2026

Что сделано и как устроено — [docs/BRAND_RIGHTS_HOLDERS.md](../../docs/BRAND_RIGHTS_HOLDERS.md).

Снимки сняты с локальной сборки ветки; каталог читался с mudaroba.com (только чтение), признак
«бренд вне товарных площадок» для Myvitamins подставлен так, как его отдаст бэкенд после выпуска.

| Файл | Что на нём |
|---|---|
| `page-ru-desktop.jpg`, `page-ru-mobile.jpg` | страница «Правообладателям» целиком |
| `page-en-desktop.jpg`, `page-en-mobile.jpg` | английская версия |
| `footer-desktop.jpg`, `footer-mobile.jpg` | ссылка «Правообладателям» в подвале |
| `card-myvitamins-desktop.jpg`, `card-myvitamins-mobile-notice.jpg` | карточка Myvitamins со строкой о бренде |
| `card-turkish-desktop.jpg`, `card-turkish-mobile-notice.jpg` | карточка турецкого товара (Seniorah) со строкой о бренде |

Сверка локальной сборки с живым сайтом (заголовок, описание, `og:type`, JSON-LD):

| Страница | Итог |
|---|---|
| БАД турецкого бренда (`dr-over-black-cohosh…`) | всё совпадает; добавилась только строка о бренде |
| Туфли Seniorah, русская и английская | всё совпадает; добавилась только строка о бренде |
| Лекарство (`nemartro-jel-100-ml-sise`) | страница не изменилась, строки о бренде нет |
| Myvitamins Vitamin D Gummies | `og:type` `website` (было `product`), `Product`/`Offer` в JSON-LD нет, цена под `data-nosnippet`; заголовок и описание прежние |

Не проверено: как Google отреагирует на снятую разметку (видно только после выпуска, через
Merchant Center); YML-фид на живых данных (проверен тестом).

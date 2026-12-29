"""Три режима запуска парсеров — подсказки для админки и документации.

1. Один товар — ссылка на карточку товара.
2. Вся категория — ссылка на страницу категории; все страницы проходятся
   цепочкой чанков до конца (или до «Макс. товаров»).
3. Весь сайт — тип задачи «Весь сайт»: парсер сам находит категории
   (parse_categories) и обходит их по очереди. У Instagram третий режим —
   весь профиль (задача Instagram с username).

У IlacFiyati есть ещё тип «Только изменения» (docs/PARSER_MODES.md): листинги
по строкам и sitemap, карточка открывается только при отличии строки.
"""

PARSER_MODES = {
    "ilacfiyati": {
        "label": "IlacFiyati",
        "product": "https://ilacfiyati.com/ilaclar/majezik-100-mg-15-film-tablet",
        "category": "https://ilacfiyati.com/takviye-edici-gida/bagisiklik-destek-urunleri",
        "site": "лекарства (/ilaclar) и БАДы (/takviye-edici-gida) целиком",
        "note": (
            "Регулярное обновление — тип «Только изменения»: открываются только новые "
            "карточки и те, чья строка в листинге изменилась; «Весь сайт» — раз в месяц."
        ),
    },
    "zara": {
        "label": "Zara",
        "product": "https://www.zara.com/tr/tr/<название>-p02286602.html",
        "category": "https://www.zara.com/tr/tr/kadin-elbiseler-l1066.html",
        "site": "все разделы меню магазина (~340, с промо-подборками — обход долгий)",
    },
    "bershka": {
        "label": "Bershka",
        "product": "https://www.bershka.com/tr/<название>-c0p228309045.html",
        "category": "https://www.bershka.com/tr/kadin/giyim/elbise-n3802.html?celement=1010193213",
        "site": "дерево категорий магазина (API)",
        "note": "Ссылку категории вставлять целиком, вместе с ?celement=…",
    },
    "pullandbear": {
        "label": "Pull&Bear",
        "product": "https://www.pullandbear.com/tr/<название>-l03233901?pelement=752040619",
        "category": "https://www.pullandbear.com/tr/kadin/giyim/pantolonlar/kargo-n6603.html?celement=1030475974",
        "site": "дерево категорий магазина (API)",
        "note": "Ссылку категории вставлять целиком, вместе с ?celement=…",
    },
    "massimodutti": {
        "label": "Massimo Dutti",
        "product": "https://www.massimodutti.com/tr/<название>-l00648198?pelement=61733884",
        "category": "ссылка на страницу раздела (…-n<номер>, лучше с ?celement=…)",
        "site": "дерево категорий магазина (API)",
    },
    "lcw": {
        "label": "LC Waikiki",
        "product": "https://www.lcw.com/<название>-o-5271243",
        "category": "https://www.lcw.com/erkek-tisort-t-345",
        "site": "подразделы 12 корней каталога (Kadın, Erkek, Çocuk, Bebek, Ev & Yaşam…)",
    },
    "flo": {
        "label": "FLO",
        "product": "https://www.flo.com.tr/urun/<название>-101987837",
        "category": "https://www.flo.com.tr/sandalet",
        "site": "дерево категорий /tum-kategoriler (~130 разделов)",
        "note": "Идёт через платный прокси — большие прогоны только с согласия.",
    },
    "superstep": {
        "label": "SuperStep",
        "product": "https://www.superstep.com.tr/urun/<название>/b75806-1/",
        "category": "https://www.superstep.com.tr/erkek-spor-ayakkabi/",
        "site": "корни каталога Erkek, Kadın, Çocuk, Heartbeat (~20 тыс. строк, ~430 страниц)",
        "note": (
            "Без прокси. Товары без нашего раздела (фигурки, шахматы) не загружаются — "
            "их число в «Причине остановки» чанка."
        ),
    },
    "intersport": {
        "label": "Intersport",
        "product": "https://www.intersport.com.tr/urun/<название>/dn3611-010/",
        "category": "https://www.intersport.com.tr/erkek-spor-ekipmanlari/?attributes_integration_alt_grup=257",
        "site": "подгруппы инвентаря трёх разделов (мужской, женский, детский) — ~90 ссылок по одной странице",
        "note": (
            "Без прокси. Только спортивный инвентарь: обувь и одежда не загружаются (число — в «Причине "
            "остановки»). Раздел читается одной страницей (страницы «?page=» магазин закрыл для роботов), "
            "поэтому ссылку раздела брать с фильтром подгруппы. Товар, который уже есть из SuperStep, "
            "второй раз не создаётся."
        ),
    },
    "spx": {
        "label": "SPX",
        "product": "https://www.spx.com.tr/oakley-mod1-pro-erkek-kask-antrasit-465-s1-19764/",
        "category": "https://www.spx.com.tr/erkek/ekipman/",
        "site": "три раздела «Ekipman» (мужской, женский, детский) — ~1 600 строк, ~70 страниц",
        "note": (
            "Без прокси. Только снаряжение: одежда, обувь, наушники, ножи, баллоны и экзоскелеты "
            "не загружаются (число — в «Причине остановки»). Stanley не берётся — он уже есть из SuperStep."
        ),
    },
    "seniorah": {
        "label": "Seniorah",
        "product": "https://seniorah.com/products/<название>",
        "category": "https://seniorah.com/collections/topuklu-ayakkabi",
        "site": "разделы сайта /collections.json (8 разделов, ~255 товаров — несколько минут)",
        "note": (
            "Shopify, без прокси. Женская обувь одной марки: в настройках «Бренд по умолчанию» — "
            "Seniorah. Раздел у нас — по виду обуви в названии; нового вида — в «Причине остановки»."
        ),
    },
    "aloparca": {
        "label": "Aloparça",
        "product": "https://aloparca.com/product/bosch-0242236596-atesleme-bujisi-…",
        "category": "https://aloparca.com/sitemaps/products-1.xml?brand=bosch&q=fren-balatasi",
        "site": "17 файлов карты сайта по 20 000 карточек (~340 тыс.) — только с небольшим «Макс. товаров»",
        "note": (
            "Автозапчасти. Без прокси, не чаще запроса в 2,5 с (100 карточек ≈ 5 минут). «Раздел» — файл "
            "карты сайта products-1…17.xml; выборку сужают ?brand=<бренд> и ?q=<слова из адреса карточки>. "
            "Весь каталог не обходить: объём задаёт «Макс. товаров». При проверке Cloudflare задача "
            "останавливается с понятной причиной."
        ),
    },
    "myvitamins": {
        "label": "Myvitamins",
        "product": "https://www.myvitamins.com/p/myvitamins-collagen-capsules/11338775/",
        "category": "https://www.myvitamins.com/c/product-a-z/",
        "site": "раздел «все товары A–Z» (~110 товаров, 4 страницы по 28; ~200 карточек — каждая фасовка отдельно)",
        "note": (
            "БАДы из Великобритании, цены в фунтах (GBP). Без прокси, не чаще запроса в 2,5 с. Каждая фасовка "
            "и вкус — отдельная карточка; ссылка с ?variation=<номер> загружает одну фасовку. Наборы (Bundle), "
            "подписки и цифровые гиды не загружаются — их число в «Причине остановки»."
        ),
    },
    "ikea": {
        "label": "IKEA",
        "product": "https://www.ikea.com.tr/urun/<название>-80541594",
        "category": "https://www.ikea.com.tr/kategori/kanepeler",
        "site": "разделы меню «Ürünler» (~22)",
    },
    "ummaland": {
        "label": "UmmaLand",
        "product": "https://umma-land.com/product/bolshaya-kniga-ramadana",
        "category": "https://umma-land.com/product-category/books",
        "site": "все категории магазина",
    },
    "instagram": {
        "label": "Instagram",
        "product": "https://www.instagram.com/p/<код поста>/",
        "category": "—",
        "site": "весь профиль: «Задачи Instagram» → username и «Максимум постов» (например, 5000)",
        "note": "Нужен вход: cookie sessionid в настройках парсера Instagram.",
    },
}

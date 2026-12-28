"""Парсер Myvitamins (myvitamins.com) — британский магазин БАДов, цены в фунтах (GBP).

Сайт на платформе THG (Astro). Список раздела — ``/c/<раздел>/`` и ``?pageNumber=N`` по 28
товаров; строки списка лежат в ``<script type="application/ld+json">`` (``ItemList``: номер
товара, адрес, цена), число товаров и размер страницы — в ``<view-more-pagination>``.
Полный каталог — ``/c/product-a-z/`` (~110 товаров, 4 страницы).

Карточка ``/p/<…>/<номер товара>/``: предложения — во встроенном блоке
``const masterData = {…}``. ``variants`` — все фасовки и вкусы (номер, название с фасовкой,
штрихкод, цена, зачёркнутая цена ``rrp``, наличие, выбранные опции «Amount» / «Flavour»);
``activeVariant`` — фасовка, открытая сейчас, со своими фото. Тексты — раскрывающиеся блоки
страницы (``<accordion-item>``: Description, Key Benefits, Suggested Use, Nutritional
Information, Ingredients, Product Details) — то, что видит покупатель; в ``masterData`` части
этих текстов нет. Тексты и фото у фасовок разные (желатиновая и веганская капсула, вкусы),
поэтому каждая фасовка открывается своим адресом ``?variation=<номер>``.

У БАДов нет вариантов: каждая фасовка и вкус — отдельная карточка
(``external_id = myvitamins-<номер фасовки>``). Название — «бренд, товар, вкус, фасовка»:
бренд в начале и фасовка в конце, как у остальных БАДов каталога, — так их разбирает
обработка БАДов. Наборы («Bundle»), «собери свой набор»,
подписки и товары без выбора фасовки (цифровые гиды) не загружаются — это пропуск, не ошибка.

Текст магазина (описание, польза, применение, состав) на витрину не попадает (решение
владельца 29.12.2026: «тексты свои, фото магазина»): он лежит только в
``attributes["source_tabs"]``, которые читает обработка БАДов и не отдаёт публичный API.
Описание карточки до обработки — короткий текст из фактов: название, вариант (вкус), фасовка,
вещества и количество на порцию из таблицы.

Вежливый режим: один поток, не чаще запроса в 2,5 с, честное имя робота, без прокси.
403 или проверка Cloudflare — остановка без повторов; 429/503 — ожидание.
robots.txt закрывает ``search=``, ``sortBy=``, ``facetFilters=``, корзину и оформление —
эти адреса парсер не запрашивает.

Решение владельца 28.12.2026 и условия сайта — reports/myvitamins-parser-2026-12-28.md.
"""

import html as html_lib
import json
import re
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from apps.http_errors import SourceRateLimitedError, raise_for_blocked_status

from ..base.listing_snapshot import listing_fingerprint
from ..base.offers import (
    MalformedOfferResponse,
    OfferCheckContext,
    OfferCheckResult,
    OfferNotFound,
    result_from_scraped_product,
    translate_offer_check_errors,
)
from ..base.scraper import (
    BaseScraper,
    CategoryPageNotFoundError,
    ScrapedProduct,
    ScraperAccessBlockedError,
)
from ..base.utils import clean_text


class MyvitaminsFormatError(RuntimeError):
    """В ответе нет ожидаемого блока — сайт сменил вёрстку, а не «товара нет»."""


SOURCE_CURRENCY = "GBP"
SOURCE_COUNTRY = "GB"
SUPPLEMENTS_ROOT = "supplements"

_LD_JSON_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
_PAGINATION_RE = re.compile(r"<view-more-pagination\b[^>]*>", re.IGNORECASE)
_MASTER_DATA_MARKER = "const masterData = "
_ACCORDION_RE = re.compile(
    r'<div class="content[^"]*"[^>]*\bid="(\w+)"[^>]*>(.*?)</accordion-item>', re.IGNORECASE | re.DOTALL
)
_BLOCK_END_RE = re.compile(r"</(?:p|li|tr|h[1-6]|div|ul|ol|table)>|<br\s*/?>", re.IGNORECASE)
_CELL_END_RE = re.compile(r"</t[dh]>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_BUNDLE_RE = re.compile(r"\bbundles?\b", re.IGNORECASE)
_SUBSCRIPTION_RE = re.compile(r"\bsubscriptions?\b", re.IGNORECASE)

_AMOUNT_SPLIT_RE = re.compile(r"\s*(?:,|/|\s-\s)\s*")
_SERVINGS_RE = re.compile(r"^\d+(?:[.,]\d+)?\s*servings?$", re.IGNORECASE)

SKIP_BUNDLE = "набор"
SKIP_BUILD_YOUR_OWN = "собери свой набор"
SKIP_SUBSCRIPTION = "подписка"
SKIP_NO_PACK = "без выбора фасовки (набор или цифровой товар)"


def html_to_text(value: str) -> str:
    """Фрагмент вёрстки → строки текста; ячейки строки таблицы — через « — »."""
    text = _CELL_END_RE.sub("\t", re.sub(r"\s+", " ", str(value or "")))
    text = _BLOCK_END_RE.sub("\n", text)
    text = html_lib.unescape(_TAG_RE.sub(" ", text)).replace("\xa0", " ")
    lines = []
    for line in text.split("\n"):
        cells = [re.sub(r" +", " ", cell).strip() for cell in line.split("\t")]
        cells = [cell for cell in cells if cell]
        if cells:
            lines.append(" — ".join(cells))
    return "\n".join(lines)


def main_pack(amount: str) -> str:
    """Фасовка для названия: «90G - 20servings» → «90G», «61 servings / 245Capsules» → «245Capsules».

    Магазин пишет в опции «Amount» и вес или число штук, и число порций; в названии остаётся
    вес или число штук (порции — только если другого нет). Полная строка — в ``attributes["pack"]``.
    """
    parts = [part for part in _AMOUNT_SPLIT_RE.split(clean_text(amount)) if part]
    return next((part for part in parts if not _SERVINGS_RE.match(part)), parts[0] if parts else "")


_AMOUNT_RE = re.compile(
    r"^<?\s*\d[\d.,]*\s*(?:mg|mcg|µg|μg|ug|g|kg|iu|ml|kcal|kj|billion(?:\s*cfu)?|cfu)\b", re.IGNORECASE
)


_TABLE_HEADER_RE = re.compile(r"serving|per 100|reference intake|typical values|nrv", re.IGNORECASE)
_MACRO_ROW_RE = re.compile(
    r"^(?:energy|(?:total )?fat|of which\b.*|carbohydrates?|fibre|fiber|protein|salt|sugars?)$", re.IGNORECASE
)


def nutrition_facts(table_text: str) -> Tuple[str, List[Dict[str, str]]]:
    """Таблица «на порцию» (строки с ячейками через « — ») → (порция, [{name, amount}]).

    Колонка порции определяется по строке заголовков: «Per Daily Serving — 1 Capsule — %RI»,
    «Typical Values — 1 Sachet (4.6g) — %RI», «0g — Per 100g — Per Serving» (тут порция — третья
    колонка, а не «на 100 г»). Нет заголовков или есть только «на 100 г» — фактов нет: чужую
    колонку за порцию не выдаём. Берутся строки «вещество — количество с единицей»; если есть
    вещества, строки пищевой ценности (энергия, жиры, белки, соль) не перечисляются.
    """
    column = None
    serving = ""
    rows: List[Dict[str, str]] = []
    for line in str(table_text or "").split("\n"):
        cells = [cell.strip() for cell in line.split(" — ")]
        if len(cells) < 2:
            continue
        if column is None:
            if not _TABLE_HEADER_RE.search(line) or _AMOUNT_RE.match(cells[1]):
                continue
            named = [i for i, cell in enumerate(cells) if i and "serving" in cell.lower() and "100" not in cell]
            if named:
                column = named[0]
            elif not re.search(r"100|%", cells[1]):
                column = 1
            else:
                return "", []
            header = cells[column]
            serving = "" if header.lower().startswith("per ") else header
            continue
        if len(cells) > column and cells[0] and _AMOUNT_RE.match(cells[column]):
            if not any(row["name"] == cells[0] for row in rows):
                rows.append({"name": cells[0], "amount": cells[column]})
    actives = [row for row in rows if not _MACRO_ROW_RE.match(row["name"])]
    return serving, actives or rows


def facts_description(name: str, flavour: str, amount: str, serving: str, nutrition: List[Dict[str, str]]) -> str:
    """Описание карточки до обработки: только факты, без фраз магазина."""
    lines = [f"{name} — пищевая добавка."]
    if flavour:
        lines.append(f"Вариант: {flavour}.")
    if amount:
        # «90Capsules» → «90 Capsules»
        spaced = re.sub(r"(?<=\d)(?=[A-Za-z])", " ", amount)
        lines.append(f"Фасовка: {spaced}.")
    if nutrition:
        portion = f" ({serving})" if serving else ""
        # «<0.1g» → «менее 0.1g»: знак «<» в описании страница приняла бы за начало тега.
        facts = "; ".join(f"{row['name']} — {row['amount'].replace('<', 'менее ').replace('  ', ' ')}" for row in nutrition)
        lines.append(f"В порции{portion}: {facts}.")
    return "\n".join(lines)


def skip_reason(master: Dict[str, Any], slug: str) -> str:
    """Почему товар не загружается (решение владельца: наборы, подписки, «собери свой набор»)."""
    title = f"{master.get('pageTitle') or ''} {slug.replace('-', ' ')}"
    if master.get("isAdvancedBYOB"):
        return SKIP_BUILD_YOUR_OWN
    if _BUNDLE_RE.search(title):
        return SKIP_BUNDLE
    if _SUBSCRIPTION_RE.search(title):
        return SKIP_SUBSCRIPTION
    options = master.get("options") if isinstance(master.get("options"), list) else []
    if not any(isinstance(option, dict) and option.get("key") == "Amount" for option in options):
        # У каждого БАДа магазина есть выбор фасовки («Amount»), даже если она одна.
        # Без него — набор без слова «Bundle» или цифровой гид (штрихкод «PRERELEASE»).
        return SKIP_NO_PACK
    return ""


class MyvitaminsParser(BaseScraper):
    """Парсер myvitamins.com: список раздела → карточка → страница каждой фасовки."""

    SUPPORTS_PAGE_CHUNKING = True
    REPORTS_PAGES_PROCESSED = True
    REPORTS_NEXT_START_PAGE = True
    SUPPORTS_LISTING_GUARD = True
    # Меняется при смене состава отпечатка строки — все карточки откроются заново.
    LISTING_FINGERPRINT_VERSION = 1

    DEFAULT_ASSUMED_STOCK_QUANTITY = 1000
    ALL_PRODUCTS_PATH = "/c/product-a-z/"
    PRODUCT_PATH_RE = re.compile(r"^/p/(?:[^/?#]+/)*?(\d+)/?$", re.IGNORECASE)
    CATEGORY_PATH_RE = re.compile(r"^/c/[^?#]+$", re.IGNORECASE)
    IMAGE_HOST = "static.thcdn.com"
    # Столько карточек подряд без блока данных — вёрстка сменилась, обход останавливается.
    MAX_FORMAT_ERRORS_IN_ROW = 5

    # Честное имя робота: сайт отвечает ему 200 и с сервера прода (проверено 28.12.2026).
    BOT_USER_AGENT = "MudarobaBot/1.0 (+https://mudaroba.com)"
    MIN_REQUEST_INTERVAL = 2.5
    RATE_LIMIT_STATUSES = frozenset({429, 503})
    RATE_LIMIT_WAITS = (60, 180)
    # Страница проверки Cloudflare вместо товара: её не обходим, а останавливаемся.
    CHALLENGE_MARKERS = ("challenge-platform", "cf-chl-", "Just a moment...")
    _request_lock = threading.Lock()
    _last_request_at = 0.0  # общий для процесса

    def __init__(self, base_url: str = "https://www.myvitamins.com", **kwargs):
        super().__init__(base_url=base_url, delay_range=(2.5, 4), **kwargs)
        self.user_agent = self.BOT_USER_AGENT
        self.default_headers = {
            "User-Agent": self.BOT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        }
        # Заголовки «браузера» базового клиента заменяются целиком.
        self.client.headers.clear()
        self.client.headers.update(self.default_headers)
        self.item_errors = 0
        self.stop_reason = ""
        self.next_start_page = 1
        self.skipped: Dict[str, int] = {}

    def get_name(self) -> str:
        return "myvitamins"

    def get_supported_domains(self) -> List[str]:
        return ["myvitamins.com", "www.myvitamins.com"]

    # --- ссылки --------------------------------------------------------------

    @staticmethod
    def _is_own_host(url: str) -> bool:
        host = urlparse(url).netloc.lower()
        return not host or host in ("myvitamins.com", "www.myvitamins.com")

    @classmethod
    def is_product_url(cls, url: str) -> bool:
        return cls._is_own_host(url) and bool(cls.PRODUCT_PATH_RE.match(urlparse(url).path or ""))

    @classmethod
    def is_category_url(cls, url: str) -> bool:
        return cls._is_own_host(url) and bool(cls.CATEGORY_PATH_RE.match(urlparse(url).path or ""))

    @classmethod
    def supports_page_chunking_for_url(cls, url: str) -> bool:
        return cls.is_category_url(url)

    @classmethod
    def _group_id(cls, url: str) -> str:
        match = cls.PRODUCT_PATH_RE.match(urlparse(url).path or "")
        return match.group(1) if match else ""

    @staticmethod
    def _variation(url: str) -> str:
        return re.sub(r"\D", "", (parse_qs(urlparse(url).query).get("variation") or [""])[0])

    def _card_url(self, url: str, variation: str = "") -> str:
        """Адрес карточки на сайте магазина: без параметров, с ``?variation=`` для фасовки."""
        path = urlparse(urljoin(self.base_url + "/", url)).path
        if not path.endswith("/"):
            path += "/"
        return f"{self.base_url}{path}" + (f"?variation={variation}" if variation else "")

    # --- запросы -------------------------------------------------------------

    def _throttle(self) -> None:
        """Не чаще запроса в MIN_REQUEST_INTERVAL (или «Минимальной задержки» настроек, если она больше)."""
        interval = max(self.MIN_REQUEST_INTERVAL, float(self.delay_range[0] or 0))
        with self._request_lock:
            wait = MyvitaminsParser._last_request_at + interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            MyvitaminsParser._last_request_at = time.monotonic()

    def _make_request(self, url: str, patient: bool = True, **kwargs) -> Optional[str]:
        """Страница сайта; None — 404/410 (карточку или раздел сняли).

        403 и страница проверки Cloudflare — ``ScraperAccessBlockedError`` сразу, без
        повторов. 429/503 — два ожидания, затем ``SourceRateLimitedError``;
        ``patient=False`` (проверка при открытии карточки) — без ожиданий.
        """
        if not url.startswith(("http://", "https://")):
            url = urljoin(self.base_url + "/", url)
        network_errors = 0
        rate_limited = 0
        while True:
            self._throttle()
            self.logger.info("Запрос к %s", url)
            try:
                response = self.client.get(url, **kwargs)
            except httpx.TransportError:
                network_errors += 1
                if not patient or network_errors > self.max_retries:
                    raise
                time.sleep(2 ** network_errors)
                continue
            challenged = response.headers.get("cf-mitigated", "").lower() == "challenge" or (
                response.status_code in (403, 503) and any(m in response.text for m in self.CHALLENGE_MARKERS)
            )
            if challenged:
                raise ScraperAccessBlockedError(
                    f"Myvitamins показал проверку Cloudflare (HTTP {response.status_code}) — обход остановлен, "
                    "защиту не обходим. Повторите позже.",
                    source="Myvitamins", status_code=response.status_code, url=url,
                )
            raise_for_blocked_status(
                status_code=response.status_code, url=str(response.url or url), source="Myvitamins",
            )
            if response.status_code in self.RATE_LIMIT_STATUSES:
                if not patient or rate_limited >= len(self.RATE_LIMIT_WAITS):
                    raise SourceRateLimitedError(
                        source="Myvitamins", status_code=response.status_code, url=url, attempts=rate_limited + 1,
                    )
                wait = self.RATE_LIMIT_WAITS[rate_limited]
                rate_limited += 1
                self.logger.warning("Myvitamins: HTTP %s на %s — жду %s с", response.status_code, url, wait)
                time.sleep(wait)
                continue
            if response.status_code in (404, 410):
                return None
            response.raise_for_status()
            self.last_response_url = str(response.url or url)
            return response.text

    # --- список раздела ------------------------------------------------------

    def parse_categories(self) -> List[Dict[str, Any]]:
        """Режим «Весь сайт»: один раздел «все товары A–Z» — он содержит весь каталог."""
        return self._site_categories([
            {
                "name": "Все товары (A–Z)",
                "url": f"{self.base_url}{self.ALL_PRODUCTS_PATH}",
                "external_id": "product-a-z",
            }
        ])

    def _listing_page_url(self, category_url: str, page: int) -> str:
        path = urlparse(urljoin(self.base_url + "/", category_url)).path
        if not self.CATEGORY_PATH_RE.match(path):
            raise CategoryPageNotFoundError(
                f"Myvitamins: это не ссылка раздела (нужна …/c/<раздел>/): {category_url}"
            )
        if not path.endswith("/"):
            path += "/"
        return f"{self.base_url}{path}" + (f"?pageNumber={page}" if page > 1 else "")

    @staticmethod
    def _listing_rows(page_html: str, url: str) -> Tuple[List[Dict[str, str]], Optional[int], Optional[int]]:
        """Строки списка (номер товара, адрес, цена) и «всего товаров» / «на странице».

        Страница за концом списка приходит без ``ItemList``, но с блоком пагинации — это
        конец раздела. Нет ни списка, ни блока пагинации — вёрстка сменилась.
        """
        rows: List[Dict[str, str]] = []
        found_list = False
        for raw in _LD_JSON_RE.findall(page_html):
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
            for node in nodes if isinstance(nodes, list) else []:
                if not isinstance(node, dict) or node.get("@type") != "ItemList":
                    continue
                found_list = True
                for item in node.get("itemListElement") or []:
                    if not isinstance(item, dict):
                        continue
                    offers = item.get("offers") if isinstance(item.get("offers"), dict) else {}
                    sku = re.sub(r"\D", "", str(item.get("sku") or ""))
                    link = str(item.get("url") or "")
                    if sku and link:
                        rows.append({"sku": sku, "url": link, "price": str(offers.get("price") or "")})
        total = limit = None
        pagination = _PAGINATION_RE.search(page_html)
        if pagination:
            numbers = dict(re.findall(r'data-(total|limit)="(\d+)"', pagination.group(0)))
            total = int(numbers["total"]) if "total" in numbers else None
            limit = int(numbers["limit"]) if "limit" in numbers else None
        if not found_list and not pagination:
            raise MyvitaminsFormatError(f"нет списка товаров (ItemList) и блока пагинации: {url}")
        return rows, total, limit

    def _fingerprint(self, row: Dict[str, str]) -> str:
        return listing_fingerprint({"v": self.LISTING_FINGERPRINT_VERSION, "price": row["price"]})

    def _skip_summary(self) -> str:
        if not self.skipped:
            return ""
        parts = ", ".join(f"{reason} — {count}" for reason, count in sorted(self.skipped.items()))
        return f"Не загружаются (решение владельца): {parts}."

    def parse_product_list(
        self,
        category_url: str,
        max_pages: int = 10,
        start_page: int = 1,
    ) -> Iterator[ScrapedProduct]:
        """Товары раздела страница за страницей; каждая фасовка — отдельная карточка.

        Карточка открывается, если товара нет в базе или цена в строке списка другая
        (``ListingGuard``). Снятая карточка (404/410), набор и подписка пропускаются.
        """
        self.has_more_pages = True
        self.pages_processed = 0
        self.item_errors = 0
        self.skipped = {}
        self.stop_reason = ""
        page = max(1, start_page)
        self.next_start_page = page
        guard = getattr(self, "listing_guard", None)
        yielded = 0
        format_errors_in_row = 0
        try:
            for _ in range(max(1, max_pages)):
                url = self._listing_page_url(category_url, page)
                page_html = self._make_request(url)
                if page_html is None:
                    if page == 1:
                        raise CategoryPageNotFoundError(f"Myvitamins: раздела нет (404): {category_url}")
                    self.has_more_pages = False
                    self.stop_reason = "Раздел пройден до конца."
                    return
                rows, total, limit = self._listing_rows(page_html, url)
                if not rows:
                    if page == 1 and total != 0:
                        raise MyvitaminsFormatError(f"первая страница раздела без товаров: {url}")
                    self.has_more_pages = False
                    self.stop_reason = "Раздел пройден до конца." if page > 1 else "В разделе нет товаров."
                    return
                self.next_start_page = page
                if guard:
                    guard.prefetch([row["sku"] for row in rows])
                for row in rows:
                    if self.max_products is not None and yielded >= self.max_products:
                        self.has_more_pages = False
                        self.stop_reason = "Достигнут лимит товаров."
                        return
                    fingerprint = self._fingerprint(row) if row["price"] else ""
                    if guard and fingerprint and not guard.should_open(row["sku"], fingerprint):
                        continue
                    try:
                        products = self._card_products(row["url"])
                    except MyvitaminsFormatError as exc:
                        self.item_errors += 1
                        format_errors_in_row += 1
                        self.logger.warning("Myvitamins: карточка не разобрана: %s", exc)
                        if format_errors_in_row >= self.MAX_FORMAT_ERRORS_IN_ROW:
                            raise
                        continue
                    format_errors_in_row = 0
                    products = [product for product in products if self.validate_product(product)]
                    for index, product in enumerate(products):
                        if self.max_products is not None and yielded >= self.max_products:
                            # Товар загружен не весь: отпечаток строки не запоминается.
                            self.has_more_pages = False
                            self.stop_reason = "Достигнут лимит товаров."
                            return
                        if guard and fingerprint and index == len(products) - 1:
                            guard.attach(product, row["sku"], fingerprint)
                        yield product
                        yielded += 1
                self.pages_processed += 1
                page += 1
                self.next_start_page = page
                if total is not None and limit and (page - 1) * limit >= total:
                    self.has_more_pages = False
                    self.stop_reason = "Раздел пройден до конца."
                    return
                if not _PAGINATION_RE.search(page_html):
                    # Короткий раздел без блока «показать ещё» — одна страница.
                    self.has_more_pages = False
                    self.stop_reason = "Раздел пройден до конца."
                    return
        finally:
            self.stop_reason = f"{self.stop_reason} {self._skip_summary()}".strip()

    # --- карточка ------------------------------------------------------------

    @staticmethod
    def _master_data(page: str, url: str) -> Dict[str, Any]:
        start = page.find(_MASTER_DATA_MARKER)
        if start < 0:
            raise MyvitaminsFormatError(f"нет блока данных masterData: {url}")
        try:
            data, _ = json.JSONDecoder().raw_decode(page, start + len(_MASTER_DATA_MARKER))
        except ValueError as exc:
            raise MyvitaminsFormatError(f"блок masterData не читается: {url}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("variants"), list) or not data["variants"]:
            raise MyvitaminsFormatError(f"в masterData нет списка фасовок (variants): {url}")
        return data

    def parse_product_detail(self, product_url: str):
        """Карточка по ссылке: все фасовки товара, а со ссылкой ``?variation=`` — одна."""
        if not self.is_product_url(product_url):
            return None
        self.skipped = {}
        products = self._card_products(product_url, only=self._variation(product_url))
        self.stop_reason = self._skip_summary()
        return products or None

    def _card_products(self, product_url: str, only: str = "") -> List[ScrapedProduct]:
        """Фасовки одной карточки. Запросов — по числу фасовок: тексты и фото у каждой свои."""
        url = self._card_url(product_url, only)
        page = self._make_request(url)
        if page is None:
            return []
        master = self._master_data(page, url)
        parts = urlparse(url).path.strip("/").split("/")
        slug = parts[-2] if len(parts) >= 3 else ""
        reason = skip_reason(master, slug)
        if reason:
            self.skipped[reason] = self.skipped.get(reason, 0) + 1
            self.logger.info("Myvitamins: пропуск (%s): %s", reason, url)
            return []
        active = master.get("activeVariant") if isinstance(master.get("activeVariant"), dict) else {}
        active_page = page
        products: List[ScrapedProduct] = []
        for row in master["variants"]:
            if not isinstance(row, dict):
                continue
            sku = str(row.get("sku") or "")
            if not sku or (only and sku != only):
                continue
            detail, detail_page = active, active_page
            if str(active.get("sku") or "") != sku:
                variant_url = self._card_url(url, sku)
                variant_page = self._make_request(variant_url)
                if variant_page is None:
                    continue
                detail, detail_page = self._master_data(variant_page, variant_url).get("activeVariant"), variant_page
                if not isinstance(detail, dict) or str(detail.get("sku") or "") != sku:
                    raise MyvitaminsFormatError(f"страница фасовки показывает другую фасовку: {variant_url}")
            variant_url = self._card_url(url, sku)
            products.append(
                self._build_product(master, row, detail, self._sections(detail_page, variant_url), variant_url)
            )
        return products

    @staticmethod
    def _amount(value: Any) -> Optional[float]:
        """Цена THG: ``{"currency": "GBP", "amount": "8.0"}`` → 8.0; 0 — цена не опубликована."""
        if not isinstance(value, dict):
            return None
        try:
            amount = float(str(value.get("amount") or "").replace(",", "."))
        except ValueError:
            return None
        return round(amount, 2) if amount > 0 else None

    def _offer_fields(self, row: Dict[str, Any], url: str) -> Tuple[Optional[float], Optional[float], bool]:
        """Цена, зачёркнутая цена и наличие фасовки из строки ``variants``."""
        prices = row.get("price") if isinstance(row.get("price"), dict) else {}
        current = prices.get("price") if isinstance(prices.get("price"), dict) else None
        if current is None or not isinstance(row.get("inStock"), bool):
            raise MyvitaminsFormatError(f"у фасовки {row.get('sku')} нет цены или отметки наличия: {url}")
        currency = str(current.get("currency") or "").upper()
        if currency != SOURCE_CURRENCY:
            # Сайт показал цены другой страны: записать их как фунты нельзя.
            raise MyvitaminsFormatError(f"цена в валюте «{currency}», ожидаются фунты (GBP): {url}")
        price = self._amount(current)
        rrp = self._amount(prices.get("rrp"))
        old_price = rrp if price is not None and rrp is not None and rrp > price else None
        return price, old_price, row["inStock"]

    @staticmethod
    def _sections(page: str, url: str) -> Dict[str, str]:
        """Раскрывающиеся блоки карточки: ключ блока (``keybenefits``, ``ingredients``…) → текст.

        Блоки повторяются в вёрстке дважды (телефон и компьютер) — берётся первый.
        """
        sections: Dict[str, str] = {}
        for key, body in _ACCORDION_RE.findall(page):
            key = key.lower()
            if key not in sections:
                text = html_to_text(body)
                if text:
                    sections[key] = text
        if not sections:
            raise MyvitaminsFormatError(f"нет блоков описания карточки (accordion-item): {url}")
        return sections

    def _build_product(
        self, master: Dict[str, Any], row: Dict[str, Any], detail: Dict[str, Any], texts: Dict[str, str], url: str,
    ) -> ScrapedProduct:
        sku = str(row["sku"])
        price, old_price, is_available = self._offer_fields(row, url)
        options = {
            str(choice.get("optionKey")): clean_text(str(choice.get("title") or choice.get("key") or ""))
            for choice in row.get("choices") or []
            if isinstance(choice, dict) and choice.get("optionKey")
        }
        title = clean_text(str(master.get("pageTitle") or ""))
        if not title:
            raise MyvitaminsFormatError(f"у товара нет названия (pageTitle): {url}")
        brand = clean_text(str(master.get("brand") or ""))
        # «Myvitamins Multivitamin Gummies Strawberry 60gummies»: бренд, товар, вкус, фасовка в конце.
        # Магазин бренд в названии обычно не пишет («Collagen Capsules»), но у части товаров он уже есть.
        lead = "" if title.lower().startswith(brand.lower()) else brand
        parts = (lead, title, options.get("Flavour", ""), main_pack(options.get("Amount", "")))
        name = " ".join(part for part in parts if part)

        ingredients = texts.get("ingredients", "")
        usage = texts.get("suggesteduse") or texts.get("directions") or ""
        details = texts.get("productdetails", "")
        info_parts = [
            texts.get("synopsis", ""),
            f"Suggested Use:\n{usage}" if usage else "",
            f"Nutritional Information:\n{texts['nutritionalinfo']}" if texts.get("nutritionalinfo") else "",
            f"Product Details:\n{details}" if details else "",
        ]
        benefits = "\n".join(part for part in (texts.get("keybenefits", ""), texts.get("whychoose", "")) if part)
        tabs = {
            "product_info": ("Product information", "\n\n".join(part for part in info_parts if part)),
            "supplement_indications": ("Key Benefits", benefits),
            "ingredients": ("Ingredients", ingredients),
        }
        source_tabs = {
            key: {"title": title, "url": url, "text": text} for key, (title, text) in tabs.items() if text
        }
        range_match = re.search(r"Range:\s*(.+)", details)

        product_images = detail.get("product") if isinstance(detail.get("product"), dict) else {}
        images: List[str] = []
        # Свои фото фасовки; нет — общие фото товара. Блок «с этим покупают» сюда не попадает.
        for gallery in (detail.get("images"), product_images.get("images"), master.get("defaultImages")):
            for image in gallery or []:
                image_url = str(image.get("original") or "") if isinstance(image, dict) else ""
                if urlparse(image_url).netloc == self.IMAGE_HOST and image_url not in images:
                    images.append(image_url)
            if images:
                break

        barcode = re.sub(r"\D", "", str(row.get("barcode") or ""))
        barcode = barcode if len(barcode) in (8, 12, 13, 14) else ""
        serving, nutrition = nutrition_facts(texts.get("nutritionalinfo", ""))
        description = facts_description(
            " ".join(part for part in (lead, title) if part), options.get("Flavour", ""), options.get("Amount", ""),
            serving, nutrition,
        )
        return ScrapedProduct(
            name=name[:255],
            description=description,
            price=price,
            old_price=old_price,
            currency=SOURCE_CURRENCY,
            url=url,
            images=images,
            category=SUPPLEMENTS_ROOT,
            brand=brand,
            external_id=f"myvitamins-{sku}",
            sku=sku,
            barcode=barcode,
            is_available=is_available,
            stock_quantity=self.DEFAULT_ASSUMED_STOCK_QUANTITY if is_available else 0,
            attributes={
                "source_tabs": source_tabs,
                # Как у ilacfiyati: поиск по штрихкоду читает его из атрибутов товара.
                "barcode": barcode,
                "myvitamins_group_id": str(master.get("masterSku") or self._group_id(url)),
                "myvitamins_group_title": title,
                "myvitamins_variant_title": clean_text(str(row.get("title") or "")),
                "options": options,
                "serving": serving,
                "nutrition_per_serving": nutrition,
                # Товар не из Турции: обработка БАДов не пишет в SEO «из Турции» (решение владельца).
                "origin_country_code": SOURCE_COUNTRY,
                "pack": options.get("Amount", ""),
                "flavour": options.get("Flavour", ""),
                "range": clean_text(range_match.group(1)) if range_match else "",
            },
            source=self.get_name(),
        )

    # --- проверка цены и наличия ---------------------------------------------

    @translate_offer_check_errors
    def check_offer(self, offer: OfferCheckContext) -> OfferCheckResult:
        """Один запрос страницы сохранённой фасовки: цена и «есть/нет».

        404/410 или фасовки больше нет в списке — «не найден». Нет блока данных — сбой
        формата; таймаут, 403 и проверка Cloudflare — «источник недоступен», не «нет в наличии».
        """
        if not self.is_product_url(offer.canonical_url):
            raise OfferNotFound(offer.canonical_url)
        sku = (
            self._variation(offer.canonical_url)
            or re.sub(r"\D", "", offer.external_sku or "")
            or re.sub(r"\D", "", (offer.external_product_id or "").rpartition("-")[2])
        )
        if not sku:
            raise OfferNotFound(offer.canonical_url)
        url = self._card_url(offer.canonical_url, sku)
        page = self._make_request(url, patient=False)
        if page is None:
            raise OfferNotFound(offer.canonical_url)
        try:
            master = self._master_data(page, url)
            row = next(
                (r for r in master["variants"] if isinstance(r, dict) and str(r.get("sku") or "") == sku), None,
            )
            if row is None:
                raise OfferNotFound(offer.canonical_url)
            price, old_price, is_available = self._offer_fields(row, url)
        except MyvitaminsFormatError as exc:
            raise MalformedOfferResponse(str(exc)) from exc
        product = ScrapedProduct(
            name=clean_text(str(row.get("title") or "")),
            price=price,
            old_price=old_price,
            currency=SOURCE_CURRENCY,
            url=url,
            external_id=f"myvitamins-{sku}",
            sku=sku,
            is_available=is_available,
            source=self.get_name(),
        )
        return result_from_scraped_product(
            OfferCheckContext(canonical_url=url, external_product_id=product.external_id), product,
        )

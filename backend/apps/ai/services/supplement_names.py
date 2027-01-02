"""Название товара и вкус карточки БАДа, у которой магазин отдал части названия отдельными полями.

Прогон всего каталога Myvitamins без записи (02.01.2027, 137 карточек): название переводил общий запрос карточки, где
модель видит и описание товара, — она дописывала в название сведения оттуда («Мака, экстракт 10:1», «Energy, 16
витаминов и минералов», «Омега-3 рыбий жир») или оставляла название без перевода, а код потом снимал форму и получал
обрывки («Липид-связывающие», «Суставы,,»). Здесь название переводится отдельным коротким запросом — модель видит
только само название, — и перевод сверяется с источником: сначала кодом (числа, сокращения, латиница), потом вторым
запросом («что добавлено, что пропущено, что записано русскими буквами»). Не прошло — один повтор с замечаниями; снова
не прошло — карточка идёт на модерацию с причиной, перевод в память не попадает.

Вкус: признаки и частые вкусы — словарём (``supplement_glossary``), остальное — запросом из одного слова.
"""

from __future__ import annotations

import json
import re
from typing import Any

from apps.ai.services import supplement_glossary
from apps.ai.services.medicine_title import CYRILLIC_RE

NAME_PROMPT = """
Ты переводишь названия товаров (БАДы, спортивное питание) с английского на русский для карточки интернет-магазина. На входе — JSON {"name": "..."}: название товара без бренда, вкуса и фасовки; кроме него, о товаре ничего не известно — не додумывай.
Правила:
- Переведи слова названия и только их. Ничего не добавляй: ни веществ, ни «экстракт», «комплекс», «моногидрат», ни дозировок, ни назначения, если этих слов нет в названии. Ничего не пропускай: каждое слово названия должно быть в переводе («Essential Omega-3» → «Омега-3 базовая», а не «Омега-3»).
- Слово формы (Capsules, Tablets, Softgels, Gummies, Powder, Liquid) в переводе пиши, только если без него название — не существительное: «Sleep Capsules» → «Капсулы для сна», «Joint Capsules» → «Капсулы для суставов», «Lipid Binder Capsules» → «Капсулы для связывания жиров», «High-Fibre Gummies» → «Жевательные конфеты с клетчаткой», «Active Women Tablets» → «Таблетки для активных женщин». Если название вещества понятно и без формы — форму не пиши: «Zinc Tablets» → «Цинк», «Collagen Capsules» → «Коллаген», «Vitamin D3 Softgels» → «Витамин D3», «Biotin Gummies» → «Биотин». Порошок и жидкость пиши всегда: «Electrolyte Powder» → «Электролитный порошок».
- Английское слово не записывай русскими буквами («Иммунити», «Эссеншл», «Хани» — нельзя): либо переведи, либо, если это придуманное торговое название (Creapure®, Thermopure, UTRelief, Testofen®, Bioperine®), оставь латиницей как есть, со знаком ® или ™. Обычные слова (Active, Alpha, Gentle, Daily, Essential, Energy, Concentration, Glow) — переведи.
- Сокращения и обозначения сохрани как в названии: BCAA, ZMA, CLA, KSM66, CEE, MSM, A-Z, B12, D3, K2, 4:1:1, 1000mg → «1000 мг»; «6 In 1» → «6 в 1»; скобки сохрани: «Retinol (Vitamin A)» → «Ретинол (витамин A)».
- С заглавной буквы — только первое слово и названия латиницей. Без кавычек и точки в конце.
Ответ — строго JSON: {"ru": "..."}
"""

CHECK_PROMPT = """
Ты проверяешь перевод названия товара (БАДы, спортивное питание) с английского на русский. На входе — JSON {"name": "английское название", "ru": "перевод"}.
Найди ошибки трёх видов:
- added — слова перевода, смысла которых нет в английском названии (добавленное вещество, «экстракт», «комплекс», дозировка, назначение);
- lost — слова английского названия, смысла которых нет в переводе. Слово формы (Capsules, Tablets, Softgels, Gummies) может быть опущено — это не ошибка;
- translit — английские слова, записанные русскими буквами вместо перевода («Иммунити», «Хани»). Торговое название латиницей, привычные русские названия веществ (ашваганда, куркумин, биотин, омега, креатин, коллаген, инозитол, ниацинамид) и сокращения — не ошибка.
- grammar — грамматическая ошибка в переводе: неверный падеж или согласование («конфеты с ашваганды» вместо «с ашвагандой»), бессмысленное сочетание («комплекс из 6 грибов в 1 капсулах» вместо «6 в 1»).
Другой порядок слов и синонимы — не ошибка. Если ошибок нет, списки пустые.
Ответ — строго JSON: {"added": [], "lost": [], "translit": [], "grammar": []}
"""

FLAVOUR_PROMPT = """
Ты переводишь название вкуса товара с английского на русский. На входе — JSON {"flavour": "..."}.
Ответ — существительное в именительном падеже со строчной буквы, без слов «вкус» и «со вкусом»: «Salted Caramel» → «солёная карамель», «Mixed Berry» → «ягодный микс», «Orange» → «апельсин» (не цвет). Название торговой марки или напитка, которое не переводится (Vimto, Cola), оставь латиницей как есть.
Ответ — строго JSON: {"ru": "..."}
"""


def _ask(llm, system_prompt: str, payload: dict) -> tuple[dict, dict[str, Any]]:
    result = llm.generate_content(
        system_prompt=system_prompt, user_prompt=json.dumps(payload, ensure_ascii=False), max_tokens=300, temperature=0.0,
    )
    content = result.get("content") if isinstance(result.get("content"), dict) else {}
    return content, result


def _compact(text: Any) -> str:
    return re.sub(r"[^a-z0-9а-яё]", "", str(text or "").lower())


def _clean(text: Any) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip(" .,«»\"")
    return text[:1].upper() + text[1:]


def name_problems(source: str, ru: str) -> list[str]:
    """Расхождения перевода названия с источником, которые видны без модели (пусто — расхождений нет)."""
    problems = []
    if not CYRILLIC_RE.search(ru):
        problems.append("название не переведено")
    compact = _compact(ru)
    # Числа и сокращения названия: «KSM66» — «KSM-66», «1000mg» — «1000 мг», «6 In 1» — «6 в 1».
    for token in re.findall(r"\d+(?:[.,:]\d+)*", source):
        if _compact(token) not in compact:
            problems.append(f"пропало число {token}")
    for token in re.findall(r"(?<![A-Za-z])[A-Z][A-Z0-9]+(?![a-z])", source):
        if _compact(token) not in compact:
            problems.append(f"пропало сокращение {token}")
    for token in re.findall(r"[A-Za-z][A-Za-z0-9-]*\s*[®™]", source):
        if _compact(token) not in compact:
            problems.append(f"пропало торговое название {token}")
    source_compact = _compact(source)
    for word in re.findall(r"[A-Za-z]{2,}", ru):
        if word.lower() not in source_compact:
            problems.append(f"слова {word} нет в названии магазина")
    if re.search(r"(?<![а-яё])вкус", ru, re.IGNORECASE):
        problems.append("в названии товара слово «вкус»")
    if re.search(r",\s*,|\s[а-яё]$", ru):
        problems.append("обрывок в названии")
    # «6 In 1», «3-in-1» — «6 в 1», а не «комплекс из 6 грибов в 1 капсулах».
    for first, second in re.findall(r"(?i)(\d+)[\s-]*in[\s-]*(\d+)", source):
        if not re.search(rf"(?<!\d){first}[\s-]*в[\s-]*{second}(?!\d)", ru):
            problems.append(f"«{first} в {second}» записано иначе")
    return problems


_FORM_WORD_RE = re.compile(r"(?i)^(?:capsules?|tablets?|tabs|softgels?|gumm(?:y|ies)|powder|liquid)$")
_CHECK_LABELS = (
    ("added", "добавлено"), ("lost", "пропущено"), ("translit", "записано русскими буквами"),
    ("grammar", "грамматическая ошибка"),
)


def check_problems(check: dict, ru: str) -> list[str]:
    """Замечания сверки без её ложных находок: опущенное слово формы — не пропуск, а «записано русскими буквами»
    может быть только слово перевода кириллицей («Essential», «BCAA» латиницей — не транслит)."""
    problems = []
    for key, label in _CHECK_LABELS:
        items = [str(item).strip() for item in check.get(key) or [] if str(item).strip()] if isinstance(check.get(key), list) else []
        if key == "lost":
            items = [item for item in items if not _FORM_WORD_RE.match(item)]
        if key == "translit":
            items = [item for item in items if CYRILLIC_RE.search(item) and item.lower() in ru.lower()]
        if items:
            problems.append(f"{label}: {', '.join(items)}")
    return problems


def translate_name(source: str, llm) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Название товара по-русски → (перевод, замечания, ответы модели для учёта расхода).

    Замечания пусты — перевод прошёл сверку кодом и вторым запросом; иначе это последняя попытка из двух.
    """
    calls: list[dict[str, Any]] = []
    ru, problems = "", []
    for _attempt in range(2):
        payload = {"name": source}
        if problems:
            payload["previous"] = {"ru": ru, "problems": problems}
        answer, call = _ask(
            llm, NAME_PROMPT + ("В previous — прошлый перевод и замечания к нему: исправь их.\n" if problems else ""),
            payload,
        )
        calls.append(call)
        ru = _clean(answer.get("ru"))
        if not ru:
            problems = ["модель не вернула перевод"]
            continue
        # Знак ® / ™ магазина у того же слова: «Creapure» → «Creapure®».
        for word, sign in re.findall(r"([A-Za-z][A-Za-z0-9-]*)\s*([®™])", source):
            ru = re.sub(rf"(?<![\w®™]){re.escape(word)}(?![\w®™])", f"{word}{sign}", ru, count=1, flags=re.IGNORECASE)
        if not re.search(r"[®™]", source):
            ru = re.sub(r"\s*[®™]", "", ru)  # знак, которого у магазина нет, модель дописала сама
        problems = name_problems(source, ru)
        if problems:
            continue
        check, call = _ask(llm, CHECK_PROMPT, {"name": source, "ru": ru})
        calls.append(call)
        problems = check_problems(check, ru)
        if not problems:
            return ru, [], calls
    return ru, problems, calls


def translate_flavour(source: str, llm) -> tuple[str, list[dict[str, Any]]]:
    """Вкус по-русски или '' (перевод не годится: латиница не из источника, число, слово «вкус»)."""
    answer, call = _ask(llm, FLAVOUR_PROMPT, {"flavour": source})
    ru = re.sub(r"\s+", " ", str(answer.get("ru") or "")).strip(" .,«»\"")
    if ru and CYRILLIC_RE.search(ru[:1]):
        ru = ru[:1].lower() + ru[1:]
    source_compact = _compact(source)
    bad = (
        not ru or re.search(r"\d", ru) or re.search(r"(?<![а-яё])вкус", ru, re.IGNORECASE)
        or any(word.lower() not in source_compact for word in re.findall(r"[A-Za-z]+", ru))
    )
    return ("" if bad else ru), [call]


def variant_text(variant: str, remembered, llm) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
    """Вариант карточки по-русски → (текст, {вкус: перевод} для памяти, ответы модели).

    Признаки («Sugar Free», «(Vegan)», «(Extra Strength)») и частые вкусы — словарём; вкус не из словаря — из
    памяти (``remembered(text) -> ru | None``) или запросом. Текст пуст — вариант не переведён.
    """
    signs, flavour = supplement_glossary.variant_parts(variant)
    calls: list[dict[str, Any]] = []
    flavour_ru, learned = "", {}
    if flavour:
        flavour_ru = remembered(flavour) or supplement_glossary.flavour_ru(flavour) or ""
        if not flavour_ru:
            flavour_ru, calls = translate_flavour(flavour, llm)
            learned = {flavour: flavour_ru} if flavour_ru else {}
        if not flavour_ru:
            return "", {}, calls
    return ", ".join(part for part in (flavour_ru, *signs) if part), learned, calls

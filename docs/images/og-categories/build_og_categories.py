"""Превью разделов каталога (og:image 1200×630) — сборка кодом, без платных сервисов.

Берёт главные разделы из открытого API сайта (только чтение), иллюстрацию карточки раздела
и рисует картинку в стиле og-default: фон, печать Mudaroba, название раздела (ru и en).
Пишет frontend/public/og/categories/<slug>-<ru|en>.jpg и список разделов
frontend/src/lib/categoryOgImages.js. Подробности — README.md рядом.

    python3 docs/images/og-categories/build_og_categories.py [--api https://mudaroba.com]
"""
import argparse
import html
import io
import json
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUT_DIR = ROOT / 'frontend' / 'public' / 'og' / 'categories'
LIST_JS = ROOT / 'frontend' / 'src' / 'lib' / 'categoryOgImages.js'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
UA = 'Mozilla/5.0 (compatible; MudarobaOgBuilder/1.0)'

TEXT = {
    'ru': {
        'label': 'Раздел каталога',
        'sub': 'из Турции с доставкой в Россию, СНГ и по всему миру',
        'days': 'дней доставки',
        'foot': 'Заявка без регистрации — менеджер проверит наличие и цену',
    },
    'en': {
        'label': 'Catalog section',
        'sub': 'from Turkey, delivered to Russia, the CIS and worldwide',
        'days': 'days delivery',
        'foot': 'No sign-up request — a manager checks stock and price',
    },
}


def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def title_size(title):
    # Длинные названия («Исламская одежда») — мельче, чтобы влезли в две строки
    return 76 if len(title) <= 11 else 64 if len(title) <= 16 else 56


def render(template, card_path, slug, lang, name, tmp):
    text = TEXT[lang]
    values = {
        'lang': lang,
        'root': ROOT.as_uri(),
        'image': card_path.as_uri(),
        'title_size': str(title_size(name)),
        'title': html.escape(name),
        'label': text['label'],
        'sub': text['sub'],
        'days': text['days'],
        'foot': text['foot'],
    }
    page = template
    for key, value in values.items():
        page = page.replace('{%s}' % key, value)
    html_path = tmp / f'{slug}-{lang}.html'
    png_path = tmp / f'{slug}-{lang}.png'
    html_path.write_text(page, encoding='utf-8')
    subprocess.run([
        CHROME, '--headless=new', '--hide-scrollbars', '--force-device-scale-factor=1',
        '--allow-file-access-from-files', '--window-size=1200,630',
        f'--screenshot={png_path}', html_path.as_uri(),
    ], check=True, capture_output=True)
    out = OUT_DIR / f'{slug}-{lang}.jpg'
    Image.open(png_path).convert('RGB').save(out, 'JPEG', quality=82, optimize=True, progressive=True)
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--api', default='https://mudaroba.com')
    args = parser.parse_args()

    data = json.loads(fetch(f'{args.api}/api/catalog/categories?top_level=true&page_size=200'))
    template = (HERE / 'template.html').read_text(encoding='utf-8')
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for old in OUT_DIR.glob('*.jpg'):
        old.unlink()

    slugs = []
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        for category in data['results']:
            slug = category['slug']
            card_url = category.get('card_media_url')
            if not card_url:
                print(f'{slug}: нет иллюстрации карточки — пропуск (останется og-default)')
                continue
            card_path = tmp / f'{slug}-card.png'
            Image.open(io.BytesIO(fetch(card_url))).convert('RGB').save(card_path)
            names = {t['locale']: t['name'] for t in category.get('translations') or []}
            for lang in ('ru', 'en'):
                name = names.get(lang) or category['name']
                out = render(template, card_path, slug, lang, name, tmp)
                print(f'{out.relative_to(ROOT)}  {name}  {out.stat().st_size // 1024} КБ')
            slugs.append(slug)

    slugs.sort()
    LIST_JS.write_text(
        '// Файл собран docs/images/og-categories/build_og_categories.py — не править руками.\n'
        '// Главные разделы, у которых есть превью /og/categories/<slug>-<ru|en>.jpg (1200×630).\n'
        f'export const CATEGORY_OG_SLUGS = {json.dumps(slugs, indent=2)}\n'.replace('"', "'"),
        encoding='utf-8',
    )
    print(f'{LIST_JS.relative_to(ROOT)}: {len(slugs)} разделов')


if __name__ == '__main__':
    main()

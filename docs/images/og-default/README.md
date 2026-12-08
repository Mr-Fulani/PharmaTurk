# Картинка-превью сайта (og:image по умолчанию)

`frontend/public/og-default.jpg` (ru) и `frontend/public/og-default-en.jpg` (en), 1200×630, JPEG ~120 КБ.
Сделаны кодом 09.11.2026 вместо прежней английской картинки «Global Export» с выдуманными
банками «MUDAROBA PHARMA». На картинке — только правдивые факты сайта: логотип, «Лекарства,
БАДы и товары из Турции», «с доставкой в Россию, СНГ и по всему миру», 25 000+ позиций,
800+ брендов (с 07.12.2026 — 30 000+ и 900+), 3–14 дней доставки (короткая форма сроков, решение владельца 09.11.2026), «заявка без регистрации — менеджер проверит наличие и цену».
Шрифт — фирменный InkVerse, цвета — сайта (фон `#fdf3e7`, акцент `#365bd4`, логотип).
С 27.11.2026 логотип — сургучная печать с пальмой: рядом с названием и на пакете стоит
`frontend/public/logo-512.png` ([../logo-seal/README.md](../logo-seal/README.md)); прежний знак
(красный квадрат с линией пульса) был нарисован в исходниках прямо в SVG.

Числа взяты с запасом вниз, чтобы не устаревали. 07.12.2026 обновлены: 30 000+ позиций и
900+ брендов (было 25 000+ и 800+; в описании главной в тот день — «32 000+ позиций и 900+
брендов», оно считается из API на лету: 32 032 позиции). Если позиций станет меньше 30 000 или
брендов меньше 900 — поправить исходник и пересобрать.

Где используется: `lib/ogImage.js` (`defaultOgImagePath`, `defaultOgImageAlt`) — главная
(`pages/index.tsx`, ещё и `image` в разметке `Organization`) и все страницы через `SEO.tsx`
без своей картинки; остальные страницы ссылаются на `/og-default.jpg` напрямую. Превью
разделов каталога — отдельные картинки: [../og-categories/README.md](../og-categories/README.md).

## Пересборка

Картинка берёт `frontend/public/logo-512.png`: после смены логотипа сначала `build_logo.py`
([../logo-seal/README.md](../logo-seal/README.md)), потом эта пересборка.

```bash
cd docs/images/og-default
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
for n in ru en; do
  "$CHROME" --headless=new --hide-scrollbars --force-device-scale-factor=1 \
    --allow-file-access-from-files --window-size=1200,630 \
    --screenshot=/tmp/og-$n.png "file://$PWD/og-default-$n.html"
  sips -s format jpeg -s formatOptions 85 /tmp/og-$n.png --out /tmp/og-$n.jpg
done
cp /tmp/og-ru.jpg ../../../frontend/public/og-default.jpg
cp /tmp/og-en.jpg ../../../frontend/public/og-default-en.jpg
```

Имя файла то же: соцсети и ИИ-поиск перечитывают картинку при следующем обходе страницы
(в Telegram превью можно обновить сразу через бота @WebpageBot).

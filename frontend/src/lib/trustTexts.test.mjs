import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

// Решение владельца 31.12.2026 (замечание Merchant Center «Искажение фактов»): на сайте нет
// неподтверждаемых обещаний, срок возврата денег один, адрес как в кабинете Google.
const read = (path) => readFile(new URL(`../../${path}`, import.meta.url), 'utf8')
const locales = {
  ru: JSON.parse(await read('public/locales/ru/common.json')),
  en: JSON.parse(await read('public/locales/en/common.json')),
}

test('срок возврата денег один — 5–10 рабочих дней', async () => {
  assert.match(locales.ru.return_step_3_text, /5–10 рабочих дней/)
  assert.match(locales.en.return_step_3_text, /5–10 business days/)
  for (const locale of ['ru', 'en']) {
    for (const [key, value] of Object.entries(locales[locale])) {
      if (/^returns?_/.test(key)) assert.doesNotMatch(value, /3\s*[-–]\s*5/, `${locale}.${key}`)
    }
  }
  assert.doesNotMatch(await read('src/pages/returns/index.tsx'), /3\s*[-–]\s*5 дн/)
})

test('адрес в подвале — как в кабинете Google, на обоих языках', () => {
  assert.equal(locales.ru.footer_location, 'Beyazıt, Fatih, Стамбул 34126, Турция')
  assert.equal(locales.en.footer_location, 'Beyazıt, Fatih, Istanbul 34126, Türkiye')
})

test('описание страницы бренда не обещает «оригинальные товары»', async () => {
  assert.doesNotMatch(locales.ru.brand_meta_description_suffix, /оригинал/i)
  assert.doesNotMatch(locales.en.brand_meta_description_suffix, /original|genuine|authentic/i)
  assert.doesNotMatch(await read('src/pages/brand/[slug].tsx'), /оригинальные товары/)
})

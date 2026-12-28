import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'

// Английская версия страницы — отдельная запись <url> со своим <loc>: адрес,
// стоящий только в xhtml:link, Bing записью карты не считает («В файлах sitemap
// нет важных страниц», 28.12.2026).
const source = await readFile(new URL('./sitemap.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
}).outputText

const sitemap = {}
vm.runInNewContext(compiled, {
  exports: sitemap,
  require: () => ({}),
  process: { env: {} },
})

const HREFLANG = (path, enPath = `/en${path}`) => [
  `<xhtml:link rel="alternate" hreflang="ru" href="https://mudaroba.com${path}"/>`,
  `<xhtml:link rel="alternate" hreflang="en" href="https://mudaroba.com${enPath}"/>`,
  `<xhtml:link rel="alternate" hreflang="x-default" href="https://mudaroba.com${path}"/>`,
]

function entries(xml) {
  return xml.match(/<url>[\s\S]*?<\/url>/g) || []
}

test('у страницы две записи: русская и английская, с одинаковым набором hreflang', () => {
  const url = sitemap.buildUrl('/brand/torex', '/brand/torex', 'weekly', 0.65)
  url.lastmod = '2026-12-28'

  const [ru, en, ...rest] = entries(sitemap.generateSitemapXml([url]))

  assert.equal(rest.length, 0)
  assert.match(ru, /<loc>https:\/\/mudaroba\.com\/brand\/torex<\/loc>/)
  assert.match(en, /<loc>https:\/\/mudaroba\.com\/en\/brand\/torex<\/loc>/)
  for (const entry of [ru, en]) {
    for (const link of HREFLANG('/brand/torex')) assert.ok(entry.includes(link), link)
    assert.equal(entry.match(/<xhtml:link /g).length, 3)
    assert.match(entry, /<lastmod>2026-12-28<\/lastmod>/)
    assert.match(entry, /<priority>0\.65<\/priority>/)
  }
})

test('главная EN — /en без слэша', () => {
  const [ru, en] = entries(sitemap.generateSitemapXml([sitemap.buildUrl('/', '/', 'daily', 1)]))

  assert.match(ru, /<loc>https:\/\/mudaroba\.com\/<\/loc>/)
  assert.match(en, /<loc>https:\/\/mudaroba\.com\/en<\/loc>/)
  for (const link of HREFLANG('/', '/en')) assert.ok(en.includes(link), link)
})

test('запись без английской альтернативы не удваивается', () => {
  const xml = sitemap.generateSitemapXml([{ loc: 'https://mudaroba.com/only-ru' }])

  assert.equal(entries(xml).length, 1)
  assert.doesNotMatch(xml, /\/en\//)
})

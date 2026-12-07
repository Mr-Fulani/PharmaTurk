// Картинки-превью и robots для Google (в том числе ответы ИИ): docs/SEO_AI_VISIBILITY.md, раздел «Картинки-превью».
import assert from 'node:assert/strict'
import { readFile, stat } from 'node:fs/promises'
import test from 'node:test'
import { CATEGORY_OG_SLUGS } from './categoryOgImages.js'
import { categoryOgImagePath, defaultOgImageAlt, defaultOgImagePath, INDEXABLE_ROBOTS } from './ogImage.js'

const read = (path) => readFile(new URL(`../../${path}`, import.meta.url), 'utf8')

// Размер JPEG из заголовка SOF — без сторонних библиотек
async function jpegSize(path) {
  const buf = await readFile(new URL(`../../public${path}`, import.meta.url))
  let i = 2
  while (i < buf.length) {
    const marker = buf[i + 1]
    if (marker >= 0xc0 && marker <= 0xc3) return { width: buf.readUInt16BE(i + 7), height: buf.readUInt16BE(i + 5) }
    i += 2 + buf.readUInt16BE(i + 2)
  }
  throw new Error(`не JPEG: ${path}`)
}

test('картинка-превью по языку страницы', () => {
  assert.equal(defaultOgImagePath('ru'), '/og-default.jpg')
  assert.equal(defaultOgImagePath(undefined), '/og-default.jpg')
  assert.equal(defaultOgImagePath('en'), '/og-default-en.jpg')
  assert.match(defaultOgImageAlt('ru'), /из Турции/)
  assert.match(defaultOgImageAlt('en'), /from Turkey/)
})

test('robots индексируемых страниц разрешает большую картинку, сниппет и видео', () => {
  assert.equal(INDEXABLE_ROBOTS, 'max-image-preview:large, max-snippet:-1, max-video-preview:-1')
  assert.ok(!/noindex/.test(INDEXABLE_ROBOTS))
})

test('SEO.tsx: noindex-страницам — noindex, остальным — max-image-preview:large', async () => {
  const seo = await read('src/components/SEO.tsx')
  assert.ok(seo.includes("content={noindex ? 'noindex, nofollow' : INDEXABLE_ROBOTS}"))
})

test('страницы со своим <Head> ставят robots с большой картинкой, noindex не смешан', async () => {
  const always = ['src/pages/index.tsx', 'src/pages/[slug].tsx', 'src/pages/brands/index.tsx',
    'src/pages/privacy/index.tsx', 'src/pages/returns/index.tsx', 'src/pages/delivery/index.tsx',
    'src/pages/product/[[...slug]].tsx']
  for (const page of always) {
    const src = await read(page)
    assert.ok(src.includes('<meta name="robots" content={INDEXABLE_ROBOTS} />'), page)
    assert.ok(!/noindex/.test(src), `${page}: индексируемая страница без noindex`)
  }
  assert.ok((await read('src/pages/brand/[slug].tsx')).includes("content={noindex ? 'noindex, follow' : INDEXABLE_ROBOTS}"))
  assert.ok((await read('src/pages/categories/[slug].tsx')).includes("content={catalogSeo.noindex ? 'noindex, follow' : INDEXABLE_ROBOTS}"))
  for (const page of ['src/pages/cart.tsx', 'src/pages/search.tsx', 'src/pages/404.tsx', 'src/pages/checkout-success.tsx']) {
    assert.ok(!(await read(page)).includes('INDEXABLE_ROBOTS'), `${page}: noindex-страница без max-image-preview`)
  }
})

test('превью разделов: подраздел берёт картинку главного раздела, ru/en отдельно', () => {
  assert.equal(categoryOgImagePath('medicines', 'ru'), '/og/categories/medicines-ru.jpg')
  assert.equal(categoryOgImagePath('medicines', 'en'), '/og/categories/medicines-en.jpg')
  assert.equal(categoryOgImagePath('antibiotics', 'ru'), null, 'подраздел передаёт slug главного раздела')
  assert.equal(categoryOgImagePath(undefined, 'ru'), null)
})

test('все картинки-превью существуют и имеют размер 1200×630', async () => {
  assert.ok(CATEGORY_OG_SLUGS.length >= 17, 'главные разделы с превью')
  const paths = ['/og-default.jpg', '/og-default-en.jpg']
  for (const slug of CATEGORY_OG_SLUGS) paths.push(categoryOgImagePath(slug, 'ru'), categoryOgImagePath(slug, 'en'))
  for (const path of paths) {
    assert.deepEqual(await jpegSize(path), { width: 1200, height: 630 }, path)
    assert.ok((await stat(new URL(`../../public${path}`, import.meta.url))).size < 200 * 1024, `${path}: тяжелее 200 КБ`)
  }
})

test('разделы и бренды подключают превью 1200×630 в og:image, twitter:image и JSON-LD', async () => {
  const category = await read('src/pages/categories/[slug].tsx')
  assert.ok(category.includes('currentCategory?.ancestors?.[0]?.slug || currentCategory?.slug'))
  assert.ok(category.includes('<meta name="twitter:image" content={ogImageUrl} />'))
  assert.ok(category.includes('image: ogImageUrl,'), 'CollectionPage.image = og:image')
  const brand = await read('src/pages/brand/[slug].tsx')
  assert.ok(brand.includes('<meta property="og:image" content={ogImageUrl} />'))
  assert.ok(brand.includes('<meta name="twitter:image" content={ogImageUrl} />'))
})

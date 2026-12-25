// Run with a local test server, Chrome and playwright-core. Uses the real speech provider.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const origin = process.argv[2] || 'http://127.0.0.1:5000';

async function check(browser, width) {
  const ctx = await browser.newContext({ viewport: {width, height: 844}, serviceWorkers: 'block' });
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    const assets = ['fonts.googleapis.com', 'fonts.gstatic.com', 'cdnjs.cloudflare.com', 'cdn.jsdelivr.net'];
    return url.origin === origin || assets.includes(url.hostname) ? route.continue() : route.abort();
  });
  page.setDefaultTimeout(14000);
  const $ = selector => page.locator(selector);
  const cards = $('#voice-grid .gcard');
  const lang = $('.voice-library-language select');
  const query = $('#voice-query');
  const overflow = () => page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  try {
    await page.goto(origin + '/?view=voices', {waitUntil:'domcontentloaded', timeout:45000});
    await cards.first().waitFor();
    assert.equal(await $('h1').innerText(), 'Voice Library');
    assert.equal(await cards.count(), 122);
    assert.equal(await lang.locator('option').count(), 104);
    assert.equal(await overflow(), 0);
    async function category(btn) {
      if (width <= 640) await $('#voice-category').selectOption(await btn.getAttribute('data-category'));
      else await btn.click();
    }
    for (const btn of await $('.voice-library-categories button').all()) {
      await category(btn);
      assert.equal(await btn.getAttribute('aria-pressed'), 'true');
      assert.ok(await cards.count() > 0);
    }
    await category($('[data-category="original"]'));
    assert.equal(await cards.count(), 10);
    assert.equal(await $('#voice-category').inputValue(), 'original');
    await query.pressSequentially('zzzznotfound');
    assert.equal(await cards.count(), 0);
    assert.match(await $('#voice-count').innerText(), /No matching/);
    await $('.voice-results-bar button').click();
    assert.equal(await cards.count(), 122);
    await lang.selectOption('hi-IN');
    await query.pressSequentially('Swara');
    assert.equal(await cards.count(), 1);
    assert.equal(await query.inputValue(), 'Swara');
    const response = page.waitForResponse(r=>r.url() === origin + '/preview-voice',{timeout:45000});
    await cards.first().getByText('Preview', {exact:true}).click();
    const preview = await response;
    assert.equal(preview.request().postDataJSON().language, 'hi-IN');
    const data = await preview.json();
    assert.equal(data.voice, 'hi-IN-SwaraNeural');
    assert.ok(data.success && data.audio_data.length > 1000);
    await page.waitForFunction(() => voicePreview?.audio?.currentTime > 0);
    await cards.first().getByText('Use Voice').click();
    assert.equal(await $('#dd-langS').textContent(), 'hi-IN');
    assert.match(await $('#dd-voiceL').textContent(), /Swara/);
    assert.ok(!page.url().includes('view=voices'));
    const draft = 'पालकांची बैठक बुधवारी सकाळी दहा वाजता आहे.';
    await $('#txt').fill(draft);
    const nav = $('.site-nav a[href="/?view=voices"]:visible');
    if (!await nav.count()) await $('.site-nav__mobile-trigger').click();
    await nav.first().click();
    await lang.selectOption('mr-IN');
    await query.fill('Aarohi');
    assert.equal(await cards.count(), 1);
    await cards.first().getByText('Use Voice').click();
    assert.equal(await $('#txt').inputValue(), draft);
    await page.goBack();
    await cards.first().waitFor();
    await page.goForward();
    assert.equal(await $('#txt').inputValue(), draft);
    assert.equal(await $('#dd-langS').textContent(), 'mr-IN');
    assert.match(await $('#dd-voiceL').textContent(), /Aarohi/);
    assert.ok(!await $('#lang-detect-pill').isVisible());
    if (width === 390) {
      const generating = page.waitForResponse(r=>r.url() === origin + '/generate',{timeout:45000});
      await $('#gen-btn').click();
      const audio = await (await generating).json();
      assert.ok(audio.success && audio.audio_data.length > 1000);
      assert.equal(audio.voice_used, 'mr-IN-AarohiNeural');
    }
    await page.goto(origin + '/', {waitUntil:'domcontentloaded', timeout:45000});
    await $('#dd-langS').waitFor({state:'attached'});
    await $('#txt').fill(draft);
    await page.waitForFunction(() => document.querySelector('#dd-langS').textContent === 'mr-IN');
    assert.match(await $('#lang-detect-name').textContent(), /Marathi/);
    await $('#txt').fill('यह कमरा हर सुबह खाली होता है।');
    await page.waitForFunction(() => document.querySelector('#dd-langS').textContent === 'hi-IN');
    assert.match(await $('#lang-detect-name').textContent(), /Hindi/);
    assert.equal(await overflow(), 0);
    assert.deepEqual(errors, []);
    console.log('PASS', width, 'categories, search, localized preview playback, voice selection, draft, Marathi/Hindi, layout');
    if (process.env.VOICE_SCREENSHOTS) {
      await page.goto(origin+'/?view=voices&language=hi-IN',{waitUntil:'domcontentloaded'});
      await category($('[data-category="original"]'));
      await page.screenshot({path:'scratch/voices-'+width+'.png'});
    }
  } finally {
    if (errors.length) console.error(errors);
    await ctx.close();
  }
}
(async () => {
  const browser = await chromium.launch({ channel: 'chrome', headless:true });
  try { for (const width of [390,1366]) await check(browser,width); }
  finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });

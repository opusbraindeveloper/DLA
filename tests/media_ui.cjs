const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createHash} = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const readline = require('node:readline');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {waitForAsync} = require('./browser_wait.cjs');

async function main() {
  const fixture = spawn(process.env.PYTHON || 'python3', [path.join(__dirname, 'media_browser_fixture.py')]);
  const lines = readline.createInterface({input: fixture.stdout});
  let stderr = '';
  fixture.stderr.on('data', chunk => { stderr += chunk; });
  const closed = new Promise(resolve => fixture.once('close', resolve));
  let config, browser;
  try {
    config = await Promise.race([
      new Promise((resolve, reject) => {
        lines.once('line', line => {
          try { resolve(JSON.parse(line)); } catch (error) { reject(error); }
        });
        fixture.once('error', reject);
      }),
      closed.then(code => { throw Error(`Fixture ${code}: ${stderr}`); }),
    ]);
    browser = await chromium.launch({headless: true});
    const page = await browser.newPage({viewport: {width: 1260, height: 900}});
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const api = async endpoint => {
      const result = await fetch(config.origin + '/api' + endpoint, {'headers': {'X-App-Token': config.token}});
      assert.equal(result.ok, true, endpoint);
      return result.json();
    };
    await page.goto(config.origin + '/#token=' + config.token);
    const source = page.locator('#discover-source');
    const review = page.getByRole('button', {name: 'Review', exact: true});
    await source.fill(config.page);
    await review.click();
    await page.getByRole('heading', {name: config.title, exact: true}).waitFor();
    await page.locator('#media-panel[aria-busy=false]').waitFor();
    const thumbnail = page.locator('#media-thumbnail');
    await thumbnail.waitFor();
    assert.equal(await thumbnail.evaluate(img => img.complete && img.naturalWidth > 0), true);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'media-draft-title');
    assert.equal(await page.evaluate(() => {
      const card = document.querySelector('.media-preview-card').getBoundingClientRect();
      return card.top >= 0 && card.bottom <= innerHeight;
    }), true);
    assert.equal(await page.evaluate(() => window.MEDIA_XSS), undefined);
    const quality = page.getByLabel('Quality', {exact: true});
    assert.deepEqual(await quality.locator('option').allTextContents(), ['Choose a quality', '720p', '360p']);
    assert.equal((await api('/jobs')).length, 0);
    const [draft] = await api('/media/drafts');
    assert(draft);
    await quality.selectOption({label: '720p'});
    await page.getByRole('textbox', {name: 'Destination folder', exact: true}).fill(config.destination);
    const download = page.getByRole('button', {name: 'Download', exact: true});
    assert.equal(await download.isEnabled(), true);
    assert.equal(await download.evaluate(button => getComputedStyle(button).backgroundColor), 'rgb(98, 237, 146)');
    await download.click();
    await waitForAsync(page, async ({origin, token}) => {
      const result = await fetch(origin + '/api/jobs', {headers: {'X-App-Token': token}});
      return result.ok && (await result.json()).some(job => job.state === 'completed');
    }, config);
    assert.equal((await api('/jobs')).length, 1);
    assert.deepEqual((await api('/media/drafts/' + draft.id)).selection.format_ids, ['avc720']);
    const files = await fs.readdir(config.destination, {recursive: true, withFileTypes: true});
    const [video, ...other] = files.filter(entry => entry.isFile());
    assert(video && other.length === 0);
    const bytes = await fs.readFile(path.join(video.parentPath, video.name));
    assert.equal(createHash('sha256').update(bytes).digest('hex'), config.sha256);

    await page.reload();
    await page.locator('#library-view').click();
    await page.locator('#library-items [data-library-action=details]').waitFor();
    await page.locator('#discover-view').click();
    await page.setViewportSize({width: 320, height: 844});
    await source.fill(config.slowPage);
    await review.click();
    const analysisBusy = async ({origin, token, busy}) => {
      const response = await fetch(origin + '/api/media/capabilities', {headers: {'X-App-Token': token}});
      return response.ok && (await response.json()).busy === busy;
    };
    await waitForAsync(page, analysisBusy, {...config, busy: true});
    await page.getByRole('button', {name: 'Cancel analysis', exact: true}).click();
    await waitForAsync(page, analysisBusy, {...config, busy: false});
    await page.waitForFunction(() => !document.getElementById('discover-review').disabled);
    assert.equal((await api('/media/drafts')).length, 1);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({sharedReview: true, thumbnailDecoded: true, titleFocused: true,
      reviewScrolledIntoView: true, qualityLabels: ['720p', '360p'], compatibleFormat: 'avc720',
      originalBytes: true, restoredInLibrary: true, cancellationPreservedDrafts: true, mobileWidth: 320}));
  } finally {
    if (browser) await browser.close();
    if (config && fixture.exitCode === null) await fs.writeFile(path.join(config.base, 'stop'), '');
    else if (!config) fixture.kill();
    assert.equal(await closed, 0, stderr);
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });

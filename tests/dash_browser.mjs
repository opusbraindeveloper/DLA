import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {appendFile, readFile, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {test} from 'node:test';

const require = createRequire(import.meta.url);
const {chromium} = require(process.env.PLAYWRIGHT_MODULE);
const {DLA_UI_BASE: origin, DLA_UI_TOKEN: token, DLA_UI_DRAFT: draftId,
  DLA_UI_DESTINATION: destination, DLA_UI_OUTPUT: outputPath,
  DLA_UI_SUCCESS: successPath} = process.env;

test('Chromium downloads reviewed DASH and rejects changed evidence on replay', async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage();
    const errors = [];
    const transfers = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('response', response => {
      const path = new URL(response.url()).pathname;
      if (response.request().method() === 'POST' && /\/(activate|start|dash-video-capability)$/.test(path))
        transfers.push({path,status:response.status()});
    });
    await page.goto(origin + '/#token=' + token);
    const open = page.locator('[data-media-open="' + draftId + '"]');
    const activate = page.locator('#media-activate');
    const status = page.locator('#media-status');
    const alert = page.locator('#media-error');
    const draftEndpoint = '/api/media/drafts/' + draftId;
    const isPost = path => response =>
      response.url() === origin + draftEndpoint + path &&
      response.request().method() === 'POST';
    const openDraft = async () => {
      const discover = page.locator('#discover-panel');
      if (!await discover.isVisible()) {
        const listed = page.waitForResponse(response => response.url() === origin + '/api/media/drafts');
        await page.locator('#discover-view').click();
        await (await listed).finished();
      }
      const saved = page.locator('#media-saved-list');
      if (!await saved.evaluate(node => node.open)) await saved.locator('summary').click();
      const [grant] = await Promise.all([
        page.waitForResponse(isPost('/dash-video-capability')), open.click(),
      ]);
      assert.equal(grant.status(), 200);
      await page.locator('#media-destination').fill(destination);
      await page.waitForFunction(() => !document.getElementById('media-activate').disabled);
    };
    const saveDraft = async () => {
      const [response] = await Promise.all([
        page.waitForResponse(isPost('/activate')), activate.click(),
      ]);
      return response;
    };

    await openDraft();
    const accepted = await saveDraft();
    assert.equal(accepted.status(), 200);
    const job = await accepted.json();
    assert.equal(job.activation_accepted, true);
    assert.equal(job.state, 'ready');
    await page.locator('#discover-panel').waitFor({state:'hidden'}).catch(async error=>{
      console.error('DASH download after activation', {transfers, alert:await alert.textContent(), errors});
      throw error;
    });
    assert.deepEqual(transfers.filter(item=>item.path===`/api/jobs/${job.id}/start`),
      [{path:`/api/jobs/${job.id}/start`,status:200}]);
    await page.locator('#library-view').click();
    await page.locator('.library-card').filter({hasText: 'Clip'}).waitFor();

    await page.reload();
    await openDraft();
    await appendFile(outputPath, 'altered');
    const retained = JSON.parse(await readFile(successPath, 'utf8'));
    retained.output_sha256 = createHash('sha256').update(await readFile(outputPath)).digest('hex');
    await writeFile(successPath, JSON.stringify(retained));
    const rejected = await saveDraft();
    assert.equal(rejected.ok(), false);
    assert.equal((await rejected.json()).error_code, 'media_dash_evidence_stale');
    await alert.waitFor({state: 'visible'});
    assert.match(await alert.textContent(), /DASH evidence changed/);
    assert.doesNotMatch(await status.textContent(), /Download started/);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

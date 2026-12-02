const {waitForAsync}=require('./browser_wait.cjs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');

(async()=>{
  const fixture=spawn(process.env.PYTHON || 'python3',[path.join(__dirname,'browser_fixture.py')]);
  let stderr=''; fixture.stderr.on('data',d=>stderr+=d);
  const config=await new Promise((resolve,reject)=>{
    let output=''; fixture.stdout.on('data',d=>{output+=d;if(output.includes('\n'))resolve(JSON.parse(output.split('\n')[0]));});
    fixture.on('exit',code=>reject(Error(`Fixture ${code}: ${stderr}`)));
  });
  const browser=await chromium.launch({headless:true});
  try {
    const context=await browser.newContext({viewport:{width:1440,height:1000},permissions:['clipboard-read','clipboard-write']});
    const page=await context.newPage();const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.goto(config.origin+'/#token='+config.token);
    await page.locator('#discover-panel').waitFor({state:'visible'});
    assert.deepEqual(await page.locator('.product-nav .selected').evaluateAll(nodes=>nodes.map(node=>node.id)),['discover-view']);
    assert.deepEqual(await page.locator('.product-nav [aria-pressed=true]').evaluateAll(nodes=>nodes.map(node=>node.id)),['discover-view']);
    assert((await page.title()).includes('DLA'));
    assert.equal(await page.locator('.app-shell').evaluate(el=>getComputedStyle(el).display),'block');
    assert.equal(await page.locator('#transfer-sidebar').evaluate(el=>el.parentElement.id),'downloads');
    await page.screenshot({path:path.join(__dirname,'../docs/dla-discover-fixture.png'),fullPage:true,animations:'disabled'});
    await page.locator('#settings-view').focus();await page.keyboard.press('Enter');
    await page.locator('#settings-panel').waitFor({state:'visible'});
    await page.waitForFunction(()=>!document.querySelector('#settings-fields').disabled);
    await page.locator('#settings-destination').fill(config.destination);
    await page.locator('#settings-concurrency').fill('2');
    await page.locator('#settings-motion').check();
    await page.locator('#settings-save').click();
    await page.locator('#settings-status').filter({hasText:'proyectos nuevos'}).waitFor();
    assert(await page.evaluate(()=>document.documentElement.classList.contains('reduced-motion')));
    await page.reload();
    await page.locator('#settings-view').click();
    await page.waitForFunction(destination=>document.querySelector('#settings-destination').value===destination,config.destination);
    assert.equal(await page.locator('#settings-concurrency').inputValue(),'2');
    assert(await page.locator('#settings-motion').isChecked());
    await page.screenshot({path:path.join(__dirname,'../docs/dla-settings-fixture.png'),fullPage:true,animations:'disabled'});
    await page.locator('#discover-view').click();
    await page.evaluate(text=>{const transfer=new DataTransfer();transfer.setData('text/uri-list',text);document.querySelector('#discover-form').dispatchEvent(new DragEvent('drop',{dataTransfer:transfer,bubbles:true,cancelable:true}));},config.batchSources[0]);
    await page.waitForFunction(text=>document.querySelector('#discover-source').value===text,config.batchSources[0]);
    await page.locator('#discover-form button[type=submit]').click();
    await page.locator('#create-dialog').waitFor({state:'visible'});
    assert.equal(await page.locator('#destination').inputValue(),config.destination);
    assert.equal(await page.locator('#concurrency').inputValue(),'2');
    assert.equal(await page.locator('#source').inputValue(),config.batchSources[0]);
    await page.locator('#project-name').fill('Studio sample');
    await page.locator('#create-submit').click();
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.state==='completed',config);
    await page.locator('#library-view').click();
    await page.locator('.library-card').waitFor();
    assert.equal(await page.locator('.library-card').count(),1);
    await page.locator('#library-search').fill('unmatched');
    assert.equal(await page.locator('.library-card').count(),0);
    await page.locator('#library-search').fill('studio');
    await page.locator('#library-provider').selectOption('google-drive');
    assert.equal(await page.locator('.library-card').count(),0);
    await page.locator('#library-provider').selectOption('http');
    await page.locator('#library-sort').selectOption('name');
    await page.locator('[data-library-action=copy]').click();
    const jobs=await fetch(config.origin+'/api/jobs',{headers:{'X-App-Token':config.token}}).then(r=>r.json());
    await waitForAsync(page,async expected=>(await navigator.clipboard.readText())===expected,jobs[0].destination);
    const manifest=await fetch(config.origin+'/api/jobs/'+jobs[0].id+'/files',{headers:{'X-App-Token':config.token}}).then(r=>r.json());
    assert.equal(require('node:crypto').createHash('sha256').update(fs.readFileSync(path.join(jobs[0].destination,manifest.items[0].path))).digest('hex'),config.payloadHash);
    await page.screenshot({path:path.join(__dirname,'../docs/dla-library-fixture.png'),fullPage:true});
    await page.locator('[data-library-action=details]').click();
    await page.locator('#detail-title').filter({hasText:'Studio sample'}).waitFor();
    await page.screenshot({path:path.join(__dirname,'../docs/dla-downloads-storefront-fixture.png'),fullPage:true});
    for (const width of [320,390,768,1024]) {
      await page.setViewportSize({width,height:844});
      for(const view of ['discover','settings','library','history','queue']) {
        await page.locator('#'+view+'-view').click();
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,view+' overflow at '+width);
      }
    }
    await page.setViewportSize({width:390,height:844});
    await page.locator('#discover-view').click();
    await page.screenshot({path:path.join(__dirname,'../docs/dla-discover-mobile-fixture.png'),fullPage:true});
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({settingsPersisted:true,keyboardNavigation:true,discoverDrop:true,defaultsApplied:true,exactDownload:true,librarySearchFilterCopy:true,mobileViewsNoOverflow:true,jsErrors:errors}));
  } finally {
    await browser.close();fs.writeFileSync(path.join(config.base,'stop'),'yes');
    await new Promise(resolve=>fixture.on('exit',resolve));
  }
})().catch(error=>{console.error(error);process.exit(1);});

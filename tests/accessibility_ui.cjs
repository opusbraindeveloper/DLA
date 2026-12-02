const {waitForAsync}=require('./browser_wait.cjs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {startBrowserFixture}=require('./browser_fixture_process.cjs');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');

(async()=>{
  const offline=process.env.DLA_BROWSER_PIPE==='1';
  const locale=process.env.DLA_ENGLISH_DEFAULT_FIXTURE==='1'?'en':'es';
  const fixture=await startBrowserFixture(offline);
  const {config}=fixture;
  let browser;
  try {
    browser=await chromium.launch({headless:true,
      ...(offline ? {chromiumSandbox:true, executablePath:process.env.DLA_CHROMIUM_PATH} : {})});
    const page=await browser.newPage({viewport:{width:1440,height:1000},
      ...(offline ? {serviceWorkers:'block'} : {})});
    await fixture.attach(page);
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    const cdp=await page.context().newCDPSession(page);
    const assertNamedControls=async()=>{ const {nodes}=await cdp.send('Accessibility.getFullAXTree'); const controls=nodes.filter(node=>!node.ignored&&['button','checkbox','combobox','textbox','slider','link'].includes(node.role?.value)); assert(controls.length>0); assert.deepEqual(controls.filter(node=>!node.name?.value?.trim()).map(node=>node.role.value),[],'unnamed accessible controls'); };
    await page.goto(config.origin+'/#token='+config.token);
    await page.locator('#discover-panel').waitFor({state:'visible'});
    assert.equal(await page.locator('html').getAttribute('lang'),locale);
    if(offline) assert.equal(await page.evaluate(async () => (await fetch('/api/jobs')).status),401);
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(()=>document.activeElement.className),'skip-link');
    await page.keyboard.press('Enter');
    assert.equal(await page.evaluate(()=>document.activeElement.id),'downloads');
    await page.locator('#new-job').focus();await page.keyboard.press('Enter');
    assert.equal(await page.evaluate(()=>document.activeElement.id),'discover-source');
    await page.locator('#discover-source').fill(config.batchSources[0]);
    const review=page.locator('#discover-review');
    await review.focus();await page.keyboard.press('Enter');
    await page.locator('#create-dialog').waitFor({state:'visible'});
    assert.equal(await page.evaluate(()=>document.activeElement.id),'create-title');
    await page.keyboard.press('Tab');
    assert(await page.evaluate(()=>document.activeElement.matches('#create-dialog .close-dialog')));
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(()=>document.activeElement.id),'project-name');
    await assertNamedControls();
    for(let i=0;i<18;i++) {
      await page.keyboard.press('Tab');
      assert(await page.evaluate(()=>document.querySelector('#create-dialog').contains(document.activeElement)),'dialog focus escaped');
    }
    await page.keyboard.press('Escape');
    await page.waitForFunction(()=>document.activeElement.id==='discover-review',null,{timeout:6000}).catch(async error=>{
      console.error('Review dialog focus',await page.evaluate(()=>({
        focus:document.activeElement?.id, tag:document.activeElement?.tagName,
        open:document.getElementById('create-dialog').open,
        reviewDisabled:document.getElementById('discover-review').disabled,
      })));
      throw error;
    });
    await page.keyboard.press('Enter');
    const destination=page.locator('#destination');
    await destination.fill('relative-fixture');
    await page.locator('#create-submit').focus();
    await page.keyboard.press('Enter');
    const formError=page.locator('#create-error');
    await formError.waitFor({state:'visible'});
    assert.equal(await formError.getAttribute('role'),'alert');
    assert.match(await formError.innerText(),/absolute path|ruta absoluta/i);
    assert.equal(await destination.getAttribute('aria-invalid'),'true');
    const descriptions=(await destination.getAttribute('aria-describedby')).split(/\s+/);
    assert(descriptions.includes('destination-instructions'));
    assert(descriptions.includes('create-error'));
    await destination.fill(config.destination);
    await formError.waitFor({state:'hidden'});
    assert.equal(await destination.getAttribute('aria-invalid'),null);
    await page.locator('#project-name').fill('Keyboard fixture');
    await page.locator('#create-submit').focus();await page.keyboard.press('Enter');
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.state==='completed',config);
    await page.locator('#history-view').click();
    await page.locator('#detail-title').filter({hasText:'Keyboard fixture'}).waitFor();
    if(!await page.locator('#selection-preview').evaluate(node=>node.open))
      await page.locator('#selection-preview summary').click();
    await page.waitForFunction(()=>document.querySelector('[data-tree-index]')?.disabled===false);
    const checkbox=page.locator('[data-tree-index]').first();
    await checkbox.focus();
    const response=await page.waitForResponse(r=>r.url().includes('/tree?')&&r.status()===200);
    await response.finished();
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    assert(await checkbox.evaluate(node=>node===document.activeElement),'tree polling lost keyboard focus');
    await page.keyboard.press('Space');
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.total_files===0,config);
    await page.waitForFunction(()=>document.querySelector('[data-tree-index]')?.disabled===false);
    assert(await checkbox.evaluate(node=>node===document.activeElement),'selection save lost keyboard focus');
    await page.keyboard.press('Space');
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.total_files===1,config);
    let releaseSelection, markSelection;
    const heldSelection=new Promise(resolve=>releaseSelection=resolve), selectionEntered=new Promise(resolve=>markSelection=resolve);
    await page.route('**/selection',async route=>{ markSelection(); await heldSelection; await route.fallback(); });
    await page.waitForFunction(()=>document.querySelector('[data-tree-index]')?.disabled===false);
    await checkbox.focus();await page.keyboard.press('Space');await selectionEntered;
    await page.locator('#file-search').focus();releaseSelection();
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.total_files===0,config);
    await page.waitForFunction(()=>document.querySelector('[data-tree-index]')?.disabled===false);
    assert.equal(await page.evaluate(()=>document.activeElement.id),'file-search','late selection response stole focus');
    await page.unroute('**/selection');
    await checkbox.focus();await page.keyboard.press('Space');
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.total_files===1,config);
    await page.waitForFunction(()=>Boolean(document.querySelector('[data-action=verify]:enabled')));
    await page.locator('[data-action=verify]').press('Enter');
    await page.locator('#verify-dialog button[value=confirm]').click();
    await waitForAsync(page,async c=>Boolean((await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.last_verified_at),config);
    await page.waitForFunction(completed=>document.querySelector('#jobs [data-job]')===null ||
      document.querySelector('#detail-state')?.textContent===completed,locale==='en'?'Completed':'Completada');
    assert(await page.evaluate(()=>['detail-title','workspace-title'].includes(document.activeElement.id)||document.activeElement.closest('#detail-actions')),'transfer action lost focus');
    await page.locator('#library-view').click();
    await page.locator('[data-library-action=details]').focus();await page.keyboard.press('Enter');
    assert.equal(await page.evaluate(()=>document.activeElement.id),'detail-title');
    await assertNamedControls();
    for(const width of [640,320]) {
      await page.setViewportSize({width,height:900});
      for(const view of ['discover','settings','library','history','queue']) {
        await page.locator('#'+view+'-view').click();
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,view+' overflow at '+width);
      }
    }
    await page.setViewportSize({width:1280,height:1000});
    await page.evaluate(()=>{
      const sizes=[...document.body.querySelectorAll('*')].map(node=>[node,parseFloat(getComputedStyle(node).fontSize)]);
      for(const [node,size] of sizes) node.style.fontSize=(size*2)+'px';
    });
    for(const view of ['discover','settings','library','history','queue']) {
      await page.locator('#'+view+'-view').click();
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,view+' text resize overflow');
    }
    await page.locator('#settings-view').click();
    const screenshot=process.env.DLA_BROWSER_SCREENSHOT ||
      (offline ? path.join(config.base,'text200.png') : path.join(__dirname,'../docs/dla-accessibility-text200-fixture.png'));
    await page.screenshot({path:screenshot,fullPage:true});
    assert.deepEqual(errors,[]);
    assert.deepEqual(fixture.errors,[]);
    let downloadBytes;
    if(offline) {
      const downloaded=fs.readdirSync(config.destination,{recursive:true}).filter(name=>name.endsWith('frame.exr'));
      assert.equal(downloaded.length,1);
      const bytes=fs.readFileSync(path.join(config.destination,downloaded[0]));
      downloadBytes=bytes.length;
      const digest=require('node:crypto').createHash('sha256').update(bytes).digest('hex');
      assert.equal(digest,config.payloadHash);
    }
    console.log(JSON.stringify({browser:browser.version(),locale,fixtureTransport:offline?'pipes':'tcp',
      ...(offline ? {browserSandbox:true,authenticationGuard:true,downloadBytes,downloadSha256:config.payloadHash} : {}),accessibleControlNames:true,skipLink:true,dialogKeyboardTrapAndEscape:true,linkedFormError:true,actionAndLibraryFocus:true,treePollFocus:true,selectionSaveFocus:true,lateResponseKeepsUserFocus:true,reflow320:true,computedTextResize200:true,jsErrors:errors}));
  } finally {
    try { await browser?.close(); } finally { await fixture.close(); }
  }
})().catch(error=>{console.error(error);process.exit(1);});

const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
(async()=>{
  const fixture=spawn('python3',[path.join(__dirname,'browser_fixture.py')],{env:{...process.env,DLA_ENGLISH_DEFAULT_FIXTURE:'1'}});
  let stderr='';fixture.stderr.on('data',d=>stderr+=d);
  const config=await new Promise((resolve,reject)=>{let out='';fixture.stdout.on('data',d=>{out+=d;if(out.includes('\n'))resolve(JSON.parse(out.split('\n')[0]));});fixture.on('exit',code=>reject(Error(`Fixture ${code}: ${stderr}`)));});
  const browser=await chromium.launch({headless:true});
  try {
    const page=await browser.newPage({viewport:{width:1440,height:1000}});
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    const prefs=()=>fetch(config.origin+'/api/preferences',{headers:{'X-App-Token':config.token}}).then(r=>r.json());
    assert.equal((await prefs()).locale,'en');
    await page.goto(config.origin+'/#token='+config.token);
    await page.locator('#discover-panel').waitFor({state:'visible'});
    assert.equal(await page.locator('html').getAttribute('lang'),'en');
    assert.deepEqual(await page.locator('.product-nav .selected').evaluateAll(nodes=>nodes.map(n=>n.id)),['discover-view']);
    assert.equal(await page.locator('#discover-title').innerText(),'DownLoad Anything');
    assert.equal((await page.locator('#queue-view').innerText()).replace(/\s+/g,' ').trim(),'Downloads 0');
    assert(!(await page.locator('.product-nav').innerText()).includes('Descargas'));
    assert(!(await page.locator('body').innerText()).includes('One link.'));
    await page.screenshot({path:path.join(__dirname,'../docs/dla-english-discover.png'),fullPage:true,animations:'disabled'});
    await page.setViewportSize({width:390,height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
    await page.screenshot({path:path.join(__dirname,'../docs/dla-english-discover-mobile.png'),fullPage:true,animations:'disabled'});
    for(const width of [320,768,1024,1440]) {
      await page.setViewportSize({width,height:1000});
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`overflow at ${width}`);
    }
    await page.emulateMedia({reducedMotion:'reduce'});
    assert.equal(await page.locator('#discover-panel').evaluate(el=>getComputedStyle(el).animationName),'none');
    await page.emulateMedia({reducedMotion:'no-preference'});
    await page.locator('html').evaluate(el=>el.classList.add('reduced-motion'));
    assert.equal(await page.locator('#discover-panel').evaluate(el=>getComputedStyle(el).animationName),'none');
    await page.locator('html').evaluate(el=>el.classList.remove('reduced-motion'));
    await page.locator('#settings-view').click();
    await page.waitForFunction(()=>!document.querySelector('#settings-fields').disabled);
    assert.equal(await page.locator('#settings-language').inputValue(),'en');
    await page.locator('#settings-language').selectOption('es');
    await page.locator('#settings-save').click();
    await page.locator('html[lang=es]').waitFor();
    await page.reload();
    await page.locator('html[lang=es]').waitFor();
    assert.equal((await prefs()).locale,'es');
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({freshDefaultEnglish:true,simpleHeading:true,mobileNoOverflow:true,reflowWidths:[320,390,768,1024,1440],systemAndAppReducedMotion:true,explicitSpanishPreserved:true,jsErrors:errors}));
  } finally {
    await browser.close();fs.writeFileSync(path.join(config.base,'stop'),'yes');await new Promise(resolve=>fixture.on('exit',resolve));
  }
})().catch(e=>{console.error(e);process.exit(1);});

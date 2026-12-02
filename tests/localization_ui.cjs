const {waitForAsync}=require('./browser_wait.cjs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');

(async()=>{
  const fixture=spawn(process.env.PYTHON || 'python3',[path.join(__dirname,'browser_fixture.py')]);
  let stderr='';fixture.stderr.on('data',d=>stderr+=d);
  const config=await new Promise((resolve,reject)=>{
    let out='';fixture.stdout.on('data',d=>{out+=d;if(out.includes('\n'))resolve(JSON.parse(out.split('\n')[0]));});
    fixture.on('exit',code=>reject(Error(`Fixture ${code}: ${stderr}`)));
  });
  const browser=await chromium.launch({headless:true});
  try {
    const page=await browser.newPage({viewport:{width:1440,height:1000}});
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    const api=async endpoint=>fetch(config.origin+'/api/'+endpoint,{headers:{'X-App-Token':config.token}}).then(r=>r.json());
    await page.goto(config.origin+'/#token='+config.token);
    await page.locator('#discover-panel').waitFor({state:'visible'});
    await page.locator('#discover-source').fill(config.batchSources[0]);
    await page.locator('#settings-view').click();
    await page.waitForFunction(()=>!document.querySelector('#settings-fields').disabled);
    await page.locator('#settings-destination').fill(config.destination);
    await page.locator('#settings-language').selectOption('en');
    await page.locator('#settings-save').click();
    await page.waitForFunction(()=>document.documentElement.lang==='en');
    assert.match(await page.locator('#settings-view').innerText(),/Settings/);
    assert.equal(await page.locator('#discover-source').inputValue(),config.batchSources[0]);
    await page.reload();
    await page.waitForFunction(()=>document.documentElement.lang==='en');
    await page.locator('#settings-view').click();
    await page.waitForFunction(()=>!document.querySelector('#settings-fields').disabled);
    assert.equal(await page.locator('#settings-language').inputValue(),'en');
    await page.locator('#settings-destination').fill('relative/path');
    await page.locator('#settings-save').click();
    await page.locator('#settings-error').filter({hasText:'The destination must be an absolute path'}).waitFor();
    assert.equal((await api('preferences')).default_destination,config.destination);
    await page.locator('#settings-destination').fill(config.destination);
    await page.locator('#settings-save').click();
    await page.waitForFunction(()=>!document.querySelector('#settings-save').disabled);
    await page.screenshot({path:path.join(__dirname,'../docs/dla-settings-en-fixture.png'),fullPage:true});
    await page.locator('#discover-view').click();
    await page.locator('#discover-source').fill(config.batchSources[0]);
    await page.locator('#discover-form button[type=submit]').click();
    await page.locator('#create-dialog').waitFor({state:'visible'});
    const name='Archivo listo <b>no traducir</b>';
    await page.locator('#project-name').fill(name);
    await page.locator('#create-submit').click();
    await waitForAsync(page,async c=>(await fetch(c.origin+'/api/jobs',{headers:{'X-App-Token':c.token}}).then(r=>r.json()))[0]?.state==='completed',config);
    await page.locator('#history-view').click();
    await page.locator('#detail-title').filter({hasText:name}).waitFor();
    await page.locator('#job-warning').filter({hasText:'Direct HTTP resource'}).waitFor();
    assert.equal(await page.locator('#detail-title b').count(),0);
    const before=(await api('jobs'))[0];
    const selectionBefore=await api('jobs/'+before.id+'/selection');
    await page.locator('#library-view').click();
    await page.locator('.library-card').filter({hasText:name}).waitFor();
    assert.equal(await page.locator('.library-card b').count(),0);
    await page.screenshot({path:path.join(__dirname,'../docs/dla-library-en-fixture.png'),fullPage:true});
    await page.locator('#settings-view').click();
    await page.locator('#settings-language').selectOption('es');
    await page.locator('#settings-save').click();
    await page.waitForFunction(()=>document.documentElement.lang==='es');
    assert.match(await page.locator('#settings-view').innerText(),/Ajustes/);
    await page.locator('#library-view').click();
    await page.locator('[data-library-action=details]').click();
    await page.locator('#job-warning').filter({hasText:'Recurso HTTP directo'}).waitFor();
    await page.locator('#settings-view').click();
    assert.equal((await api('jobs'))[0].name,name);
    assert.equal((await api('jobs'))[0].state,'completed');
    assert.deepEqual(await api('jobs/'+before.id+'/selection'),selectionBefore);
    await page.locator('#settings-destination').fill('relative/path');
    await page.locator('#settings-save').click();
    await page.locator('#settings-error').filter({hasText:'El destino debe ser una ruta absoluta'}).waitFor();
    await page.setViewportSize({width:390,height:844});
    for(const view of ['discover','settings','library','history','queue']) {
      await page.locator('#'+view+'-view').click();
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,view+' overflow');
    }
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({localePersists:true,liveSwitchPreservesDraft:true,translatedValidation:true,userTextEscapedUnchanged:true,completedJobAndSelectionPreserved:true,mobileViewsNoOverflow:true,jsErrors:errors}));
  } finally {
    await browser.close();fs.writeFileSync(path.join(config.base,'stop'),'yes');
    await new Promise(resolve=>fixture.on('exit',resolve));
  }
})().catch(error=>{console.error(error);process.exit(1);});

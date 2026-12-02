const test=require('node:test'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {waitForAsync}=require('./browser_wait.cjs');
test('async browser waits reject false promises and await an actually true condition',async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  const page=await browser.newPage();
  await assert.rejects(waitForAsync(page,async()=>false,null,{timeout:150}),/remained false/);
  const result=await waitForAsync(page,async()=>{await Promise.resolve();window.attempts=(window.attempts||0)+1;return window.attempts>=3;},null,{timeout:3000});
  assert.equal(result,true);assert.equal(await page.evaluate(()=>window.attempts),3);
 }finally{await browser.close();}
});

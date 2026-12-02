// Explicitly await async predicates. The bundled browser runtime's
// waitForFunction(async () => false) was observed to return a false handle.
// Do not let a Promise's truthiness certify a transfer or persisted state.
async function waitForAsync(page, predicate, argument, {timeout=30000}={}) {
  const deadline=Date.now()+timeout;
  while(Date.now()<deadline) {
    const value=await page.evaluate(predicate,argument);
    if(value) return value;
    await new Promise(resolve=>setTimeout(resolve,50));
  }
  throw new Error(`Async browser condition remained false for ${timeout} ms`);
}
module.exports={waitForAsync};

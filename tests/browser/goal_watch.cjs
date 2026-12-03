/* Optional local acceptance check: Playwright + Chromium, no network or live model. */
const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path');
const {chromium}=require('playwright');
(async()=>{
  const binary=process.env.CHROMIUM_PATH;
  const browser=await chromium.launch({headless:true,...(binary?{executablePath:binary}:{})});
  try {
    const page=await browser.newPage(); const errors=[];page.on('pageerror',e=>errors.push(String(e)));
    let revision='a', rendered=0, polls=0;
    const html=()=>`<aside id="other"><input id="unrelated"></aside>
      <span hidden data-goal-watch="${revision}" data-goal-active="${revision === 'terminal' ? 0 : 1}" data-goal-url="/goals/one/revision"></span>
      <section data-goal-live="summary">State ${revision}</section>
      <section data-goal-live="work"><span>Work ${revision}</span><form><input id="draft" value=""></form></section>
      <section data-goal-live="deliveries">Delivery ${revision}</section><script src="/static/goal-watch.js" defer></script>`;
    const script=fs.readFileSync(path.resolve(__dirname,"../../orchestrator/static/goal-watch.js"),"utf8");
    await page.route("https://fixture.test/**",async r=>{
      const url=new URL(r.request().url());
      if (url.pathname==='/static/goal-watch.js')return r.fulfill({contentType:"application/javascript",body:script});
      if (url.pathname.endsWith("/revision")) {
        polls++;const etag='"'+revision+'"';return r.fulfill({status:r.request().headers()["if-none-match"]===etag?304:204,headers:{ETag:etag}});
      }
      const policy = "default-src 'none'; script-src 'self'; connect-src https://fixture.test/goals/one https://fixture.test/goals/one/revision";
      rendered++;return r.fulfill({contentType:"text/html",headers:{"Content-Security-Policy":policy},body:html()});
    });
    await page.clock.install();await page.goto("https://fixture.test/goals/one");
    await page.evaluate(()=>{window.originalOutside=document.querySelector('#other');window.originalDraft=document.querySelector('#draft')});
    await page.clock.runFor(15001);await page.waitForFunction(()=>true);assert.equal(polls,1);assert.equal(rendered,1);
    const blocked=await page.evaluate(async()=>{try{await fetch('/healthz');return false}catch{return true}});
    assert(blocked);assert.equal(rendered,1);
    await page.fill("#draft","mi texto sin guardar");revision="b";await page.clock.runFor(15001);
    await page.waitForFunction(()=>document.querySelector('[data-goal-live=summary]').textContent==='State b');
    assert.equal(await page.locator('[data-goal-live=deliveries]').textContent(),"Delivery b");
    assert.equal(await page.locator("#draft").inputValue(),"mi texto sin guardar");
    assert(await page.evaluate(()=>window.originalOutside===document.querySelector("#other") &&
      window.originalDraft===document.querySelector("#draft") && document.activeElement.id==='draft'));
    revision='terminal';
    await page.clock.runFor(15001);
    await page.waitForFunction(()=>document.querySelector('[data-goal-watch]').dataset.goalActive==='0');
    const terminalPolls=polls;
    await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
    await page.clock.runFor(30001);
    assert.equal(polls,terminalPolls);
    assert.deepEqual(errors,[]);console.log('PASS: unchanged state no reload; changed status only; focused draft and unrelated elements preserved');
  } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});

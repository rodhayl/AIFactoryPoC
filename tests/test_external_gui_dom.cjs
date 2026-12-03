// Real synthetic HTML and shipped JS. No network, native browser or live submission.
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const root=path.resolve(process.argv[2]);
const script=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
const pages=['machines/local-primary/jobs/index.html','machines/local-primary/jobs/preview/index.html','external-schedule-preview/index.html'];
(async()=>{let groups=0,network=0;
for(const file of pages){
 const dom=new JSDOM(fs.readFileSync(path.join(root,file),'utf8'),{url:'https://h.test/'+file.replace('index.html','')+'#remote-job-form',runScripts:'outside-only'});
 const w=dom.window,d=w.document,errors=[];
 w.fetch=()=>{network++;throw new Error('No network expected')};w.addEventListener('error',e=>errors.push(e.message));w.eval(script);
 assert.equal(errors.length,0);groups++;
 const form=d.querySelector('form[data-remote-schedule-form]')||d.querySelector('form[action="/machines/local-primary/jobs"]');assert.ok(form);
 const key=form.elements.request_key.value;assert.ok(key);assert.equal(form.querySelectorAll('[name=request_key]').length,1);groups++;
 if(file===pages[0]){
  assert.equal(form.getAttribute('action'),'/machines/local-primary/jobs/preview');
  assert.equal(form.querySelector('[name=confirm_send]'),null);assert.equal(form.elements.target.value,'aio|codex|native-thread');groups++;
  form.elements.title.value='Unsent <draft>';form.elements.instructions.value='Line one\nLine two & á';
  form.elements.delivery.value='now';form.elements.kind.value='daily';
  form.elements.start.value='2028-01-01T08:00';form.elements.times.value='09:00, 17:30';
  form.querySelector('[name=weekdays][value="0"]').checked=true;
  form.querySelector('[name=weekdays][value="2"]').checked=true;
  form.elements.activate.checked=true;
  form.elements.delivery.dispatchEvent(new w.Event('change',{bubbles:true}));
  assert.ok(form.elements.start.disabled);groups++;
  form.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
  const data=new w.FormData(form);
  assert.equal(data.get('start'),'2028-01-01T08:00');assert.equal(data.get('times'),'09:00, 17:30');
  assert.deepEqual(data.getAll('weekdays'),['0','2']);assert.equal(data.get('activate'),'yes');
  assert.equal(data.get('instructions'),'Line one\nLine two & á');assert.equal(data.get('request_key'),key);groups++;
  form.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
  assert.deepEqual(new w.FormData(form).getAll('weekdays'),['0','2']);groups++;
  w.dispatchEvent(new w.Event('pageshow'));
  assert.equal(form.querySelectorAll('[data-remote-schedule-mirror]').length,0);
  form.elements.delivery.value='schedule';form.elements.delivery.dispatchEvent(new w.Event('change',{bubbles:true}));
  assert.equal(form.elements.start.disabled,false);assert.equal(form.elements.start.value,'2028-01-01T08:00');groups++;
 }else{
  const confirm=form.elements.confirm_send;assert.ok(confirm.required);assert.equal(confirm.checked,false);
  const edit=form.querySelector('[formaction="/machines/local-primary/jobs/form"]');assert.ok(edit);assert.equal(edit.formNoValidate,true);groups++;
  const before=[...new w.FormData(form)];
  form.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));await new Promise(r=>setTimeout(r,5));
  assert.equal(edit.disabled,true);w.dispatchEvent(new w.Event('pageshow'));assert.equal(edit.disabled,false);
  assert.deepEqual([...new w.FormData(form)],before);assert.equal(form.elements.request_key.value,key);groups++;
 }
 assert.ok(!JSON.stringify({...w.sessionStorage}).includes('Line one'));groups++;
 dom.window.close();
}
assert.equal(network,0);console.log(JSON.stringify({status:'PASS',groups,fixtures:pages.length,network_calls:network}));
})().catch(error=>{console.error(error);process.exit(1)});

const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const dir=path.resolve(process.argv[2]);let checks=0;
(async()=>{for(const name of ['new','edit','channel']){
 const dom=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'https://hub.test/bridges',runScripts:'outside-only'}),w=dom.window,d=w.document;
 w.eval(fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8'));
 for(const form of d.querySelectorAll('form')){
  assert.equal(form.method,'post');assert.ok(form.elements.csrf.value);checks+=2;
  for(const input of form.querySelectorAll('input:not([type=hidden]),select')){
   assert.ok(input.closest('label')||input.labels.length,input.name);checks++;
  }
  const before=[...form.querySelectorAll('input[type=hidden]')].map(i=>i.name+':'+i.value);
  form.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));await new Promise(r=>setTimeout(r,3));
  const button=form.querySelector('button[type=submit]');assert.ok(button.disabled);checks++;
  w.dispatchEvent(new w.Event('pageshow'));assert.equal(button.disabled,false);checks++;
  assert.deepEqual([...form.querySelectorAll('input[type=hidden]')].map(i=>i.name+':'+i.value),before);checks++;
 }
 if(name!=='channel'){
  assert.ok(d.querySelector('[name=confirm_scope]').required);assert.equal(d.querySelector('[name=confirm_scope]').checked,false);checks+=2;
  assert.equal(d.querySelector('[name=scope]').value,'application_tests');checks++;
  assert.ok(d.body.textContent.includes('Guardar deshabilitado'));checks++;
  if(name==='edit'){assert.ok(d.querySelector('[name=project_id]').readOnly);checks++;}
 }else{
  const probe=d.querySelector('form[action$="/probe"]');assert.ok(probe);checks++;
  assert.equal(probe.elements.confirm_write.checked,false);checks++;
  assert.ok(d.body.textContent.includes('Habilitar admisión Git'));checks++;
 }
 assert.equal(w.sessionStorage.length,0);checks++;dom.window.close();
}console.log(JSON.stringify({status:'PASS',checks,fixtures:3,scope:'synthetic DOM, no layout/network/native acceptance'}));})().catch(e=>{console.error(e);process.exit(1)});

const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const dir=path.resolve(process.argv[2]),js=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
(async()=>{let checks=0;
for(const name of ['unconfigured','configured','prepared','uncertain']){
 const dom=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'https://hub.test/machines/linux',runScripts:'outside-only'}),w=dom.window,d=w.document;
 const add=d.querySelector('[data-add-bindings-command]');assert.ok(add);assert.match(add.textContent,/--add-bindings/);checks+=2;
 assert.ok(d.body.textContent.includes('AIO_REMOTE_LINUX_'));checks++;
 w.eval(js);let forms=[...d.querySelectorAll('[data-remote-admin] form')];
 assert.equal(forms.length,name==='unconfigured'?0:name==='prepared'?2:1);checks++;
 for(const f of forms){
  assert.equal(f.method,'post');assert.ok(f.elements.csrf.value);checks+=2;
  assert.equal(f.elements.confirm_ssh.checked,false);assert.ok(f.elements.confirm_ssh.required);checks+=2;
  for(const input of f.querySelectorAll('input:not([type=hidden]),select')){assert.ok(input.closest('label')||input.labels.length,input.name);checks++;}
  const saved=[...f.elements].filter(e=>e.type==='hidden').map(e=>e.name+':'+e.value);
  const button=f.querySelector('button[type=submit]');f.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
  await new Promise(r=>setTimeout(r,5));assert.equal(button.disabled,true);checks++;
  w.dispatchEvent(new w.Event('pageshow'));assert.equal(button.disabled,false);checks++;
  assert.deepEqual([...f.elements].filter(e=>e.type==='hidden').map(e=>e.name+':'+e.value),saved);checks++;
 }
 if(name==='prepared'){const f=forms[1];assert.equal(f.elements.expected_sha.value,'');assert.equal(f.elements.expected_sha.pattern,'[0-9a-f]{40}');assert.ok(f.elements.expected_plan.value);assert.equal(f.elements.confirm_effect.checked,false);checks+=4;}
 if(name==='uncertain'){assert.ok(d.querySelector('[data-remote-admin]').textContent.includes('No repitas Aplicar'));assert.equal(d.querySelectorAll('[data-remote-admin] form[action$="/apply"]').length,0);checks+=2;}
 assert.equal(w.sessionStorage.length,0);checks++;dom.window.close();
}
console.log(JSON.stringify({status:'PASS',checks,fixtures:4,scope:'synthetic DOM; no layout, network or native acceptance'}));
})().catch(e=>{console.error(e);process.exit(1)});

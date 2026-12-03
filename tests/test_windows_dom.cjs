// Execute the actual shipped app.js in jsdom against real server-rendered fixtures.
// This covers DOM behavior, not Chromium layout or visual acceptance.
// JSDOM_PATH may point to an isolated jsdom@26.1.0 installation.
const {JSDOM,VirtualConsole}=require(process.env.JSDOM_PATH||'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const root=path.resolve(process.argv[2]);
const app=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
const results=[];
function doc(name){
 const virtualConsole=new VirtualConsole();let reloads=0;
 virtualConsole.on('jsdomError',e=>{if(e.message.includes('navigation'))reloads++;else throw e;});
 const dom=new JSDOM(fs.readFileSync(path.join(root,name+'.html'),'utf8'),{url:'http://localhost/',runScripts:'outside-only',pretendToBeVisual:true,virtualConsole});
 const callbacks=[];dom.window.setInterval=cb=>callbacks.push(cb);
 return {dom,w:dom.window,callbacks,reloads:()=>reloads};
}
for(const [name,expected] of [['new','STALE TITLE'],['returned','Correct title']]){
 const {w,dom}=doc(name);
 w.sessionStorage.setItem('orq-draft:new',JSON.stringify({base:'',fields:[['title','STALE TITLE'],['tz','Invalid/Zone']]}));
 w.eval(app);
 assert.equal(w.document.querySelector('[name=title]').value,expected);
 if(name==='returned'){
   assert.equal(w.document.querySelector('[name=tz]').value,'Europe/Madrid');
   assert.equal(JSON.parse(w.sessionStorage.getItem('orq-draft:new')).fields.find(([k])=>k==='tz')[1],'Europe/Madrid');
 }
 results.push({case:name==='new'?'get-restores-unsaved-draft':'post-preserves-authoritative-values',status:'PASS'});dom.window.close();
}
{
 const {w,dom,callbacks,reloads}=doc('tasks');w.eval(app);assert.equal(callbacks.length,1);const tick=callbacks[0];
 for(const selector of ['nav a','button','select','input[type=search]']){
   const el=w.document.querySelector(selector);el.focus();assert.equal(w.document.activeElement,el);tick();assert.equal(reloads(),0);
 }
 const custom=w.document.createElement('span');custom.tabIndex=0;w.document.body.appendChild(custom);custom.focus();tick();assert.equal(reloads(),0);
 custom.blur();tick();assert.equal(reloads(),1);
 const q=w.document.querySelector('input[type=search]');q.value='unsaved';q.dispatchEvent(new w.Event('input',{bubbles:true}));tick();assert.equal(reloads(),1);
 results.push({case:'timer-pauses-for-link-button-input-select-custom-focus-and-dirty-filters',status:'PASS'});dom.window.close();
}
console.log(JSON.stringify({status:'PASS',engine:'jsdom 26.1.0, not a layout browser',results},null,2));

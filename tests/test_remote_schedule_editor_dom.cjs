// Real HTML + shipped CSS/JS: computed display regression, not native browser layout acceptance.
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const root=path.resolve(process.argv[2]),script=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
const styles=['ui.css','app.css'].map(name=>fs.readFileSync(path.resolve(__dirname,'../orchestrator/static',name),'utf8'));
(async()=>{let checks=0;
for(const name of ['edit','clone','invalid','stale']){
 const dom=new JSDOM(fs.readFileSync(path.join(root,name+'.html'),'utf8'),{url:'https://h.example:9443/machines/linux/schedules/s1/'+name,runScripts:'outside-only'}),w=dom.window,d=w.document,errors=[];
 for(const css of styles){const style=d.createElement('style');style.textContent=css;d.head.append(style);}
 w.addEventListener('error',e=>errors.push(e.message));w.eval(script);assert.equal(errors.length,0);checks++;
 const form=d.querySelector('form[data-remote-schedule-editor]');assert.ok(form);checks++;
 assert.equal(form.elements.delivery.value,'schedule');checks++;
 const identity=['request_key','base_revision','csrf'].map(k=>form.elements[k].value);
 assert.ok(identity.every(Boolean));checks++;
 assert.equal(form.querySelectorAll('[name="request_key"]').length,1);checks++;
 for(const el of form.querySelectorAll('input:not([type="hidden"]),textarea,select')){assert.ok(el.closest('label')||el.labels.length,el.name);checks++;}
 if(name==='clone'){assert.equal(form.elements.activate.checked,false);checks++;}
 for(const kind of ['once','interval','daily']){
   form.elements.kind.value=kind;form.elements.kind.dispatchEvent(new w.Event('change',{bubbles:true}));
   for(const group of form.querySelectorAll('[data-remote-kinds]')){
     const active=group.dataset.remoteKinds.split(' ').includes(kind);assert.equal(group.hidden,!active);checks++;
     assert.equal(w.getComputedStyle(group).display==='none',!active, name+': '+kind+' / '+group.dataset.remoteKinds+' computed display');checks++;
     if(active){assert.notEqual(w.getComputedStyle(group).visibility,'hidden');checks++;}
     for(const el of group.querySelectorAll('input,select,textarea')){assert.equal(el.disabled,!active);checks++;}
   }
   assert.deepEqual(['request_key','base_revision','csrf'].map(k=>form.elements[k].value),identity);checks++;
 }
 assert.equal(w.sessionStorage.length,0);checks++;
 const submit=form.querySelector('button[type="submit"]');form.dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));await new Promise(r=>setTimeout(r,5));assert.equal(submit.disabled,true);checks++;
 w.dispatchEvent(new w.Event('pageshow'));assert.equal(submit.disabled,false);checks++;
 assert.deepEqual(['request_key','base_revision','csrf'].map(k=>form.elements[k].value),identity);checks++;
 if(name==='invalid'||name==='stale'){assert.match(form.elements.title.value,/Borrador/);checks++;}
 dom.window.close();
}
console.log(JSON.stringify({status:'PASS',remote_editor_dom_checks:checks,fixtures:4,dispatches:0}));
})().catch(e=>{console.error(e);process.exit(1)});

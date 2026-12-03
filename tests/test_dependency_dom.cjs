// Real inert server HTML and shipped JS. DOM semantics, not native visual QA.
const {JSDOM} = require(process.env.JSDOM_PATH || 'jsdom');
const fs=require('fs'), path=require('path'), assert=require('node:assert/strict');
const dir=path.resolve(process.argv[2]);
const app=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
const html=fs.readFileSync(path.join(dir,'edit.html'),'utf8');
const identity=JSON.parse(fs.readFileSync(path.join(dir,'identity.json'),'utf8'));
const results=[];
function open({saved, run=true}={}) {
  const dom=new JSDOM(html,{url:'https://h.example:9443/schedules/'+identity.sid+'/edit',runScripts:'outside-only'});
  const w=dom.window, doc=w.document, form=doc.querySelector('form[data-draft]');
  if(saved) w.sessionStorage.setItem('orq-draft:'+form.dataset.draft,saved);
  if(run) w.eval(app);
  return {dom,w,doc,form,select:form.elements.namedItem('depends_on'),search:doc.querySelector('[data-dependency-search]')};
}
function query(d, value) {
  d.search.value=value; d.search.dispatchEvent(new d.w.Event('input',{bubbles:true}));
}
function chosen(d) {return [...new d.w.FormData(d.form).getAll('depends_on')];}
function test(name, fn) {try{fn();results.push({name,status:'PASS'});}catch(e){results.push({name,status:'FAIL',error:e.message});}}
test('without_js_complete_catalogue_and_old_selection_work',()=>{
  const d=open({run:false}); assert.equal(d.select.options.length,206);
  assert.deepEqual(chosen(d),[identity.old]);
  assert.equal(d.doc.querySelector('[data-dependency-tools]').hidden,true);d.w.close();
});
test('accent_insensitive_search_preserves_selected_and_matching_options',()=>{
  const d=open();query(d,'verificacion util');
  const visible=[...d.select.options].filter(o=>!o.hidden);
  assert.deepEqual(visible.map(o=>o.value),[identity.old]);
  assert.match(d.doc.querySelector('[data-dependency-count]').textContent,/1 de 206/);
  assert.deepEqual(chosen(d),[identity.old]);d.w.close();
});
test('search_newer_task_keeps_unmatched_old_selection_and_ids',()=>{
  const d=open(), before=[...d.select.options];query(d,'new-204');
  assert.equal([...d.select.options].filter(o=>!o.hidden).length,2);
  assert.deepEqual(chosen(d),[identity.old]);
  assert(before.every((option,index)=>d.select.options[index]===option));
  assert([...d.select.options].every(option=>!option.disabled));d.w.close();
});
test('no_matches_is_explicit_without_clearing_selection',()=>{
  const d=open();query(d,'no-such-task');
  assert.match(d.doc.querySelector('[data-dependency-count]').textContent,/0 de 206/);
  assert.equal([...d.select.options].filter(o=>!o.hidden).length,1);
  assert.deepEqual(chosen(d),[identity.old]);d.w.close();
});
test('clear_filter_restores_full_catalogue_without_selecting_more',()=>{
  const d=open();query(d,'new-204');query(d,'');
  assert.equal([...d.select.options].filter(o=>!o.hidden).length,206);
  assert.deepEqual(chosen(d),[identity.old]);d.w.close();
});
test('explicit_add_and_remove_are_retained_in_the_tab_draft',()=>{
  const d=open();query(d,'new-204');
  const added=[...d.select.options].find(o=>o.textContent.includes('new-204'));
  added.selected=true;d.select.dispatchEvent(new d.w.Event('change',{bubbles:true}));
  let saved=d.w.sessionStorage.getItem('orq-draft:'+d.form.dataset.draft);
  assert.equal(JSON.parse(saved).fields.filter(([name])=>name==='depends_on').length,2);
  d.w.close();const restored=open({saved});
  assert.deepEqual(new Set(chosen(restored)),new Set([identity.old,added.value]));
  query(restored,'new-204');
  const old=[...restored.select.options].find(o=>o.value===identity.old);
  old.selected=false;restored.select.dispatchEvent(new restored.w.Event('change',{bubbles:true}));
  assert.equal(old.hidden,true);assert.deepEqual(chosen(restored),[added.value]);
  restored.w.close();
});
test('filter_never_enters_submission_or_changes_form_identity',()=>{
  const d=open();const before=new d.w.FormData(d.form);
  query(d,'no-such-task');const after=new d.w.FormData(d.form);
  assert.deepEqual([...after.entries()],[...before.entries()]);
  assert(![...after.keys()].some(key=>key.includes('search')));d.w.close();
});
test('history_restoration_reapplies_filter_without_losing_selection',()=>{
  const d=open();query(d,'no-such-task');d.w.dispatchEvent(new d.w.Event('pageshow'));
  assert.deepEqual(chosen(d),[identity.old]);
  assert.equal([...d.select.options].filter(o=>!o.hidden).length,1);d.w.close();
});
test('unavailable_id_in_draft_is_preserved_on_get_and_next_edit',()=>{
  const d=open(), saved=JSON.parse(d.w.sessionStorage.getItem('orq-draft:'+d.form.dataset.draft) || 'null') ||
    {base:d.form.dataset.base,fields:[...new d.w.FormData(d.form).entries()]};
  const missing='t0123456789';
  saved.fields=saved.fields.filter(([name])=>name!=='depends_on');saved.fields.push(['depends_on',missing]);
  d.w.close();const restored=open({saved:JSON.stringify(saved)});
  assert.deepEqual(chosen(restored),[missing]);
  assert.match([...restored.select.selectedOptions][0].textContent,/Dependencia no disponible/);
  restored.form.elements.namedItem('title').dispatchEvent(new restored.w.Event('input',{bubbles:true}));
  const next=JSON.parse(restored.w.sessionStorage.getItem('orq-draft:'+restored.form.dataset.draft));
  assert.deepEqual(next.fields.filter(([name])=>name==='depends_on'),[['depends_on',missing]]);
  restored.w.close();
});
test('unavailable_draft_label_is_text_not_markup_and_is_deduplicated',()=>{
  const d=open(), hostile='"><img src=x onerror=alert(1)>';
  const saved={base:d.form.dataset.base,fields:[['depends_on',hostile],['depends_on',hostile]]};
  d.w.close();const restored=open({saved:JSON.stringify(saved)});
  assert.deepEqual(chosen(restored),[hostile]);assert.equal(restored.doc.querySelector('img'),null);
  assert.match([...restored.select.selectedOptions][0].textContent,/Dependencia no disponible/);
  restored.w.close();
});
console.log(JSON.stringify({engine:'jsdom; no native layout/Windows claim',results},null,2));
process.exitCode=results.some(x=>x.status==='FAIL')?1:0;

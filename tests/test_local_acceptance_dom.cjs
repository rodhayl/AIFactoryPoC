// Real rendered inert fixtures; jsdom does not claim native Windows/visual QA.
const {JSDOM}=require(process.env.JSDOM_PATH || 'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const app=fs.readFileSync(process.argv[2],'utf8'),dir=process.argv[3],results=[];
function open(name,saved=null,navigation='navigate') {
 const d=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'https://h.example:9443/',runScripts:'outside-only'});
 if(saved)d.window.sessionStorage.setItem('orq-draft:new',saved);
 Object.defineProperty(d.window.performance,'getEntriesByType',{value:()=>[{type:navigation}]});
 d.window.eval(app);return d;
}
function check(name,fn){try{fn();results.push({name,status:'PASS'});}catch(e){results.push({name,status:'FAIL',error:e.message});}}
check('opt_in_default_off_and_checkbox_saved_on_get_reload',()=>{
 const d=open('new');const f=d.window.document.querySelector('[name=acceptance_required]');assert(!f.checked);
 f.checked=true;f.dispatchEvent(new d.window.Event('change',{bubbles:true}));
 const saved=d.window.sessionStorage.getItem('orq-draft:new');assert(JSON.parse(saved).fields.some(([k,v])=>k==='acceptance_required'&&v==='1'));
 const r=open('new',saved,'reload');assert(r.window.document.querySelector('[name=acceptance_required]').checked);d.window.close();r.window.close();
});
check('unchecking_draft_does_not_restore_acceptance_by_accident',()=>{
 const d=open('new');const f=d.window.document.querySelector('[name=acceptance_required]');f.checked=true;f.dispatchEvent(new d.window.Event('input',{bubbles:true}));
 f.checked=false;f.dispatchEvent(new d.window.Event('input',{bubbles:true}));
 const saved=d.window.sessionStorage.getItem('orq-draft:new');const r=open('new',saved,'reload');assert(!r.window.document.querySelector('[name=acceptance_required]').checked);d.window.close();r.window.close();
});
check('authoritative_post_preserves_explicit_opt_in_and_preview_hidden_field',()=>{
 const stale=JSON.stringify({base:'',fields:[['title','old'],['acceptance_required','0']]});
 const d=open('returned',stale);assert(d.window.document.querySelector('[name=acceptance_required]').checked);d.window.close();
 const p=open('preview');assert.equal(p.window.document.querySelector('[name=acceptance_required]').value,'1');p.window.close();
});
check('pending_human_form_requires_each_criterion_note_and_csrf',()=>{
 const d=open('pending'),doc=d.window.document;const form=doc.querySelector('form[action$="/acceptance"]');
 assert.equal(form.querySelector('[name=choice]').value,'accepted');
 assert(form.querySelector('[name=csrf]').value);assert(form.querySelector('[name=fingerprint]').value.match(/^[0-9a-f]{64}$/));
 assert(form.querySelector('[name=checked_criteria]').required);assert(!form.querySelector('[name=checked_criteria]').checked);
 assert(form.querySelector('[name=note]').required);assert(!form.checkValidity());
 form.querySelector('[name=checked_criteria]').checked=true;form.querySelector('[name=note]').value='Artefacto comprobado';assert(form.checkValidity());d.window.close();
});
check('accepted_has_revocation_no_reaccept_button_and_note_is_text',()=>{
 const d=open('accepted'),doc=d.window.document;assert.equal(doc.querySelector('[data-acceptance-state]').dataset.acceptanceState,'accepted');
 assert.equal(doc.querySelector('form[action$="/acceptance"] [name=choice]').value,'revoked');
 assert(!doc.querySelector('#local-acceptance script'));assert(doc.querySelector('#local-acceptance').textContent.includes('<script>alert(1)</script>'));d.window.close();
});
check('stale_evidence_visible_and_requires_new_decision',()=>{
 const d=open('stale'),doc=d.window.document;assert.equal(doc.querySelector('[data-acceptance-state]').dataset.acceptanceState,'stale');
 assert.equal(doc.querySelector('form[action$="/acceptance"] [name=choice]').value,'accepted');
 assert(!doc.querySelector('[name=checked_criteria]').checked);d.window.close();
});
console.log(JSON.stringify({engine:'jsdom; synthetic state; no native QA',results},null,2));
process.exitCode=results.some(x=>x.status==='FAIL')?1:0;

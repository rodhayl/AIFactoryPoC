// DOM regression only. Arguments: app.js, directory of real inert HTTP fixtures.
const {JSDOM}=require(process.env.JSDOM_PATH || 'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const app=fs.readFileSync(process.argv[2],'utf8'),dir=process.argv[3],results=[];
function open(name,saved,navigation='navigate',prepare=null){
 const dom=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'http://localhost/',runScripts:'outside-only'});
 if(saved)dom.window.sessionStorage.setItem('orq-draft:new',saved);
 Object.defineProperty(dom.window.performance,'getEntriesByType',{value:navigation===null?undefined:(kind)=>kind==='navigation'?[{type:navigation}]:[]});
 if(prepare)prepare(dom.window);
 dom.window.eval(app);return dom;
}
function title(d){return d.window.document.querySelector('[name=title]').value;}
function save(d){return d.window.sessionStorage.getItem('orq-draft:new');}
function test(name,fn){try{fn();results.push({name,status:'PASS'});}catch(e){results.push({name,status:'FAIL',error:e.message});}}
const stale=JSON.stringify({base:'',fields:[['title','Stale old draft'],['tz','Invalid/Zone']]});
test('a_new_authoritative_post_beats_old_draft',()=>{
 const d=open('returned',stale);assert.equal(title(d),'Server corrected title');d.window.close();
});
let retained;
test('reloading_same_post_preserves_newer_local_edit',()=>{
 const a=open('returned');const el=a.window.document.querySelector('[name=title]');
 el.value='Newer local edit';el.dispatchEvent(new a.window.Event('input',{bubbles:true}));
 retained=save(a);a.window.close();const b=open('returned',retained,'reload');
 assert.equal(title(b),'Newer local edit');
 assert.equal(JSON.parse(save(b)).fields.find(([k])=>k==='title')[1],'Newer local edit');b.window.close();
});
test('different_post_still_beats_previous_local_draft',()=>{
 const d=open('next_post',retained);assert.equal(title(d),'Next server correction');d.window.close();
});
test('fresh_get_still_restores_draft',()=>{
 const d=open('new',stale);assert.equal(title(d),'Stale old draft');d.window.close();
});
test('back_forward_same_response_preserves_local_edit',()=>{
 const d=open('returned',retained,'back_forward');assert.equal(title(d),'Newer local edit');d.window.close();
});
test('new_post_with_identical_server_values_is_still_authoritative',()=>{
 const d=open('returned',retained,'navigate');assert.equal(title(d),'Server corrected title');d.window.close();
});
test('absent_navigation_api_does_not_assume_reload',()=>{
 const d=open('returned',retained,null);assert.equal(title(d),'Server corrected title');d.window.close();
});
test('new_csrf_survives_reload_restore',()=>{
 const d=open('returned',retained,'reload',w=>w.document.querySelector('[name=csrf]').value='new-synthetic-csrf');
 assert.equal(title(d),'Newer local edit');assert.equal(d.window.document.querySelector('[name=csrf]').value,'new-synthetic-csrf');d.window.close();
});
test('different_request_key_never_restores_previous_context',()=>{
 const d=open('returned',retained,'reload',w=>w.document.querySelector('[name=request_key]').value='new-synthetic-request-key');
 assert.equal(title(d),'Server corrected title');assert.equal(d.window.document.querySelector('[name=request_key]').value,'new-synthetic-request-key');d.window.close();
});
test('different_base_revision_never_restores_previous_context',()=>{
 const d=open('returned',retained,'reload',w=>w.document.querySelector('form[data-draft]').dataset.base='99.1');
 assert.equal(title(d),'Server corrected title');d.window.close();
});
console.log(JSON.stringify({engine:'jsdom; no layout or native browser claim',results},null,2));
process.exitCode=results.some(x=>x.status==='FAIL')?1:0;

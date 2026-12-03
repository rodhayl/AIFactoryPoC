'use strict';
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {JSDOM}=require('jsdom');
const root=process.argv[2], script=fs.readFileSync(path.join(__dirname,'../orchestrator/static/app.js'),'utf8');
const routes=JSON.parse(fs.readFileSync(path.join(root,'routes.json'),'utf8'));
let groups=0;
function page(name,hash='',saved=null){
 const d=new JSDOM(fs.readFileSync(path.join(root,name+'.html'),'utf8'),{url:'https://qa.invalid'+routes[name]+hash,runScripts:'outside-only'});
 if(saved)d.window.sessionStorage.setItem('orq-sections:'+routes[name],JSON.stringify(saved));
 d.window.setInterval=()=>0;d.window.eval(script);return d;
}
for(const name of Object.keys(routes)){
 const dom=page(name),doc=dom.window.document;
 assert.equal(doc.querySelectorAll('h1').length,1);
 assert(!doc.title.includes('<'));
 const ids=[...doc.querySelectorAll('[id]')].map(e=>e.id);assert.equal(new Set(ids).size,ids.length);
 for(const form of doc.forms){assert(!form.querySelector('form'));if(form.method==='post')assert.equal(form.querySelectorAll('input[name=csrf]').length,1);}
 if(name!=='schedule')assert.equal(doc.querySelectorAll('[data-phase]').length,4);
 dom.window.close();groups++;
}
{
 const dom=page('done','#request'),doc=dom.window.document;
 assert(doc.querySelector('#request-details').open);
 assert(!doc.querySelector('#output-details').open);
 assert(!doc.querySelector('#history-details').open);
 doc.querySelector('#request-details').open=false;
 doc.querySelector('a[href$="#request"]').click();
 assert(doc.querySelector('#request-details').open,'same hash must reveal closed ancestor');
 dom.window.close();groups++;
}
{
 const dom=page('done','',{'output-details':true,'technical-details':true});
 assert(dom.window.document.querySelector('#output-details').open);
 assert(dom.window.document.querySelector('#technical-details').open);
 dom.window.close();groups++;
}
{
 const dom=page('review','#review-prepare'),doc=dom.window.document;
 assert(doc.querySelector('#review-prepare').open);
 const history=doc.querySelector('#review-history'),form=doc.querySelector('#review-prepare');
 assert(history.compareDocumentPosition(form)&dom.window.Node.DOCUMENT_POSITION_FOLLOWING);
 assert.equal(doc.querySelectorAll('form[action$="/reviews/preview"]').length,1);
 dom.window.close();groups++;
}
{
 const dom=page('queued'),doc=dom.window.document;
 assert(doc.querySelector('#output-details').open);assert(!doc.querySelector('#technical-details').open);
 assert(!doc.querySelector('[data-component=next-step]').closest('details'), 'next action remains outside optional technical details');
 assert(doc.querySelector('[data-component=next-step]').textContent.includes('pausados'));
 dom.window.close();groups++;
}
{
 const dom=page('decision'),doc=dom.window.document;
 assert.deepEqual([...doc.querySelectorAll('form[action$="/decide"] input[name=choice]')].map(input=>input.value).sort(), ['confirm_sent','recheck','resend']);
 assert(!doc.querySelector('form[action$="/decide"] input[name=choice][value=cancel]'), 'uncertain send never offers unsafe pre-send cancellation');
 assert(doc.querySelector('#execution-decision'));
 dom.window.close();groups++;
}
console.log(JSON.stringify({passed_groups:groups,fixtures:Object.keys(routes).length,network_calls:0}));

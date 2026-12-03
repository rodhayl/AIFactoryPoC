// Actual shipped settings.js on real synthetic HTTP fixtures. DOM, not geometry.
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const fixture=path.resolve(process.argv[2]),root=path.resolve(process.argv[3]||path.join(__dirname,'..'));
const script=fs.readFileSync(path.join(root,'orchestrator/static/settings.js'),'utf8');
const results=[];
function load(name){
 const d=new JSDOM(fs.readFileSync(path.join(fixture,name+'.html'),'utf8'),{url:'https://synthetic.invalid/settings',runScripts:'outside-only'});
 const w=d.window; w.fetch=()=>{throw Error('No network')};w.XMLHttpRequest=function(){throw Error('No XHR')};
 const storage=()=>{throw Error('No local credential/draft storage')};
 for(const key of ['localStorage','sessionStorage']) Object.defineProperty(w,key,{get:storage});
 w.eval(script); const form=w.document.querySelector('form[data-model-settings]');
 return {w,d,form,f:n=>form.elements.namedItem(n),change(n,v,kind='change'){form.elements.namedItem(n).value=v;form.elements.namedItem(n).dispatchEvent(new w.Event(kind,{bubbles:true}));}};
}
function run(name,fn){const x=load(name==='new-default'?'new':'edited');try{fn(x);results.push({name,passed:true})}finally{x.d.window.close()}}
run('new-default',({f})=>{assert.equal(f('provider').value,'jev');assert.equal(f('mode').value,'systemone');assert.equal(f('model').value,'jev-latest');assert.equal(f('api_base').value,'https://api.typesafe.ai');assert.equal(f('api_base').readOnly,true)});
run('load-retains-explicit-reference',({f})=>{assert.equal(f('key_env').value,'AIORQ_MODEL_SYNTHETIC_HTTP');assert.equal(f('model').value,'anthropic/claude-sonnet-4-5');assert.equal(f('mode').value,'completion');});
run('same-family-retains-reference',({f,change})=>{change('model','anthropic/claude-other','input');assert.equal(f('key_env').value,'AIORQ_MODEL_SYNTHETIC_HTTP');assert.equal(f('api_base').value,'https://api.anthropic.com')});
run('family-switch-clears-reference',({f,change})=>{change('model','groq/synthetic-model','input');assert.equal(f('key_env').value,'');assert.equal(f('api_base').value,'https://api.groq.com/openai/v1');assert.equal(f('mode').value,'completion')});
run('unknown-family-is-pending',({f,change})=>{change('model','bedrock/synthetic-model','input');assert.equal(f('mode').value,'unavailable');assert.equal(f('api_base').value,'');assert.equal(f('key_env').value,'');assert.ok([...f('mode').options].filter(o=>!o.disabled).every(o=>o.value==='unavailable'))});
run('provider-switch-clears-reference',({f,change})=>{change('provider','openai');assert.equal(f('key_env').value,'');assert.equal(f('api_base').value,'https://api.openai.com/v1');assert.equal(f('api_base').readOnly,true)});
run('local-endpoint-editable-and-simulator-isolated',({f,change})=>{change('provider','local_openai');assert.equal(f('api_base').readOnly,false);assert.equal(f('mode').value,'completion');change('provider','simulated');assert.equal(f('mode').value,'simulated');assert.equal(f('api_base').value,'');assert.equal(f('key_env').value,'')});
console.log(JSON.stringify({groups:results.length,results},null,2));

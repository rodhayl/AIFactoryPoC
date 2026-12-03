// Socket-free behavioral test for the production script. Browser acceptance is goal_watch.cjs.
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
let rev='a', calls=0, reads=0;
let mark={dataset:{goalWatch:'a',goalActive:'1',goalUrl:'/goals/one/revision'}};
class Part {
  constructor(key,value){this.dataset={goalLive:key};this.innerHTML=value;this.childNodes=[value];}
  matches(){return false}
  contains(x){return this===x||x?.part===this}
  querySelectorAll(){return []}
  replaceChildren(...s){this.innerHTML=s.join('');this.childNodes=s}
}
const parts=['work','summary','deliveries'].map(k=>new Part(k,k+'-a'));
const editor={part:parts[0],value:'',closest(s){return s==='form'?{}:this.part}};
let cb={},pump;
const doc={hidden:false,activeElement:null,querySelector:()=>mark,querySelectorAll:()=>parts,addEventListener:(k,f)=>{cb[k]=f}};
const C={document:doc,window:{getSelection:()=>({isCollapsed:true})},location:{pathname:'/goals/one'},
  setInterval:(f)=>{pump=f;return 1},clearInterval:()=>{},setTimeout:(f)=>f(),
  DOMParser:class {parseFromString(){return {querySelector:(sel)=>sel==='[data-goal-watch]'?{dataset:{...mark.dataset,goalWatch:rev}}:new Part('x',sel.match(/"(.+)"/)[1]+'-'+rev)}}},
  fetch:async(url,options)=>{if(url.endsWith('/revision')){calls++;return {status:options.headers['If-None-Match']==='"'+rev+'"'?304:204,headers:{get:()=>'"'+rev+'"'}}}
    reads++;return {ok:true,text:async()=>''}}
};
vm.runInNewContext(fs.readFileSync(path.resolve(__dirname,'../../orchestrator/static/goal-watch.js'),'utf8'),C);
(async()=>{await pump();assert.equal(reads,0);editor.value='unsaved';doc.activeElement=editor;cb.input({target:editor});
  rev='b';await pump();assert.equal(parts[1].innerHTML,'summary-b');assert.equal(parts[2].innerHTML,'deliveries-b');
  assert.equal(parts[0].innerHTML,'work-a');assert.equal(editor.value,'unsaved');assert.equal(doc.activeElement,editor);
  await pump();assert.equal(reads,1);doc.hidden=true;await pump();assert.equal(calls,3);
  console.log('PASS conditional reads, bounded DOM updates, preserved unsaved input/focus, hidden tab idle.');
})().catch(e=>{console.error(e);process.exitCode=1});

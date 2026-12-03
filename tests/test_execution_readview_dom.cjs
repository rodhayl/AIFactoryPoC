const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const dir=path.resolve(process.argv[2]),identity=JSON.parse(fs.readFileSync(path.join(dir,'identity.json'),'utf8'));
const js=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8'),results=[];
for(const [name,url]of Object.entries(identity.pages))for(const run of [false,true]){
 let dom;
 try{
  dom=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'https://h.example:9443'+url,runScripts:'outside-only'});
  const w=dom.window,d=w.document;if(run)w.eval(js);
  assert.equal(d.querySelectorAll('h1').length,1);assert.equal(d.querySelectorAll('form form').length,0);
  assert.match(d.body.textContent,/interpretable/);assert(!d.body.textContent.includes('PRIVATE_EXECUTION_MARKER'));
  if(name==='decision'){
   assert.equal(d.querySelectorAll('form[action$="/decide"]').length,0);
   assert(d.getElementById('execution-history'));assert.match(d.body.textContent,/no se inventan opciones/);
  }
  if(name==='receipt'){
   assert.match(d.getElementById('result').textContent,/Recibo no interpretable/);
   assert(!d.getElementById('result').textContent.includes('comprobación técnica superada'));
  }
  if(name==='board'){
   assert.match(d.body.textContent,/Healthy fixture/);
   assert(d.querySelector('a[href="/jobs/'+identity.receipt+'"]'));assert(d.querySelector('a[href="/jobs/'+identity.decision+'"]'));
  }
  for(const table of d.querySelectorAll('table'))assert(table.closest('[role="region"][aria-label][tabindex="0"]'));
  results.push({name:name+(run?' with JS':' without JS'),status:'PASS'});
 }catch(e){results.push({name:name+(run?' with JS':' without JS'),status:'FAIL',error:e.message});}
 finally{if(dom)dom.window.close();}
}
console.log(JSON.stringify({scope:'HTTP and DOM semantics, not native visual QA',results},null,2));
if(results.some(x=>x.status!=='PASS'))process.exitCode=1;

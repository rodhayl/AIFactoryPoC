// Semantic DOM checks on actual inert HTTP pages; no native layout claim.
const {JSDOM}=require(process.env.JSDOM_PATH||'jsdom');
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const dir=path.resolve(process.argv[2]),id=JSON.parse(fs.readFileSync(path.join(dir,'identity.json'),'utf8'));
const js=fs.readFileSync(path.resolve(__dirname,'../orchestrator/static/app.js'),'utf8');
const results=[];
for(const name of ['list','board','agenda','home','detail','edit']){
  for(const run of [false,true]){
    const label=name+(run?' with JS':' without JS');
    let dom;
    try{
      dom=new JSDOM(fs.readFileSync(path.join(dir,name+'.html'),'utf8'),{url:'https://h.example:9443/schedules/'+id.bad,runScripts:'outside-only'});
      const w=dom.window,d=w.document;if(run)w.eval(js);
      assert.equal(d.querySelectorAll('h1').length,1);
      assert.equal(d.querySelectorAll('form form').length,0);
      assert.match(d.body.textContent,/interpretable/);
      if(['board','agenda','home'].includes(name)){
        assert.match(d.body.textContent,/no se calculan fechas futuras/);
        assert(d.querySelector('a[href="/schedules/'+id.bad+'"]'));
      }
      if(name==='list') assert.match(d.body.textContent,/Healthy schedule fixture/);
      if(name==='detail'){
        const forms=[...d.querySelectorAll('form')];assert.equal(forms.length,1);
        assert.equal(forms[0].getAttribute('action'),'/schedules/'+id.bad+'/action/pause');
        assert.equal(forms[0].method,'post');assert(forms[0].elements.namedItem('csrf').value);
        assert.equal(d.querySelectorAll('input[name="kind"],form[data-draft]').length,0);
        assert.equal(d.querySelectorAll('a[href$="/edit"]').length,0);
        assert.match(d.body.textContent,/no repara los datos/);
      }
      if(name==='edit'){
        assert.equal(d.querySelectorAll('form[data-draft]').length,0);
        assert(d.querySelector('a[href="/schedules/'+id.bad+'"]'));
        assert.match(d.body.textContent,/valores sustituidos/);
      }
      for(const table of d.querySelectorAll('table'))assert(table.closest('[role="region"][aria-label][tabindex="0"]'));
      results.push({name:label,status:'PASS'});
    }catch(e){results.push({name:label,status:'FAIL',error:e.message});}
    finally{if(dom)dom.window.close();}
  }
}
console.log(JSON.stringify({scope:'HTTP+DOM semantics, not native visual QA',results},null,2));
if(results.some(x=>x.status!=='PASS'))process.exitCode=1;

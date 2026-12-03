const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const os=require('node:os');
const path=require('node:path');
const http=require('node:http');
const {check}=require('../../scripts/check_browser_download.cjs');
(async()=>{
  const dir=await fs.mkdtemp(path.join(os.tmpdir(),'aio-download-'));
  const server=http.createServer((req,res)=>{
    if(req.url==='/audio'){
      res.writeHead(200,{'Content-Disposition':'attachment; filename=track.wav'});res.end('known client bytes');
    } else if(req.url==='/wrong') res.end('<button onclick="this.textContent=\'Descarga completada\'">Descargar</button>');
    else res.end('<a href="/audio" download>Descargar</a>');
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const base='http://127.0.0.1:'+server.address().port;
  try {
    const trial={url:base+'/wrong',steps:[],download_button:'button',output_dir:dir,timeout_ms:1400};
    await assert.rejects(check(trial),/Timeout/);
    assert.deepEqual(await fs.readdir(dir),[]);
    const ok=await check({...trial,url:base,download_button:'a',timeout_ms:8000});
    assert.equal(ok.event,'download');assert.equal(ok.download_count,1);
    assert.equal(await fs.readFile(ok.download_path,'utf8'),'known client bytes');
    console.log('PASS: un mensaje de éxito sin descarga falla; Chromium guarda sólo los bytes entregados.');
  } finally {server.close(); await fs.rm(dir,{force:true,recursive:true});}
})().catch(e=>{console.error(e.message);process.exitCode=1;});

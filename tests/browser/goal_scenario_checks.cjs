// Run with the same Chromium and Playwright as the executor's package tests.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const {createServer} = require('node:http');
const os = require('node:os');
const path = require('node:path');
const {check} = require('../../scripts/check_browser_download.cjs');

async function main() {
  const server = createServer((request, response) => {
    if (request.url === '/file') {
      response.writeHead(200, {'Content-Disposition':'attachment; filename="test.txt"'});
      return response.end('archivo');
    }
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end('<select id="choice"><option>Lista A</option><option>Lista B</option></select>' +
      '<button id="open" onclick="document.querySelector(\'#items\').hidden=false">Abrir</button>' +
      '<p id="items" hidden>Pista B</p><a href="/file">Guardar</a>');
  });
  const output = await fs.mkdtemp(path.join(os.tmpdir(), 'aio-browser-'));
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const url = 'http://127.0.0.1:' + server.address().port;
    const steps = [
      {action:'assert',kind:'count',selector:'#choice option',expected:2},
      {action:'assert',kind:'visible',selector:'#items',expected:false},
      {action:'click',selector:'#open'},
      {action:'assert',kind:'text',selector:'#items',expected:'Pista B'},
      {action:'assert',kind:'downloads',expected:0},
    ];
    const receipt = await check({url, mode:'observe', steps});
    assert.deepEqual(receipt.checks.map(row => row.actual), [2, false, 'Pista B', 0]);
    assert.equal(receipt.download_count, 0);
    await assert.rejects(check({url, mode:'observe', steps:[
      {action:'assert',kind:'count',selector:'#choice option',expected:3},
    ]}), /no coincide/);
    const download = await check({url,steps,download_button:'a',output_dir:output});
    assert.equal(download.bytes, 7);
    assert.equal(download.download_count, 1);
    console.log('PASS · mediciones visibles, fallo de cardinalidad y descarga');
  } finally {
    server.close();
    await fs.rm(output, {recursive:true,force:true});
  }
}
main().catch(error => {console.error(error);process.exitCode=1;});

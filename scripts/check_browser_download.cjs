// Run in the executor's own test environment against its extracted package.
const fs = require('node:fs/promises');
const path = require('node:path');
const crypto = require('node:crypto');
const { chromium } = require(process.env.AIO_PLAYWRIGHT || 'playwright');

async function check(scenario) {
  const origin = new URL(scenario.url);
  if (origin.protocol !== 'http:' || !['127.0.0.1','localhost','[::1]'].includes(origin.hostname) ||
      origin.username || origin.password) throw Error('Se requiere una aplicación local de prueba.');
  const browser = await chromium.launch({headless:true, executablePath:process.env.AIO_CHROMIUM || undefined});
  try {
    const page = await browser.newPage({acceptDownloads:true});
    await page.route('**/*', route => {
      const target = new URL(route.request().url());
      return target.origin === origin.origin || target.protocol === 'blob:' ? route.continue() : route.abort();
    });
    const downloads = [];
    page.on('download', event => downloads.push(event));
    await page.goto(origin.href);
    const checks = [];
    for (const step of scenario.steps) {
      if (step.action === 'assert') {
        const locator = step.kind === 'downloads' ? null : page.locator(step.selector);
        const target = locator ? step.selector : 'descargas del navegador';
        let actual;
        const read = async () => {
          switch (step.kind) {
            case 'text': return (await locator.innerText({timeout:5000})).trim();
            case 'count': return locator.count();
            case 'visible': return locator.isVisible();
            case 'checked': return locator.isChecked({timeout:5000});
            case 'downloads': return downloads.length;
            default: throw Error('Comparación de navegador desconocida.');
          }
        };
        const until = Date.now() + 5000;
        do {
          actual = await read();
          if (actual === step.expected) break;
          await new Promise(resolve => setTimeout(resolve,100));
        } while (Date.now() < until);
        if (actual !== step.expected) throw Error('El control no coincide con lo esperado: '+target);
        checks.push({kind:step.kind,target,expected:step.expected,actual});
        continue;
      }
      const control = page.locator(step.selector);
      if (step.action === 'fill') await control.fill(step.value);
      else if (step.action === 'click') await control.click();
      else if (step.action === 'select') await control.selectOption(step.value);
      else if (step.action === 'check') await control.check();
      else if (step.action === 'visible') await control.waitFor({state:'visible'});
      else throw Error('Acción de navegador desconocida.');
    }
    if (downloads.length) throw Error('El navegador recibió una descarga antes de la selección final.');
    if (scenario.mode === 'goal') {
      // Read the approved target independently of any assertion supplied with the interaction steps.
      const {goal,phase,attempt,source_sha256,check,input,action,target,source_type} = scenario.observation;
      if (![source_sha256,check].every(x => typeof x === 'string' && /^[a-f0-9]{64}$/.test(x)) ||
          !Number.isSafeInteger(attempt) || attempt < 1 || !['controlled','real'].includes(source_type) ||
          ![goal,phase,input,action,target].every(x => typeof x === 'string' && x.trim()))
        throw Error('Falta la identidad de la prueba aprobada.');
      const locator = page.locator(target);
      await locator.waitFor({state:'visible',timeout:5000});
      const actual = (await locator.innerText({timeout:5000})).trim();
      return {goal,phase,attempt,source_sha256,check,input,action,target,source_type,actual,browser:browser.version()};
    }
    if (scenario.mode === 'observe') {
      if (!checks.some(check => check.kind !== 'downloads')) throw Error('Falta una comprobación de la interfaz.');
      return {event:'observation',browser:'Chromium '+browser.version(),download_count:downloads.length,checks};
    }
    if (scenario.mode && scenario.mode !== 'download') throw Error('Modo de navegador desconocido.');
    const [download] = await Promise.all([
      page.waitForEvent('download',{timeout:scenario.timeout_ms || 90000}),
      page.locator(scenario.download_button).click(),
    ]);
    if (await download.failure()) throw Error('El navegador no recibió el archivo completo.');
    // A fresh output prevents a second run from certifying a file left by an earlier one.
    const directory = await fs.mkdtemp(path.join(scenario.output_dir,'received-'));
    const output = path.join(directory,path.basename(download.suggestedFilename()));
    await download.saveAs(output);
    const bytes = await fs.readFile(output);
    if (!bytes.length || downloads.length !== 1) throw Error('Se esperaba una única descarga no vacía.');
    return {event:'download',checks,browser:'Chromium '+browser.version(),download_count:downloads.length,
      download_path:output, bytes:bytes.length, sha256:crypto.createHash('sha256').update(bytes).digest('hex')};
  } finally { await browser.close(); }
}

module.exports = {check};
if (require.main === module) (async () => {
  const trial = JSON.parse(await fs.readFile(process.argv[2],'utf8'));
  const recorded = await check(trial);
  await fs.writeFile(process.argv[3],JSON.stringify(recorded,null,2)+'\n',{flag:'wx'});
})().catch(e => { console.error(e.message); process.exitCode=1; });

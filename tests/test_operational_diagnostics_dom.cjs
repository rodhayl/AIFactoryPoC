'use strict';
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const dir = process.argv[2];
let checks = 0;
function check(ok, msg) { assert.ok(ok, msg); checks++; }
const operation = new JSDOM(fs.readFileSync(path.join(dir, 'operation.html'), 'utf8')).window.document;
const trace = new JSDOM(fs.readFileSync(path.join(dir, 'trace.html'), 'utf8')).window.document;
for (const d of [operation, trace]) {
  check(d.documentElement.lang === 'es', 'Spanish document');
  check(d.querySelector('h1') && d.querySelector('main#content'), 'Heading and main landmark');
  check(!d.body.textContent.includes('private endpoint'), 'Raw error hidden');
  check(!d.body.textContent.includes('another private error'), 'Raw repeated error hidden');
  check(!d.body.textContent.includes('Private recovery details'), 'Raw recovery details hidden');
  check(!d.querySelector('[data-refresh]'), 'No automatic refresh or network probes');
  check([...d.querySelectorAll('a')].every(a => a.getAttribute('href')), 'No dead placeholder links');
  const ids = [...d.querySelectorAll('[id]')].map(x => x.id);
  check(ids.length === new Set(ids).size, 'IDs unique');
}
check(operation.querySelector('form[action="/queue/pause"][method="post"] input[name="csrf"]'), 'Existing guarded queue action retained');
check(operation.querySelector('form[action="/operation"][method="get"] select[name="project"]'), 'Filter remains local GET');
check(operation.querySelector('select[name="project"]').closest('label'), 'Filter has accessible label');
check(operation.querySelectorAll('[data-diagnostic-job]').length === 4, 'Every fixture job shown once');
check(operation.querySelector('[data-diagnostic-job] a[href$="#execution-history"]'), 'Error next step opens history');
check(operation.querySelectorAll('a[href$="#execution-history"]').length >= 2, 'Uncertain next step opens history, not absent decision');
check(operation.querySelectorAll('a[href^="/diagnostics/jobs/"]').length === 4, 'One trace link per job');
check(!trace.querySelector('form'), 'Trace cannot replay or mutate');
check(trace.querySelector('a[href^="/api/diagnostics/jobs/"]'), 'Sanitized JSON available');
check(trace.querySelector('.table-scroll[tabindex="0"][role="region"]'), 'Trace table accessible scroll region');
check(trace.querySelectorAll('tbody tr').length === 3, 'Consecutive errors grouped, request and recovery retained');
check(trace.querySelectorAll('tbody tr')[1].lastElementChild.textContent === '2', 'Repeated count explicit');
check(trace.body.textContent.includes('timeout'), 'Safe error category visible');
check(trace.body.textContent.includes('no reintenta') || trace.body.textContent.includes('sin repetir'), 'No blind retry guidance');
console.log(JSON.stringify({checks, status:'PASS', pages:2}, null, 2));

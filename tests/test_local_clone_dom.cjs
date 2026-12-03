// DOM behavior on actual server-rendered fixtures; not native browser/layout QA.
const {JSDOM} = require(process.env.JSDOM_PATH || 'jsdom');
const fs = require('fs'), path = require('path'), assert = require('node:assert/strict');
const app = fs.readFileSync(process.argv[2], 'utf8'), dir = process.argv[3], results = [];
function open(name, storage = {}, navigation = 'navigate') {
  const dom = new JSDOM(fs.readFileSync(path.join(dir, name + '.html'), 'utf8'), {url: 'https://fixture.invalid/', runScripts: 'outside-only'});
  for (const [key, value] of Object.entries(storage)) dom.window.sessionStorage.setItem(key, value);
  Object.defineProperty(dom.window.performance, 'getEntriesByType', {value: () => [{type: navigation}]});
  dom.window.eval(app);
  return dom;
}
function form(d) { return d.window.document.querySelector('form[data-draft]'); }
function field(d, name) { return form(d).querySelector(`[name="${name}"]`); }
function storage(d) { return Object.fromEntries(Object.keys(d.window.sessionStorage).map(k => [k, d.window.sessionStorage.getItem(k)])); }
function change(d, name, value) { const el = field(d, name); el.value = value; el.dispatchEvent(new d.window.Event('input', {bubbles: true})); }
function test(name, run) { try { run(); results.push({name, status: 'PASS'}); } catch (error) { results.push({name, status: 'FAIL', error: error.message}); } }
let saved, draftKey, requestKey;
test('clone_draft_identity_and_raw_fields_survive_reload', () => {
  const d = open('clone');
  draftKey = 'orq-draft:' + form(d).dataset.draft;
  requestKey = field(d, 'request_key').value;
  assert.match(draftKey, /^orq-draft:clone:s[0-9a-f]+:/);
  change(d, 'title', 'Local unsent copy'); saved = storage(d); d.window.close();
  const r = open('clone', saved, 'reload');
  assert.equal(field(r, 'title').value, 'Local unsent copy');
  assert.equal(field(r, 'request_key').value, requestKey);
  assert.equal(field(r, 'acceptance_required').checked, true); r.window.close();
});
test('clone_isolated_from_new_edit_and_second_clone', () => {
  for (const name of ['new', 'edit', 'other']) {
    const d = open(name, saved);
    assert.notEqual(field(d, 'title').value, 'Local unsent copy');
    assert.notEqual('orq-draft:' + form(d).dataset.draft, draftKey); d.window.close();
  }
});
test('preview_return_server_values_win_over_unsent_draft', () => {
  const d = open('returned', saved);
  assert.equal(field(d, 'title').value, 'Corrected clone');
  assert.equal(field(d, 'request_key').value, requestKey);
  assert.equal(field(d, 'base_revision').value, '1.1');
  change(d, 'title', 'New local edit'); saved = storage(d); d.window.close();
});
test('reload_of_return_restores_local_edits_not_stale_server_response', () => {
  const d = open('returned', saved, 'reload');
  assert.equal(field(d, 'title').value, 'New local edit'); d.window.close();
});
test('later_preview_return_is_authoritative', () => {
  const d = open('next_return', saved);
  assert.equal(field(d, 'title').value, 'New server correction'); d.window.close();
});
test('clone_preview_only_offers_paused_save_and_safe_cancel', () => {
  const d = open('preview'), doc = d.window.document;
  const f = doc.querySelector('form[action$="/clone"]'); assert.ok(f);
  assert.equal(f.querySelector('[name="activate"]'), null);
  assert.ok([...f.querySelectorAll('button')].some(b => b.textContent === 'Guardar copia pausada'));
  const cancel = [...f.querySelectorAll('a')].find(a => a.textContent === 'Cancelar copia');
  assert.equal(cancel.getAttribute('href'), '/schedules/' + f.querySelector('[name="clone_sid"]').value);
  d.window.close();
});
test('successful_save_clears_only_matching_clone_draft', () => {
  const extra = {...saved, 'orq-draft:new': JSON.stringify({base: '', fields: [['title', 'Keep new']]}),
    'orq-draft:clone:another:request': 'keep unrelated copy', 'orq-draft:edit:another': 'keep unrelated edit'};
  const d = open('saved', extra);
  assert.equal(d.window.sessionStorage.getItem(draftKey), null);
  for (const key of Object.keys(extra).filter(k => k !== draftKey)) assert.equal(d.window.sessionStorage.getItem(key), extra[key]);
  d.window.close();
});
test('browser_history_reenables_only_submit_buttons_disabled_by_guard', () => {
  const d = open('preview');
  const buttons = [...d.window.document.querySelectorAll('button[type="submit"]')];
  buttons[0].disabled = true; buttons[0].dataset.busy = '1';
  buttons[1].disabled = true;
  d.window.dispatchEvent(new d.window.Event('pageshow'));
  assert.equal(buttons[0].disabled, false); assert.equal(buttons[1].disabled, true); d.window.close();
});
console.log(JSON.stringify({engine: 'jsdom; no native browser or layout claim', results}, null, 2));
process.exitCode = results.some(r => r.status === 'FAIL') ? 1 : 0;

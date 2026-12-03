// Real server HTML + shipped JS. DOM semantics only, not native layout acceptance.
const {JSDOM} = require(process.env.JSDOM_PATH || 'jsdom');
const fs = require('fs'), path = require('path'), assert = require('node:assert/strict');
const root = path.resolve(process.argv[2]);
const app = fs.readFileSync(path.resolve(__dirname, '../orchestrator/static/app.js'), 'utf8');
const checks = [];
function doc(name, {draft, navigation} = {}) {
  const dom = new JSDOM(fs.readFileSync(path.join(root, name + '.html'), 'utf8'), {
    url:'https://h.example:9443/schedules/new', runScripts:'outside-only', pretendToBeVisual:true
  });
  const w = dom.window, form = w.document.querySelector('form[data-draft]');
  if (draft) w.sessionStorage.setItem('orq-draft:' + form.dataset.draft, JSON.stringify(draft));
  if (navigation) w.performance.getEntriesByType = () => [{type:navigation}];
  w.eval(app);
  return {dom,w,form, field:name=>form.elements.namedItem(name)};
}
function choose(d, kind) {
  d.form.querySelector(`[name=kind][value=${kind}]`).checked = true;
  d.form.querySelector(`[name=kind][value=${kind}]`).dispatchEvent(new d.w.Event('change', {bubbles:true}));
}
function onlyKind(d, kind) {
  for (const group of d.form.querySelectorAll('[data-schedule-kinds]')) {
    const active = group.dataset.scheduleKinds.split(' ').includes(kind);
    assert.equal(group.hidden, !active);
    for (const field of group.querySelectorAll('input,select,textarea')) assert.equal(field.disabled, !active);
  }
}
function submit(d) {
  d.form.dispatchEvent(new d.w.Event('submit', {bubbles:true,cancelable:true}));
  return new d.w.FormData(d.form);
}
for (const [name, kind] of [['new','once'],['daily','daily'],['error','daily'],['returned','daily'],['edit','interval']]) {
  const d=doc(name); onlyKind(d, kind); assert.equal(d.field('csrf').disabled, false);
  checks.push({case:`${name}-shows-only-selected-kind`,status:'PASS'}); d.dom.window.close();
}
{
  const d=doc('daily'); const values={run_at:d.field('run_at').value,times:d.field('times').value,interval_n:d.field('interval_n').value};
  const key=d.field('request_key').value, csrf=d.field('csrf').value;
  choose(d,'interval');onlyKind(d,'interval');choose(d,'once');onlyKind(d,'once');choose(d,'daily');onlyKind(d,'daily');
  for(const [name,value] of Object.entries(values)) assert.equal(d.field(name).value,value);
  const stored=JSON.parse(d.w.sessionStorage.getItem('orq-draft:new'));
  for(const [name,value] of Object.entries(values)) assert.equal(stored.fields.find(([n])=>n===name)[1],value);
  assert.equal(stored.fields.some(([n])=>n==='csrf'),false);assert.equal(d.field('csrf').value,csrf);assert.equal(d.field('request_key').value,key);
  assert.deepEqual(stored.fields.filter(([n])=>n==='weekdays').map(([,v])=>v),['0','2']);
  checks.push({case:'toggle-preserves-all-values-draft-key-and-csrf-boundary',status:'PASS'});d.dom.window.close();
}
{
  const d=doc('daily');choose(d,'interval');d.field('interval_n').value='0';
  assert.equal(d.field('interval_n').checkValidity(),false);choose(d,'daily');
  assert.equal(d.field('interval_n').disabled,true);assert.equal(d.field('interval_n').checkValidity(),true);
  const first=submit(d), second=submit(d);
  for(const [name,value] of [['interval_n','0'],['run_at','2026-11-25T11:00'],['times','09:30']]) {
    assert.deepEqual(first.getAll(name),[value]);assert.deepEqual(second.getAll(name),[value]);
  }
  assert.deepEqual(first.getAll('weekdays'),['0','2']);
  choose(d,'interval');const third=submit(d);assert.deepEqual(third.getAll('interval_n'),['0']);
  assert.equal(d.field('interval_n').disabled,false);assert.equal(d.field('interval_n').checkValidity(),false);
  checks.push({case:'irrelevant-invalid-control-does-not-block-and-mirrors-never-duplicate',status:'PASS'});d.dom.window.close();
}
{
  const d=doc('new',{draft:{base:'',fields:[['kind','daily'],['times','18:20'],['interval_n','9'],['run_at','2026-12-01T12:00'],['weekdays','4']]}});
  onlyKind(d,'daily'); assert.equal(d.field('times').value,'18:20');choose(d,'once');assert.equal(d.field('run_at').value,'2026-12-01T12:00');
  choose(d,'interval');assert.equal(d.field('interval_n').value,'9');
  checks.push({case:'restored-tab-draft-selects-correct-panel-before-interaction',status:'PASS'});d.dom.window.close();
}
{
  const d=doc('edit');const base=d.field('base_revision').value, key=d.field('request_key').value;
  choose(d,'daily');d.field('times').value='10:45';d.field('times').dispatchEvent(new d.w.Event('input',{bubbles:true}));
  const stored=JSON.parse(d.w.sessionStorage.getItem('orq-draft:'+d.form.dataset.draft));
  assert.equal(stored.base,base);assert.equal(d.field('base_revision').value,base);assert.equal(d.field('request_key').value,key);
  assert.equal(d.form.querySelector('select[name=project]').value,'demo');assert.equal(d.form.querySelector('select[name=project]').disabled,true);assert.deepEqual(new d.w.FormData(d.form).getAll('project'),['demo']);
  checks.push({case:'edit-preserves-concurrency-identity-and-disabled-project',status:'PASS'});d.dom.window.close();
}
console.log(JSON.stringify({status:'PASS',engine:'jsdom 26.1.0, not a layout browser',groups:checks.length,checks},null,2));

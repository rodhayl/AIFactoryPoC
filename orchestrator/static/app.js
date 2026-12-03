"use strict";
// Double-submit guard: disable this form's buttons while its request is in flight. Only buttons
// disabled here are re-enabled when the page comes back from history or the back/forward cache;
// a re-submit of a restored page stays safe server-side (request key / base revision).
document.addEventListener("submit", (e) => {
  const buttons = e.target.querySelectorAll("button[type=submit]:not([disabled])");
  setTimeout(() => buttons.forEach((b) => { b.disabled = true; b.dataset.busy = "1"; }), 0);
});
window.addEventListener("pageshow", () => {
  for (const b of document.querySelectorAll("button[data-busy]")) { b.disabled = false; delete b.dataset.busy; }
});

// Schedule form drafts, per tab (sessionStorage), so a reload keeps the values and the form identity
// (request key; for edits, the revision the form was opened on).
const DRAFT = "orq-draft:";
const SKIP = new Set(["csrf", "sid", "clone_sid", "base_revision"]);

function readForm(f) {
  const out = [];
  for (const el of f.elements) {
    if (!el.name || SKIP.has(el.name) || el.hasAttribute("data-schedule-mirror") || (el.disabled && !el.hasAttribute("data-schedule-inactive")) || ["submit", "button"].includes(el.type)) continue;
    if ((el.type === "radio" || el.type === "checkbox") && !el.checked) continue;
    if (el.tagName === "SELECT" && el.multiple) { for (const o of el.selectedOptions) out.push([el.name, o.value]); continue; }
    out.push([el.name, el.value]);
  }
  return out;
}

function writeForm(f, pairs) {
  const by = {};
  for (const [k, v] of pairs) (by[k] = by[k] || []).push(v);
  for (const el of f.elements) {
    if (!el.name || SKIP.has(el.name) || el.hasAttribute("data-schedule-mirror") || (el.disabled && !el.hasAttribute("data-schedule-inactive")) || ["submit", "button"].includes(el.type)) continue;
    const vs = by[el.name] || [];
    if (el.name === 'depends_on' && el.tagName === 'SELECT' && el.multiple) {
      // A draft can retain an unavailable ID after a validation error. Keep it
      // visible and selected on GET/reload too; the server still rejects it.
      const present = new Set([...el.options].map(option => option.value));
      for (const value of vs) if (typeof value === 'string' && !present.has(value)) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = `${value} · Dependencia no disponible: revisa el identificador o retírala expresamente`;
        el.appendChild(option); present.add(value);
      }
    }
    if (el.type === "radio" || el.type === "checkbox") el.checked = vs.includes(el.value);
    else if (el.tagName === "SELECT" && el.multiple) for (const o of el.options) o.selected = vs.includes(o.value);
    else if (vs.length) el.value = vs[0];
    else if (el.type !== "hidden") el.value = "";
  }
}

function loadDraft(key) {
  try { return JSON.parse(sessionStorage.getItem(key) || "null"); } catch { return null; }
}

for (const f of document.querySelectorAll("form[data-draft]")) {
  const key = DRAFT + f.dataset.draft;
  const base = f.dataset.base || "";
  // Identify the original server fields, not the later unsent edits. Reloading the
  // same POST response may restore its draft; a new POST must win even if identical.
  const serverFields = f.dataset.serverValues ? JSON.stringify(readForm(f)) : null;
  const save = () => {
    try { sessionStorage.setItem(key, JSON.stringify({ base, serverFields, fields: readForm(f) })); } catch { /* storage full/off */ }
  };
  const d = loadDraft(key);
  if (f.dataset.serverValues) {
    const navigation = performance.getEntriesByType?.("navigation")[0];
    const returning = navigation && ["reload", "back_forward"].includes(navigation.type);
    if (returning && d && d.base === base && d.serverFields === serverFields) writeForm(f, d.fields);
    save(); // new POST / changed server fields remain authoritative
  } else if (d && d.base === base) {
    writeForm(f, d.fields);
  } else if (d) {
    sessionStorage.removeItem(key);
    const note = document.getElementById("draft-note");
    if (note) { note.textContent = "Se descartó un borrador sin guardar porque partía de otra revisión."; note.hidden = false; }
  }
  f.addEventListener("input", save);
  f.addEventListener("change", save);
  f.addEventListener("submit", save);
}

// Search the complete dependency catalogue locally. Never rebuild/detach options,
// disable selected values or mutate their selection: drafts and form submission
// retain the same IDs even while a filter hides other tasks. Without JS all tasks
// remain available in the native multi-select.
for (const picker of document.querySelectorAll('[data-dependency-picker]')) {
  const search = picker.querySelector('[data-dependency-search]');
  const select = picker.querySelector('select[name="depends_on"]');
  const count = picker.querySelector('[data-dependency-count]');
  const tools = picker.querySelector('[data-dependency-tools]');
  if (!search || !select || !count || !tools) continue;
  const fold = text => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('es');
  const update = () => {
    const query = fold(search.value.trim());
    let matches = 0, selected = 0;
    for (const option of select.options) {
      const match = !query || fold(option.textContent).includes(query);
      if (match) matches++;
      if (option.selected) selected++;
      option.hidden = !match && !option.selected;
    }
    count.textContent = `${matches} de ${select.options.length} tareas coinciden. ${selected} seleccionadas, siempre visibles.`;
  };
  tools.hidden = false;
  search.addEventListener('input', update);
  select.addEventListener('change', update);
  window.addEventListener('pageshow', update);
  update();
}

// Progressive enhancement: show only the chosen schedule fields. Keep inactive
// values in the tab draft and submitted form, without hidden validation blockers.
for (const form of document.querySelectorAll("form[data-draft]")) {
  const groups = [...form.querySelectorAll("[data-schedule-kinds]")];
  if (!groups.length) continue;
  const updateScheduleFields = () => {
    const kind = form.querySelector('[name="kind"]:checked')?.value;
    for (const group of groups) {
      const inactive = !group.dataset.scheduleKinds.split(" ").includes(kind);
      group.hidden = inactive;
      for (const el of group.querySelectorAll("input,select,textarea")) {
        if (inactive && !el.disabled) { el.disabled = true; el.setAttribute("data-schedule-inactive", ""); }
        else if (!inactive && el.hasAttribute("data-schedule-inactive")) {
          el.disabled = false; el.removeAttribute("data-schedule-inactive");
        }
      }
    }
  };
  form.addEventListener("change", e => { if (e.target.name === "kind") updateScheduleFields(); });
  // Disabled controls avoid validating irrelevant fields. Hidden mirrors preserve
  // them through preview/return without changing the server's selected-kind rules.
  form.addEventListener("submit", () => {
    for (const el of form.querySelectorAll("[data-schedule-mirror]")) el.remove();
    for (const el of form.querySelectorAll("[data-schedule-inactive]")) {
      if (!el.name || ((el.type === "checkbox" || el.type === "radio") && !el.checked)) continue;
      const values = el.tagName === "SELECT" && el.multiple ? [...el.selectedOptions].map(o => o.value) : [el.value];
      for (const value of values) {
        const mirror = document.createElement("input");
        mirror.type = "hidden"; mirror.name = el.name; mirror.value = value;
        mirror.setAttribute("data-schedule-mirror", ""); form.appendChild(mirror);
      }
    }
  });
  updateScheduleFields();
  window.addEventListener("pageshow", updateScheduleFields);
}

// A saved schedule ends the drafts that produced it.
for (const s of document.querySelectorAll("[data-saved-sid]")) {
  const n = loadDraft(DRAFT + "new");
  if (n && s.dataset.savedKey && n.fields.some(([k, v]) => k === "request_key" && v === s.dataset.savedKey)) {
    sessionStorage.removeItem(DRAFT + "new");
  }
  // Clone draft names include the source and stable request key, matching its create_key.
  // Only the completed copy is cleared; new/edit and other clone drafts are independent.
  if (s.dataset.savedKey?.startsWith("clone:")) sessionStorage.removeItem(DRAFT + s.dataset.savedKey);
  const ek = DRAFT + "edit:" + s.dataset.savedSid;
  const e = loadDraft(ek);
  if (e && e.base !== s.dataset.savedRevision) sessionStorage.removeItem(ek);
}

// Agent dialogs and latest output sit at the end of the capture.
for (const p of document.querySelectorAll("pre.tail")) p.scrollTop = p.scrollHeight;
// Do not discard filter or priority edits when a live view refreshes.
let pendingFormEdits = false;
for (const form of document.querySelectorAll("form[method=get], form[data-dirty-guard]")) {
  form.addEventListener("input", () => { pendingFormEdits = true; });
  form.addEventListener("change", () => { pendingFormEdits = true; });
}
const every = Number(document.body.dataset.refresh || 0);
if (every > 0) {
  setInterval(() => {
    const a = document.activeElement;
    const interacting = a && (a.isContentEditable || ["INPUT", "TEXTAREA", "SELECT", "BUTTON", "A", "SUMMARY"].includes(a.tagName)
      || a.matches("[tabindex]:not([tabindex='-1'])"));
    const dirty = [...document.querySelectorAll("textarea, input[type=text]")].some((x) => x.value);
    if (!interacting && !dirty && !pendingFormEdits && !document.hidden) location.reload();
  }, every * 1000);
}


// Progressive disclosure: anchors reveal their destination even inside a closed
// section. Preserve open sections per tab/path through live refresh, not globally.
const sectionKey = 'orq-sections:' + location.pathname;
let sectionState = {};
try { sectionState = JSON.parse(sessionStorage.getItem(sectionKey) || '{}') || {}; } catch { /* storage unavailable */ }
for (const section of document.querySelectorAll('details[data-remember-open][id]')) {
  if (Object.prototype.hasOwnProperty.call(sectionState, section.id)) section.open = !!sectionState[section.id];
  section.addEventListener('toggle', () => {
    sectionState[section.id] = section.open;
    try { sessionStorage.setItem(sectionKey, JSON.stringify(sectionState)); } catch { /* storage unavailable */ }
  });
}
function revealWorkflowAnchor() {
  let id;
  try { id = decodeURIComponent(location.hash.slice(1)); } catch { return; }
  const target = id && document.getElementById(id);
  if (!target && /^delivery-[a-f0-9]{64}$/.test(id) &&
      document.querySelector('[data-delivery-history]')) {
    const detail = new URL(location.href);
    if (!detail.searchParams.has('delivery')) {
      detail.searchParams.delete('deliveries');
      detail.searchParams.delete('page');
      detail.searchParams.set('delivery', id.slice('delivery-'.length));
      location.replace(detail.href);
    }
    return;
  }
  if (!target) return;
  for (let el = target; el; el = el.parentElement) if (el.tagName === 'DETAILS') el.open = true;
  target.scrollIntoView?.({ block: 'start' });
}
window.addEventListener('hashchange', revealWorkflowAnchor);
window.addEventListener('pageshow', revealWorkflowAnchor);
// Clicking the current hash does not emit hashchange, but must still reveal it.
document.addEventListener('click', e => {
  const link = e.target.closest?.('a[href]');
  if (link && link.pathname === location.pathname && link.hash && link.hash === location.hash) revealWorkflowAnchor();
});
revealWorkflowAnchor();

// Remote work uses the existing scheduler, not a second clock. Inactive time
// fields must not block an immediate queue request or a different schedule kind.
// Values stay in the DOM/request only; no remote instructions/identity enter draft storage.
for (const form of document.querySelectorAll("form[data-remote-schedule-form]")) {
  const clearMirrors = () => {
    for (const el of form.querySelectorAll("[data-remote-schedule-mirror]")) el.remove();
  };
  const update = () => {
    clearMirrors();
    const scheduled = form.querySelector('[name="delivery"]')?.value === "schedule";
    const kind = form.querySelector('[name="kind"]')?.value;
    for (const group of form.querySelectorAll("[data-remote-schedule],[data-remote-kinds]")) {
      const inactive = !scheduled || (group.dataset.remoteKinds && !group.dataset.remoteKinds.split(" ").includes(kind));
      group.hidden = Boolean(inactive);
      for (const el of group.querySelectorAll("input,select,textarea")) {
        if (inactive && !el.disabled) { el.disabled = true; el.dataset.remoteDisabled = "1"; }
        else if (!inactive && el.dataset.remoteDisabled) { el.disabled = false; delete el.dataset.remoteDisabled; }
      }
    }
  };
  form.addEventListener("change", e => { if (["delivery", "kind"].includes(e.target.name)) update(); });
  // Only controls disabled by this enhancement are mirrored. Preserve their
  // unsent values through preview/back without changing selected-kind validation,
  // including repeated weekdays and unchecked activation staying absent.
  form.addEventListener("submit", () => {
    clearMirrors();
    for (const el of form.querySelectorAll("[data-remote-disabled]")) {
      if (!el.name || ((el.type === "checkbox" || el.type === "radio") && !el.checked)) continue;
      const values = el.tagName === "SELECT" && el.multiple ? [...el.selectedOptions].map(o => o.value) : [el.value];
      for (const value of values) {
        const mirror = document.createElement("input");
        mirror.type = "hidden"; mirror.name = el.name; mirror.value = value;
        mirror.setAttribute("data-remote-schedule-mirror", ""); form.appendChild(mirror);
      }
    }
  });
  window.addEventListener("pageshow", update);
  update();
}

// Explicit reading density, never hides warnings or actions and makes no request.
for (const button of document.querySelectorAll('[data-reading-toggle]')) {
  const scope = document.getElementById(button.dataset.readingToggle);
  if (!scope) continue;
  button.hidden = false;
  const sections = [...scope.querySelectorAll('details[data-reading-detail]')];
  const sync = () => {
    const expanded = sections.length > 0 && sections.every(section => section.open);
    button.setAttribute('aria-expanded', String(expanded));
    button.textContent = expanded ? 'Vista rápida' : 'Mostrar detalles';
  };
  button.addEventListener('click', () => {
    const expand = !sections.every(section => section.open);
    sections.forEach(section => { section.open = expand; });
    sync();
  });
  sections.forEach(section => section.addEventListener('toggle', sync));
  sync();
}

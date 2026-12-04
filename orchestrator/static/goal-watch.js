// Scoped to one private goal. Only changed status sections are replaced.
(() => {
  const watch = document.querySelector("[data-goal-watch]");
  function revealCard() {
    const id=location.hash.slice(1);
    const card=document.getElementById(id)?.querySelector(":scope > details.deliverable");
    if (card) card.open=true;
  }
  window.addEventListener("hashchange", revealCard);
  revealCard();
  if (!watch || watch.dataset.goalActive !== "1") return;
  let stamp = watch.dataset.goalWatch, busy = false, timer, pending=null;
  const edited = new WeakSet();
  const edit = (e) => {
    const part = e.target.closest("[data-goal-live]");
    if (part && (e.target.form || e.target.closest("form"))) edited.add(part);
  };
  document.addEventListener("input", edit);
  document.addEventListener("change", e => {
    edit(e);
    const form = e.target.form;
    if (form?.id !== "draft-plan" || e.target.name !== "one_attempt") return;
    const cycle = form.elements.namedItem("cycle_enable");
    if (cycle) {
      cycle.disabled = e.target.checked;
      if (cycle.disabled) cycle.checked = false;
    }
  });

  function sync(fresh,mark) {
    let deferred = false;
      for (const part of document.querySelectorAll("[data-goal-live]")) {
        const incoming = fresh.querySelector('[data-goal-live="'+part.dataset.goalLive+'"]');
        if (!incoming || part.innerHTML === incoming.innerHTML) continue;
        const sel = window.getSelection();
        if (edited.has(part) || part.contains(document.activeElement) ||
            (sel && !sel.isCollapsed && (part.contains(sel.anchorNode)||part.contains(sel.focusNode)))) {
          deferred=true; continue;
        }
        const opened = new Set([...part.querySelectorAll("details[open]")].map(d=>d.querySelector("summary")?.textContent));
        part.replaceChildren(...incoming.childNodes);
        for (const d of part.querySelectorAll("details")) {
          if (opened.has(d.querySelector("summary")?.textContent)) d.open=true;
        }
      }
      pending=deferred?fresh:null;
      stamp=mark.dataset.goalWatch;
      watch.dataset.goalActive = mark.dataset.goalActive;
      if (watch.dataset.goalActive !== "1") clearInterval(timer);
  }
  document.addEventListener("focusout",()=>setTimeout(()=>{if(pending)sync(pending,pending.querySelector("[data-goal-watch]"));},0));
  async function check() {
    if (busy || document.hidden || watch.dataset.goalActive !== "1") return;
    busy = true;
    try {
      const opts = {credentials:"same-origin",cache:"no-store",redirect:"error"};
      const tag = '"' + stamp + '"';
      const r = await fetch(watch.dataset.goalUrl, {...opts,headers:{"If-None-Match":tag}});
      if (r.status !== 204 || !r.headers.get("ETag") || r.headers.get("ETag") === tag) return;
      const response = await fetch(location.pathname,opts);
      if (!response.ok || document.hidden) return;
      const fresh = new DOMParser().parseFromString(await response.text(),"text/html");
      const mark = fresh.querySelector("[data-goal-watch]");
      if (!mark || mark.dataset.goalUrl !== watch.dataset.goalUrl) return;
      sync(fresh,mark);
    } catch (_) { /* Network/sign-in failures leave the current view and controls intact. */ }
    finally { busy=false; }
  }
  timer=setInterval(check,15000);
  document.addEventListener("visibilitychange",()=>{if (!document.hidden) check();});
})();

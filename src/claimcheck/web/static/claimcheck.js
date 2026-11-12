/* claimcheck: client state that must survive htmx swaps (open video, expanded and ticked takes,
   filters) and the signature handshake used for live updates. No framework. */
(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const S = {
    ticked: new Set(),    // claim ids ticked for checking
    expanded: new Set(),  // claim ids expanded in the open video
    open: null,           // open video id
    sf: null,             // outcome filter (summary legend)
    tf: "all",            // type filter
    focusId: null,
  };

  /* ---------------------------------------------------------------- requests */
  function collectSigs() {
    const sigs = {};
    $$("[data-key]").forEach((el) => { sigs[el.dataset.key] = el.dataset.sig; });
    return sigs;
  }

  document.addEventListener("htmx:configRequest", (e) => {
    S.focusId = document.activeElement && document.activeElement.id ? document.activeElement.id : null;
    if (e.detail.verb !== "post") return;
    const p = e.detail.parameters;
    p.sigs = JSON.stringify(collectSigs());
    if (!("ch" in p)) p.ch = ($("#channel") || { dataset: {} }).dataset.ch || "";
    p.nv = String($$("#videos > li.video").length);
    p.polling = $("#poller[data-polling]") ? "1" : "0";
  });

  document.addEventListener("htmx:sendError", () => {
    const m = $("#add-msg");
    if (m) { m.className = "msg err"; m.textContent = "Нет связи с сервером. Проверьте, что он запущен."; }
  });

  /* ---------------------------------------------------------------- hydrate after swaps */
  let hydrateQueued = false;
  function scheduleHydrate() {
    if (hydrateQueued) return;
    hydrateQueued = true;
    queueMicrotask(() => { hydrateQueued = false; hydrate(); });
  }
  ["htmx:afterSwap", "htmx:oobAfterSwap", "htmx:afterSettle"].forEach((n) =>
    document.addEventListener(n, scheduleHydrate));

  function setExpanded(li, on) {
    li.classList.toggle("expanded", on);
    $(".trow", li).setAttribute("aria-expanded", String(on));
    $(".tbody", li).hidden = !on;
  }

  function syncOpen() {
    $$("#videos > li.video").forEach((li) => {
      const isOpen = li.dataset.vid === S.open;
      li.classList.toggle("open", isOpen);
      $(".vrow", li).setAttribute("aria-expanded", String(isOpen));
      const panel = $(".vpanel", li);
      panel.hidden = !isOpen;
      if (isOpen && !panel.firstElementChild && !panel.dataset.loading) loadPanel(li, panel);
      if (!isOpen && panel.firstElementChild) panel.innerHTML = "";
    });
  }

  function loadPanel(li, panel) {
    panel.dataset.loading = "1";
    const done = () => { delete panel.dataset.loading; };
    htmx.ajax("GET", "/video/" + encodeURIComponent(li.dataset.vid) + "/takes",
      { target: panel, swap: "innerHTML" }).then(done, done);
  }

  function applyFilters() {
    $$("#videos > li.video").forEach((li) => {
      const st = ($(".vstate", li) || { dataset: {} }).dataset.statuses || "";
      li.hidden = !!S.sf && !st.split(" ").includes(S.sf);
    });
    $$(".take").forEach((li) => {
      const okType = S.tf === "all" || li.dataset.type === S.tf;
      const okStatus = !S.sf || li.dataset.status === S.sf;
      li.hidden = !(okType && okStatus);
    });
    $$(".takes").forEach((ul) => {
      const fold = $(".foldbtn", ul);
      const unfold = !!S.sf || (fold && fold.getAttribute("aria-expanded") === "true");
      ul.classList.toggle("unfold", unfold);
      const foldLi = $(".fold", ul);
      if (foldLi) foldLi.hidden = !!S.sf;
    });
    $$("[data-sf]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.sf === S.sf)));
    $$("[data-tf]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.tf === S.tf)));
  }

  function updateBar() {
    const n = S.ticked.size;
    $("#bar").hidden = n === 0;
    $("#bar-n").textContent = String(n);
    $("#bar-m").textContent = String(Math.max(1, Math.ceil(n * 1.5)));
  }

  function hydrate() {
    syncOpen();
    $$(".take").forEach((li) => {
      const id = li.dataset.cid;
      const cb = $(".tick input", li);
      if (cb) cb.checked = S.ticked.has(id); else S.ticked.delete(id);
      setExpanded(li, S.expanded.has(id));
    });
    applyFilters();
    updateBar();
    const active = document.activeElement;
    if (S.focusId && (!active || active === document.body)) {
      const el = document.getElementById(S.focusId);
      if (el) el.focus({ preventScroll: true });
    }
  }

  /* ---------------------------------------------------------------- open video + hash */
  function writeHash() {
    const url = S.open ? "#v=" + encodeURIComponent(S.open) : location.pathname + location.search;
    try { history.replaceState(null, "", url); } catch (_) { /* ignore */ }
  }

  function readHash() {
    const m = /^#v=(.+)$/.exec(location.hash);
    return m ? decodeURIComponent(m[1]) : null;
  }

  function toggleVideo(li) {
    const top = li.getBoundingClientRect().top;
    S.open = S.open === li.dataset.vid ? null : li.dataset.vid;
    S.expanded.clear();
    writeHash();
    syncOpen();
    // keep the clicked row where the finger is, even if a panel above it collapsed
    const shift = li.getBoundingClientRect().top - top;
    if (shift) window.scrollBy(0, shift);
  }

  window.addEventListener("hashchange", () => { S.open = readHash(); S.expanded.clear(); syncOpen(); });

  /* ---------------------------------------------------------------- interaction */
  function toggleTake(li) {
    const id = li.dataset.cid;
    const on = !S.expanded.has(id);
    if (on) S.expanded.add(id); else S.expanded.delete(id);
    setExpanded(li, on);
  }

  function setTick(cb, on) {
    cb.checked = on;
    if (on) S.ticked.add(cb.value); else S.ticked.delete(cb.value);
  }

  document.addEventListener("change", (e) => {
    if (e.target.matches(".tick input")) { setTick(e.target, e.target.checked); updateBar(); }
  });

  document.addEventListener("click", (e) => {
    const t = e.target;
    const ex = t.closest("[data-example]");
    if (ex) { const i = $("#url"); i.value = ex.dataset.example; i.focus(); return; }

    const tf = t.closest("[data-tf]");
    if (tf) { S.tf = tf.dataset.tf; applyFilters(); return; }
    const sf = t.closest("[data-sf]");
    if (sf) { S.sf = S.sf === sf.dataset.sf ? null : sf.dataset.sf; applyFilters(); return; }

    const fold = t.closest(".foldbtn");
    if (fold) {
      fold.setAttribute("aria-expanded", String(fold.getAttribute("aria-expanded") !== "true"));
      applyFilters();
      return;
    }
    if (t.closest('[data-act="tick-all"]')) {
      $$(".vpanel .take:not([hidden]) .tick input").forEach((cb) => setTick(cb, true));
      updateBar();
      return;
    }
    if (t.closest("#bar-clear")) {
      S.ticked.clear();
      $$(".tick input").forEach((cb) => { cb.checked = false; });
      updateBar();
      return;
    }
    if (t.closest("#bar-go")) {
      const ids = Array.from(S.ticked);
      if (!ids.length) return;
      S.ticked.clear();
      $$(".tick input").forEach((cb) => { cb.checked = false; });
      updateBar();
      htmx.ajax("POST", "/check", { target: "#poller", swap: "none", values: { ids: ids.join(",") } });
      return;
    }

    if (t.closest("a, button, label, input, summary")) return;
    const trow = t.closest(".trow");
    if (trow) { toggleTake(trow.closest(".take")); return; }
    const vrow = t.closest(".vrow");
    if (vrow) toggleVideo(vrow.closest(".video"));
  });

  document.addEventListener("keydown", (e) => {
    if (e.target !== e.target.closest(".trow, .vrow")) return;
    const isTake = e.target.classList.contains("trow");
    if (e.key === "Enter") {
      e.preventDefault();
      if (isTake) toggleTake(e.target.closest(".take")); else toggleVideo(e.target.closest(".video"));
    } else if (e.key === " ") {
      e.preventDefault();
      if (isTake) {
        const cb = $(".tick input", e.target);
        if (cb) { setTick(cb, !cb.checked); updateBar(); }
      } else {
        toggleVideo(e.target.closest(".video"));
      }
    }
  });

  document.body.addEventListener("cc-added", () => { const i = $("#url"); if (i) i.value = ""; });

  /* ---------------------------------------------------------------- start */
  document.addEventListener("DOMContentLoaded", () => {
    S.open = readHash();
    hydrate();
    const li = S.open && $$("#videos > li.video").find((x) => x.dataset.vid === S.open);
    if (li && window.scrollY < 5) {
      const r = li.getBoundingClientRect();
      if (r.top > innerHeight - 80) li.scrollIntoView({ block: "start" });
    }
  });
})();

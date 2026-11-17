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
    lim: 30,              // takes shown before «показать ещё»
    jobsOpen: false,      // background-jobs panel
    jobsScroll: 0,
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
    const vl = $(".vpanel .vlist");
    if (vl) { p.view = vl.dataset.view || ""; p.uv = vl.dataset.uv || "0"; }
  });

  function barError(text) {
    const el = $("#bar-err");
    el.textContent = text || "";
    el.hidden = !text;
  }

  const isCheck = (e) => {
    const d = e.detail || {};
    return ((d.pathInfo && d.pathInfo.requestPath) || (d.requestConfig && d.requestConfig.path)) === "/check";
  };

  document.addEventListener("htmx:sendError", (e) => {
    if (isCheck(e)) { barError("Нет связи с сервером. Отметки сохранены, попробуйте ещё раз."); return; }
    const m = $("#add-msg");
    if (m) { m.className = "msg err"; m.textContent = "Нет связи с сервером. Проверьте, что он запущен."; }
  });

  // /check: ticks are dropped only after the server accepted them; on failure they stay and the
  // reason is shown inside the sticky bar.
  document.addEventListener("htmx:afterRequest", (e) => {
    if (!isCheck(e)) return;
    const x = e.detail.xhr;
    if (e.detail.successful) {
      S.ticked.clear();
      $$(".tick input").forEach((cb) => { cb.checked = false; });
      barError("");
      updateBar();
    } else if (x && x.status) {
      barError((x.responseText || "").trim().slice(0, 300) || "Не удалось поставить проверки в очередь.");
    }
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
    // Outcome filter scope: the loaded videos, and the takes of the open video (all of them).
    const vids = $$("#videos > li.video");
    let shown = 0;
    vids.forEach((li) => {
      const st = ($(".vstate", li) || { dataset: {} }).dataset.statuses || "";
      li.hidden = !!S.sf && !st.split(" ").includes(S.sf);
      if (!li.hidden) shown++;
    });
    const note = $("#sfnote");
    if (note) {
      note.hidden = !S.sf;
      if (S.sf) {
        const btn = $('[data-sf="' + S.sf + '"]');
        const lab = btn ? btn.textContent.replace(/\s*\d+\s*$/, "").trim() : S.sf;
        note.textContent = "Показаны только ролики и тейки с итогом «" + lab + "»: " + shown + " из "
          + vids.length + " загруженных роликов. В открытом ролике смотрим все тейки, не только главные.";
      }
    }
    const vl = $(".vpanel .vlist");
    if (S.sf && vl && vl.dataset.view === "main") {
      const all = $('[data-vsw][hx-get$="view=all"]', vl);
      if (all && !vl.dataset.switching) { vl.dataset.switching = "1"; all.click(); }
    }
    $$(".take").forEach((li) => {
      const view = (li.closest(".vlist") || { dataset: {} }).dataset.view;
      const okType = view !== "all" || S.tf === "all" || li.dataset.type === S.tf;
      const okStatus = !S.sf || li.dataset.status === S.sf;
      li.hidden = !(okType && okStatus);
    });
    $$(".takes").forEach((ul) => {
      const fold = $(".foldbtn[aria-expanded]", ul);
      const unfold = !!S.sf || (fold && fold.getAttribute("aria-expanded") === "true");
      ul.classList.toggle("unfold", unfold);
      const foldLi = $(".fold", ul);
      if (foldLi) foldLi.hidden = !!S.sf;
      // cap: only the first S.lim takes that pass the filters
      let n = 0;
      let over = 0;
      $$(".take:not(.quiet)", ul).forEach((li) => {
        if (li.hidden) return;
        n++;
        if (n > S.lim) { li.hidden = true; over++; }
      });
      const cap = $(".capli", ul);
      if (cap) {
        cap.hidden = over === 0;
        $(".capn", cap).textContent = String(Math.min(over, 30));
      }
    });
    $$("[data-sf]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.sf === S.sf)));
    $$("[data-tf]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.tf === S.tf)));
  }

  function updateBar() {
    const n = S.ticked.size;
    $("#bar").hidden = n === 0;
    $("#bar-n").textContent = String(n);
    const m = Math.max(1, n);  // about 60 s per take
    $("#bar-m").textContent = m < 60 ? m + " мин" : Math.floor(m / 60) + " ч " + String(m % 60).padStart(2, "0") + " мин";
  }

  function applyJobs() {
    const panel = $("#jpanel");
    if (!panel) return;
    panel.hidden = !S.jobsOpen;
    const t = $("#jtoggle");
    if (t) t.setAttribute("aria-expanded", String(S.jobsOpen));
    $("#jobs").classList.toggle("open", S.jobsOpen);
    if (S.jobsOpen) panel.scrollTop = S.jobsScroll;
  }

  function tickClocks() {
    const now = Date.now() / 1000;
    $$("time.el[data-since]").forEach((el) => {
      const sec = Math.max(0, Math.floor(now - Number(el.dataset.since)));
      const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), r = sec % 60;
      el.textContent = (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(r).padStart(2, "0");
    });
  }
  setInterval(tickClocks, 1000);

  function hydrate() {
    applyJobs();
    tickClocks();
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

  function toggleVideo(li, forceOpen) {
    // measure the row, not the li: on wide screens the open li has no box of its own (display: contents)
    const row = $(".vrow", li);
    const top = row.getBoundingClientRect().top;
    S.open = (S.open === li.dataset.vid && !forceOpen) ? null : li.dataset.vid;
    S.expanded.clear();
    S.lim = 30;
    writeHash();
    syncOpen();
    // keep the clicked row where the finger is, even if a panel above it collapsed
    const shift = row.getBoundingClientRect().top - top;
    if (shift) window.scrollBy(0, shift);
  }

  window.addEventListener("hashchange", () => { S.open = readHash(); S.expanded.clear(); S.lim = 30; syncOpen(); });

  document.addEventListener("scroll", (e) => {
    if (e.target && e.target.id === "jpanel") S.jobsScroll = e.target.scrollTop;
  }, true);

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

    if (t.closest('[data-act="jobs-toggle"]')) { S.jobsOpen = !S.jobsOpen; applyJobs(); return; }
    if (S.jobsOpen && !t.closest("#jobs")) { S.jobsOpen = false; applyJobs(); }

    const op = t.closest("[data-open]");
    if (op) {
      const li = $$("#videos > li.video").find((x) => x.dataset.vid === op.dataset.open);
      if (li) {
        if (S.open !== li.dataset.vid) toggleVideo(li, true);
        $(".vrow", li).scrollIntoView({ block: "start", behavior: "smooth" });
      }
      return;
    }
    if (t.closest("[data-vsw]")) { S.lim = 30; }
    if (t.closest('[data-act="more-takes"]')) { S.lim += 30; applyFilters(); return; }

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
      // ticks what is shown: in «Главное» those are the key takes, otherwise the loaded part of the list
      $$(".vpanel .take:not([hidden]):not(.folded) .tick input").forEach((cb) => setTick(cb, true));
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
      barError("");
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
    if (e.key === "Escape" && S.jobsOpen) { S.jobsOpen = false; applyJobs(); const t = $("#jtoggle"); if (t) t.focus(); return; }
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
      const row = $(".vrow", li);
      const r = row.getBoundingClientRect();
      if (r.top > innerHeight - 80) row.scrollIntoView({ block: "start" });
    }
  });
})();

/* Application OctoPhage : accueil, scan en cours, résultats et historique.
   Dialogue avec le serveur local (server.py) ; le rapport est le composant OctoReport. */
(function () {
  "use strict";

  const TOKEN = document.querySelector('meta[name="octophage-token"]').content;
  const R = window.OctoReport;
  const $ = id => document.getElementById(id);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const nInt = new Intl.NumberFormat("fr-FR");
  const size = b => R.fmtSize(b, "si");

  const app = {
    info: null,
    scans: [],
    view: null,          // "home" | "scan" | "results"
    scanId: null,        // scan affiché dans les résultats
    report: null,        // instance OctoReport
    target: null,        // dossier choisi sur l'accueil
    poll: null,
    highlights: [],      // dossiers mis en avant (le premier est le dossier courant)
    notes: new Map(),    // chemin -> compte rendu (Claude, via MCP)
    marksKey: "",        // pour ne réafficher que si quelque chose a changé
    mcpInstalled: false,
  };

  // -- Appels au serveur -------------------------------------------------------------
  async function api(method, path, body) {
    const res = await fetch("/api/" + path, {
      method,
      headers: Object.assign({ "X-Octophage-Token": TOKEN },
        body !== undefined ? { "Content-Type": "application/json" } : {}),
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch (e) { /* réponse vide */ }
    if (!res.ok) throw new Error((data && data.error) || `Erreur ${res.status}`);
    return data;
  }

  // -- Petits utilitaires d'interface ----------------------------------------------------
  let toastTimer = null;
  function toast(msg, ms) {
    const t = $("toast");
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, ms || 4000);
  }

  // Boîte de dialogue : renvoie true/false (ou le texte saisi, null si annulé).
  function dialog({ title, text, ok = "OK", cancelLabel = "Annuler", danger = false, input = null, code = null }) {
    return new Promise(resolve => {
      const m = $("modal"), okBtn = $("modal-ok"), cancel = $("modal-cancel"), inp = $("modal-input");
      $("modal-title").textContent = title;
      $("modal-text").textContent = text || "";
      $("modal-code").hidden = code === null;
      $("modal-code").textContent = code || "";
      okBtn.textContent = ok;
      cancel.textContent = cancelLabel;
      okBtn.classList.toggle("danger", danger);
      inp.hidden = input === null;
      if (input !== null) inp.value = input;
      m.hidden = false;
      (input !== null ? inp : (danger ? cancel : okBtn)).focus();
      const done = v => {
        m.hidden = true;
        okBtn.onclick = cancel.onclick = m.onclick = null;
        document.removeEventListener("keydown", onKey, true);
        resolve(v);
      };
      const accept = () => done(input !== null ? inp.value : true);
      const refuse = () => done(input !== null ? null : false);
      const onKey = e => {
        if (e.key === "Escape") { e.preventDefault(); refuse(); }
        else if (e.key === "Enter" && document.activeElement !== cancel) { e.preventDefault(); accept(); }
      };
      okBtn.onclick = accept;
      cancel.onclick = refuse;
      m.onclick = e => { if (e.target === m) refuse(); };
      document.addEventListener("keydown", onKey, true);
    });
  }

  function show(view) {
    app.view = view;
    for (const v of ["home", "scan", "results"]) $("view-" + v).hidden = v !== view;
    if (view !== "scan") stopPolling();
    renderHistory();
  }

  const isRoot = p => p === (app.info && app.info.root);
  const baseName = p => {
    if (isRoot(p)) return "Disque entier";
    if (app.info && p === app.info.home) return "Dossier personnel";
    const parts = p.split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : p;
  };
  const shortDate = ts => {
    const d = new Date(ts * 1000), now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    return sameDay ? "aujourd'hui " + d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })
      : d.toLocaleDateString("fr-FR", { day: "numeric", month: "short", year: d.getFullYear() === now.getFullYear() ? undefined : "numeric" });
  };
  const STATUS = { interrupted: "partiel", running: "en cours", failed: "échec" };

  // -- Historique (barre latérale) ----------------------------------------------------------
  async function loadScans() {
    app.scans = await api("GET", "scans");
    renderHistory();
  }

  function renderHistory() {
    const h = $("history");
    if (!app.scans.length) {
      h.innerHTML = '<div class="side-empty">Aucune analyse pour l\'instant.</div>';
      return;
    }
    h.innerHTML = app.scans.map(s => {
      const current = app.view === "results" && s.id === app.scanId;
      const badge = STATUS[s.status] ? ` <span class="badge">${STATUS[s.status]}</span>` : "";
      return `<button type="button" class="hist-item" data-id="${s.id}" title="${esc(s.root)}"${current ? ' aria-current="true"' : ""}>` +
        `<span class="hist-name">${esc(baseName(s.root))}${badge}</span>` +
        `<span class="hist-size">${s.status === "running" ? "…" : esc(size(s.size))}</span>` +
        `<span class="hist-meta"><span>${esc(shortDate(s.startedAt))} · ${nInt.format(s.files)} fichiers</span>` +
        `<span class="hist-del" role="button" tabindex="0" data-del="${s.id}" title="Supprimer cette analyse" aria-label="Supprimer">✕</span></span>` +
        `</button>`;
    }).join("");
  }

  $("history").addEventListener("click", async e => {
    const del = e.target.closest("[data-del]");
    if (del) {
      e.stopPropagation();
      const s = app.scans.find(x => x.id === +del.dataset.del);
      if (!s) return;
      const ok = await dialog({
        title: "Supprimer cette analyse ?",
        text: `L'analyse de « ${s.root} » du ${R.fmtDate(s.startedAt)} sera retirée de l'historique. Aucun fichier du disque n'est touché.`,
        ok: "Supprimer", danger: true,
      });
      if (!ok) return;
      try {
        await api("DELETE", `scans/${s.id}`);
        await loadScans();
        if (app.scanId === s.id && app.view === "results") openLatestOrHome();
      } catch (err) { toast(err.message); }
      return;
    }
    const item = e.target.closest(".hist-item");
    if (!item) return;
    const s = app.scans.find(x => x.id === +item.dataset.id);
    if (s && s.status === "running") { showScanView(); return; }
    openResults(+item.dataset.id);
  });

  $("new-scan").addEventListener("click", () => {
    if (app.view === "scan") return;
    showHome();
  });

  // -- Dossiers mis en avant et comptes rendus (Claude, via le serveur MCP) ------------------
  async function loadMarks() {
    let h, n;
    try { [h, n] = await Promise.all([api("GET", "highlights"), api("GET", "notes")]); }
    catch (e) { return; }
    const key = JSON.stringify([h, n]);
    if (key === app.marksKey) return;
    app.marksKey = key;
    app.highlights = h;
    app.notes = new Map(n.map(x => [x.path, x]));
    renderHighlights();
    if (app.report) app.report.refresh();
  }

  function renderHighlights() {
    const el = $("highlights");
    if (!app.highlights.length) {
      el.innerHTML = '<div class="side-empty">Sélectionnez un dossier puis « ☆ Mettre en avant » : ' +
        'Claude pourra vous l\'expliquer.</div>';
      return;
    }
    el.innerHTML = app.highlights.map((h, i) => {
      const meta = (h.current ? '<span class="hl-current">dossier courant</span>' : esc(shortDate(h.createdAt))) +
        (h.hasNote ? " · compte rendu" : "") + (h.scanId == null ? " · hors analyses" : "");
      return `<button type="button" class="hist-item" data-hl="${i}" title="${esc(h.path)}">` +
        `<span class="hist-name">${h.current ? "★" : "☆"} ${esc(baseName(h.path))}</span>` +
        `<span class="hist-size">${h.size != null ? esc(size(h.size)) : ""}</span>` +
        `<span class="hist-meta"><span>${meta}</span>` +
        `<span class="hist-del" role="button" tabindex="0" data-hl-del="${i}" title="Retirer la mise en avant" aria-label="Retirer">✕</span></span>` +
        `</button>`;
    }).join("");
  }

  $("highlights").addEventListener("click", async e => {
    const del = e.target.closest("[data-hl-del]");
    if (del) {
      e.stopPropagation();
      const h = app.highlights[+del.dataset.hlDel];
      if (!h) return;
      try { await api("DELETE", "highlights", { path: h.path }); } catch (err) { toast(err.message); }
      await loadMarks();
      return;
    }
    const item = e.target.closest("[data-hl]");
    const h = item && app.highlights[+item.dataset.hl];
    if (!h) return;
    if (h.scanId == null) { toast("Ce dossier ne figure plus dans aucune analyse : relancez une analyse qui le contient."); return; }
    openResults(h.scanId, h.dirId);
  });

  // Fonctions passées au rapport pour le panneau du dossier sélectionné.
  function reportExtras(scanId) {
    const extras = {
      highlightState: path => {
        const h = app.highlights.find(x => x.path === path);
        return h ? (h.current ? "current" : "listed") : null;
      },
      toggleHighlight: async n => {
        try {
          if (extras.highlightState(n.path) === "current") {
            await api("DELETE", "highlights", { path: n.path });
            toast("Mise en avant retirée.");
          } else {
            await api("POST", "highlights", { scanId, path: n.path });
            toast(app.mcpInstalled
              ? `« ${n.n} » est le dossier courant. Dans Claude Desktop : « Explique-moi le dossier courant d'OctoPhage ».`
              : `« ${n.n} » est le dossier courant. Connectez d'abord OctoPhage à Claude : bouton « Claude… » dans la barre latérale.`, 7000);
          }
        } catch (err) { toast(err.message); }
        await loadMarks();
      },
      note: path => app.notes.get(path) || null,
      deleteNote: async path => {
        const ok = await dialog({
          title: "Effacer ce compte rendu ?",
          text: "Le compte rendu sera retiré d'OctoPhage. Vous pourrez en redemander un à Claude.",
          ok: "Effacer", danger: true,
        });
        if (!ok) return false;
        try { await api("DELETE", "notes", { path }); } catch (err) { toast(err.message); return false; }
        await loadMarks();
        return true;
      },
    };
    return extras;
  }

  $("mcp-setup").addEventListener("click", async () => {
    let info;
    try { info = await api("GET", "mcp"); } catch (err) { toast(err.message); return; }
    app.mcpInstalled = info.installed;
    const ok = await dialog({
      title: "Connecter OctoPhage à Claude Desktop",
      text: (info.installed
        ? `OctoPhage est déjà déclaré dans ${info.configPath}. Vous pouvez mettre à jour la déclaration (après avoir déplacé l'app ou l'environnement Python, par exemple).`
        : `Claude Desktop lance lui-même le serveur MCP d'OctoPhage, déclaré dans ${info.configPath}. OctoPhage peut ajouter ce bloc pour vous (le fichier actuel est sauvegardé en .bak), ou vous pouvez le copier à la main.`) +
        " Quittez puis relancez Claude Desktop ensuite.",
      code: info.snippet,
      ok: info.installed ? "Mettre à jour" : "Ajouter à Claude Desktop",
      cancelLabel: "Fermer",
    });
    if (!ok) return;
    try {
      const r = await api("POST", "mcp/install");
      app.mcpInstalled = true;
      toast(`Ajouté à ${r.path}. Quittez puis relancez Claude Desktop.`, 8000);
    } catch (err) { toast(err.message, 8000); }
  });

  // Revenir dans l'app (après avoir parlé à Claude) recharge les comptes rendus.
  window.addEventListener("focus", loadMarks);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadMarks(); });
  setInterval(() => { if (!document.hidden && app.view === "results") loadMarks(); }, 5000);

  // -- Accueil -------------------------------------------------------------------------------
  function targetsList() {
    const info = app.info;
    const out = [{
      path: info.root, icon: "💽", name: "Disque entier",
      sub: info.disk ? `${size(info.disk.used)} utilisés sur ${size(info.disk.total)}` : info.root,
    }, { path: info.home, icon: "🏠", name: "Dossier personnel", sub: info.home }];
    for (const v of info.volumes) {
      out.push({ path: v.path, icon: "🗄️", name: v.name, sub: `${size(v.used)} utilisés sur ${size(v.total)}` });
    }
    out.push({ path: null, icon: "📁", name: "Choisir un dossier…", sub: "N'importe quel dossier" });
    return out;
  }

  function showHome() {
    show("home");
    if (!app.target) app.target = app.info.home;
    renderHome();
  }

  function renderHome() {
    const list = targetsList();
    $("targets").innerHTML = list.map((t, i) =>
      `<button type="button" class="target" data-i="${i}" aria-pressed="${t.path !== null && t.path === app.target}">` +
      `<span class="t-icon" aria-hidden="true">${t.icon}</span><span class="t-name">${esc(t.name)}</span>` +
      `<span class="t-sub" title="${esc(t.sub)}">${esc(t.sub)}</span></button>`).join("");
    const inp = $("root-input");
    if (document.activeElement !== inp) inp.value = app.target || "";
    const mac = app.info.platform === "darwin";
    $("volumes-opt").hidden = !(mac && isRoot(app.target));
    $("fda-note").hidden = !mac;
    // Dernière analyse du même dossier : proposer de la rouvrir plutôt que de rescanner.
    const prev = app.scans.find(s => s.root === app.target && s.status !== "running");
    const last = $("last-scan");
    last.hidden = !prev;
    if (prev) {
      last.innerHTML = `Déjà analysé le ${esc(R.fmtDate(prev.startedAt))} (${esc(size(prev.size))}). ` +
        `<button type="button" data-open="${prev.id}">Voir ces résultats</button>`;
    }
    $("start-scan").textContent = prev ? "Relancer l'analyse" : "Lancer l'analyse";
  }

  $("targets").addEventListener("click", async e => {
    const b = e.target.closest(".target");
    if (!b) return;
    const t = targetsList()[+b.dataset.i];
    if (t.path !== null) { app.target = t.path; renderHome(); return; }
    const picked = await pickFolder();
    if (picked) { app.target = picked; renderHome(); }
  });

  async function pickFolder() {
    // Fenêtre native (pywebview) : vrai sélecteur de dossier. Navigateur : saisie du chemin.
    if (window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder) {
      try { return await window.pywebview.api.pick_folder(); } catch (e) { console.error(e); }
    }
    const v = await dialog({ title: "Dossier à analyser", text: "Chemin complet du dossier :", input: app.target || app.info.home });
    return v && v.trim() ? v.trim() : null;
  }

  $("root-input").addEventListener("input", e => { app.target = e.target.value.trim(); });
  $("root-input").addEventListener("change", () => renderHome());
  $("root-input").addEventListener("keydown", e => { if (e.key === "Enter") startScan(app.target); });
  $("last-scan").addEventListener("click", e => {
    const b = e.target.closest("[data-open]");
    if (b) openResults(+b.dataset.open);
  });
  $("start-scan").addEventListener("click", () => startScan(app.target));

  async function startScan(root) {
    if (!root) { toast("Choisissez d'abord un dossier."); return; }
    try {
      await api("POST", "scan", {
        root,
        includeVolumes: isRoot(root) && $("include-volumes").checked,
      });
    } catch (err) { toast(err.message); return; }
    await loadScans();
    showScanView();
  }

  // -- Scan en cours ------------------------------------------------------------------------
  function showScanView() {
    show("scan");
    $("cancel-scan").disabled = false;
    $("cancel-scan").textContent = "Arrêter (garder les résultats partiels)";
    $("progress-fill").style.width = "0";
    $("progress-text").textContent = "Préparation…";
    $("scan-stats").innerHTML = "";
    $("scan-current").textContent = "";
    $("scan-estimate").textContent = "";
    startPolling();
  }

  function startPolling() {
    stopPolling();
    const tick = async () => {
      let st;
      try { st = await api("GET", "scan/status"); }
      catch (e) { app.poll = setTimeout(tick, 1500); return; }
      if (app.view !== "scan") return;
      renderStatus(st);
      if (st.state === "running") { app.poll = setTimeout(tick, 400); return; }
      app.poll = null;
      await loadScans();
      if (st.state === "done") {
        const r = st.result;
        if (r.status === "interrupted") toast("Analyse arrêtée : résultats partiels enregistrés.");
        openResults(r.scanId);
      } else if (st.state === "error") {
        toast("L'analyse a échoué : " + st.error, 8000);
        showHome();
      } else {
        openLatestOrHome();
      }
    };
    tick();
  }

  function stopPolling() {
    if (app.poll) clearTimeout(app.poll);
    app.poll = null;
  }

  function renderStatus(st) {
    const p = st.progress;
    $("scan-root").textContent = st.root || "";
    $("scan-title").textContent = st.cancelling ? "Arrêt en cours…"
      : `Analyse de « ${baseName(st.root || "")} »…`;
    const bar = $("progress"), fill = $("progress-fill");
    if (!p) return;
    const frac = p.fraction;
    bar.classList.toggle("indeterminate", frac == null);
    if (frac != null) {
      // Le dégradé couvre toute la piste : les couleurs se révèlent au fil de l'avancement.
      fill.style.backgroundSize = `${bar.clientWidth}px 100%`;
      fill.style.width = (frac * 100).toFixed(1) + "%";
      bar.setAttribute("aria-valuenow", Math.round(frac * 100));
      let txt = Math.floor(frac * 100) + " %";
      if (p.eta != null) txt += " · " + etaText(p.eta);
      $("progress-text").textContent = txt;
    } else {
      fill.style.width = "";
      bar.removeAttribute("aria-valuenow");
      $("progress-text").textContent = size(p.size) + " parcourus";
    }
    const stats = [
      [size(p.size), "sur disque"],
      [nInt.format(p.files), "fichiers"],
      [nInt.format(p.dirs), "dossiers"],
      [R.fmtDuration(p.elapsed), "écoulé"],
    ];
    if (p.errors) stats.push([nInt.format(p.errors), "illisibles"]);
    $("scan-stats").innerHTML = stats.map(([v, l]) =>
      `<div><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`).join("");
    // Marques LRM : le texte reste lu de gauche à droite malgré direction: rtl (ellipse à gauche).
    $("scan-current").textContent = p.current ? "\u200E" + p.current + "\u200E" : "";
    $("scan-current").title = p.current || "";
    $("scan-estimate").textContent = st.estimate
      ? `Estimation : ${size(st.estimate.size)} · ${st.estimate.label}`
      : "Pas d'estimation disponible : la progression s'affiche en volume parcouru.";
    if (st.cancelling) {
      $("cancel-scan").disabled = true;
      $("cancel-scan").textContent = "Arrêt en cours…";
    }
  }

  function etaText(s) {
    if (s < 10) return "presque fini";
    if (s < 60) return `environ ${Math.ceil(s / 10) * 10} s restantes`;
    const m = Math.round(s / 60);
    return m < 60 ? `environ ${m} min restante${m > 1 ? "s" : ""}` : `environ ${R.fmtDuration(s)} restantes`;
  }

  $("cancel-scan").addEventListener("click", async () => {
    $("cancel-scan").disabled = true;
    $("cancel-scan").textContent = "Arrêt en cours…";
    try { await api("POST", "scan/cancel"); } catch (err) { toast(err.message); }
  });

  // -- Résultats --------------------------------------------------------------------------------
  async function openResults(scanId, dirId) {
    let data;
    try {
      data = await api("GET", `scans/${scanId}/view` + (dirId != null ? `?dir=${dirId}` : ""));
    } catch (err) { toast(err.message); return; }
    if (app.report) app.report.destroy();
    app.scanId = scanId;
    show("results");
    const s = app.scans.find(x => x.id === scanId);
    $("results-title").textContent = data.scan.root +
      (s && STATUS[s.status] ? ` (${STATUS[s.status]})` : "");
    app.report = R.mount($("report"), data, {
      title: false,
      loader: dir => api("GET", `scans/${scanId}/view?dir=${dir}`),
      actions: {
        revealLabel: app.info.revealLabel,
        reveal: async path => {
          try { await api("POST", "reveal", { scanId, path }); } catch (err) { toast(err.message); }
        },
        trash: app.info.canTrash ? async (path, label) => {
          const ok = await dialog({
            title: "Mettre à la corbeille ?",
            text: `Mettre ${label} à la corbeille ? Vous pourrez le récupérer depuis la Corbeille tant qu'elle n'est pas vidée.`,
            ok: "Mettre à la corbeille", danger: true,
          });
          if (!ok) return false;
          try {
            await api("POST", "trash", { scanId, path });
            toast("Mis à la corbeille. La place sera libérée quand la Corbeille sera vidée.");
            return true;
          } catch (err) { toast(err.message); return false; }
        } : null,
      },
      extras: reportExtras(scanId),
    });
    $("view-results").parentElement.scrollTop = 0;
  }

  function openLatestOrHome() {
    const s = app.scans.find(x => x.status !== "running");
    if (s) openResults(s.id); else showHome();
  }

  $("rescan").addEventListener("click", () => {
    const s = app.scans.find(x => x.id === app.scanId);
    if (s) startScan(s.root);
  });

  $("export").addEventListener("click", async () => {
    const b = $("export");
    b.disabled = true;
    try {
      const r = await api("POST", `scans/${app.scanId}/export`);
      toast("Rapport enregistré : " + r.path, 7000);
    } catch (err) { toast(err.message); }
    finally { b.disabled = false; }
  });

  // -- Démarrage -------------------------------------------------------------------------------
  async function init() {
    try {
      app.info = await api("GET", "info");
      await loadScans();
      await loadMarks();
      api("GET", "mcp").then(m => { app.mcpInstalled = m.installed; }).catch(() => {});
    } catch (err) {
      document.body.innerHTML = `<p style="padding:40px">Impossible de joindre le moteur d'OctoPhage : ${esc(err.message)}</p>`;
      return;
    }
    $("side-foot").textContent = `v${app.info.version} · ${app.info.db}`;
    $("side-foot").title = app.info.db;
    const st = await api("GET", "scan/status");
    if (st.state === "running") showScanView();
    else openLatestOrHome();
  }

  init();
})();

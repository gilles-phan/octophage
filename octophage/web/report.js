/* Composant « rapport » : sunburst des dossiers, répartition par extension,
   plus gros fichiers, erreurs.

   Utilisé par le rapport HTML autonome (données embarquées) et par l'application
   (données chargées depuis le serveur local, sous-arbres à la demande).

     const view = OctoReport.mount(element, data, {
       title: true,                         // afficher le titre (rapport autonome)
       loader: dirId => Promise<data>,      // optionnel : recharger à partir d'un dossier
       actions: {                           // optionnel : actions sur les fichiers
         revealLabel: "Afficher dans le Finder",
         reveal: path => Promise<void>,
         trash: (path, label) => Promise<boolean>,
       },
       extras: {                            // optionnel : mise en avant et comptes rendus (app)
         highlightState: path => "current" | "listed" | null,
         toggleHighlight: node => Promise<void>,   // node : { path, n (nom), s (taille) }
         note: path => { text, author, size, updatedAt } | null,
         deleteNote: path => Promise<boolean>,
       },
     });
     view.refresh();                        // réaffiche le panneau (mise en avant, comptes rendus)
     view.destroy();
*/
(function (global) {
  "use strict";

  const NODE_RANK = { d: 0, files: 1, rest: 2 };
  const PIE_SLICES = 6;
  const OTHER_EXT = "(autres extensions)";
  const R0 = 17, R1 = 97; // rayons du sunburst en % (trou central, bord extérieur)

  // -- Formatage ------------------------------------------------------------------
  const nfCache = {};
  const nf = d => nfCache[d] || (nfCache[d] = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: d, minimumFractionDigits: d }));
  const nInt = new Intl.NumberFormat("fr-FR");
  function fmtSize(b, units) {
    const iec = units === "iec";
    const base = iec ? 1024 : 1000;
    const u = iec ? ["o", "Kio", "Mio", "Gio", "Tio", "Pio"] : ["o", "Ko", "Mo", "Go", "To", "Po"];
    let v = b, i = 0;
    while (v >= base && i < u.length - 1) { v /= base; i++; }
    const d = i === 0 ? 0 : (v < 10 ? 2 : (v < 100 ? 1 : 0));
    return nf(d).format(v) + " " + u[i];
  }
  function fmtPct(part, whole) {
    if (!whole) return "–";
    const p = 100 * part / whole;
    return (p > 0 && p < 0.1 ? "< 0,1" : nf(p < 10 ? 1 : 0).format(p)) + " %";
  }
  const fmtDate = t => t ? new Date(t * 1000).toLocaleString("fr-FR", { dateStyle: "medium", timeStyle: "short" }) : "–";
  function fmtDuration(s) {
    if (s == null) return "–";
    if (s < 60) return nf(1).format(s) + " s";
    const m = Math.floor(s / 60), r = Math.round(s % 60);
    return m < 60 ? `${m} min ${r} s` : `${Math.floor(m / 60)} h ${m % 60} min`;
  }
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const series = () => [1, 2, 3, 4, 5, 6, 7, 8].map(i => css("--series-" + i));

  // Mélange deux couleurs hexadécimales (t = 0..1).
  function mix(a, b, t) {
    const pa = parseInt(a.slice(1), 16), pb = parseInt(b.slice(1), 16);
    const ch = (p, s) => (p >> s) & 255;
    const m = s => Math.round(ch(pa, s) + (ch(pb, s) - ch(pa, s)) * t);
    return "#" + ((1 << 24) + (m(16) << 16) + (m(8) << 8) + m(0)).toString(16).slice(1);
  }
  // Texte lisible sur un fond donné (noir ou blanc selon la luminance).
  function inkOn(hex) {
    const p = parseInt(hex.slice(1), 16);
    const lin = c => { c /= 255; return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); };
    const L = 0.2126 * lin((p >> 16) & 255) + 0.7152 * lin((p >> 8) & 255) + 0.0722 * lin(p & 255);
    return L > 0.36 ? "#191919" : "#ffffff";
  }
  // Markdown minimal et sûr (texte échappé d'abord) : titres, listes, **gras**, `code`.
  function miniMarkdown(text) {
    const inline = t => esc(t).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");
    const out = [];
    let para = [], list = null;
    const flushPara = () => { if (para.length) out.push(`<p>${para.join("<br>")}</p>`); para = []; };
    const flushList = () => { if (list) out.push(`<${list.tag}>${list.items.map(i => `<li>${i}</li>`).join("")}</${list.tag}>`); list = null; };
    for (const raw of String(text).split(/\r?\n/)) {
      const line = raw.trim();
      let m;
      if (!line) { flushPara(); flushList(); continue; }
      if ((m = line.match(/^#{1,6}\s+(.*)$/))) { flushPara(); flushList(); out.push(`<h4>${inline(m[1])}</h4>`); continue; }
      if ((m = line.match(/^(?:[-*•]|(\d+)[.)])\s+(.*)$/))) {
        flushPara();
        const tag = m[1] ? "ol" : "ul";
        if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
        list.items.push(inline(m[2]));
        continue;
      }
      flushList();
      para.push(inline(line));
    }
    flushPara(); flushList();
    return out.join("");
  }

  function splitPath(p) {
    const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
    return i < 0 ? ["", p] : [p.slice(0, i) || "/", p.slice(i + 1)];
  }

  const TEMPLATE = `
    <div class="head">
      <h1 data-r="title" hidden>OctoPhage — <code data-r="root-path"></code></h1>
      <div class="muted" data-r="scan-meta"></div>
      <div class="tiles" data-r="tiles"></div>
      <div class="banner" data-r="banner" hidden></div>
      <div class="banner fatal" data-r="fatal">ECharts n'a pas pu être chargé (pas de connexion ?).
        Régénérez le rapport avec <code>--offline</code> pour l'embarquer.</div>
    </div>
    <div class="grid">
      <section class="card">
        <div class="toolbar">
          <nav class="crumbs" data-r="crumbs" aria-label="Chemin"></nav>
          <div class="controls">
            <label>Anneaux <select data-r="depth"></select></label>
            <label>Unités <select data-r="units">
              <option value="si">Go (10³)</option>
              <option value="iec">Gio (2¹⁰)</option>
            </select></label>
          </div>
        </div>
        <div class="chart-wrap">
          <div class="sunburst" data-r="sunburst" role="img" aria-label="Répartition des dossiers"></div>
          <button class="center" data-r="center" type="button" title="Remonter au dossier parent">
            <span class="name" data-r="center-name"></span>
            <span class="size" data-r="center-size"></span>
            <span class="up" data-r="center-up"></span>
          </button>
          <div class="loading" data-r="loading">Chargement…</div>
        </div>
        <div class="hint">Clic sur un dossier : descendre · clic au centre : remonter · les secteurs gris regroupent
          les fichiers directs et les petits dossiers.</div>
      </section>
      <section class="card">
        <div class="toolbar">
          <h2 data-r="sel-name"></h2>
          <div class="seg" role="group" aria-label="Regroupement">
            <button type="button" data-group="ext">Extensions</button>
            <button type="button" data-group="family">Familles</button>
          </div>
        </div>
        <div class="sel-head">
          <div class="sel-path mono" data-r="sel-path"></div>
          <div data-r="sel-actions"></div>
        </div>
        <div class="sel-stats" data-r="sel-stats"></div>
        <div class="note-box" data-r="sel-note" hidden></div>
        <div class="pie" data-r="pie" role="img" aria-label="Répartition par type de fichier"></div>
        <div class="scroll"><table data-r="ext-table"></table></div>
      </section>
      <section class="card full">
        <div class="toolbar">
          <h2>Plus gros fichiers</h2>
          <div class="seg" role="group" aria-label="Portée">
            <button type="button" data-scope="all">Tout l'affichage</button>
            <button type="button" data-scope="sel">Dossier sélectionné</button>
          </div>
        </div>
        <div class="scroll" style="max-height: 640px"><table data-r="files-table"></table></div>
        <div class="note" data-r="files-note"></div>
      </section>
      <section class="card full">
        <details>
          <summary><h2 style="display:inline" data-r="errors-title"></h2></summary>
          <p class="note" data-r="errors-hint"></p>
          <div class="scroll"><table data-r="errors-table"></table></div>
        </details>
        <div class="note" data-r="excluded"></div>
      </section>
    </div>`;

  function mount(root, initialData, opts) {
    opts = opts || {};
    const $ = r => root.querySelector(`[data-r="${r}"]`);
    root.classList.add("octo-report");
    root.innerHTML = TEMPLATE;

    const hasCharts = typeof echarts !== "undefined";
    if (!hasCharts) $("fatal").style.display = "block";
    const sunChart = hasCharts ? echarts.init($("sunburst")) : null;
    const pieChart = hasCharts ? echarts.init($("pie")) : null;

    let DATA, S, nodes, ROOT;
    const gone = new Set();      // chemins mis à la corbeille depuis l'app
    const state = {
      depth: initialData.options.depth || 4,
      units: initialData.options.units || "si",
      group: initialData.options.group === "family" ? "family" : "ext",
      scope: "all",
      current: null, selected: null,
    };
    let loading = false;

    function setData(data) {
      DATA = data;
      S = DATA.scan;
      nodes = DATA.nodes;
      nodes.forEach(n => { n.c = []; });
      nodes.forEach(n => { if (n.p >= 0) nodes[n.p].c.push(n); });
      nodes.forEach(n => n.c.sort((a, b) => (b.s - a.s) || (NODE_RANK[a.k] - NODE_RANK[b.k])));
      ROOT = nodes[0];
      state.current = ROOT;
      state.selected = ROOT;
    }
    setData(initialData);

    const size = b => fmtSize(b, state.units);
    const ancestorsOf = n => { const out = []; for (let x = n; x; x = x.p >= 0 ? nodes[x.p] : null) out.unshift(x); return out; };
    const kindLabel = n => n.k === "files" ? "Fichiers directement dans " + nodes[n.p].n
      : n.k === "rest" ? "Sous-dossiers trop petits pour être détaillés" : n.path;
    const isGone = p => { for (const g of gone) if (p === g || p.startsWith(g.endsWith("/") ? g : g + "/")) return true; return false; };

    // -- En-tête ------------------------------------------------------------------
    function renderHead() {
      $("title").hidden = !opts.title;
      $("root-path").textContent = S.root;
      $("scan-meta").textContent = `Scan n°${S.id} du ${fmtDate(S.startedAt)} · durée ${fmtDuration(S.duration)}` +
        (S.hostname ? ` · ${S.hostname}` : "");
      const tiles = [
        [size(S.size), "sur disque"],
        [size(S.apparent), "taille apparente"],
        [nInt.format(S.files), "fichiers"],
        [nInt.format(S.dirs), "dossiers"],
        [nInt.format(S.errors), "chemins illisibles"],
      ];
      if (S.hardlinksSkipped) tiles.push([nInt.format(S.hardlinksSkipped), "liens physiques comptés une fois"]);
      $("tiles").innerHTML = tiles.map(([v, l]) =>
        `<div class="tile"><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`).join("");
      const b = $("banner");
      const msgs = [];
      if (S.status === "interrupted") msgs.push("Scan interrompu avant la fin : les résultats sont partiels.");
      else if (S.status !== "complete") msgs.push(`Statut du scan : ${S.status}. Les résultats peuvent être incomplets.`);
      if (gone.size) msgs.push(`${gone.size} élément${gone.size > 1 ? "s" : ""} mis à la corbeille depuis ce scan : relancez un scan pour actualiser les tailles.`);
      b.hidden = !msgs.length;
      b.textContent = msgs.join(" ");
    }

    // -- Sunburst ----------------------------------------------------------------
    function buildSeriesData() {
      const pal = series(), neutral = css("--neutral"), synth = css("--synthetic"), surface = css("--surface");
      let slot = 0;
      function walk(n, left, color, level) {
        const item = { name: n.n, value: n.s, nid: n.i, itemStyle: { color }, label: { color: inkOn(color) } };
        if (left > 1 && n.c.length) {
          item.children = n.c.filter(c => c.s > 0).map(c =>
            walk(c, left - 1, c.k === "d" ? mix(color, surface, 0.2) : mix(synth, surface, 0.15 * level), level + 1));
        }
        return item;
      }
      const kids = state.current.c.filter(c => c.s > 0);
      if (!kids.length) return [walk({ ...state.current, c: [] }, 1, pal[0], 1)];
      return kids.map(c => walk(c, state.depth, c.k !== "d" ? synth : (slot < pal.length ? pal[slot++] : neutral), 1));
    }

    function renderSunburst() {
      if (!sunChart) { renderCrumbs(); return; }
      const el = $("sunburst");
      const radiusPx = Math.min(el.clientWidth, el.clientHeight) / 2;
      const ringPct = (R1 - R0) / state.depth;
      const levels = [{}];
      for (let i = 0; i < state.depth; i++) {
        const r0 = R0 + i * ringPct;
        levels.push({ r0: r0 + "%", r: (r0 + ringPct) + "%", label: { width: Math.max(30, radiusPx * ringPct / 100 - 10) } });
      }
      sunChart.setOption({
        animationDurationUpdate: 350,
        tooltip: {
          trigger: "item", confine: true,
          formatter: p => {
            const n = nodes[p.data.nid];
            if (!n) return "";
            return `<b>${esc(n.n)}</b><br><span style="opacity:.7">${esc(kindLabel(n))}</span><br>` +
              `${esc(size(n.s))} · ${esc(fmtPct(n.s, state.current.s))} du dossier affiché · ` +
              `${esc(fmtPct(n.s, S.size))} du total<br>${esc(nInt.format(n.f))} fichiers`;
          },
        },
        series: [{
          type: "sunburst", data: buildSeriesData(), radius: [R0 + "%", R1 + "%"],
          sort: null, nodeClick: false, startAngle: 90,
          itemStyle: { borderColor: css("--surface"), borderWidth: 2, borderRadius: 3 },
          label: { rotate: "radial", minAngle: 6, fontSize: 11, overflow: "truncate" },
          emphasis: { focus: "ancestor" },
          levels,
        }],
      }, { replaceMerge: ["series"] });

      const center = $("center");
      const d = 2 * radiusPx * R0 / 100 - 6;
      center.style.width = center.style.height = d + "px";
      $("center-name").textContent = state.current.n;
      $("center-size").textContent = size(state.current.s);
      const canUp = state.current.p >= 0 || (opts.loader && DATA.ancestors && DATA.ancestors.length);
      $("center-up").textContent = canUp ? "↑ remonter" : "";
      center.disabled = !canUp;
      renderCrumbs();
    }

    function renderCrumbs() {
      // Ancêtres hors des données chargées (mode application), puis chaîne locale.
      const outer = (opts.loader && DATA.ancestors) || [];
      const local = ancestorsOf(state.current);
      const items = outer.map(([id, name, path]) => ({ remote: id, name, path }))
        .concat(local.map(n => ({ nid: n.i, name: n.n, path: n.path })));
      $("crumbs").innerHTML = items.map((it, i) => {
        const last = i === items.length - 1;
        const attr = it.remote != null ? `data-remote="${it.remote}"` : `data-nid="${it.nid}"`;
        return (i ? '<span class="sep">›</span>' : "") +
          `<button type="button" ${attr}${last ? ' aria-current="page"' : ""} title="${esc(it.path)}">${esc(it.name)}</button>`;
      }).join("");
    }

    // Recharge la vue à partir d'un dossier (mode application uniquement).
    async function reload(dirId) {
      if (!opts.loader || loading) return;
      loading = true;
      $("loading").classList.add("on");
      try {
        setData(await opts.loader(dirId));
        renderAll();
      } catch (e) {
        console.error(e);
      } finally {
        loading = false;
        $("loading").classList.remove("on");
      }
    }

    // Un dossier dont le détail a été élagué (petits dossiers regroupés, ou
    // sous-dossiers non chargés) est rechargé depuis le serveur s'il y en a un.
    const needsReload = n => opts.loader && n.k === "d" && n !== ROOT &&
      (n.c.some(c => c.k === "rest") || (!n.c.some(c => c.k === "d") && n.d > 0));

    function navigate(n) {
      if (needsReload(n)) { reload(n.lo); return; }
      state.current = n;
      state.selected = n;
      renderSunburst();
      renderPanel();
      renderFiles();
    }
    function goUp() {
      if (state.current.p >= 0) navigate(nodes[state.current.p]);
      else if (opts.loader && DATA.ancestors && DATA.ancestors.length) reload(DATA.ancestors[DATA.ancestors.length - 1][0]);
    }
    function select(n) {
      state.selected = n;
      renderPanel();
      renderFiles();
    }

    if (sunChart) {
      sunChart.on("click", p => {
        const n = p.data && nodes[p.data.nid];
        if (!n) return;
        if (n.k === "d" && n !== state.current && (n.c.some(c => c.s > 0) || needsReload(n))) navigate(n);
        else select(n);
      });
    }
    $("center").addEventListener("click", goUp);
    $("crumbs").addEventListener("click", e => {
      const b = e.target.closest("button");
      if (!b || b.getAttribute("aria-current")) return;
      if (b.dataset.remote != null) reload(+b.dataset.remote);
      else if (b.dataset.nid != null) navigate(nodes[+b.dataset.nid]);
    });

    // -- Panneau : répartition par extension / famille ----------------------------
    function breakdown(n) {
      if (state.group === "family") return n.fam.map(([name, s, count]) => ({ name, size: s, count }));
      return n.ext.map(([name, s, count, extra]) => ({
        name: name === "" ? "(sans extension)" : name,
        family: name === OTHER_EXT ? "" : (DATA.extFamily[name] || "autres"),
        size: s, count, extra,
      }));
    }

    function renderPanel() {
      const n = state.selected;
      $("sel-name").textContent = n.n;
      $("sel-path").textContent = kindLabel(n);
      const stats = [[size(n.s), "sur disque"], [fmtPct(n.s, S.size), "du total"], [nInt.format(n.f), "fichiers"]];
      if (n.k === "d") stats.push([nInt.format(n.d), "sous-dossiers"]);
      if (n.k === "rest") stats.push([nInt.format(n.d), "dossiers regroupés"]);
      if (n.err) stats.push(["⚠", "dossier illisible"]);
      $("sel-stats").innerHTML = stats.map(([v, l]) =>
        `<div><span class="v">${esc(v)}</span> <span class="muted">${esc(l)}</span></div>`).join("");
      root.querySelectorAll("[data-group]").forEach(b =>
        b.setAttribute("aria-pressed", String(b.dataset.group === state.group)));

      // Actions sur le dossier sélectionné (application).
      const acts = $("sel-actions");
      acts.innerHTML = "";
      const ex = opts.extras;
      const hl = ex && n.k === "d" ? ex.highlightState(n.path) : null;
      if (ex && n.k === "d" && !isGone(n.path)) {
        acts.innerHTML += hl === "current"
          ? `<button type="button" class="btn small" data-act="highlight" aria-pressed="true" title="Dossier que Claude explique quand on lui parle du « dossier courant ». Cliquer pour retirer la mise en avant.">★ Dossier courant</button> `
          : `<button type="button" class="btn small" data-act="highlight" title="En faire le « dossier courant », que Claude peut expliquer (serveur MCP d'OctoPhage).">☆ Mettre en avant</button> `;
      }
      if (opts.actions && n.k === "d") {
        const isScanRoot = n.path === S.root;
        acts.innerHTML +=
          `<button type="button" class="btn small" data-act="reveal">${esc(opts.actions.revealLabel || "Afficher")}</button> ` +
          (isScanRoot || isGone(n.path) || !opts.actions.trash ? "" : `<button type="button" class="btn small danger" data-act="trash">Corbeille…</button>`);
      }
      renderNote(n, hl);

      const rows = breakdown(n);
      const total = rows.reduce((a, r) => a + r.size, 0);
      const pal = series(), neutral = css("--neutral");
      const sliceRows = rows.filter(r => r.name !== OTHER_EXT).slice(0, PIE_SLICES);
      const restSize = total - sliceRows.reduce((a, r) => a + r.size, 0);
      const colorOf = new Map(sliceRows.map((r, i) => [r.name, pal[i]]));
      const pieData = sliceRows.map((r, i) => ({ name: r.name, value: r.size, count: r.count, itemStyle: { color: pal[i] } }));
      if (restSize > 0) pieData.push({ name: "Autres", value: restSize, itemStyle: { color: neutral } });
      if (pieChart) {
        pieChart.setOption({
          tooltip: {
            trigger: "item", confine: true,
            formatter: p => `<b>${esc(p.name)}</b><br>${esc(size(p.value))} · ${esc(fmtPct(p.value, total))}` +
              (p.data.count != null ? `<br>${esc(nInt.format(p.data.count))} fichiers` : ""),
          },
          series: [{
            type: "pie", radius: ["42%", "70%"], center: ["50%", "52%"],
            avoidLabelOverlap: true, startAngle: 90, minShowLabelAngle: 5,
            itemStyle: { borderColor: css("--surface"), borderWidth: 2, borderRadius: 3 },
            label: { color: css("--ink"), formatter: p => `${p.name}\n${fmtPct(p.value, total)}`, fontSize: 12 },
            labelLine: { lineStyle: { color: css("--ink-2") } },
            data: total > 0 ? pieData : [],
          }],
          graphic: total > 0 ? [] : [{ type: "text", left: "center", top: "middle", style: { text: "Aucun fichier", fill: css("--ink-2") } }],
        }, { replaceMerge: ["series", "graphic"] });
      }

      const fam = state.group === "family";
      const maxSize = rows.length ? Math.max(...rows.map(r => r.size)) : 1;
      let h = `<thead><tr><th>${fam ? "Famille" : "Extension"}</th>${fam ? "" : "<th>Famille</th>"}` +
        `<th class="num">Taille</th><th class="num">Part</th><th class="num">Fichiers</th></tr></thead><tbody>`;
      for (const r of rows) {
        const sw = colorOf.get(r.name) || neutral;
        const label = r.name === OTHER_EXT ? `${r.extra} autres extensions` : r.name;
        h += `<tr><td><span class="sw" style="background:${sw}"></span>${esc(label)}</td>` +
          (fam ? "" : `<td class="muted">${esc(r.family)}</td>`) +
          `<td class="num">${esc(size(r.size))}</td>` +
          `<td class="num"><span class="bar" style="width:${Math.max(1, 48 * r.size / (maxSize || 1))}px"></span>${esc(fmtPct(r.size, total))}</td>` +
          `<td class="num">${esc(nInt.format(r.count))}</td></tr>`;
      }
      if (!rows.length) h += `<tr><td colspan="5" class="muted">Aucun fichier.</td></tr>`;
      $("ext-table").innerHTML = h + "</tbody>";
    }
    // Compte rendu (Claude, via MCP) du dossier sélectionné, ou rappel de la marche à suivre.
    function renderNote(n, hl) {
      const box = $("sel-note");
      const ex = opts.extras;
      const note = ex && n.k === "d" ? ex.note(n.path) : null;
      if (note) {
        const when = fmtDate(note.updatedAt);
        const drift = note.size && Math.abs(note.size - n.s) > 0.05 * Math.max(n.s, 1)
          ? ` · rédigé quand le dossier faisait ${size(note.size)}` : "";
        box.innerHTML = `<div class="note-head"><span>Compte rendu${note.author ? " · " + esc(note.author) : ""}</span>` +
          `<span class="muted">${esc(when)}${esc(drift)} · <button type="button" class="linkish" data-act="note-del">Effacer</button></span></div>` +
          `<div class="note-body">${miniMarkdown(note.text)}</div>`;
        box.hidden = false;
      } else if (hl === "current") {
        box.innerHTML = `<div class="note-body muted">C'est le dossier courant. Dans Claude Desktop, demandez ` +
          `« <b>Explique-moi le dossier courant d'OctoPhage</b> » : son compte rendu s'affichera ici.</div>`;
        box.hidden = false;
      } else {
        box.hidden = true;
        box.innerHTML = "";
      }
    }

    root.querySelectorAll("[data-group]").forEach(b => b.addEventListener("click", () => {
      state.group = b.dataset.group;
      renderPanel();
    }));
    $("sel-note").addEventListener("click", async e => {
      const b = e.target.closest("button[data-act=note-del]");
      if (b && opts.extras && await opts.extras.deleteNote(state.selected.path)) renderPanel();
    });
    $("sel-actions").addEventListener("click", async e => {
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      const n = state.selected;
      if (b.dataset.act === "highlight" && opts.extras) {
        b.disabled = true;
        try { await opts.extras.toggleHighlight(n); } finally { renderPanel(); }
        return;
      }
      if (!opts.actions) return;
      if (b.dataset.act === "reveal") opts.actions.reveal(n.path);
      if (b.dataset.act === "trash" && await opts.actions.trash(n.path, `le dossier « ${n.n} » (${size(n.s)})`)) {
        gone.add(n.path);
        renderHead(); renderPanel(); renderFiles();
      }
    });

    // -- Plus gros fichiers --------------------------------------------------------
    // Filtre « dossier sélectionné » : intervalle pré-ordre [lo, hi] du dossier.
    function fileFilter(n) {
      if (n.k === "d") return f => f[4] >= n.lo && f[4] <= n.hi;
      const parent = nodes[n.p];
      if (n.k === "files") return f => f[4] === parent.lo;
      const kept = parent.c.filter(c => c.k === "d");
      return f => f[4] > parent.lo && f[4] <= parent.hi && !kept.some(c => f[4] >= c.lo && f[4] <= c.hi);
    }
    let shownFiles = [];
    function renderFiles() {
      root.querySelectorAll("[data-scope]").forEach(b =>
        b.setAttribute("aria-pressed", String(b.dataset.scope === state.scope)));
      const limit = DATA.options.topFiles || 50;
      let list = DATA.files;
      const scoped = state.scope === "sel" && state.selected !== ROOT;
      if (scoped) list = list.filter(fileFilter(state.selected));
      list = list.slice(0, limit);
      shownFiles = list;
      const withActs = !!opts.actions;
      let h = `<thead><tr><th class="num">#</th><th>Fichier</th><th>Ext.</th><th class="num">Taille</th>` +
        `<th class="num">Part du total</th><th class="num">Modifié</th>${withActs ? "<th></th>" : ""}</tr></thead><tbody>`;
      list.forEach((f, i) => {
        const [dir, name] = splitPath(f[0]);
        const isG = isGone(f[0]);
        h += `<tr${isG ? ' class="gone"' : ""}><td class="num muted">${i + 1}</td>` +
          `<td><div class="fname">${esc(name)}</div><div class="fdir mono">${esc(dir)}</div></td>` +
          `<td class="muted">${esc(f[5])}</td><td class="num">${esc(size(f[1]))}</td>` +
          `<td class="num">${esc(fmtPct(f[1], S.size))}</td><td class="num muted">${esc(fmtDate(f[3]))}</td>` +
          (withActs ? `<td class="act">${isG ? '<span class="muted">À la corbeille</span>' :
            `<button type="button" class="btn small" data-fact="reveal" data-i="${i}">${esc(opts.actions.revealLabel || "Afficher")}</button>` +
            (opts.actions.trash ? ` <button type="button" class="btn small danger" data-fact="trash" data-i="${i}">Corbeille…</button>` : "")}</td>` : "") +
          `</tr>`;
      });
      if (!list.length) h += `<tr><td colspan="7" class="muted">Aucun fichier parmi les plus gros du scan.</td></tr>`;
      $("files-table").innerHTML = h + "</tbody>";
      const where = ROOT.path === S.root ? "du scan" : `de « ${ROOT.n} »`;
      root.querySelector('[data-scope="all"]').textContent = ROOT.path === S.root ? "Tout le scan" : `Tout « ${ROOT.n} »`;
      $("files-note").textContent = scoped
        ? `Fichiers de « ${state.selected.n} » présents parmi les ${nInt.format(DATA.files.length)} plus gros fichiers enregistrés ${where}.`
        : `Les ${limit} plus gros fichiers ${where} (taille réelle sur disque).`;
    }
    root.querySelectorAll("[data-scope]").forEach(b => b.addEventListener("click", () => {
      state.scope = b.dataset.scope;
      renderFiles();
    }));
    $("files-table").addEventListener("click", async e => {
      const b = e.target.closest("button[data-fact]");
      if (!b || !opts.actions) return;
      const f = shownFiles[+b.dataset.i];
      if (!f) return;
      if (b.dataset.fact === "reveal") opts.actions.reveal(f[0]);
      else if (await opts.actions.trash(f[0], `le fichier « ${splitPath(f[0])[1]} » (${size(f[1])})`)) {
        gone.add(f[0]);
        renderHead(); renderFiles();
      }
    });

    // -- Erreurs et exclusions -------------------------------------------------------
    function renderErrors() {
      const errs = DATA.errors;
      const n = S.errors;
      $("errors-title").textContent = n
        ? `${nInt.format(n)} chemin${n > 1 ? "s" : ""} illisible${n > 1 ? "s" : ""} (ignoré${n > 1 ? "s" : ""})`
        : "Aucune erreur de lecture";
      $("errors-hint").textContent = (S.platform || "").toLowerCase().includes("mac")
        ? "Sur macOS, accordez l'« Accès complet au disque » à l'application (Réglages Système › Confidentialité et sécurité), puis relancez le scan. Les dossiers réservés à l'administrateur resteront illisibles ; ils pèsent généralement peu."
        : "Relancez le scan avec des droits plus élevés pour lire ces chemins.";
      let h = "<thead><tr><th>Chemin</th><th>Erreur</th></tr></thead><tbody>";
      for (const [p, m] of errs) h += `<tr><td class="mono">${esc(p)}</td><td class="muted">${esc(m)}</td></tr>`;
      if (n > errs.length) h += `<tr><td colspan="2" class="muted">… et ${nInt.format(n - errs.length)} autres (commande « octophage errors ${S.id} »).</td></tr>`;
      $("errors-table").innerHTML = h + "</tbody>";
      const ex = S.excluded || [];
      $("excluded").innerHTML = ex.length
        ? "Non parcourus : " + ex.map(e => Array.isArray(e)
          ? `<code>${esc(e[0])}</code> (${esc(e[1])})` : `<code>${esc(e)}</code>`).join(", ")
        : "Aucun chemin exclu.";
    }

    // -- Contrôles -------------------------------------------------------------------
    const depthSel = $("depth");
    depthSel.innerHTML = [2, 3, 4, 5, 6, 7].map(d => `<option value="${d}">${d}</option>`).join("");
    depthSel.value = String(state.depth);
    depthSel.addEventListener("change", () => { state.depth = +depthSel.value; renderSunburst(); });
    const unitsSel = $("units");
    unitsSel.value = state.units;
    unitsSel.addEventListener("change", () => { state.units = unitsSel.value; renderAll(); });

    function renderAll() {
      renderHead();
      renderSunburst();
      renderPanel();
      renderFiles();
      renderErrors();
    }

    // Redimensionnement (fenêtre ou conteneur) et changement de thème clair/sombre.
    let resizeTimer = null;
    const onResize = () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (sunChart) sunChart.resize();
        if (pieChart) pieChart.resize();
        renderSunburst();
      }, 120);
    };
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(onResize) : null;
    if (ro) ro.observe($("sunburst")); else window.addEventListener("resize", onResize);
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    mq.addEventListener("change", renderAll);

    renderAll();

    return {
      refresh() { renderPanel(); },
      destroy() {
        if (ro) ro.disconnect(); else window.removeEventListener("resize", onResize);
        mq.removeEventListener("change", renderAll);
        if (sunChart) sunChart.dispose();
        if (pieChart) pieChart.dispose();
        root.innerHTML = "";
      },
    };
  }

  global.OctoReport = { mount, fmtSize, fmtPct, fmtDate, fmtDuration, miniMarkdown };
})(window);

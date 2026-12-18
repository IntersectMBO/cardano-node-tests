"use strict";

(function () {
  const SOURCE = document.querySelector('meta[name="dashboard-data"]').content;
  const REFRESH_MS = 60000;
  const DAY_MS = 86400000;
  const LATEST_ROWS = 12;
  const THEME_KEY = "cardano-test-runs-theme";
  const SYNC_TYPES = ["node-sync", "db-sync"];
  const TYPE_LABELS = { regression: "Regression", upgrade: "Upgrade", "node-sync": "Node sync", "db-sync": "db-sync" };
  const SVG = "http://www.w3.org/2000/svg";

  let data = null;
  let runMetadata = new Map();
  let days = 30;
  let kind = "all";
  let source = "all";
  let network = "all";
  let only = null;

  // Small DOM helpers. Data is only ever set as text, never as markup.
  const svgEl = (tag, attrs, text) => {
    const n = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const h = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const byId = (id) => document.getElementById(id);
  const fmt = (n) => Math.round(n).toLocaleString("en-US");
  const compact = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(2)}M` : n >= 1e4 ? `${(n / 1e3).toFixed(0)}k` : fmt(n));
  const dur = (s) => {
    const hh = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return hh ? `${fmt(hh)}h ${m}m` : `${m}m`;
  };
  const stamp = (iso) => iso.slice(0, 16).replace("T", " ");
  const dateOf = (ms) => new Date(ms).toISOString().slice(0, 10);
  const dayTick = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
  const monthTick = new Intl.DateTimeFormat("en-GB", { month: "short", year: "numeric", timeZone: "UTC" });

  function valid(doc) {
    return Boolean(doc) && doc.schema === 1 && typeof doc.generated_at === "string" && doc.all_time && doc.all_time.by_source &&
      ["test_runs", "daily", "latest", "releases"].every((k) => Array.isArray(doc[k]));
  }

  // A testrun is a name plus its source: a local "nightly" is not the CI "nightly".
  const keyOf = (e) => `${e.name}|${e.source}`;
  const typeOf = (key) => runMetadata.get(key)?.type ?? "regression";
  const kindMatch = (e) => kind === "all" || typeOf(keyOf(e)) === kind;
  const sourceMatch = (e) => source === "all" || e.source === source;
  const filterMatch = (e) => kindMatch(e) && sourceMatch(e) && (!only || keyOf(e) === only);

  function niceMax(v) {
    const p = Math.pow(10, Math.floor(Math.log10(Math.max(v, 1))));
    for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
    return 10 * p;
  }

  const W = 560;
  const H = 220;
  const PAD = { t: 10, r: 10, b: 24, l: 52 };
  const PW = W - PAD.l - PAD.r;
  const PH = H - PAD.t - PAD.b;

  function axes(svg, rows, lo, hi) {
    for (const f of [0, 0.5, 1]) {
      const y = PAD.t + PH - f * PH;
      svg.appendChild(svgEl("line", { class: f ? "grid" : "axis", x1: PAD.l, x2: W - PAD.r, y1: y, y2: y }));
      svg.appendChild(svgEl("text", { class: "tick", x: PAD.l - 6, y: y + 4, "text-anchor": "end" }, compact(lo + (hi - lo) * f)));
    }
    const step = PW / rows.length;
    const ticks = Math.min(rows.length, 5);
    for (let tick = 0; tick < ticks; tick += 1) {
      const i = Math.round(tick * (rows.length - 1) / Math.max(ticks - 1, 1));
      const row = rows[i];
      // Leave room for the full label at the right edge of the SVG.
      const x = Math.min(PAD.l + (i + 0.5) * step, W - 30);
      const label = row.label ?? dayTick.format(new Date(row.date));
      svg.appendChild(svgEl("text", { class: "tick", x, y: H - 6, "text-anchor": "middle" }, label));
    }
    return step;
  }

  function empty(svg, message = "No runs in this window") {
    svg.appendChild(svgEl("text", { class: "empty", x: W / 2, y: H / 2, "text-anchor": "middle" }, message));
  }

  function bars(container, rows, series, unit) {
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const totals = rows.map((r) => series.reduce((s, k) => s + r[k], 0));
    const max = niceMax(Math.max(...totals));
    const step = axes(svg, rows, 0, max);
    const bw = Math.max(1, step * 0.72);
    rows.forEach((r, i) => {
      const x = PAD.l + i * step + (step - bw) / 2;
      let y = PAD.t + PH;
      for (const k of series) {
        const hh = (r[k] / max) * PH;
        if (hh <= 0) continue;
        y -= hh;
        const rect = svgEl("rect", { class: k, x, y, width: bw, height: hh });
        rect.appendChild(svgEl("title", {}, `${r.date}: ${fmt(r[k])} ${unit(k)}`));
        svg.appendChild(rect);
      }
    });
    if (totals.every((t) => t === 0)) empty(svg);
    container.replaceChildren(svg);
  }

  function line(container, rows, key, opts) {
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const vals = rows.map((r) => r[key]).filter((v) => v !== null);
    if (!vals.length) {
      axes(svg, rows, 0, 1);
      empty(svg, opts.emptyMessage);
      container.replaceChildren(svg);
      return;
    }
    const lo = opts.zero ? 0 : Math.floor(Math.min(...vals) * 0.98);
    const hi = Math.max(niceMax(Math.max(...vals)), lo + 1);
    const step = axes(svg, rows, lo, hi);
    const pts = [];
    rows.forEach((r, i) => {
      if (r[key] !== null) pts.push([PAD.l + i * step + step / 2, PAD.t + PH - ((r[key] - lo) / (hi - lo)) * PH]);
    });
    if (opts.area) {
      const d = `M${pts[0][0]},${PAD.t + PH} ` + pts.map((p) => `L${p[0]},${p[1]}`).join(" ") + ` L${pts[pts.length - 1][0]},${PAD.t + PH} Z`;
      svg.appendChild(svgEl("path", { class: "area", d }));
    }
    svg.appendChild(svgEl("polyline", { class: opts.cls, points: pts.map((p) => p.join(",")).join(" ") }));
    const last = pts[pts.length - 1];
    svg.appendChild(svgEl("circle", { class: opts.dot, cx: last[0], cy: last[1], r: 4 }));
    svg.appendChild(svgEl("text", { class: "tick", x: last[0] - 6, y: last[1] - 8, "text-anchor": "end" }, compact(vals[vals.length - 1])));
    container.replaceChildren(svg);
  }

  function typeCell(e, steps) {
    const c = h("td");
    const key = keyOf(e);
    const t = typeOf(key);
    c.append(h("span", `tag t-${t}`, TYPE_LABELS[t] || t));
    if (steps > 1) c.append(h("span", "steps", `${steps} steps`));
    if (e.source === "local") c.append(h("span", "tag local", "Local"));
    if (e.release === true) c.append(h("span", "tag release", "Release"));
    return c;
  }

  function noRows(cols, message = "No runs in this window") {
    const tr = h("tr");
    const c = h("td", "none", message);
    c.colSpan = cols;
    tr.append(c);
    return [tr];
  }

  function renderRunList(windowDaily) {
    const counts = new Map();
    for (const d of windowDaily) {
      if (!kindMatch(d) || !sourceMatch(d)) continue;
      const key = keyOf(d);
      const group = counts.get(key) || { runs: 0, release: true };
      group.runs += d.runs;
      group.release = group.release && d.release === true;
      counts.set(key, group);
    }
    if (only && !counts.has(only)) only = null;
    const total = [...counts.values()].reduce((s, group) => s + group.runs, 0);
    const split = (key) => { const i = key.lastIndexOf("|"); return { name: key.slice(0, i), source: key.slice(i + 1) }; };
    const order = (k) => { const e = split(k); return [e.source === "local", counts.get(k).release, e.name]; };
    const keys = [...counts.keys()].sort((a, b) => {
      const x = order(a);
      const y = order(b);
      return (x[0] - y[0]) || (x[1] - y[1]) || x[2].localeCompare(y[2]);
    });
    const items = [["All test runs", null, total, null], ...keys.map((k) => [split(k).name, k, counts.get(k).runs, split(k)])];
    const list = byId("runlist");
    const active = document.activeElement;
    const focusedKey = list.contains(active) ? active.dataset.runKey : undefined;
    let focusedButton;
    list.replaceChildren(...items.map(([label, value, n, e]) => {
      const li = h("li");
      const b = h("button");
      b.type = "button";
      b.dataset.runKey = value ?? "";
      if (b.dataset.runKey === focusedKey) focusedButton = b;
      b.setAttribute("aria-pressed", String(only === value));
      const kindCls = e ? (e.source === "local" ? "kind local" : `kind ${typeOf(value)}`) : "kind";
      b.append(h("span", kindCls), h("span", "nm", e && e.source === "local" ? `${label} (local)` : label), h("span", "ct", fmt(n)));
      b.addEventListener("click", () => { only = value; render(); });
      li.append(b);
      return li;
    }));
    if (focusedKey !== undefined) (focusedButton || list.querySelector("button")).focus({ preventScroll: true });
  }

  function renderImpact(impact) {
    const panel = byId("impact");
    if (!impact) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    byId("i-found").textContent = fmt(impact.found);
    byId("i-bugs").textContent = fmt(impact.bugs);
    byId("i-open").textContent = fmt(impact.open);
    byId("i-comp").textContent = fmt(impact.components.length);

    const maxComp = Math.max(1, ...impact.components.map((c) => c.count));
    byId("comps").replaceChildren(...impact.components.map((c) => {
      const li = h("li");
      const bar = h("span", "bar");
      bar.style.width = `${(c.count / maxComp) * 100}%`;
      const track = h("span");
      track.append(bar);
      li.append(h("span", "mono", c.repo), track, h("span", "n", fmt(c.count)));
      return li;
    }));

    // One point per month from the first issue to the data date; the total only rises.
    const rows = [];
    if (impact.months.length) {
      const perMonth = new Map(impact.months.map((m) => [m.month, m.found]));
      const end = data.generated_at.slice(0, 7);
      let [y, m] = impact.months[0].month.split("-").map(Number);
      let found = 0;
      for (;;) {
        const key = `${y}-${String(m).padStart(2, "0")}`;
        found += perMonth.get(key) || 0;
        const date = `${key}-01`;
        rows.push({ date, label: monthTick.format(new Date(date)), cumul: found });
        if (key >= end) break;
        m += 1;
        if (m > 12) { m = 1; y += 1; }
      }
    }
    if (rows.length) line(byId("chart-issues"), rows, "cumul", { cls: "lineS", dot: "endpt", area: true, zero: true });
    else byId("chart-issues").replaceChildren();

    byId("issues").replaceChildren(...impact.latest.map((i) => {
      const tr = h("tr");
      const a = h("a", "issue-link");
      a.href = `https://github.com/${encodeURIComponent(impact.owner)}/${encodeURIComponent(i.repo)}/issues/${Number(i.number)}`;
      a.rel = "noopener";
      a.append(h("span", "ref", `#${Number(i.number)}`), document.createTextNode(i.title));
      const link = h("td");
      link.append(a);
      const type = h("td");
      type.append(h("span", i.bug ? "tag t-bug" : "tag", i.bug ? "Bug" : "Issue"));
      const state = h("td");
      state.append(h("span", "state", i.state === "open" ? "Open" : "Closed"));
      tr.append(h("td", "mono", i.opened), link, h("td", "mono", i.repo), type, state);
      return tr;
    }));
  }

  function renderSync(inWindow, ref) {
    const panel = byId("sync");
    const sync = data.sync;
    const usable = sync && Array.isArray(sync.runs);
    const syncTotals = [...runMetadata.values()].filter((e) => SYNC_TYPES.includes(e.type));
    const onlyType = only ? typeOf(only) : null;
    const hidden = !usable || !syncTotals.length || (kind !== "all" && !SYNC_TYPES.includes(kind)) || (only && !SYNC_TYPES.includes(onlyType));
    panel.hidden = hidden;
    if (hidden) return;
    const typeOfRun = (r) => (r.kind === "dbsync" ? "db-sync" : "node-sync");
    const nameOf = (r) => `sync-${r.kind}-${r.network}`;
    const runs = sync.runs.filter((r) => inWindow(r.started.slice(0, 10)) && sourceMatch(r)
      && (network === "all" || r.network === network)
      && (kind === "all" || typeOfRun(r) === kind)
      && (!only || keyOf({ name: nameOf(r), source: r.source }) === only));
    const count = (list, f) => list.filter(f).length;
    const seconds = (list) => list.reduce((s, r) => s + r.seconds, 0);
    const nodeRuns = count(runs, (r) => r.kind === "node");
    const dbsyncRuns = count(runs, (r) => r.kind === "dbsync");
    const mainnet = runs.filter((r) => r.network === "mainnet");
    const byNetwork = new Map();
    for (const r of runs) if (r.network !== "mainnet") byNetwork.set(r.network, (byNetwork.get(r.network) || 0) + 1);

    byId("y-runs").textContent = fmt(runs.length);
    byId("y-runs-hint").textContent = `${fmt(nodeRuns)} node sync · ${fmt(dbsyncRuns)} db-sync`;
    byId("y-time").textContent = dur(seconds(runs));
    byId("y-time-hint").textContent = `${dur(seconds(runs.filter((r) => r.kind === "node")))} node · ${dur(seconds(runs.filter((r) => r.kind === "dbsync")))} db-sync`;
    byId("y-mainnet").textContent = fmt(mainnet.length);
    byId("y-mainnet-hint").textContent = [...byNetwork].map(([n, c]) => `${fmt(c)} ${n}`).join(" · ") || "no other network";
    const latestMainnet = mainnet.find((r) => r.kind === "node" && r.completed);
    byId("y-latest").textContent = latestMainnet ? dur(latestMainnet.seconds) : "–";
    byId("y-latest-hint").textContent = latestMainnet ? `cardano-node ${latestMainnet.node || "?"} · ${latestMainnet.started.slice(0, 10)}` : "no completed mainnet node sync in this window";

    // All-time figures under the same filters, from the per test run totals.
    const allTime = syncTotals.filter((e) => filterMatch(e)
      && (network === "all" || e.name.endsWith(`-${network}`)));
    const atSum = (list, k) => list.reduce((s, e) => s + e[k], 0);
    byId("y-runs-all").textContent = `${fmt(atSum(allTime, "runs"))} all time`;
    byId("y-time-all").textContent = `${dur(atSum(allTime, "seconds"))} all time`;
    byId("y-mainnet-all").textContent = `${fmt(atSum(allTime.filter((e) => e.name.endsWith("-mainnet")), "runs"))} all time`;
    byId("y-latest-all").textContent = `${fmt(atSum(allTime.filter((e) => e.type === "node-sync"), "runs"))} node sync attempts all time`;

    const perDay = [];
    for (let i = days - 1; i >= 0; i -= 1) {
      const date = dateOf(ref - i * DAY_MS);
      const today = runs.filter((r) => r.started.slice(0, 10) === date);
      const hours = (net) => today.filter((r) => r.network === net).reduce((s, r) => s + r.seconds, 0) / 3600;
      perDay.push({ date, mainnet: hours("mainnet"), preview: hours("preview"), preprod: hours("preprod") });
    }
    bars(byId("chart-sync-hours"), perDay, ["mainnet", "preview", "preprod"], (k) => `hours spent on ${k} sync attempts`);
    const trend = mainnet.filter((r) => r.kind === "node" && r.completed).reverse().map((r) => ({ date: r.started.slice(0, 10), hours: r.seconds / 3600 }));
    line(byId("chart-sync-trend"), trend.length ? trend : [{ date: dateOf(ref), hours: null }], "hours", { cls: "lineS", dot: "endpt", area: true, zero: true });

  }

  function renderStatic() {
    const releases = data.releases.map((r) => {
      const li = h("li");
      const left = h("span");
      left.append(h("b", "", r.version ? `cardano-node ${r.version}` : r.name));
      if (r.version) left.append(h("span", "sub release-name", r.name));
      li.append(left, h("span", "sub", `${fmt(r.runs)} run${r.runs === 1 ? "" : "s"} · ${fmt(r.tests)} tests · ${r.last.slice(0, 10)}`));
      return li;
    });
    byId("releases").replaceChildren(...(releases.length ? releases : [h("li", "sub", "No release runs yet")]));
    renderImpact(data.impact);
    const hasReleaseSplit = data.daily.some((d) => typeof d.release === "boolean");
    byId("suite-release-note").textContent = hasReleaseSplit ? "Release runs are excluded."
      : "This feed does not separate release runs.";
  }

  function render() {
    if (!data) return;
    const end = data.generated_at.slice(0, 10);
    const ref = Date.parse(end);
    const start = dateOf(ref - (days - 1) * DAY_MS);
    const inWindow = (date) => date >= start && date <= end;
    const windowDaily = data.daily.filter((d) => inWindow(d.date));
    renderRunList(windowDaily);
    const daily = windowDaily.filter(filterMatch);

    const onlyLabel = only ? only.replace(/\|ci$/, "").replace(/\|local$/, " (local)") : null;
    byId("heading").textContent = onlyLabel || (kind === "all" ? "Cardano testing at a glance" : `${TYPE_LABELS[kind]} testing`);
    // The "What we test" cards follow the selected type, or the selected test run's type.
    const shownType = only ? typeOf(only) : kind;
    for (const card of document.querySelectorAll("[data-about]")) {
      card.hidden = shownType !== "all" && !card.dataset.about.split(" ").includes(shownType);
    }
    byId("subheading").textContent = `Last ${days} days · ${source === "all" ? "CI and local runs" : source === "ci" ? "CI runs" : "local runs"}`;

    const sum = (list, k) => list.reduce((s, d) => s + d[k], 0);
    const runsByType = (list, type) => sum(list.filter((d) => typeOf(keyOf(d)) === type), "runs");
    const runs = sum(daily, "runs");
    const byType = (type) => runsByType(daily, type);
    const localRuns = sum(daily.filter((d) => d.source === "local"), "runs");
    byId("t-runs").textContent = fmt(runs);
    byId("t-runs-hint").textContent = `${fmt(byType("regression"))} regression · ${fmt(byType("upgrade"))} upgrade · ${fmt(byType("node-sync"))} node sync · ${fmt(byType("db-sync"))} db-sync · ${fmt(localRuns)} local`;
    byId("t-cases").textContent = fmt(sum(daily, "tests"));
    byId("t-time").textContent = dur(sum(daily, "seconds"));

    // All-time figures for the same filters (test type, source, test run).
    const allTime = [...runMetadata.values()].filter(filterMatch);
    const atSum = (k) => allTime.reduce((s, t) => s + t[k], 0);
    byId("t-runs-all").textContent = `${fmt(atSum("runs"))} all time`;
    byId("t-cases-all").textContent = `${fmt(atSum("tests"))} all time`;
    byId("t-time-all").textContent = `${dur(atSum("seconds"))} all time`;
    const upgradeOnly = (list) => shownType === "upgrade"
      || (list.length > 0 && list.every((e) => typeOf(keyOf(e)) === "upgrade"));
    const cliUnavailable = upgradeOnly(daily);
    const attempts = (n) => `${fmt(n)} CLI submission attempt${n === 1 ? "" : "s"}`;
    byId("t-cli").textContent = cliUnavailable ? "–" : fmt(sum(daily, "invocations"));
    byId("t-cli-hint").textContent = cliUnavailable ? "Not collected" : attempts(sum(daily, "submits"));
    byId("t-cli-all").textContent = upgradeOnly(allTime) ? "Not collected all time"
      : `${fmt(atSum("invocations"))} recorded all time · ${attempts(atSum("submits"))}`;

    let running = atSum("tests") - sum(daily, "tests");
    const rows = [];
    for (let i = days - 1; i >= 0; i -= 1) {
      const date = dateOf(ref - i * DAY_MS);
      const today = daily.filter((d) => d.date === date);
      const tests = sum(today, "tests");
      running += tests;
      const suiteCandidates = today.filter((d) => d.source === "ci" && typeOf(keyOf(d)) === "regression" && d.release !== true && d.runs > 0);
      rows.push({
        date,
        regression: runsByType(today, "regression"),
        upgrade: runsByType(today, "upgrade"),
        "node-sync": runsByType(today, "node-sync"),
        "db-sync": runsByType(today, "db-sync"),
        tests,
        cumul: running,
        suite: suiteCandidates.length ? Math.max(...suiteCandidates.map((d) => d.tests / d.runs)) : null,
      });
    }
    bars(byId("chart-runs"), rows, ["regression", "upgrade", "node-sync", "db-sync"], (k) => `${TYPE_LABELS[k].toLowerCase()} runs`);
    bars(byId("chart-tests"), rows, ["tests"], () => "tests");
    line(byId("chart-cumul"), rows, "cumul", { cls: "lineA", dot: "endptA", area: false });
    line(byId("chart-suite"), rows, "suite", { cls: "lineS", dot: "endpt", area: true, emptyMessage: "No matching CI regression runs" });

    const groups = new Map();
    for (const d of daily) {
      const g = groups.get(keyOf(d)) || { name: d.name, source: d.source, release: true, runs: 0, tests: 0, seconds: 0 };
      g.runs += d.runs;
      g.tests += d.tests;
      g.seconds += d.seconds;
      g.release = g.release && d.release === true;
      groups.set(keyOf(d), g);
    }
    const byName = [...groups.entries()]
      .sort((a, b) => ((a[1].source === "local") - (b[1].source === "local")) || (a[1].release - b[1].release) || b[1].runs - a[1].runs)
      .map(([key, g]) => {
        const tr = h("tr");
        const last = runMetadata.get(key)?.last || "";
        tr.append(h("td", "", g.name), typeCell(g, 1), h("td", "num", fmt(g.runs)), h("td", "num", fmt(g.tests)),
          h("td", "num", dur(g.seconds)), h("td", "num", fmt(g.tests / g.runs)), h("td", "mono", last.slice(0, 10) <= end ? stamp(last) : "–"));
        return tr;
      });
    byId("by-name").replaceChildren(...(byName.length ? byName : noRows(7)));

    const latest = data.latest
      .filter((r) => inWindow(r.started.slice(0, 10)) && filterMatch(r))
      .slice(0, LATEST_ROWS)
      .map((r) => {
        const tr = h("tr");
        const versions = [r.node, r.db_sync ? `db-sync ${r.db_sync}` : null].filter(Boolean).join(" · ") || "–";
        tr.append(h("td", "mono", stamp(r.started)), h("td", "", r.name), typeCell(r, r.steps),
          h("td", "mono", versions), h("td", "num", fmt(r.tests)), h("td", "num", dur(r.seconds)));
        return tr;
      });
    const emptyLatest = runs ? "No matching runs in the recent sample" : undefined;
    byId("latest").replaceChildren(...(latest.length ? latest : noRows(6, emptyLatest)));
    renderSync(inWindow, ref);
  }

  function totalsThroughSnapshot(doc) {
    // Older feeds include future days in all-time totals. Subtract them once per snapshot.
    const end = doc.generated_at.slice(0, 10);
    const totals = new Map(doc.test_runs.map((r) => [keyOf(r), { ...r }]));
    for (const d of doc.daily) {
      if (d.date <= end) continue;
      const total = totals.get(keyOf(d));
      if (!total) continue;
      for (const metric of ["runs", "tests", "seconds", "invocations", "submits"]) {
        total[metric] -= d[metric];
      }
    }
    return new Map([...totals].filter(([, r]) => r.runs > 0));
  }

  function renderUpdated(problem) {
    if (!data) {
      byId("updated").textContent = problem || "Loading…";
      return;
    }
    const minutes = Math.max(0, Math.round((Date.now() - Date.parse(data.generated_at)) / 60000));
    const ago = minutes < 1 ? "just now" : minutes < 120 ? `${minutes} minutes ago` : `${Math.round(minutes / 60)} hours ago`;
    byId("updated").textContent = `Updated ${ago}${problem ? ` · ${problem}` : ""}`;
  }

  async function load() {
    try {
      const response = await fetch(SOURCE, { cache: "no-cache" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const doc = await response.json();
      if (!valid(doc)) throw new Error("unexpected data");
      const changed = !data || doc.generated_at !== data.generated_at;
      data = doc;
      if (changed) {
        runMetadata = totalsThroughSnapshot(doc);
        renderStatic();
        render();
      }
      renderUpdated();
    } catch (err) {
      // Keep the last good data on screen and try again on the next poll.
      renderUpdated(`could not refresh (${err.message})`);
    }
  }

  function wire(selector, attr, set) {
    const buttons = document.querySelectorAll(selector);
    for (const b of buttons) {
      b.addEventListener("click", () => {
        for (const o of buttons) o.setAttribute("aria-pressed", String(o === b));
        set(b.dataset[attr]);
        render();
      });
    }
  }

  // Theme: "system" follows the operating system; light and dark override it.
  const themeButtons = document.querySelectorAll("[data-theme-choice]");
  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") document.documentElement.setAttribute("data-theme", choice);
    else document.documentElement.removeAttribute("data-theme");
    for (const b of themeButtons) b.setAttribute("aria-pressed", String(b.dataset.themeChoice === choice));
  }
  let saved = "system";
  try { saved = localStorage.getItem(THEME_KEY) || "system"; } catch (e) { /* storage blocked */ }
  applyTheme(saved);
  for (const b of themeButtons) {
    b.addEventListener("click", () => {
      applyTheme(b.dataset.themeChoice);
      try { localStorage.setItem(THEME_KEY, b.dataset.themeChoice); } catch (e) { /* storage blocked */ }
    });
  }

  wire("[data-days]", "days", (v) => { days = Number(v); });
  wire("[data-kind]", "kind", (v) => { kind = v; });
  wire("[data-source]", "source", (v) => { source = v; });
  wire("[data-network]", "network", (v) => { network = v; });

  load();
  setInterval(() => { if (document.visibilityState === "visible") load(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") load(); });
})();

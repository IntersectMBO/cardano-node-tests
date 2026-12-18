"use strict";

(function () {
  const SOURCE = document.querySelector('meta[name="sync-analyzer-data"]').content;
  // The chart data and zips are served next to the run list, under sync-analyzer/.
  const API = new URL("sync-analyzer/", new URL(SOURCE, location.href)).href;
  const REPORTS_PAGE = "../test_results/sync_tests.html";
  const REFRESH_MS = 300000;
  const MAX_SERIES_RETRIES = 2;
  const MAX_RETRY_WAIT_MS = 5000;
  const THEME_KEY = "cardano-test-runs-theme";
  const LETTERS = ["A", "B", "C", "D"];
  const COLORS = ["var(--run-a)", "var(--run-b)", "var(--run-c)", "var(--run-d)"];
  const ERAS = ["byron", "shelley", "allegra", "mary", "alonzo", "babbage", "conway"];
  const NETWORK_ORDER = ["mainnet", "preprod", "preview"];
  const GRAPHS = [
    { key: "progress", caption: "Sync progress with era boundaries", x: "Hours since start", y: "Chain tip (slots)", hover: "%{x:.2f} h, slot %{y:,.0f}" },
    { key: "era_seconds", caption: "Sync time per era", x: "Run", y: "Sync duration (s)" },
    { key: "epoch_seconds", caption: "Sync duration per epoch", x: "Epoch", y: "Sync duration (s)", hover: "Epoch %{x:.0f}: %{y:,.1f} s" },
    { key: "heap_by_slot", caption: "RAM (heap)", x: "Slot number", y: "Heap (GiB)", hover: "Slot %{x:,.0f}: %{y:.2f} GiB" },
    { key: "cpu_by_slot", caption: "CPU load, mean per million-slot band", x: "Start slot of band", y: "CPU (%)", hover: "From slot %{x:,.0f}: %{y:.1f}%" },
  ];
  const ERA_COLORS = ["#8dd3c7", "#bebada", "#fb8072", "#80b1d3", "#fdb462", "#b3de69", "#fccde5"];
  const GB = 1e9;

  let data = null;
  let network = "mainnet";
  let picks = [];
  let shown = null;
  let chartRequest = null;
  let charts = [];
  let plotlyLoad = null;
  // The server names how many runs a pick may hold.
  const maxPick = () => Math.min(LETTERS.length, (data && data.max_pick) || LETTERS.length);

  // The address names a comparison, so it can be shared: #<run ids joined by ->.
  const hashPicks = () => (/^#\d+(-\d+)*$/.test(location.hash) ? location.hash.slice(1).split("-").map(Number) : []);

  // Small DOM helpers. Data is only ever set as text, never as markup.
  const h = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const byId = (id) => document.getElementById(id);
  // Made here and not in the page file, so a cached copy of that file cannot lack it.
  const clear = h("button", "secondary", "Clear all");
  clear.type = "button";
  clear.disabled = true;
  byId("gen").after(clear);
  const fmt = (n) => Math.round(n).toLocaleString("en-US");
  const hms = (s) => {
    const t = Math.round(s);
    const hh = Math.floor(t / 3600);
    const m = Math.floor((t % 3600) / 60);
    return `${hh}:${String(m).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`;
  };
  const stamp = (iso) => iso.slice(0, 16).replace("T", " ");
  const dash = (v) => (v === null || v === undefined ? "–" : v);

  function valid(doc) {
    return Boolean(doc) && doc.schema === 1 && typeof doc.generated_at === "string" && Array.isArray(doc.runs);
  }

  const runsOf = (net) => data.runs.filter((r) => r.environment === net).sort((a, b) => a.started.localeCompare(b.started));
  const runById = (id) => data.runs.find((r) => r.id === id);
  // The picked runs oldest first, the order the server draws them in.
  const ordered = () => picks.map(runById).filter(Boolean).sort((a, b) => a.started.localeCompare(b.started) || a.id - b.id);
  const colorOf = (id) => COLORS[ordered().findIndex((r) => r.id === id)] || "var(--line)";
  const sameAsShown = () => shown !== null && shown.length === picks.length && ordered().every((r, i) => r.id === shown[i]);
  const runLabel = (r) => `${r.label} · ${r.started.slice(0, 10)} · run ${r.id}`;

  function note(text, isError) {
    const el = byId("hint");
    el.textContent = text;
    el.className = isError ? "hint err" : "hint";
  }

  function renderNetworks() {
    const present = [...new Set(data.runs.map((r) => r.environment))];
    const nets = [...NETWORK_ORDER.filter((n) => present.includes(n)), ...present.filter((n) => !NETWORK_ORDER.includes(n)).sort()];
    if (!nets.includes(network)) network = nets[0] || "mainnet";
    byId("networks").replaceChildren(...nets.map((n) => {
      const b = h("button", "", n);
      b.type = "button";
      b.setAttribute("aria-pressed", String(n === network));
      b.addEventListener("click", () => { network = n; resetPicks(); });
      return b;
    }));
  }

  // The newest run of each of the newest versions, oldest first like the cards and graphs.
  function newestPicks() {
    const versions = new Set();
    const ids = [];
    for (const r of runsOf(network).reverse()) {
      if (versions.has(r.version)) continue;
      versions.add(r.version);
      ids.push(r.id);
    }
    return ids.slice(0, maxPick()).reverse();
  }

  function resetPicks() {
    picks = newestPicks();
    renderNetworks();
    renderPicks();
    renderRuns();
    clearResults();
  }

  function renderPicks() {
    const runs = runsOf(network);
    const versions = byId("versions");
    const focusedIndex = [...versions.querySelectorAll("select")].indexOf(document.activeElement);
    versions.replaceChildren(...picks.map((id, i) => {
      const row = h("div", "vrow");
      row.style.setProperty("--sw", colorOf(id));
      const label = h("label");
      const caption = h("span");
      caption.append(h("span", "swatch"), document.createTextNode(`Version ${LETTERS[i]}`));
      const select = h("select");
      for (const r of runs) select.add(new Option(runLabel(r), String(r.id)));
      select.value = String(id);
      select.addEventListener("change", () => { picks[i] = Number(select.value); renderPicks(); renderRuns(); });
      label.append(caption, select);
      const remove = h("button", "remove", "×");
      remove.type = "button";
      remove.setAttribute("aria-label", `Remove version ${LETTERS[i]}`);
      remove.disabled = picks.length < 2;
      remove.addEventListener("click", () => { picks.splice(i, 1); renderPicks(); renderRuns(); });
      row.append(label, remove);
      return row;
    }));
    versions.querySelectorAll("select")[focusedIndex]?.focus({ preventScroll: true });
    const add = byId("add");
    add.disabled = picks.length >= maxPick() || picks.length >= runs.length;
    add.textContent = picks.length >= maxPick() ? `${maxPick()} of ${maxPick()} versions` : "+ Add version";
    byId("gen").disabled = !picks.length;
    renderStart();
  }

  function addPick() {
    const used = new Set(picks);
    const next = runsOf(network).slice().reverse().find((r) => !used.has(r.id));
    if (!next || picks.length >= maxPick()) return;
    picks.push(next.id);
    renderPicks();
    renderRuns();
  }

  function runCard(r) {
    const card = h("div", "run");
    card.style.setProperty("--sw", shown === null || sameAsShown() ? colorOf(r.id) : "var(--line)");
    const title = h("h3");
    title.append(h("span", "tag", LETTERS[picks.indexOf(r.id)]), document.createTextNode(`cardano-node ${r.label}`));
    const f = r.facts || {};
    const dl = h("dl");
    const rows = [
      ["Environment", r.environment],
      ["Run", f.started && f.ended ? `${stamp(f.started)} to ${stamp(f.ended)} UTC` : stamp(r.started)],
      ["cardano-cli", dash(f.cli)],
      ["Sync time", f.seconds ? `${hms(f.seconds)} (${fmt(f.seconds)} s)` : "–"],
      ["Chain size", f.chain_bytes ? `${(f.chain_bytes / GB).toFixed(1)} GB` : "–"],
    ];
    for (const [k, v] of rows) dl.append(h("dt", "", k), h("dd", "", v));
    const link = h("a", "btn secondary", `Download results zip${r.zip_bytes ? ` (${(r.zip_bytes / 1e6).toFixed(1)} MB)` : ""}`);
    link.href = `${API}runs/${encodeURIComponent(r.id)}/zip`;
    card.append(title, dl, link);
    return card;
  }

  function renderRuns() {
    const runs = ordered();
    byId("runs").replaceChildren(...(runs.length ? runs.map(runCard) : [h("div", "empty", `No stored runs on ${network} yet.`)]));
  }

  // The picks are the default whatever their order, which only sets the letters.
  const atDefault = () => String(picks.slice().sort()) === String(newestPicks().sort());

  // Keeps the graphs panel on the current picks until a graph is drawn, and
  // Clear all enabled while there is a drawn graph or a changed pick to undo.
  function renderStart() {
    clear.disabled = shown === null && atDefault();
    clear.title = clear.disabled ? "Nothing to clear" : "Remove the graphs and go back to the newest versions";
    if (shown !== null) return;
    const focused = document.activeElement.classList.contains("ready-go");
    byId("graphs").replaceChildren(picks.length ? readyPanel() : h("div", "empty", "The graphs show here after the first sync run is uploaded."));
    if (focused) byId("graphs").querySelector(".ready-go")?.focus({ preventScroll: true });
  }

  // What the picks hold before any graph is drawn: each run's sync time as a bar,
  // from the run list alone, and the button that loads the graphs.
  function readyPanel() {
    const panel = h("div", "ready");
    if (new Set(picks).size !== picks.length) {
      panel.append(h("p", "ready-title", "The same run is selected twice"), h("p", "ready-sub", "Change one or remove it."));
      return panel;
    }
    const runs = ordered();
    const longest = Math.max(...runs.map((r) => (r.facts && r.facts.seconds) || 0));
    const title = runs.length === 1 ? `cardano-node ${runs[0].label} is ready` : `${atDefault() ? `The ${runs.length} newest versions` : `${runs.length} versions`} are ready to compare`;
    panel.append(h("p", "ready-title", title));
    const bars = h("div", "ready-bars");
    for (const r of runs) {
      const seconds = r.facts && r.facts.seconds;
      const bar = h("span", "ready-bar");
      bar.style.setProperty("--sw", colorOf(r.id));
      bar.style.setProperty("--len", longest && seconds ? `${(100 * seconds / longest).toFixed(1)}%` : "0%");
      bars.append(h("span", "ready-name", columnLabel(r, runs)), bar, h("span", "ready-time", seconds ? hms(seconds) : "–"));
    }
    const go = h("button", "btn ready-go", "Load graphs");
    go.type = "button";
    // The button goes with its panel; hand the focus to the one that stays.
    go.addEventListener("click", () => { show(); byId("gen").focus({ preventScroll: true }); });
    panel.append(bars, h("p", "ready-sub", `Full sync time on ${network}, hours:minutes:seconds. One run per version, so small gaps prove nothing. The graphs add sync progress, eras, epochs, RAM and CPU.`), go);
    return panel;
  }

  function clearResults() {
    clearCharts();
    shown = null;
    if (location.hash) history.replaceState(null, "", location.pathname + location.search);
    byId("graphs-title").textContent = "Graphs";
    renderStart();
    byId("numbers").replaceChildren(h("div", "empty", "The tables fill in with the graphs."));
    note("");
  }

  function captioned(title, table, foot) {
    const block = h("div");
    const cap = h("p", "tablecap");
    cap.append(h("b", "", title));
    const wrap = h("div", "tablewrap");
    wrap.append(table);
    block.append(cap, wrap, h("p", "tablecap", foot));
    return block;
  }

  // Two runs of one version are told apart by their start date, and by their run id
  // when the date repeats too, as in the graphs' legend.
  function columnLabel(r, runs) {
    const sameVersion = runs.filter((o) => o.label === r.label);
    if (sameVersion.length < 2) return r.label;
    const date = r.started.slice(0, 10);
    const sameDate = sameVersion.filter((o) => o.started.slice(0, 10) === date);
    return sameDate.length < 2 ? `${r.label} (${date})` : `${r.label} (${date}, run ${r.id})`;
  }

  function headerRow(runs, extra) {
    const tr = h("tr");
    tr.append(h("th", "", ""));
    runs.forEach((r, i) => {
      const th = h("th");
      if (extra) th.colSpan = 2;
      const sw = h("span", "swatch");
      sw.style.setProperty("--sw", COLORS[i]);
      th.append(sw, document.createTextNode(columnLabel(r, runs)));
      tr.append(th);
    });
    return tr;
  }

  function delta(cur, base) {
    if (base === null || base === undefined || cur === null || cur === undefined) return null;
    const d = cur - base;
    const pct = base ? (d / base) * 100 : 0;
    const sign = d > 0 ? "+" : d < 0 ? "−" : "±";
    return h("span", `delta ${d < 0 ? "faster" : d > 0 ? "slower" : ""}`, `${sign}${fmt(Math.abs(d))} s (${sign}${Math.abs(pct).toFixed(1)}%)`);
  }

  function eraTable(runs) {
    const table = h("table");
    table.append(h("thead"), h("tbody"));
    const head = headerRow(runs, true);
    const sub = h("tr");
    sub.append(h("th", "", ""));
    for (const r of runs) sub.append(h("th", "", "time"), h("th", "", "slots/s"));
    table.tHead.replaceChildren(head, sub);
    const base = runs[0].facts;
    const present = new Set();
    for (const r of runs) if (r.facts) for (const e of Object.keys(r.facts.eras)) present.add(e);
    const eras = [...ERAS.filter((e) => present.has(e)), ...[...present].filter((e) => !ERAS.includes(e))];
    const rows = eras.map((era) => {
      const tr = h("tr");
      tr.append(h("td", "", era));
      runs.forEach((r, i) => {
        const x = r.facts && r.facts.eras[era];
        const time = h("td", "mono", x && x.seconds !== null ? hms(x.seconds) : "–");
        const d = i && x && base && base.eras[era] ? delta(x.seconds, base.eras[era].seconds) : null;
        if (d) time.append(d);
        tr.append(time, h("td", "mono", x && x.slots_per_second !== null ? fmt(x.slots_per_second) : "–"));
      });
      return tr;
    });
    const total = h("tr", "total");
    total.append(h("td", "", "Total"));
    runs.forEach((r, i) => {
      const f = r.facts || {};
      const time = h("td", "mono", f.seconds ? hms(f.seconds) : "–");
      const d = i && f.seconds && base && base.seconds ? delta(f.seconds, base.seconds) : null;
      if (d) time.append(d);
      total.append(time, h("td", "mono", f.seconds && f.last_slot ? fmt(f.last_slot / f.seconds) : "–"));
    });
    table.tBodies[0].replaceChildren(...rows, total);
    const foot = runs.length > 1
      ? `Deltas are against ${columnLabel(runs[0], runs)}, the oldest pick. Slots per second is the era's slot count divided by its sync time, so it does not depend on chain length.`
      : "Slots per second is the era's slot count divided by its sync time. Add a second version to see deltas.";
    return captioned("Sync time per era", table, foot);
  }

  function factsTable(runs) {
    const table = h("table", "facts-table");
    table.append(h("thead"), h("tbody"));
    table.tHead.replaceChildren(headerRow(runs, false));
    const gb = (bytes) => (bytes ? `${(bytes / GB).toFixed(1)} GB` : "–");
    const rows = [
      ["Run (UTC)", (f) => (f.started && f.ended ? `${stamp(f.started)} to ${stamp(f.ended)}` : "–")],
      ["cardano-cli", (f) => dash(f.cli)],
      ["Final epoch / slot", (f) => (f.last_slot ? `${dash(f.last_epoch)} / ${fmt(f.last_slot)}` : "–")],
      ["Chain size", (f) => gb(f.chain_bytes)],
      ["Seconds per GB of chain", (f) => (f.seconds && f.chain_bytes ? fmt(f.seconds / (f.chain_bytes / GB)) : "–")],
      ["Host", (f) => (f.cores ? `${f.cores} cores, ${dash(f.ram_gb)} GB RAM, Linux ${dash(f.kernel)}` : "–")],
      ["RSS peak / at end", (f) => (f.rss_peak_bytes ? `${gb(f.rss_peak_bytes)} / ${gb(f.rss_end_bytes)}` : "–")],
      ["CPU median / p95", (f) => (f.cpu_median !== null && f.cpu_median !== undefined ? `${fmt(f.cpu_median)}% / ${fmt(f.cpu_p95)}%` : "–")],
      ["Slow epochs", (f) => (f.slow_epochs && f.slow_epochs.length
        ? f.slow_epochs.map((o) => `epoch ${o.epoch}: ${fmt(o.seconds)} s (neighbours ${fmt(o.neighbours)} s)`).join("; ")
        : f.slow_epochs ? "none" : "–")],
    ];
    table.tBodies[0].replaceChildren(...rows.map(([label, cell]) => {
      const tr = h("tr");
      tr.append(h("td", "", label));
      for (const r of runs) tr.append(h("td", "mono", cell(r.facts || {})));
      return tr;
    }));
    const foot = runs.some((r) => !r.facts)
      ? "A run shown with dashes has no readable results file; its zip is still there to download."
      : "Slow epochs took far longer than the epochs around them.";
    return captioned("Run facts", table, foot);
  }

  const graphVersion = (runs) => runs.map((r) => r.uploaded).join(",");

  function clearCharts() {
    chartRequest?.abort();
    chartRequest = null;
    for (const { plot } of charts) window.Plotly.purge(plot);
    charts = [];
  }

  function loadPlotly() {
    if (!plotlyLoad) {
      plotlyLoad = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = "https://cdn.jsdelivr.net/npm/plotly.js-basic-dist-min@4.3.1/plotly-basic.min.js";
        script.integrity = "sha384-a9dSNTqokvbB2fBqbZ5jXASQCrbOqiPUamBRgRefEpjobx77awiWQGAP/IPwqrXh";
        script.crossOrigin = "anonymous";
        const failed = () => {
          script.remove();
          plotlyLoad = null;
          reject(new Error("The chart library could not be loaded."));
        };
        script.addEventListener("load", () => window.Plotly ? resolve() : failed(), { once: true });
        script.addEventListener("error", failed, { once: true });
        document.head.append(script);
      });
    }
    return plotlyLoad;
  }

  function retryWait(header) {
    if (!header) return 1000;
    if (/^\d+$/.test(header)) return Number(header) * 1000;
    const date = Date.parse(header);
    return Number.isNaN(date) ? 1000 : Math.max(0, date - Date.now());
  }

  function waitBeforeRetry(ms, signal) {
    signal.throwIfAborted();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        signal.removeEventListener("abort", cancel);
        resolve();
      }, ms);
      function cancel() {
        clearTimeout(timer);
        reject(signal.reason);
      }
      signal.addEventListener("abort", cancel, { once: true });
    });
  }

  async function loadSeries(run, signal) {
    const url = `${API}runs/${encodeURIComponent(run.id)}/series.json`;
    let response = await fetch(url, { signal });
    for (let retry = 0; response.status === 503 && retry < MAX_SERIES_RETRIES; retry += 1) {
      const delay = retryWait(response.headers.get("Retry-After"));
      if (delay > MAX_RETRY_WAIT_MS) break;
      await waitBeforeRetry(delay, signal);
      response = await fetch(url, { signal });
    }
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new Error(error?.message || `HTTP ${response.status}`);
    }
    const series = await response.json();
    if (series?.schema !== 1 || series.run_id !== run.id
        || !GRAPHS.every(({ key }) => key === "era_seconds" ? series[key] : Array.isArray(series[key]))
        || !series.era_start_slots) {
      throw new Error("Unexpected chart data");
    }
    if (series.uploaded !== run.uploaded) {
      throw new Error("A newer upload is available; the charts will refresh with the run list");
    }
    return series;
  }

  function chartTheme() {
    const css = getComputedStyle(document.documentElement);
    const color = (name) => css.getPropertyValue(name).trim();
    return {
      colors: ["--run-a", "--run-b", "--run-c", "--run-d"].map(color),
      background: color("--panel"),
      foreground: color("--fg"),
      grid: color("--line"),
    };
  }

  function updateChartTheme() {
    const theme = chartTheme();
    for (const { plot, runPositions } of charts) {
      const colors = runPositions.map((pos) => theme.colors[pos]);
      const traces = colors.length ? { "line.color": colors, "marker.color": colors } : {};
      window.Plotly.update(plot, traces, {
        paper_bgcolor: theme.background,
        plot_bgcolor: theme.background,
        "font.color": theme.foreground,
        "xaxis.gridcolor": theme.grid,
        "yaxis.gridcolor": theme.grid,
      });
    }
  }

  function lineTraces(graph, datasets, colors) {
    return datasets.flatMap(({ series, label, position }) => {
      const points = series[graph.key];
      if (!points.length) return [];
      const color = colors[position];
      return [{
        type: "scatter",
        mode: points.length === 1 ? "markers" : "lines",
        name: label,
        x: points.map(([x]) => graph.key === "progress" ? x / 3600 : x),
        y: points.map(([, y]) => y),
        line: { color },
        marker: { color },
        hovertemplate: graph.hover,
      }];
    });
  }

  function eraBars(datasets) {
    return ERAS.flatMap((era, i) => {
      const values = datasets.map(({ series }) => series.era_seconds[era] ?? null);
      if (values.every((value) => value === null)) return [];
      return [{
        type: "bar",
        name: era,
        x: datasets.map(({ label }) => label),
        y: values,
        marker: { color: ERA_COLORS[i] },
        hovertemplate: "%{x}: %{y:,.0f} s",
      }];
    });
  }

  function progressGuides(datasets) {
    let best = [];
    let highest = 0;
    for (const { series } of datasets) {
      const boundaries = Object.entries(series.era_start_slots);
      if (boundaries.length > best.length) best = boundaries;
      highest = Math.max(highest, series.progress.at(-1)?.[1] ?? 0);
    }
    const reached = best.filter(([, slot]) => slot <= highest);
    return {
      shapes: reached.map(([, slot]) => ({
        type: "line", xref: "paper", x0: 0, x1: 1, y0: slot, y1: slot, layer: "below",
        line: { color: "#888", width: 1, dash: "dot" },
      })),
      annotations: reached.map(([era, slot]) => ({
        xref: "paper", x: 1, y: slot, text: era, showarrow: false, xanchor: "right", yanchor: "bottom",
      })),
    };
  }

  async function drawChart(grid, graph, datasets, signal) {
    const lead = graph.key === "progress";
    const era = graph.key === "era_seconds";
    const touch = matchMedia("(any-pointer: coarse)").matches;
    const figure = h("figure", lead ? "lead" : "");
    const caption = h("figcaption", "", graph.caption);
    const plot = h("div", "sync-chart");
    plot.setAttribute("aria-label", graph.caption);
    figure.append(plot, caption);
    grid.append(figure);

    const theme = chartTheme();
    const traces = era ? eraBars(datasets) : lineTraces(graph, datasets, theme.colors);
    if (!traces.length) {
      plot.replaceWith(h("div", "empty", "No samples for this chart in the selected runs."));
      return;
    }
    try {
      await window.Plotly.newPlot(plot, traces, {
        height: lead ? 400 : 330,
        margin: { t: 35, r: 12, b: 45, l: 58 },
        paper_bgcolor: theme.background,
        plot_bgcolor: theme.background,
        font: { color: theme.foreground },
        xaxis: { title: { text: graph.x }, automargin: true, gridcolor: theme.grid, type: era ? "category" : "linear" },
        yaxis: { title: { text: graph.y }, automargin: true, gridcolor: theme.grid, rangemode: "tozero" },
        legend: { orientation: "h", y: 1.02, yanchor: "bottom" },
        barmode: "stack",
        dragmode: touch ? false : "zoom",
        ...(lead ? progressGuides(datasets) : {}),
      }, {
        responsive: true,
        displaylogo: false,
        modeBarButtonsToRemove: touch ? ["zoom2d", "pan2d", "select2d", "lasso2d"] : [],
      });
    } catch (error) {
      window.Plotly.purge(plot);
      plot.replaceWith(h("div", "problem", `Could not draw this chart: ${error.message}`));
      return;
    }
    if (signal.aborted) {
      window.Plotly.purge(plot);
      return;
    }
    const runPositions = era ? [] : datasets.filter(({ series }) => series[graph.key].length).map(({ position }) => position);
    charts.push({ plot, runPositions });
    if (touch) {
      const zoom = h("button", "btn secondary chart-zoom", "Drag to zoom");
      zoom.type = "button";
      zoom.setAttribute("aria-label", `Drag to zoom: ${graph.caption}`);
      zoom.setAttribute("aria-pressed", "false");
      zoom.addEventListener("click", () => {
        const enabled = zoom.getAttribute("aria-pressed") !== "true";
        window.Plotly.relayout(plot, { dragmode: enabled ? "zoom" : false });
        zoom.setAttribute("aria-pressed", String(enabled));
      });
      figure.append(zoom);
    }
  }

  async function renderGraphs(runs) {
    clearCharts();
    chartRequest = new AbortController();
    const { signal } = chartRequest;
    const status = h("p", "graph-status", "Loading chart library...");
    status.setAttribute("role", "status");
    const grid = h("div", "graphs");
    byId("graphs").replaceChildren(status, grid);
    try {
      await loadPlotly();
    } catch (error) {
      if (signal.aborted) return;
      status.classList.add("problem");
      status.textContent = error.message;
      return;
    }
    if (signal.aborted) return;

    status.textContent = "Loading chart data...";
    const responses = await Promise.allSettled(runs.map((run) => loadSeries(run, signal)));
    if (signal.aborted) return;
    const datasets = [];
    const problems = [];
    responses.forEach((result, position) => {
      const label = columnLabel(runs[position], runs);
      if (result.status === "fulfilled") datasets.push({ series: result.value, label, position });
      else problems.push(`${label}: ${result.reason.message}.`);
    });
    status.hidden = !problems.length;
    status.classList.toggle("problem", Boolean(problems.length));
    status.textContent = problems.join(" ");
    if (!datasets.length) return;
    for (const graph of GRAPHS) {
      if (signal.aborted) return;
      await drawChart(grid, graph, datasets, signal);
    }
  }

  function showFromHash(ids) {
    const named = [...new Set(ids || hashPicks())];
    if (!named.length) return;
    const wanted = named.filter((id) => runById(id));
    if (!wanted.length) {
      note("The link names runs this page does not hold.", true);
      return;
    }
    if (wanted.length > maxPick()) {
      note(`The link names ${wanted.length} runs; this page shows at most ${maxPick()}.`, true);
      return;
    }
    network = runById(wanted[0]).environment;
    picks = wanted.filter((id) => runById(id).environment === network);
    renderNetworks();
    renderPicks();
    renderRuns();
    show();
    if (picks.length !== named.length) note("Some runs the link named are not stored or are on another network; the rest are shown.", true);
  }

  function show() {
    if (new Set(picks).size !== picks.length) {
      note("Two picks are the same run. Pick a different one or remove it.", true);
      return;
    }
    const runs = ordered();
    if (!runs.length) return;
    shown = runs.map((r) => r.id);
    renderRuns();
    renderStart();
    const hash = `#${shown.slice().sort((a, b) => a - b).join("-")}`;
    if (location.hash !== hash) history.replaceState(null, "", hash);
    byId("graphs-title").textContent = `Graphs: ${runs.map((r) => r.label).join(" vs ")} (${network})`;
    renderGraphs(runs);
    renderNumbers(runs);
    note(runs.length === 1 ? "Showing one run." : `Comparing ${runs.length} runs. The line colours match the swatches above.`);
  }

  function renderNumbers(runs) {
    byId("numbers").replaceChildren(eraTable(runs), factsTable(runs));
  }

  function refreshResults(previous) {
    if (shown === null) return;
    const runs = shown.map(runById);
    if (runs.some((r) => !r || r.environment !== network)) {
      clearResults();
      return;
    }
    // Refresh the displayed comparison independently of edits to the pickers.
    const oldRuns = shown.map((id) => previous.runs.find((r) => r.id === id));
    if (graphVersion(runs) !== graphVersion(oldRuns)) renderGraphs(runs);
    if (runs.some((r, i) => JSON.stringify(r.facts) !== JSON.stringify(oldRuns[i].facts))) renderNumbers(runs);
  }

  function renderUpdated(problem) {
    if (!data) {
      byId("updated").textContent = problem || "Loading…";
      return;
    }
    const minutes = Math.max(0, Math.round((Date.now() - Date.parse(data.generated_at)) / 60000));
    const ago = minutes < 1 ? "just now" : minutes < 120 ? `${minutes} minutes ago` : minutes < 2880 ? `${Math.round(minutes / 60)} hours ago` : `${Math.round(minutes / 1440)} days ago`;
    byId("updated").textContent = `Run list updated ${ago} · ${fmt(data.runs.length)} stored runs${problem ? ` · ${problem}` : ""}`;
  }

  let loading = null;
  function load() {
    if (!loading) loading = loadOnce().finally(() => { loading = null; });
    return loading;
  }

  async function loadOnce() {
    const before = data;
    try {
      const response = await fetch(SOURCE, { cache: "no-cache" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const doc = await response.json();
      if (!valid(doc)) throw new Error("unexpected data");
      const first = !data;
      const changed = first || doc.generated_at !== data.generated_at;
      const untouched = !first && shown === null && atDefault();
      data = doc;
      if (first) {
        // Read the address before the reset clears it.
        const wanted = hashPicks();
        resetPicks();
        showFromHash(wanted);
      } else if (changed) {
        renderNetworks();
        picks = picks.filter((id) => runById(id) && runById(id).environment === network);
        // An untouched page follows the feed to the versions that are newest now.
        if (!picks.length || (untouched && !atDefault())) resetPicks();
        else {
          refreshResults(before);
          renderPicks();
          renderRuns();
        }
      }
      renderUpdated();
    } catch (err) {
      // Keep the last data that rendered on screen and try again on the next poll.
      data = before;
      renderUpdated(`could not refresh (${err.message})`);
      if (!data) byId("runs").replaceChildren(h("div", "empty", `The run list could not be loaded (${err.message}). The address of the results service is set in this page's sync-analyzer-data tag.`));
    }
  }

  // The published reports are the pages under the Sync Tests section of this site.
  async function loadReports() {
    const list = byId("reports");
    try {
      const response = await fetch(REPORTS_PAGE, { cache: "no-cache" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const seen = new Set();
      const items = [];
      for (const a of page.querySelectorAll('a[href*="sync_reports/"]')) {
        const href = a.getAttribute("href").split("#")[0];
        if (!href.endsWith(".html") || seen.has(href)) continue;
        seen.add(href);
        const li = h("li");
        const link = h("a", "", a.textContent.trim());
        link.href = new URL(href, new URL(REPORTS_PAGE, location.href)).href;
        li.append(link);
        items.push(li);
      }
      byId("reports-count").textContent = String(items.length);
      list.replaceChildren(...(items.length ? items : [h("li", "meta", "No reports published yet")]));
    } catch (err) {
      list.replaceChildren(h("li", "meta", "The report list could not be read; use the link below."));
    }
  }

  // Theme: "system" follows the operating system; light and dark override it.
  const themeButtons = document.querySelectorAll("[data-theme-choice]");
  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") document.documentElement.setAttribute("data-theme", choice);
    else document.documentElement.removeAttribute("data-theme");
    for (const b of themeButtons) b.setAttribute("aria-pressed", String(b.dataset.themeChoice === choice));
    updateChartTheme();
  }
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", updateChartTheme);
  let saved = "system";
  try { saved = localStorage.getItem(THEME_KEY) || "system"; } catch (e) { /* storage blocked */ }
  applyTheme(saved);
  for (const b of themeButtons) {
    b.addEventListener("click", () => {
      applyTheme(b.dataset.themeChoice);
      try { localStorage.setItem(THEME_KEY, b.dataset.themeChoice); } catch (e) { /* storage blocked */ }
    });
  }

  byId("add").addEventListener("click", addPick);
  byId("gen").addEventListener("click", show);
  clear.addEventListener("click", () => { resetPicks(); (document.querySelector(".ready-go") || byId("gen")).focus({ preventScroll: true }); });

  window.addEventListener("hashchange", () => { if (data) showFromHash(); });

  load();
  loadReports();
  setInterval(() => { if (document.visibilityState === "visible") load(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") load(); });
})();

const { chromium } = require('playwright');

function percentile(arr, p) {
  if (!arr.length) return 0;
  const s = [...arr].sort((a,b)=>a-b);
  const i = Math.max(0, Math.min(s.length - 1, Math.round((s.length - 1) * p)));
  return s[i];
}
function median(arr){ return percentile(arr,0.5); }

async function runScenario(browser, disableEventSource) {
  const context = await browser.newContext({ ignoreHTTPSErrors: true });
  await context.addInitScript(({ disableEventSource }) => {
    if (disableEventSource) {
      try { Object.defineProperty(window, 'EventSource', { value: undefined, configurable: true }); } catch (_) {}
    }
    window.__yakPerf = { fcp:0, lcp:0, longTasks:[], net:[], rafFrames:0, rafStart:0, rafEnd:0 };
    const p = window.__yakPerf;
    try {
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) if (e.name === 'first-contentful-paint') p.fcp = e.startTime || 0;
      }).observe({ type: 'paint', buffered: true });
    } catch (_) {}
    try {
      new PerformanceObserver((list) => {
        const entries = list.getEntries();
        if (entries && entries.length) p.lcp = Math.max(p.lcp || 0, entries[entries.length - 1].startTime || 0);
      }).observe({ type: 'largest-contentful-paint', buffered: true });
    } catch (_) {}
    try {
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) p.longTasks.push({ start: e.startTime || 0, dur: e.duration || 0 });
      }).observe({ type: 'longtask', buffered: true });
    } catch (_) {}

    const origFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const url = String((args && args[0]) || '');
      const t0 = performance.now();
      const res = await origFetch(...args);
      const t1 = performance.now();
      const rec = { url, status: Number(res.status || 0), dur: Math.max(0, t1 - t0), size: 0 };
      try { res.clone().arrayBuffer().then((b)=>{ rec.size = b?.byteLength || 0; }).catch(()=>{}); } catch (_) {}
      p.net.push(rec);
      return res;
    };

    const runRaf = () => {
      p.rafStart = performance.now();
      p.rafEnd = p.rafStart + 10000;
      const tick = (ts) => { if (ts > p.rafEnd) return; p.rafFrames += 1; requestAnimationFrame(tick); };
      requestAnimationFrame(tick);
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', runRaf, { once: true });
    else runRaf();
  }, { disableEventSource });

  const page = await context.newPage();
  await page.goto('http://127.0.0.1:5000/', { waitUntil: 'domcontentloaded', timeout: 30000 });

  const games = ['pvp', 'crash', 'lucky', 'mines'];
  for (const g of games) {
    const sel = `[data-solo-game="${g}"]`;
    try {
      const el = page.locator(sel).first();
      if (await el.count()) await el.click({ timeout: 2000 });
    } catch (_) {}
    await page.waitForTimeout(4000);
  }
  await page.waitForTimeout(5000);

  const data = await page.evaluate(() => {
    const nav = performance.getEntriesByType('navigation')[0] || null;
    const resources = performance.getEntriesByType('resource') || [];
    const jsCss = resources.filter((r) => {
      const n = String(r.name || '');
      return n.includes('.js') || n.includes('.css');
    });
    const totalBundleBytes = jsCss.reduce((a, r) => a + Number(r.transferSize || r.encodedBodySize || 0), 0);
    const p = window.__yakPerf || { net: [], longTasks: [] };
    const apiReq = (p.net || []).filter((r) => /\/(feed|leaderboard|pvp|lucky|crash|mines)/.test(String(r.url || '')));
    return {
      nav: nav ? { ttfb: Number((nav.responseStart || 0) - (nav.requestStart || 0)) } : null,
      fcp: Number(p.fcp || 0),
      lcp: Number(p.lcp || 0),
      longTasks: p.longTasks || [],
      apiReq,
      totalBundleBytes,
      fps: (p.rafFrames && p.rafEnd > p.rafStart) ? Number((p.rafFrames / ((p.rafEnd - p.rafStart) / 1000)).toFixed(2)) : 0,
    };
  });

  await context.close();

  const reqDur = data.apiReq.map((r) => Number(r.dur || 0));
  const reqSize = data.apiReq.map((r) => Number(r.size || 0));
  const longDur = (data.longTasks || []).map((x) => Number(x.dur || 0));
  const fcp = Number(data.fcp || 0);
  const ttiHeuristic = fcp > 0
    ? Math.max(fcp, ...((data.longTasks || []).filter((x) => (x.start || 0) >= fcp && (x.dur || 0) >= 50).map((x) => (x.start || 0) + (x.dur || 0))), fcp)
    : 0;

  return {
    ttfb_ms: Number((data.nav?.ttfb || 0).toFixed(2)),
    fcp_ms: Number((data.fcp || 0).toFixed(2)),
    lcp_ms: Number((data.lcp || 0).toFixed(2)),
    tti_heuristic_ms: Number((ttiHeuristic || 0).toFixed(2)),
    bundle_bytes_js_css: Number(data.totalBundleBytes || 0),
    api_count: data.apiReq.length,
    api_avg_ms: Number((reqDur.reduce((a,b)=>a+b,0) / Math.max(1, reqDur.length)).toFixed(2)),
    api_p95_ms: Number(percentile(reqDur, 0.95).toFixed(2)),
    api_total_bytes: Number(reqSize.reduce((a,b)=>a+b,0).toFixed(0)),
    long_tasks_count: longDur.filter((d)=>d>=50).length,
    long_tasks_total_ms: Number(longDur.reduce((a,b)=>a+b,0).toFixed(2)),
    fps_estimated: Number((data.fps || 0).toFixed(2)),
  };
}

function summarize(rows){
  const keys = Object.keys(rows[0] || {});
  const out = {};
  for (const k of keys) out[k] = Number(median(rows.map((r)=>Number(r[k]||0))).toFixed(2));
  return out;
}

(async () => {
  let browser;
  try { browser = await chromium.launch({ headless: true }); }
  catch (e) { browser = await chromium.launch({ channel: 'msedge', headless: true }); }

  // warmup
  {
    const c = await browser.newContext();
    const p = await c.newPage();
    await p.goto('http://127.0.0.1:5000/', { waitUntil: 'domcontentloaded', timeout: 30000 });
    await p.waitForTimeout(1500);
    await c.close();
  }

  const beforeRuns = [];
  const afterRuns = [];
  for (let i = 0; i < 3; i++) {
    beforeRuns.push(await runScenario(browser, true));
    afterRuns.push(await runScenario(browser, false));
  }

  await browser.close();

  const before = summarize(beforeRuns);
  const after = summarize(afterRuns);
  console.log(JSON.stringify({ before, after, beforeRuns, afterRuns }, null, 2));
})();

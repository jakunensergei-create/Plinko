const { chromium } = require('playwright');

const MODES = ['pvp', 'crash', 'lucky', 'mines'];

function percentile(arr, p) {
  if (!arr.length) return 0;
  const s = [...arr].sort((a, b) => a - b);
  const i = Math.max(0, Math.min(s.length - 1, Math.round((s.length - 1) * p)));
  return s[i];
}

function median(arr) {
  return percentile(arr, 0.5);
}

async function installPerfHooks(context) {
  await context.addInitScript(() => {
    window.__yakPerfMode = {
      marks: [],
      net: [],
      longTasks: [],
      activeMark: '',
      rafFrames: 0,
      rafStart: 0,
      rafEnd: 0,
    };

    const perf = window.__yakPerfMode;

    try {
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) {
          perf.longTasks.push({
            mark: String(perf.activeMark || ''),
            start: Number(e.startTime || 0),
            dur: Number(e.duration || 0),
          });
        }
      }).observe({ type: 'longtask', buffered: true });
    } catch (_) {}

    const origFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const url = String((args && args[0]) || '');
      const t0 = performance.now();
      const res = await origFetch(...args);
      const t1 = performance.now();
      perf.net.push({
        mark: String(perf.activeMark || ''),
        url,
        status: Number(res.status || 0),
        dur: Math.max(0, t1 - t0),
      });
      return res;
    };

    window.__yakPerfBegin = (label, durationMs) => {
      perf.activeMark = String(label || '');
      perf.rafFrames = 0;
      perf.rafStart = performance.now();
      perf.rafEnd = perf.rafStart + Math.max(1000, Number(durationMs || 8000));
      const tick = (ts) => {
        if (ts > perf.rafEnd) return;
        perf.rafFrames += 1;
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    };

    window.__yakPerfEnd = (label) => {
      const now = performance.now();
      const duration = Math.max(1, (now - perf.rafStart) / 1000);
      const fps = Number((perf.rafFrames / duration).toFixed(2));
      perf.marks.push({
        label: String(label || perf.activeMark || ''),
        fps,
        durationMs: Number((duration * 1000).toFixed(2)),
      });
      perf.activeMark = '';
      return fps;
    };
  });
}

async function runMode(page, mode, durationMs = 8000) {
  const selector = `[data-solo-game="${mode}"]`;
  const el = page.locator(selector).first();
  if (!(await el.count())) {
    return { mode, ok: false, reason: 'button_not_found' };
  }
  await el.click({ timeout: 3000, force: true });
  await page.waitForTimeout(500);

  await page.evaluate(({ mode, durationMs }) => {
    window.__yakPerfBegin(mode, durationMs);
  }, { mode, durationMs });

  await page.waitForTimeout(durationMs + 300);

  const fps = await page.evaluate(({ mode }) => window.__yakPerfEnd(mode), { mode });
  await page.evaluate(() => {
    const overlay = document.querySelector('#fullscreenGameOverlay');
    overlay?.classList?.remove('active');
    overlay?.classList?.add('hidden');
    document.body?.classList?.remove('fullscreen-open');
    document.querySelectorAll('.game-panel.active').forEach((node) => node.classList.remove('active'));
  });
  await page.waitForTimeout(250);
  return { mode, ok: true, fps: Number(fps || 0) };
}

async function singleRun(browser) {
  const context = await browser.newContext({ ignoreHTTPSErrors: true });
  await installPerfHooks(context);
  const page = await context.newPage();
  await page.goto('http://127.0.0.1:5000/', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await page.waitForTimeout(1400);

  const byMode = {};
  for (const mode of MODES) {
    byMode[mode] = await runMode(page, mode, 8000);
  }

  const perf = await page.evaluate(() => window.__yakPerfMode || {});
  await context.close();

  return { byMode, perf };
}

function summarizeRuns(runs) {
  const result = {};
  for (const mode of MODES) {
    const fpsValues = runs
      .map((run) => Number(run.byMode?.[mode]?.fps || 0))
      .filter((x) => Number.isFinite(x) && x > 0);
    result[mode] = {
      runs: fpsValues,
      fps_median: Number(median(fpsValues).toFixed(2)),
      fps_p95: Number(percentile(fpsValues, 0.95).toFixed(2)),
      fps_min: Number((fpsValues.length ? Math.min(...fpsValues) : 0).toFixed(2)),
      fps_max: Number((fpsValues.length ? Math.max(...fpsValues) : 0).toFixed(2)),
    };
  }
  return result;
}

(async () => {
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
  } catch (_) {
    browser = await chromium.launch({ channel: 'msedge', headless: true });
  }

  const runs = [];
  for (let i = 0; i < 3; i += 1) {
    runs.push(await singleRun(browser));
  }

  await browser.close();
  console.log(JSON.stringify({
    summary: summarizeRuns(runs),
    raw: runs.map((run) => run.byMode),
  }, null, 2));
})();

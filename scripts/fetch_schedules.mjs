import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
const { chromium } = await import('playwright-core').catch(() => import('playwright'));

const REGIONS = [
  { id: 'kyiv', name: 'м. Київ', url: 'https://www.dtek-kem.com.ua/ua/shutdowns', yasno: { regionId: 25, dsoId: 902 } },
  { id: 'kyiv-region', name: 'Київська обл.', url: 'https://www.dtek-krem.com.ua/ua/shutdowns' },
  { id: 'dnipro', name: 'Дніпропетровська обл.', url: 'https://www.dtek-dnem.com.ua/ua/shutdowns', yasno: { regionId: 3, dsoId: 301 } },
  { id: 'odesa', name: 'Одеська обл.', url: 'https://www.dtek-oem.com.ua/ua/shutdowns' },
];

const OUT_DIR = path.resolve(process.cwd(), 'schedules');
const MAX_RETRY = 3;

function kyivMidnightTimestamp(dateStr) {
  const [y, m, d] = dateStr.split('-').map(Number);
  // Find exact UTC epoch for 00:00 in Europe/Kyiv on YYYY-MM-DD
  const guess = Date.UTC(y, m - 1, d, 0, 0, 0);
  const fmt = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Europe/Kyiv',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  const parts = Object.fromEntries(fmt.formatToParts(new Date(guess)).map((p) => [p.type, p.value]));
  const localAsUtc = Date.UTC(
    Number(parts.year),
    Number(parts.month) - 1,
    Number(parts.day),
    Number(parts.hour === '24' ? '0' : parts.hour),
    Number(parts.minute),
    0,
  );
  const offsetMs = localAsUtc - guess;
  return Math.floor((guess - offsetMs) / 1000);
}

function yasnoSlotsToHours(slots) {
  // Map 48 half-hour slots (0..1440 min) into DTEK hour map {"1".."24": "yes"|"no"|"first"|"second"}
  const halves = new Array(48).fill(false);
  for (const s of slots || []) {
    if (s.type !== 'Definite') continue;
    const startIdx = Math.max(0, Math.floor(s.start / 30));
    const endIdx = Math.min(48, Math.ceil(s.end / 30));
    for (let i = startIdx; i < endIdx; i++) halves[i] = true;
  }
  const hours = {};
  for (let h = 0; h < 24; h++) {
    const first = halves[h * 2];
    const second = halves[h * 2 + 1];
    if (first && second) hours[String(h + 1)] = 'no';
    else if (first) hours[String(h + 1)] = 'first';
    else if (second) hours[String(h + 1)] = 'second';
    else hours[String(h + 1)] = 'yes';
  }
  return hours;
}

async function fetchFromYasno(region) {
  if (!region.yasno) return null;
  const url = `https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/${region.yasno.regionId}/dsos/${region.yasno.dsoId}/planned-outages`;
  console.log(`[${region.id}] Fallback to YASNO API: ${url}`);
  const resp = await fetch(url, {
    headers: { Accept: 'application/json' },
    signal: AbortSignal.timeout(15000),
  });
  if (!resp.ok) {
    throw new Error(`YASNO HTTP ${resp.status}`);
  }
  const raw = await resp.json();
  const dataByTs = {};
  let todayTs = null;
  let latestUpdated = null;

  for (const [groupKey, info] of Object.entries(raw || {})) {
    if (!info || typeof info !== 'object') continue;
    if (info.updatedOn && (!latestUpdated || info.updatedOn > latestUpdated)) {
      latestUpdated = info.updatedOn;
    }
    for (const dayKey of ['today', 'tomorrow']) {
      const day = info[dayKey];
      if (!day || day.status !== 'ScheduleApplies' || !day.date || !Array.isArray(day.slots)) continue;
      const dateStr = String(day.date).slice(0, 10);
      const ts = String(kyivMidnightTimestamp(dateStr));
      if (dayKey === 'today' && !todayTs) todayTs = ts;
      if (!dataByTs[ts]) dataByTs[ts] = {};
      dataByTs[ts][`GPV${groupKey}`] = yasnoSlotsToHours(day.slots);
    }
  }

  if (!Object.keys(dataByTs).length) {
    throw new Error('YASNO returned no ScheduleApplies data');
  }

  return {
    fact: {
      data: dataByTs,
      update: null,
      today: todayTs ? Number(todayTs) : Number(Object.keys(dataByTs).sort()[0]),
    },
    preset: {},
    source: 'yasno_api',
    updatedOn: latestUpdated,
  };
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function readExisting(filePath) {
  try {
    const raw = await readFile(filePath, 'utf-8');
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

function extractBalancedJson(html, marker) {
  const idx = html.indexOf(marker);
  if (idx === -1) return null;
  const braceStart = html.indexOf('{', idx + marker.length);
  if (braceStart === -1) return null;

  let depth = 0;
  let inStr = false;
  let escape = false;
  for (let i = braceStart; i < html.length; i++) {
    const ch = html[i];
    if (escape) {
      escape = false;
      continue;
    }
    if (ch === '\\' && inStr) {
      escape = true;
      continue;
    }
    if (ch === '"') {
      inStr = !inStr;
      continue;
    }
    if (!inStr) {
      if (ch === '{') depth++;
      else if (ch === '}') {
        depth--;
        if (depth === 0) {
          return JSON.parse(html.slice(braceStart, i + 1));
        }
      }
    }
  }
  return null;
}

async function scrapeRegion(context, region) {
  const outPath = path.join(OUT_DIR, `${region.id}.json`);
  const nowIso = new Date().toISOString();
  let lastError = null;

  for (let attempt = 1; attempt <= MAX_RETRY; attempt++) {
    const page = await context.newPage();
    try {
      console.log(`[${region.id}] Attempt ${attempt}/${MAX_RETRY}: ${region.url}`);
      await page.goto(region.url, { waitUntil: 'networkidle', timeout: 120000 });
      await page.waitForTimeout(500);

      const html = await page.content();
      let fact = null;
      let preset = null;

      try {
        const fromWindow = await page.evaluate(() => {
          const ds = window.DisconSchedule;
          return ds ? { fact: ds.fact || null, preset: ds.preset || null } : null;
        });
        if (fromWindow) {
          fact = fromWindow.fact;
          preset = fromWindow.preset;
        }
      } catch {}

      if (!fact) fact = extractBalancedJson(html, 'DisconSchedule.fact');
      if (!preset) preset = extractBalancedJson(html, 'DisconSchedule.preset');

      if (!fact && !preset) {
        throw new Error(`No DisconSchedule found in HTML (${html.length} bytes)`);
      }

      const existing = await readExisting(outPath);
      const factChanged = JSON.stringify(existing?.fact || {}) !== JSON.stringify(fact || {});
      const presetChanged = JSON.stringify(existing?.preset || {}) !== JSON.stringify(preset || {});

      if (existing && !factChanged && !presetChanged) {
        console.log(`[${region.id}] Schedule unchanged, skipping write.`);
        return;
      }

      const payload = {
        regionId: region.id,
        regionAffiliation: region.name,
        lastUpdated: nowIso,
        fact: fact || {},
        preset: preset || {},
        lastUpdateStatus: {
          status: 'parsed',
          ok: true,
          at: nowIso,
          attempt,
        },
      };

      await writeFile(outPath, JSON.stringify(payload, null, 2) + '\n', 'utf-8');
      console.log(`[${region.id}] Saved schedule successfully (${html.length} bytes HTML).`);
      return;
    } catch (err) {
      lastError = err;
      console.warn(`[${region.id}] Attempt ${attempt} failed: ${err.message}`);
      if (attempt < MAX_RETRY) {
        await sleep(2000 * attempt + Math.floor(Math.random() * 500));
      }
    } finally {
      await page.close();
    }
  }

  console.warn(`[${region.id}] All ${MAX_RETRY} Playwright attempts failed.`);

  if (region.yasno) {
    try {
      const yasnoRes = await fetchFromYasno(region);
      if (yasnoRes) {
        const existing = await readExisting(outPath);
        const factChanged = JSON.stringify(existing?.fact || {}) !== JSON.stringify(yasnoRes.fact || {});
        if (existing && !factChanged && existing.source === 'yasno_api') {
          console.log(`[${region.id}] YASNO schedule unchanged, skipping write.`);
          return;
        }
        const payload = {
          regionId: region.id,
          regionAffiliation: region.name,
          lastUpdated: yasnoRes.updatedOn || nowIso,
          source: 'yasno_api',
          fact: yasnoRes.fact,
          preset: existing?.preset || {},
          lastUpdateStatus: {
            status: 'parsed',
            ok: true,
            source: 'yasno_api',
            fallbackFrom: String(lastError?.message || lastError),
            at: nowIso,
          },
        };
        await writeFile(outPath, JSON.stringify(payload, null, 2) + '\n', 'utf-8');
        console.log(`[${region.id}] Saved schedule from YASNO API fallback.`);
        return;
      }
    } catch (yasnoErr) {
      console.warn(`[${region.id}] YASNO fallback failed: ${yasnoErr.message}`);
      lastError = yasnoErr;
    }
  }

  const existing = await readExisting(outPath);
  if (existing) {
    existing.lastUpdateStatus = {
      status: 'error',
      ok: false,
      message: String(lastError?.message || lastError),
      at: nowIso,
    };
    await writeFile(outPath, JSON.stringify(existing, null, 2) + '\n', 'utf-8');
    console.log(`[${region.id}] Preserved existing fact/preset data.`);
  }
}

async function main() {
  await mkdir(OUT_DIR, { recursive: true });

  const onlyRegion = (process.env.REGION || '').trim().toLowerCase();
  const selectedRegions = onlyRegion
    ? REGIONS.filter((r) => r.id === onlyRegion)
    : REGIONS;

  if (!selectedRegions.length) {
    throw new Error(`Unknown REGION='${onlyRegion}'. Expected one of: ${REGIONS.map((r) => r.id).join(', ')}`);
  }

  const launchOpts = { headless: true };
  if (process.env.PLAYWRIGHT_CHANNEL) {
    launchOpts.channel = process.env.PLAYWRIGHT_CHANNEL;
  }
  const browser = await chromium.launch(launchOpts);

  try {
    const context = await browser.newContext({
      locale: 'uk-UA',
      timezoneId: 'Europe/Kyiv',
      userAgent:
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
    });

    for (const region of selectedRegions) {
      await scrapeRegion(context, region);
    }
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error('Fatal scraper error:', err);
  process.exit(1);
});

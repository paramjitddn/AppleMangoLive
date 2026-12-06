import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  ["CE", "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624200CE-20260818_151000-live.xlsx"],
  ["PE", "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624500PE-20260818_151000-live.xlsx"],
];

function bump(map, key, amount = 1) {
  const normalized = key ?? "<null>";
  map[normalized] = (map[normalized] ?? 0) + amount;
}

function parseJsonAfter(line, marker) {
  const start = line.indexOf(marker);
  if (start < 0) return null;
  const brace = line.indexOf("{", start + marker.length);
  if (brace < 0) return null;
  try { return JSON.parse(line.slice(brace)); } catch { return null; }
}

function numericSummary(records) {
  const out = {};
  for (const rec of records) {
    for (const [key, value] of Object.entries(rec ?? {})) {
      if (typeof value !== "number" || !Number.isFinite(value)) continue;
      const s = out[key] ??= { min: value, max: value, sum: 0, count: 0 };
      s.min = Math.min(s.min, value);
      s.max = Math.max(s.max, value);
      s.sum += value;
      s.count += 1;
    }
  }
  for (const s of Object.values(out)) s.avg = s.sum / s.count;
  return out;
}

for (const [label, path] of files) {
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  const sheetInfo = JSON.parse(`[${(await wb.inspect({ kind: "sheet", include: "id,name", maxChars: 12000 })).ndjson.split("\n").filter(Boolean).join(",")}]`);
  const logSheet = wb.worksheets.getItem("SessionLog");
  const logRows = logSheet.getUsedRange(true).values.flat().map((value) => String(value ?? ""));
  const counts = {};
  const rowsByMarker = {};
  const funnelFailures = {};
  const funnelMatchedRules = {};
  const avoidRules = {};
  const avoidReasons = {};
  const healthReasons = {};
  const rejectedReasons = {};
  const signalMetricSamples = [];
  const canonicalFeatures = [];
  const examples = {};
  let firstTimestamp = null;
  let lastTimestamp = null;

  const markers = [
    "[EPE READY]", "[EPE WARM-UP]", "[EPE_RULE_FUNNEL]", "[AVOID_RULE_BLOCK]",
    "[SIGNAL REJECTED]", "[SIGNAL METRICS]", "[ENGINE HEARTBEAT]", "[ORDER",
    "POSITION OPEN", "ENTRY EXECUTED", "TRADE EXECUTED", "[ERROR]", "[WARNING]",
    "Session completed", "Trading session stopped", "Market session ended", "Forward test completed",
  ];

  logRows.forEach((line, index) => {
    const row = index + 1;
    const ts = line.match(/^(\d\d:\d\d:\d\d)/)?.[1];
    if (ts) { firstTimestamp ??= ts; lastTimestamp = ts; }
    for (const marker of markers) {
      if (line.includes(marker)) {
        bump(counts, marker);
        (rowsByMarker[marker] ??= []).push(row);
        examples[marker] ??= { row, line };
        examples[`${marker}:last`] = { row, line };
      }
    }

    if (line.includes("[EPE_RULE_FUNNEL]")) {
      const obj = parseJsonAfter(line, "[EPE_RULE_FUNNEL]");
      if (obj) {
        for (const rule of obj.rules ?? []) {
          const key = `${rule.rule_id} :: ${rule.first_failed_stage ?? (rule.matched ? "MATCHED" : "UNKNOWN")}`;
          bump(funnelFailures, key);
        }
        for (const ruleId of obj.matched_rule_ids ?? []) bump(funnelMatchedRules, ruleId);
      }
    }

    if (line.includes("[AVOID_RULE_BLOCK]")) {
      const obj = parseJsonAfter(line, "[AVOID_RULE_BLOCK]");
      if (obj) {
        for (const id of obj.avoid_rule_ids ?? [obj.avoid_rule_id]) bump(avoidRules, id);
        for (const reason of obj.avoid_reasons ?? [obj.reason]) bump(avoidReasons, reason);
        canonicalFeatures.push(obj.canonical_features ?? {});
      }
    }

    if (line.includes("[ENGINE HEARTBEAT]")) {
      const reason = line.match(/health_reason=([^|]+)/)?.[1]?.trim();
      if (reason) bump(healthReasons, reason);
    }

    if (line.includes("[SIGNAL REJECTED]")) {
      const reason = line.match(/reason=(.*)$/)?.[1]?.trim();
      if (reason) bump(rejectedReasons, reason);
    }

    if (line.includes("[SIGNAL METRICS]")) {
      const raw = line.match(/raw_gate=([^|]+)/)?.[1]?.trim();
      const calls = Number(line.match(/generator_calls=(\d+)/)?.[1]);
      const triggered = Number(line.match(/triggered=(\d+)/)?.[1]);
      signalMetricSamples.push({ row, raw, calls, triggered, line });
    }
  });

  const finalSignal = signalMetricSamples.at(-1) ?? null;
  const maxSignal = signalMetricSamples.reduce((best, x) => !best || x.calls > best.calls ? x : best, null);
  const maxTriggered = signalMetricSamples.reduce((best, x) => !best || x.triggered > best.triggered ? x : best, null);
  const importantExamples = Object.fromEntries(Object.entries(examples).filter(([key]) =>
    /EPE READY|EPE_RULE_FUNNEL|AVOID_RULE_BLOCK|SIGNAL REJECTED|SIGNAL METRICS|ERROR|completed|stopped|ended/.test(key)
  ));

  console.log(JSON.stringify({
    label, path, sheets: sheetInfo, logRows: logRows.length, firstTimestamp, lastTimestamp,
    counts, rowsByMarker: Object.fromEntries(Object.entries(rowsByMarker).map(([k, rows]) => [k, { first: rows[0], last: rows.at(-1), count: rows.length }])),
    funnelFailures, funnelMatchedRules, avoidRules, avoidReasons, rejectedReasons, healthReasons,
    finalSignal, maxSignal, maxTriggered, canonicalFeatureSummary: numericSummary(canonicalFeatures),
    importantExamples,
  }, null, 2));
}

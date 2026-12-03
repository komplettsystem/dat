// Runs docs/scripts/google_sheets_push.gs with stand-ins for Google's objects and prints what it would have sent, as JSON.
// Usage: node tests/gas_harness.js <scenario.json>   (scenario: {properties, tabs: {name: rows}, timeZone, responses})
const fs = require("fs");
const vm = require("vm");
const scenario = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const revive = (v) => (v && v.__date ? new Date(v.__date) : v);
const calls = [];
const log = [];
const slept = [];
const menus = [];
const two = (n) => String(n).padStart(2, "0");
const context = {
  console,
  Logger: {log: (m) => log.push(m)},
  PropertiesService: {getScriptProperties: () => ({getProperty: (k) => (k in scenario.properties ? scenario.properties[k] : null)})},
  SpreadsheetApp: {getUi: () => ({createMenu: (title) => { const m = {title, items: []}; menus.push(m); return {addItem(label, fn) { m.items.push([label, fn]); return this; }, addToUi() {}}; }}),
    getActive: () => ({
    getSpreadsheetTimeZone: () => scenario.timeZone || "UTC",
    getSheetByName: (name) => (scenario.tabs[name] ? {getDataRange: () => ({getValues: () => scenario.tabs[name].map((r) => r.map(revive))})} : null),
  })},
  // stands in for Google's formatter, in UTC only: it tests the script's choice of format, not Google's time zone handling
  Utilities: {sleep: (ms) => slept.push(ms), formatDate: (d, tz, fmt) => fmt.replace("yyyy", d.getUTCFullYear()).replace("MM", two(d.getUTCMonth() + 1)).replace("dd", two(d.getUTCDate()))
    .replace("HH", two(d.getUTCHours())).replace("mm", two(d.getUTCMinutes())).replace("ss", two(d.getUTCSeconds()))},
  UrlFetchApp: {fetch: (url, opts) => {
    calls.push({url, method: opts.method, contentType: opts.contentType, payload: opts.payload, headers: opts.headers});
    const given = (scenario.responses || [])[calls.length - 1];
    const fallback = /\/runs\//.test(url) ? {code: 200, text: JSON.stringify({state: "done", result: {status: "locked_new", rows: 1, download: "x.csv"}})}
      : /\/run$/.test(url) ? {code: 202, text: JSON.stringify({run_id: "r1"})} : {code: 201, text: "{}"};
    const r = given || fallback;
    return {getResponseCode: () => r.code, getContentText: () => r.text};
  }},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync("docs/scripts/google_sheets_push.gs", "utf8"), context);
let error = null;
try { scenario.openMenu ? context.onOpen() : context.pushSheet(); } catch (e) { error = e.message; }
process.stdout.write(JSON.stringify({calls, log, error, slept, menus}));

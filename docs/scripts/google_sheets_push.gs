/**
 * Sends one sheet of this spreadsheet to the data transformer and starts the run.
 *
 * Setup (details in docs/CUSTOMER-GUIDE.md):
 *   1. In the spreadsheet: Extensions > Apps Script. Paste this file over the empty one.
 *   2. Project Settings > Script properties > add these:
 *        SERVICE_URL  the address you were given, without a trailing slash
 *        TOKEN        a push token (it can only upload, start a run and read a run's state)
 *        FILE_NAME    the name of the upload, for example sheet.jsonl (must end in .jsonl)
 *        SHEET_NAME   the tab to send, for example Leads
 *        HEADER_ROW   (optional) the row that holds the column names; 1 if left out
 *        JOB          (optional) the job to start after the upload
 *   3. Save, reload the spreadsheet, and use the new menu "Data transformer" > "Send this sheet". The first time, approve the permissions
 *      Google asks for. (Without a reload, choose pushSheet in the Apps Script toolbar and press Run.)
 *
 * What it sends: the cells as they are, one JSON object per row, keyed by the column names in the header row. Dates and times become text
 * (2026-11-01, or 2026-11-01 10:15:00), empty cells become null, rows without any value are skipped. Formulas are sent as their calculated value, and a percentage or money format as the plain number (0.25, not 25%).
 * One upload can be up to 50 MB (Apps Script's limit); the service's plan may allow less.
 */

/** Adds the menu "Data transformer" > "Send this sheet" whenever the spreadsheet is opened. */
function onOpen() {
  SpreadsheetApp.getUi().createMenu('Data transformer').addItem('Send this sheet', 'pushSheet').addToUi();
}

function pushSheet() {
  const cfg = settings_();
  const book = SpreadsheetApp.getActive();
  const sheet = book.getSheetByName(cfg.sheetName);
  if (!sheet) throw new Error('There is no tab named "' + cfg.sheetName + '". Check the SHEET_NAME property.');
  const body = jsonLines_(sheet.getDataRange().getValues(), cfg.headerRow, book.getSpreadsheetTimeZone());
  if (!body) throw new Error('Nothing to send: no rows under header row ' + cfg.headerRow + ' of "' + cfg.sheetName + '".');
  const headers = {Authorization: 'Bearer ' + cfg.token};
  const up = UrlFetchApp.fetch(cfg.url + '/uploads/' + encodeURIComponent(cfg.fileName),
    {method: 'put', contentType: 'application/octet-stream', payload: body, headers: headers, muteHttpExceptions: true});
  say_('upload', up);
  if (up.getResponseCode() !== 201) return;
  if (cfg.job) {
    const run = UrlFetchApp.fetch(cfg.url + '/jobs/' + encodeURIComponent(cfg.job) + '/run',
      {method: 'post', contentType: 'application/json', payload: '{}', headers: headers, muteHttpExceptions: true});
    say_('run', run);
    waitForRun_(cfg, headers, JSON.parse(run.getContentText()).run_id);
  }
}

/** Checks the run every few seconds for about a minute and says how it ended. A run that is still going is not an error. */
function waitForRun_(cfg, headers, runId) {
  if (!runId) return;
  for (let i = 0; i < 20; i++) {
    Utilities.sleep(3000);
    const r = UrlFetchApp.fetch(cfg.url + '/runs/' + encodeURIComponent(runId), {method: 'get', headers: headers, muteHttpExceptions: true});
    say_('run state', r);
    const state = JSON.parse(r.getContentText());
    if (state.state === 'done') {
      Logger.log('The run finished: status ' + state.result.status + ', ' + state.result.rows + ' rows' + (state.result.download ? ', result ' + state.result.download : '') + '.');
      return;
    }
    if (state.state === 'failed') {
      throw new Error('The run failed: ' + (state.limit ? state.limit.error : state.error));
    }
  }
  Logger.log('The run is still going after about a minute. It keeps running; ask for the result later.');
}

function settings_() {
  const p = PropertiesService.getScriptProperties();
  const need = function (key) {
    const v = p.getProperty(key);
    if (!v) throw new Error('The script property ' + key + ' is missing. See Project Settings > Script properties.');
    return v;
  };
  const header = parseInt(p.getProperty('HEADER_ROW') || '1', 10);
  if (!(header >= 1)) throw new Error('HEADER_ROW must be a row number, 1 or more.');
  const fileName = need('FILE_NAME');
  if (!/\.jsonl$/.test(fileName)) throw new Error('FILE_NAME must end in .jsonl, for example sheet.jsonl.');
  return {url: need('SERVICE_URL').replace(/\/+$/, ''), token: need('TOKEN'), fileName: fileName, sheetName: need('SHEET_NAME'),
          headerRow: header, job: p.getProperty('JOB') || ''};
}

/** Rows of a sheet as JSON lines, or '' when there is nothing under the header. `values` is what getDataRange().getValues() returns. */
function jsonLines_(values, headerRow, timeZone) {
  const names = headerNames_(values[headerRow - 1] || []);
  const lines = [];
  for (let r = headerRow; r < values.length; r++) {
    const row = values[r];
    const obj = {};
    let any = false;
    for (let c = 0; c < names.length; c++) {
      const v = cell_(row[c], timeZone);
      if (v !== null) any = true;
      obj[names[c]] = v;
    }
    if (any) lines.push(JSON.stringify(obj));
  }
  return lines.length ? lines.join('\n') + '\n' : '';
}

/** Column names from a header row: blanks inside the table become column_<n>, repeats get _2, _3; trailing blanks are dropped. */
function headerNames_(row) {
  let last = -1;
  for (let i = 0; i < row.length; i++) if (String(row[i]).trim() !== '') last = i;
  const names = [];
  const seen = {};
  for (let i = 0; i <= last; i++) {
    const text = String(row[i]).trim();
    const name = text !== '' ? text : 'column_' + (i + 1);
    seen[name] = (seen[name] || 0) + 1;
    names.push(seen[name] === 1 ? name : name + '_' + seen[name]);
  }
  return names;
}

function cell_(v, timeZone) {
  if (v === '' || v === null || v === undefined) return null;
  if (Object.prototype.toString.call(v) === '[object Date]') {
    const midnight = Utilities.formatDate(v, timeZone, 'HH:mm:ss') === '00:00:00';
    return Utilities.formatDate(v, timeZone, midnight ? 'yyyy-MM-dd' : 'yyyy-MM-dd HH:mm:ss');
  }
  return v;
}

function say_(what, response) {
  const code = response.getResponseCode();
  Logger.log(what + ': HTTP ' + code + ' ' + response.getContentText());
  if (code >= 400) throw new Error(what + ' was refused (HTTP ' + code + '): ' + response.getContentText());
}

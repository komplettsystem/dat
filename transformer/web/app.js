"use strict";

// ---- helpers (plain functions, also loaded by the tests under node)

function fileNameFor(original) {
  // The service accepts letters, digits and _ . - only, starting with a letter or digit, at most 100 characters.
  let name = String(original).normalize("NFKD").replace(/[̀-ͯ]/g, "").replace(/[^A-Za-z0-9._-]+/g, "_").replace(/_{2,}/g, "_").replace(/^[^A-Za-z0-9]+/, "");
  if (name.length > 100) {
    const m = name.match(/(\.[A-Za-z0-9]+){1,2}$/);
    const ext = m && m[0].length <= 20 ? m[0] : "";
    name = name.slice(0, 100 - ext.length) + ext;
  }
  return name;
}

function freeNameFor(name, taken) {
  // A file uploaded under a name that is already held gets a number before its extension (catalog.csv, catalog_2.csv, catalog_3.csv); to replace a file, delete it first.
  if (taken.indexOf(name) < 0) return name;
  const m = name.match(/(\.[A-Za-z0-9]+){1,2}$/);
  const ext = m && m[0].length <= 20 ? m[0] : "";
  const base = name.slice(0, name.length - ext.length);
  for (let n = 2; ; n++) {
    const suffix = "_" + n + ext;
    const candidate = base.slice(0, 100 - suffix.length) + suffix;
    if (taken.indexOf(candidate) < 0) return candidate;
  }
}

function waitText(seconds) {
  if (seconds < 90) return seconds + " seconds";
  if (seconds < 5400) return "about " + Math.round(seconds / 60) + " minutes";
  return "about " + Math.round(seconds / 3600) + " hours";
}

function formatBytes(n) {
  if (n < 1024) return n + " B";
  if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
  return (n / 1048576).toFixed(1) + " MB";
}

function refusalText(status, body) {
  body = body || {};
  const msg = body.error || "The service answered with an error (" + status + ").";
  if (body.code === "token_scope") return "This token can only upload files and start runs. Use your customer token for this.";
  if (body.code === "quota_exceeded" || body.code === "too_many_failures") return msg + (body.retry_after_seconds ? " You can try again in " + waitText(body.retry_after_seconds) + "." : "");
  if (body.code === "not_in_plan") return msg + " Waiting does not help: your plan does not allow it.";
  if (status === 401) return "The token is wrong or has been cancelled.";
  if (status === 404) return "Not found: it does not exist, or it is not yours.";
  if (status === 502 || status === 503 || status === 504) return "The service did not answer, most likely because it was restarting. Nothing is lost on your side: wait a minute and press the button again.";
  return msg;
}

function pollFailure(status, body) {
  // what to say when asking how a run is going fails: a run is kept in the service's memory only, so after a restart it is simply gone (404)
  if (status === 404) return "The run is gone: the service was most likely restarted while it was running. Press the button again.";
  return refusalText(status, body);
}

function timeAndCost(r) {
  // " in 12 s (11 s waiting for the model). Model: 3 calls, $0.0094": what the run took and what it cost; nothing when the record lacks it.
  let text = "";
  if (typeof r.seconds === "number") {
    text += " in " + secondsText(r.seconds);
    if (r.model_seconds >= 1) text += " (" + secondsText(r.model_seconds) + " waiting for the model)";
  }
  if (typeof r.model_calls === "number") {
    text += (text ? ". " : ", ") + (r.model_calls ? (text ? "Model: " : "model: ") + r.model_calls + " call" + (r.model_calls === 1 ? "" : "s") + ", $" + Number(r.cost_usd || 0).toFixed(4) : "No model calls, no model cost");
  }
  return text;
}

function secondsText(s) {
  return s < 90 ? Math.max(1, Math.round(s)) + " s" : Math.floor(s / 60) + " min " + Math.round(s % 60) + " s";
}

function reportLines(report) {
  // The report's header, rows, enrichment and notes as plain sentences, in the order a person reads them. The table of fields is built by the page.
  const out = [];
  const size = (n) => (n < 1048576 ? (n / 1024).toFixed(0) + " KB" : (n / 1048576).toFixed(1) + " MB");
  out.push("Job " + report.job + ", mapping version " + report.mapping_version + ", run at " + String(report.at || "").replace("T", " ").slice(0, 16) + " UTC.");
  for (const i of report.inputs || []) {
    out.push("Read " + i.file + (i.feed ? " (as " + i.feed + ")" : "") + (i.bytes != null ? ", " + size(i.bytes) : "") + (i.uploaded_at ? ", uploaded " + i.uploaded_at.replace("T", " ").slice(0, 16) + " UTC" : "") + ".");
  }
  const rows = report.rows || {};
  out.push(rows.in + " rows in, " + rows.out + " rows out" + (rows.without_partner != null ? ", " + rows.without_partner + " without a match in the second file" : "") + ".");
  for (const e of report.enrichment || []) {
    out.push("Found in the text: " + e.field + (e.used ? " was used" + (e.precision != null ? " (checked on " + e.cases_reviewed + " cases, " + Math.round(e.precision * 100) + "% right)" : "") : " was not used: " + (e.why_not || "no reason given")) + ".");
  }
  const nm = report.not_mapped || {};
  if (nm.count) out.push(nm.count + " target fields are not filled" + (nm.required && nm.required.length ? "; required but missing: " + nm.required.join(", ") : "") + ".");
  for (const n of report.notes || []) out.push(n);
  for (const p of report.problems || []) out.push("Problem: " + p);
  return out;
}

function runSummary(state) {
  if (state.state === "done") {
    const r = state.result || {};
    if (r.status === "needs_review" && r.mapping) return "This mapping does not pass its checks yet (version " + r.version + ")" + timeAndCost(r) + ". Change a field below, undo a change of yours, or press Match again." + (r.notes && r.notes.length ? " " + r.notes.join(" ") : "");
    if (r.status === "matched") return "Mapping ready (version " + r.version + ")" + timeAndCost(r) + ". Nothing is written yet: check the mapping below, then press Run to produce the file with it." + (r.notes && r.notes.length ? " " + r.notes.join(" ") : "");
    if (r.status === "needs_match") return "Nothing was run. " + (r.notes || []).join(" ");  // the file's columns do not fit the saved mapping: the notes say what differs
    if (r.status === "error") return "The run failed: " + String(r.error || "unknown reason").split("\n").pop().replace(/^[\w.]+: /, "");  // a crash is not a result with 0 rows
    return "Done: " + (r.status || "finished") + ", " + (r.rows == null ? "?" : r.rows) + " rows" + timeAndCost(r) + (r.download ? ". Your result is " + r.download + ", under Your results." : ".") + (r.status === "cached" ? " The file is the same as in an earlier run, so that result is shown again and nothing was run." : "") + (r.notes && r.notes.length ? " " + r.notes.join(" ") : "");
  }
  if (state.state === "failed") return "The run failed: " + (state.limit ? refusalText(0, state.limit) : String(state.error || "unknown reason").split("\n").pop());
  return "Running ...";
}

function feedNameFor(file, taken) {
  // A feed is named after its file: catalog.csv.gz becomes "catalog"; a second file with the same stem gets _2.
  let base = String(file).replace(/(\.[A-Za-z0-9]+){1,2}$/, "").replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^[^A-Za-z0-9]+/, "").slice(0, 30) || "data";
  let name = base;
  for (let i = 2; (taken || []).indexOf(name) >= 0; i++) name = base + "_" + i;
  return name;
}

function schemaGroups(schemas) {
  // [[title, [schema, ...]], ...]: the customer's own first, then Google, Meta and everything else, each sorted by name.
  const groups = {};
  for (const s of schemas || []) {
    const key = s.yours ? "yours" : s.family === "google" || s.family === "meta" ? s.family : "other";
    (groups[key] = groups[key] || []).push(s);
  }
  return [["yours", "Yours"], ["google", "Google"], ["meta", "Meta"], ["other", "Other"]].filter(([k]) => groups[k]).map(([k, t]) => [t, groups[k].sort((a, b) => a.schema < b.schema ? -1 : 1)]);
}

const EXAMPLE_TYPES = ["string", "number", "integer", "boolean", "url", "datetime", "date", "money", "json"];  // enum needs its list of values: write those in the JSON form

function schemaFromRows(name, kind, rows) {
  // The schema the customer confirmed in the table: kept rows only, each with the name and type shown. Throws an Error with a plain sentence.
  const fields = {};
  const seen = {};
  for (const r of rows) {
    if (!r.keep) continue;
    const field = String(r.field).trim();
    if (!/^[A-Za-z][A-Za-z0-9_.-]{0,63}$/.test(field)) throw new Error("The field name \"" + field + "\" is not allowed: start with a letter, then letters, digits and _ . - only.");
    if (seen[field.toLowerCase()]) throw new Error("Two fields are called " + field + ". Give one of them another name.");
    seen[field.toLowerCase()] = true;
    fields[field] = Object.assign({type: r.type}, r.required ? {required: true} : {}, r.personal ? {personal: true} : {});
  }
  if (!Object.keys(fields).length) throw new Error("Keep at least one field.");
  return {schema: name, kind: kind, description: "", fields: fields};
}

if (typeof module !== "undefined") module.exports = {fileNameFor, freeNameFor, waitText, formatBytes, refusalText, runSummary, reportLines, pollFailure, feedNameFor, schemaGroups, schemaFromRows, EXAMPLE_TYPES};

// ---- the page

if (typeof document !== "undefined") {
  const $ = (id) => document.getElementById(id);
  let token = "";
  let customer = "";
  let myJobs = {};

  function say(id, text, kind) {
    const el = $(id);
    el.textContent = text;
    el.className = "msg" + (kind ? " " + kind : "");
  }

  async function call(method, path, body) {
    const init = {method, headers: {Authorization: "Bearer " + token}};
    if (body !== undefined) init.body = body;
    const response = await fetch(path, init);
    let json = null;
    const type = response.headers.get("Content-Type") || "";
    if (type.indexOf("application/json") === 0) json = await response.json();
    return {status: response.status, json, response};
  }

  async function signIn(fromTab) {
    say("signin-msg", "");
    const r = await call("GET", "/usage");
    if (r.status !== 200) {
      if (fromTab) sessionStorage.removeItem("token");
      say("signin-msg", refusalText(r.status, r.json), "bad");
      return;
    }
    sessionStorage.setItem("token", token);
    $("signin").hidden = true;
    $("work").hidden = false;
    customer = r.json.customer;
    $("who").textContent = "Signed in as " + r.json.customer + (r.json.plan ? ", plan " + r.json.plan : "") + ".";
    const rem = r.json.remaining || {};
    const parts = [];
    if (rem.runs_today != null) parts.push(rem.runs_today + " runs left today");
    if (rem.model_cost_usd_this_month != null) parts.push("$" + Number(rem.model_cost_usd_this_month).toFixed(2) + " of model budget left this month");
    $("usage").textContent = parts.join(", ");
    await loadAll();
  }

  async function loadAll() {
    const jobs = await call("GET", "/jobs");
    const restricted = jobs.status === 403;
    $("lists").hidden = restricted;
    $("job").hidden = restricted || !(jobs.json && jobs.json.jobs && jobs.json.jobs.length);
    $("job-name").hidden = !restricted;
    $("new-job").hidden = restricted;
    $("show-mapping").hidden = restricted;
    if (restricted) say("run-msg", "This token can only upload files and start runs, so type the job name we gave you.");
    if (jobs.status === 200) {
      $("job").textContent = "";
      myJobs = {};
      for (const j of jobs.json.jobs) {
        const o = document.createElement("option");
        o.value = j.job;
        o.textContent = j.job + (j.description ? " - " + j.description : "");
        $("job").appendChild(o);
        myJobs[j.job] = j;
      }
      showJob();
    }
    if (!restricted) await Promise.all([loadOutputs(), loadUploads(), loadSchemas()]);
  }

  let uploads = [];  // what the customer has uploaded, as the service lists it
  let justUploaded = "";  // set when a file was uploaded, used once by the new-job form
  let lastSent = "";  // the file uploaded last: the one a run is most likely meant for
  let fileSelects = [];  // [{feed, select}] for the chosen job
  let pending = null;  // {job, files, version}: a mapping made for review that Run will approve
  let acceptJob = "";  // the job of the last run, for the button that accepts moved values

  function showFiles() {
    // one choice per feed of the chosen job: which uploaded file this run reads. The job keeps its own file name only as the default.
    const box = $("run-files");
    box.textContent = "";
    fileSelects = [];
    const j = $("job").hidden ? null : myJobs[$("job").value];
    const feeds = j ? Object.keys(j.reads_uploads || {}) : [];
    if (!feeds.length) return;
    if (!uploads.length) {
      const p = document.createElement("p");
      p.className = "hint";
      p.textContent = "Nothing uploaded yet: upload a file in step 1.";
      box.appendChild(p);
      return;
    }
    const newest = uploads.slice().sort((a, b) => (a.modified < b.modified ? 1 : -1));
    for (const feed of feeds) {
      const bound = j.reads_uploads[feed];
      const names = newest.map((u) => u.name);
      const fresh = newest.filter((u) => u.name.indexOf("example_") !== 0).map((u) => u.name);  // example_... files come from the "start from an example" form, not from the data
      // one feed: the file just uploaded, else the newest file; several feeds cannot be told apart by age: the one the job was made with, else the newest
      const wanted = feeds.length === 1 ? (names.indexOf(lastSent) >= 0 ? lastSent : fresh[0] || names[0]) : (names.indexOf(bound) >= 0 ? bound : fresh[0] || names[0]);
      const label = document.createElement("label");
      label.textContent = (feeds.length > 1 ? "File for " + feed : "Run on this file") + " (job made with " + bound + ")";
      const select = document.createElement("select");
      select.setAttribute("aria-label", "File for " + feed);
      for (const u of newest) {
        const o = document.createElement("option");
        o.value = u.name;
        o.textContent = u.name + " (" + formatBytes(u.bytes) + ", uploaded " + new Date(u.modified).toLocaleString() + ")";
        select.appendChild(o);
      }
      select.value = wanted;
      box.appendChild(label);
      box.appendChild(select);
      fileSelects.push({feed, select});
    }
    if (feeds.length === 1) {  // a job's files are fixed when it is made: merging two files is a job of its own, so this leads to the form
      const p = document.createElement("p");
      p.className = "hint";
      p.textContent = "This job reads one file. To merge it with a second one, make a new job that reads both. ";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "quiet";
      button.textContent = "Merge with a second file";
      button.addEventListener("click", () => mergeWithSecond(j, fileSelects[0].select.value));
      p.appendChild(button);
      box.appendChild(p);
    }
  }

  function mergeWithSecond(job, file) {
    // opens the new-job form with this job's result and file already chosen, so only the second file is left to pick
    const has = (select, value) => Array.from(select.children || []).some((c) => c.value === value || Array.from(c.children || []).some((o) => o.value === value));  // the schemas sit in groups
    if (job.schema && has($("nj-schema"), job.schema)) $("nj-schema").value = job.schema;
    if (file && has($("nj-file"), file)) $("nj-file").value = file;
    $("new-job").open = true;
    $("nj-file2").focus();
  }

  function showJobFiles() {
    // the files a new job can read: the ones uploaded, the newest first; example_ files come from the "own result format" form, not from data
    const fresh = uploads.slice().sort((a, b) => (a.modified < b.modified ? 1 : -1)).filter((u) => u.name.indexOf("example_") !== 0);
    for (const [id, optional] of [["nj-file", false], ["nj-file2", true]]) {
      const select = $(id);
      const before = !optional && justUploaded ? justUploaded : select.value;  // the file just uploaded is the one a new job most likely reads
      select.textContent = "";
      if (optional || !fresh.length) {
        const o = document.createElement("option");
        o.value = "";
        o.textContent = optional ? "(none)" : "(nothing uploaded yet)";
        select.appendChild(o);
      }
      for (const u of fresh) {
        const o = document.createElement("option");
        o.value = u.name;
        o.textContent = u.name;
        select.appendChild(o);
      }
      const keep = fresh.some((u) => u.name === before) ? before : (!optional && fresh.some((u) => u.name === lastSent) ? lastSent : (!optional && fresh.length ? fresh[0].name : ""));
      select.value = keep;
    }
    justUploaded = "";
  }

  function chosenFiles() {
    const files = {};
    for (const {feed, select} of fileSelects) if (select.value) files[feed] = select.value;
    return files;
  }

  async function changeField(field, value, undo) {
    // a change the person makes in the panel: kept for this job, then the mapping that waited is made again with it
    const job = $("job").value.trim();
    pending = null;  // the mapping that was waiting is replaced by the one with the change: Run must not approve the old one
    say("run-msg", undo ? "Undoing your change ..." : "Applying your change ...");
    const path = "/jobs/" + encodeURIComponent(job) + "/pins/" + encodeURIComponent(field);
    let r;
    if (undo) r = await call("DELETE", path);
    else if (value === "empty") r = await call("PUT", path, JSON.stringify({empty: true}));
    else { const at = value.indexOf("\t"); r = await call("PUT", path, JSON.stringify({feed: value.slice(0, at), column: value.slice(at + 1)})); }
    if (r.status !== 200) { say("run-msg", (r.json && r.json.error) || refusalText(r.status, r.json), "bad"); return; }
    await run(false);
  }

  function columnChoices(result, entry) {
    // [value, text] for every column a field could come from: the feed of its file and the column name
    const feeds = entry && entry.source ? [entry.source.feed] : Object.keys(result.columns || {});
    const out = [];
    for (const feed of feeds) for (const c of (result.columns || {})[feed] || []) out.push([feed + "\t" + c, Object.keys(result.columns).length > 1 ? feed + ": " + c : c]);
    return out;
  }

  function choose(options, first) {
    const select = document.createElement("select");
    const o0 = document.createElement("option");
    o0.value = "";
    o0.textContent = first;
    select.appendChild(o0);
    for (const [value, text] of options) {
      const o = document.createElement("option");
      o.value = value;
      o.textContent = text;
      select.appendChild(o);
    }
    select.value = "";
    return select;
  }

  function showMatch(result) {
    const body = $("match-body");
    body.textContent = "";
    const waiting = result.status === "matched";
    $("match-title").textContent = waiting ? "Mapping waiting for your approval (version " + result.version + ")" : "This mapping does not pass its checks yet (version " + result.version + ")";
    const note = document.createElement("p");
    note.textContent = waiting ? "Nothing has been written. If this is right, press Run: that approves it and produces the file. If a field comes from the wrong column, change it in the last column. If not, change the file or the job, or press Match again to make a new one."
                               : "Nothing has been written and this mapping cannot be approved as it is. Change a field in the last column, undo a change of yours, or press Match again.";
    body.appendChild(note);
    const table = document.createElement("table");
    const head = document.createElement("tr");
    for (const h of ["Field", "How it is filled", "Filled in the sample", "Valid", "Change"]) {
      const th = document.createElement("th");
      th.textContent = h;
      head.appendChild(th);
    }
    table.appendChild(head);
    const pct = (v) => (v == null ? "" : Math.round(v * 100) + "%");
    for (const m of result.mapping || []) {
      const tr = document.createElement("tr");
      for (const v of [m.field, m.how + (m.pinned ? " (your change)" : ""), pct(m.fill), pct(m.valid)]) {
        const td = document.createElement("td");
        td.textContent = v;
        tr.appendChild(td);
      }
      const td = document.createElement("td");
      const options = columnChoices(result, m).concat(m.required ? [] : [["empty", "(leave this field empty)"]]);
      const select = choose(options, "Fill it from ...");
      select.setAttribute("aria-label", "Change where " + m.field + " comes from");
      select.addEventListener("change", () => { if (select.value) changeField(m.field, select.value, false); });
      td.appendChild(select);
      if (m.pinned) {
        const undo = document.createElement("button");
        undo.type = "button";
        undo.className = "quiet";
        undo.textContent = "Undo my change";
        undo.addEventListener("click", () => changeField(m.field, "", true));
        td.appendChild(undo);
      }
      tr.appendChild(td);
      table.appendChild(tr);
    }
    body.appendChild(table);
    if ((result.unmapped || []).length && Object.keys(result.columns || {}).length) {
      const add = document.createElement("p");
      add.textContent = "A field that is empty and should not be: ";
      const fieldSelect = choose((result.unmapped || []).map((f) => [f, f]), "Choose the field ...");
      fieldSelect.setAttribute("aria-label", "A field to fill");
      const columnSelect = choose(columnChoices(result, null), "from the column ...");
      columnSelect.setAttribute("aria-label", "The column to fill it from");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "quiet";
      button.textContent = "Add it";
      button.addEventListener("click", () => { if (fieldSelect.value && columnSelect.value) changeField(fieldSelect.value, columnSelect.value, false); });
      for (const el of [fieldSelect, columnSelect, button]) add.appendChild(el);
      body.appendChild(add);
    }
    for (const p of result.problems || []) {
      const el = document.createElement("p");
      el.textContent = "Problem: " + p;
      body.appendChild(el);
    }
    const preview = result.preview || {columns: [], rows: []};
    if (preview.rows.length) {
      const h = document.createElement("p");
      h.textContent = "The first " + preview.rows.length + " rows of the result:";
      body.appendChild(h);
      const t = document.createElement("table");
      const hr = document.createElement("tr");
      for (const c of preview.columns) {
        const th = document.createElement("th");
        th.textContent = c;
        hr.appendChild(th);
      }
      t.appendChild(hr);
      for (const row of preview.rows) {
        const tr = document.createElement("tr");
        for (const v of row) {
          const td = document.createElement("td");
          td.textContent = v == null ? "" : String(v);
          tr.appendChild(td);
        }
        t.appendChild(tr);
      }
      body.appendChild(t);
    }
    $("match-box").hidden = false;
  }

  function forgetMatch() {
    pending = null;
    $("match-box").hidden = true;
  }

  function showReportData(data) {
    const body = $("report-body");
    body.textContent = "";
    for (const line of reportLines(data)) {
      const p = document.createElement("p");
      p.textContent = line;
      body.appendChild(p);
    }
    const table = document.createElement("table");
    const head = document.createElement("tr");
    for (const h of ["Field", "How it was filled", "Filled", "Empty", "Rejected", "Found in the text"]) {
      const th = document.createElement("th");
      th.textContent = h;
      head.appendChild(th);
    }
    table.appendChild(head);
    for (const f of data.fields || []) {
      const tr = document.createElement("tr");
      const text = Object.keys(f.found_in_text || {}).map((k) => f.found_in_text[k] + " " + k.replace("_", " ")).join(", ");
      for (const v of [f.field, f.how, String(f.filled), String(f.empty), String(f.rejected), text]) {
        const td = document.createElement("td");
        td.textContent = v;
        tr.appendChild(td);
      }
      table.appendChild(tr);
    }
    body.appendChild(table);
    $("report-box").hidden = false;
  }

  async function showReport(name) {
    $("report-box").hidden = true;
    if (!name) return;  // a script's token gets no report name in its answer: it cannot read results
    const r = await call("GET", "/outputs/" + encodeURIComponent(name));
    if (r.status !== 200) return;
    try { showReportData(JSON.parse(await r.response.text())); } catch (e) { /* a report that cannot be read is left out: the result itself is not affected */ }
  }

  function showJob() {
    // which file the chosen job reads, and whether it is one the customer made (only those can be deleted here)
    const j = myJobs[$("job").value];
    const none = !Object.keys(myJobs).length && !$("new-job").hidden;
    $("job-reads").textContent = none ? "You have no job yet. Make one below, then press Run." : "";
    if (none) $("new-job").open = true;
    $("delete-job").hidden = !(j && customer && j.job.indexOf(customer + "--") === 0);
    showFiles();
  }

  async function loadSchemas() {
    const r = await call("GET", "/schemas");
    if (r.status !== 200) return;
    const select = $("nj-schema");
    select.textContent = "";
    for (const [title, list] of schemaGroups(r.json.schemas)) {
      const group = document.createElement("optgroup");
      group.label = title;
      for (const s of list) {
        const o = document.createElement("option");
        o.value = s.schema;
        o.dataset.yours = s.yours ? "1" : "";
        o.textContent = s.schema + " (" + s.fields + " fields)";
        group.appendChild(o);
      }
      select.appendChild(group);
    }
    showSchema();
  }

  function showSchema() {
    const o = $("nj-schema").selectedOptions[0];
    $("os-delete").hidden = !(o && o.dataset.yours);
  }

  async function putSchema(doc, msg, button) {
    button.disabled = true;
    try {
      const r = await call("PUT", "/schemas/" + encodeURIComponent(doc.schema), JSON.stringify(doc));
      if (r.status !== 200) { say(msg, refusalText(r.status, r.json), "bad"); return false; }
      await loadSchemas();
      $("nj-schema").value = doc.schema;
      showSchema();
      say(msg, "Saved " + doc.schema + " (" + r.json.fields + " fields). It is selected above: name the job and the file, then make the job.", "ok");
      return true;
    } catch (e) {
      say(msg, "The schema could not be saved: " + e.message, "bad");
      return false;
    } finally {
      button.disabled = false;
    }
  }

  async function saveSchema() {
    let doc;
    try { doc = JSON.parse($("os-text").value); } catch (e) { say("os-msg", "This is not valid JSON: " + e.message, "bad"); return; }
    if (!doc || typeof doc.schema !== "string" || !doc.schema) { say("os-msg", "The schema needs a name: add \"schema\": \"my_name\".", "bad"); return; }
    await putSchema(doc, "os-msg", $("os-save"));
  }

  let exRows = [];

  function showDraft(columns) {
    const body = $("ex-table").querySelector("tbody");
    body.textContent = "";
    exRows = [];
    for (const c of columns) {
      const row = {keep: true, field: c.field, type: c.type, required: false, personal: c.personal};
      const tr = document.createElement("tr");
      const cell = (node) => { const td = document.createElement("td"); td.appendChild(node); tr.appendChild(td); };
      const keep = document.createElement("input"); keep.type = "checkbox"; keep.checked = true; keep.setAttribute("aria-label", "Keep " + c.field);
      keep.addEventListener("change", () => { row.keep = keep.checked; });
      const field = document.createElement("input"); field.type = "text"; field.value = c.field; field.spellcheck = false; field.setAttribute("aria-label", "Field name for " + c.from);
      field.addEventListener("input", () => { row.field = field.value; });
      const type = document.createElement("select"); type.setAttribute("aria-label", "Type of " + c.field);
      for (const t of EXAMPLE_TYPES) { const o = document.createElement("option"); o.value = o.textContent = t; type.appendChild(o); }
      type.value = c.type;
      type.addEventListener("change", () => { row.type = type.value; });
      const required = document.createElement("input"); required.type = "checkbox"; required.setAttribute("aria-label", c.field + " is required");
      required.addEventListener("change", () => { row.required = required.checked; });
      const personal = document.createElement("input"); personal.type = "checkbox"; personal.checked = !!c.personal; personal.setAttribute("aria-label", c.field + " is personal");
      personal.addEventListener("change", () => { row.personal = personal.checked; });
      const from = document.createElement("span"); from.className = "hint";
      from.textContent = c.from + (c.samples.length ? ": " + c.samples.join(", ") : "");
      [keep, field, type, required, personal, from].forEach(cell);
      body.appendChild(tr);
      exRows.push(row);
    }
    $("ex-table").hidden = $("ex-hint").hidden = $("ex-save").hidden = false;
  }

  async function draftExample() {
    const file = $("ex-file").files[0];
    const name = $("ex-name").value.trim();
    if (!file) { say("ex-msg", "Choose an example file first.", "bad"); return; }
    if (!name) { say("ex-msg", "Give this format a name.", "bad"); return; }
    $("ex-draft").disabled = true;
    say("ex-msg", "Reading " + file.name + " ...");
    try {
      const upload = ("example_" + fileNameFor(file.name)).slice(0, 100);
      const sent = await call("PUT", "/uploads/" + encodeURIComponent(upload), file);
      if (sent.status !== 201) { say("ex-msg", refusalText(sent.status, sent.json), "bad"); return; }
      const r = await call("POST", "/schemas/draft", JSON.stringify({upload, schema: name, kind: $("ex-kind").value}));
      if (r.status !== 200) { say("ex-msg", refusalText(r.status, r.json), "bad"); return; }
      showDraft(r.json.columns);
      say("ex-msg", "Found " + r.json.columns.length + " columns" + (r.json.rows_read ? " in " + r.json.rows_read + " example rows" : " (the file has no rows, so every type is a guess: text)") + ". Check the list, change what is wrong, then save.", "ok");
    } catch (e) {
      say("ex-msg", "The example could not be read: " + e.message, "bad");
    } finally {
      $("ex-draft").disabled = false;
    }
  }

  async function saveExample() {
    let doc;
    try { doc = schemaFromRows($("ex-name").value.trim(), $("ex-kind").value, exRows); } catch (e) { say("ex-msg", e.message, "bad"); return; }
    if (await putSchema(doc, "ex-msg", $("ex-save"))) { $("ex-table").hidden = $("ex-hint").hidden = $("ex-save").hidden = true; }
  }

  async function deleteSchema() {
    const name = $("nj-schema").value;
    if (!name || !confirm("Delete your schema " + name + "? Jobs that use it must be deleted first.")) return;
    const r = await call("DELETE", "/schemas/" + encodeURIComponent(name));
    say("nj-msg", r.status === 200 ? "Deleted " + name + "." : refusalText(r.status, r.json), r.status === 200 ? "ok" : "bad");
    await loadSchemas();
    showSchema();
  }

  async function makeJob() {
    const name = $("nj-name").value.trim();
    const files = [$("nj-file").value, $("nj-file2").value].filter(Boolean);
    if (!name || !files.length) { say("nj-msg", "Give the job a name and choose the file it reads (upload one in step 1 first).", "bad"); return; }
    if (files.length > 1 && files[0] === files[1]) { say("nj-msg", "Choose two different files, or leave the second one empty.", "bad"); return; }
    const sources = {};
    for (const f of files) sources[feedNameFor(f, Object.keys(sources))] = f;
    $("nj-make").disabled = true;
    say("nj-msg", "Making the job ...");
    try {
      const r = await call("POST", "/jobs", JSON.stringify({job: name, schema: $("nj-schema").value, sources}));
      if (r.status !== 201) { say("nj-msg", refusalText(r.status, r.json), "bad"); return; }
      await loadAll();
      $("job").value = r.json.job;
      showJob();
      say("nj-msg", "Made " + r.json.job + ". It reads " + files.join(" and ") + ". Press Run.", "ok");
    } catch (e) {
      say("nj-msg", "The job could not be made: " + e.message, "bad");
    } finally {
      $("nj-make").disabled = false;
    }
  }

  async function deleteJob() {
    const job = $("job").value;
    if (!job || !confirm("Delete the job " + job + "? Files you uploaded and results you hold stay until they expire.")) return;
    const r = await call("DELETE", "/jobs/" + encodeURIComponent(job));
    say("run-msg", r.status === 200 ? "Deleted " + job + "." : refusalText(r.status, r.json), r.status === 200 ? "ok" : "bad");
    await loadAll();
  }

  async function loadOutputs() {
    const r = await call("GET", "/outputs");
    const body = $("outputs").querySelector("tbody");
    body.textContent = "";
    const list = (r.json && r.json.outputs) || [];
    $("outputs-empty").hidden = list.length > 0;
    $("outputs").hidden = list.length === 0;
    for (const o of list) {
      const tr = document.createElement("tr");
      for (const text of [o.name, formatBytes(o.bytes), new Date(o.expires).toLocaleString()]) {
        const td = document.createElement("td");
        td.textContent = text;
        tr.appendChild(td);
      }
      const td = document.createElement("td");
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = "Download";
      b.addEventListener("click", () => download(o.name));
      td.appendChild(b);
      tr.appendChild(td);
      body.appendChild(tr);
    }
  }

  async function loadUploads() {
    const r = await call("GET", "/uploads");
    const ul = $("uploads");
    ul.textContent = "";
    const list = (r.json && r.json.uploads) || [];
    uploads = list;
    showFiles();
    showJobFiles();
    $("uploads-empty").hidden = list.length > 0;
    for (const u of list) {
      const li = document.createElement("li");
      li.textContent = u.name + " (" + formatBytes(u.bytes) + ", deleted " + new Date(u.expires).toLocaleString() + ") ";
      const b = document.createElement("button");
      b.type = "button";
      b.className = "quiet";
      b.textContent = "Delete";
      b.addEventListener("click", async () => { await call("DELETE", "/uploads/" + encodeURIComponent(u.name)); await loadUploads(); });
      li.appendChild(b);
      ul.appendChild(li);
    }
  }

  async function download(name) {
    say("download-msg", "Downloading " + name + " ...");
    const r = await call("GET", "/outputs/" + encodeURIComponent(name));
    if (r.status !== 200) { say("download-msg", refusalText(r.status, r.json), "bad"); return; }
    const url = URL.createObjectURL(await r.response.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    say("download-msg", "Downloaded " + name + ".", "ok");
  }

  async function upload(data, original, size, sample) {
    // one upload, from the file chooser or the sample buttons; a name that is already held gets a number, except for a sample (same name, same content: it is used as it is)
    const own = fileNameFor(original);  // stored under the file's own name, cleaned to what the service accepts
    if (!own) { say("send-msg", "That file name has no letters or digits the service can keep. Rename the file and try again.", "bad"); return; }
    for (const id of ["send", "use-sample", "use-changed"]) $(id).disabled = true;
    say("send-msg", "Uploading " + formatBytes(size) + " ...");
    try {
      let name = own;
      let held = [];
      if (!$("lists").hidden) {  // a token that cannot list files uploads under the plain name
        const r0 = await call("GET", "/uploads");
        held = ((r0.json && r0.json.uploads) || []).map((u) => u.name);
        name = sample ? own : freeNameFor(own, held);
      }
      const next = " Next, in step 2: " + ($("job").hidden || !$("job").value ? "make a job that reads it." : "choose the job and press Run.");
      if (sample && held.indexOf(own) >= 0) {
        say("send-msg", own + " is already uploaded." + next, "ok");
        lastSent = name;
        justUploaded = name;
        await loadUploads();
        return;
      }
      const r = await call("PUT", "/uploads/" + encodeURIComponent(name), data);
      if (r.status === 201) {
        say("send-msg", "Uploaded as " + name + "." + (name !== own ? " A file called " + own + " is already there; delete that one first if you want to replace it." : "") + next, "ok");
        lastSent = name;
        justUploaded = name;
        if (!$("lists").hidden) await loadUploads();
      } else {
        say("send-msg", refusalText(r.status, r.json), "bad");
      }
    } catch (e) {
      say("send-msg", "The file could not be uploaded: " + e.message, "bad");
    } finally {
      for (const id of ["send", "use-sample", "use-changed"]) $(id).disabled = false;
    }
  }

  async function send() {
    const file = $("file").files[0];
    if (!file) { say("send-msg", "Choose a file first.", "bad"); return; }
    await upload(file, file.name, file.size, false);
  }

  async function useSample(path) {
    say("send-msg", "Fetching the sample ...");
    try {
      const response = await fetch(path);
      if (response.status !== 200) { say("send-msg", "The sample could not be fetched (" + response.status + ").", "bad"); return; }
      const blob = await response.blob();
      const m = (response.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/);
      await upload(blob, m ? m[1] : path.slice(1), blob.size, true);
    } catch (e) {
      say("send-msg", "The sample could not be fetched: " + e.message, "bad");
    }
  }

  async function showMapping() {
    const job = $("job").value.trim();
    if (!job) { say("run-msg", "Choose the job first.", "bad"); return; }
    $("mapping-text").hidden = true;
    const r = await call("GET", "/jobs/" + encodeURIComponent(job) + "/mapping");
    if (r.status !== 200) { say("run-msg", (r.json && r.json.error) || refusalText(r.status, r.json), "bad"); return; }
    say("run-msg", "");
    $("mapping-text").textContent = "Version " + r.json.version + (r.json.versions.length > 1 ? " of " + r.json.versions.length + " (in use: " + r.json.locked_version + ")" : "") + "\n" + r.json.text;
    $("mapping-text").hidden = false;
  }

  async function run(rematch) {
    const job = ($("job").hidden ? $("job-name").value : $("job").value).trim();
    if (!job) { say("run-msg", "Choose or type the job.", "bad"); return; }
    $("run").disabled = true;
    const hadRematch = !$("rematch").hidden;  // a run that fails to start or to finish leaves the button as it was: it must not vanish while the person still needs it
    let answered = false;
    $("rematch").hidden = true;
    $("accept").hidden = true;
    $("report-box").hidden = true;
    say("run-msg", "Starting ...");
    const files = chosenFiles();
    const approving = pending && pending.job === job && JSON.stringify(pending.files) === JSON.stringify(files) ? pending.version : null;  // Run on a mapping that waits is its approval
    try {
      const format = $("format").value;
      try { localStorage.setItem("format", format); } catch (e) { /* the browser may not allow storage: the choice is then not remembered */ }
      const r = await call("POST", "/jobs/" + encodeURIComponent(job) + "/run", JSON.stringify(Object.assign(format ? {format} : {}, rematch ? {rematch: true} : {}, Object.keys(files).length ? {files} : {}, $("job").hidden ? {} : {review: true}, approving ? {approve: approving} : {})));
      if (r.status !== 202) { say("run-msg", refusalText(r.status, r.json), "bad"); return; }
      for (let i = 0; i < 100; i++) {
        await new Promise((resolve) => setTimeout(resolve, 3000));
        const s = await call("GET", "/runs/" + encodeURIComponent(r.json.run_id));
        if (s.status !== 200) { say("run-msg", pollFailure(s.status, s.json), "bad"); return; }
        say("run-msg", runSummary(s.json), s.json.state === "done" ? "ok" : s.json.state === "failed" ? "bad" : "");
        if (s.json.state !== "running") {
          answered = true;
          const res = s.json.state === "done" ? s.json.result : null;
          $("rematch").hidden = !(res && (res.status === "needs_match" || res.status === "matched" || (res.status === "needs_review" && res.mapping)));  // offered when the file does not fit the saved mapping, and beside a mapping that waits: not happy, make a new one
          $("accept").hidden = !(res && res.can_accept && res.values_moved && res.values_moved.length);  // the saved mapping kept running on values that moved: the person says whether they are right
          acceptJob = job;
          if (res && res.status === "matched") { pending = {job, files, version: res.version}; showMatch(res); }
          else if (res && res.status === "needs_review" && res.mapping) { pending = null; showMatch(res); }  // looked at, not good enough: nothing to approve, but fields can be changed
          else if (res) forgetMatch();
          if (!$("lists").hidden) await loadOutputs();
          if (s.json.state === "done" && s.json.result && s.json.result.report) await showReport(s.json.result.report);
          return;
        }
      }
      say("run-msg", "Still running after five minutes. It keeps running; check Your results later.");
    } catch (e) {
      say("run-msg", "Something went wrong: " + e.message, "bad");
    } finally {
      $("run").disabled = false;
      if (!answered) $("rematch").hidden = !hadRematch;
    }
  }

  $("use").addEventListener("click", () => { token = $("token").value.trim(); $("token").value = ""; signIn(false); });
  $("token").addEventListener("keydown", (e) => { if (e.key === "Enter") $("use").click(); });
  $("send").addEventListener("click", send);
  $("use-sample").addEventListener("click", () => useSample("/sample-catalog.csv"));
  $("use-changed").addEventListener("click", () => useSample("/sample-catalog-changed.csv"));
  $("run").addEventListener("click", () => run(false));
  $("rematch").addEventListener("click", () => run(true));
  $("accept").addEventListener("click", async () => {
    $("accept").disabled = true;
    try {
      const r = await call("POST", "/jobs/" + encodeURIComponent(acceptJob) + "/accept", "{}");
      if (r.status === 200) { $("accept").hidden = true; say("run-msg", "Accepted. Later files are compared with these values, and the model is not asked about them.", "ok"); }
      else say("run-msg", (r.json && r.json.error) || "That did not work.", "bad");
    } catch (e) {
      say("run-msg", "Something went wrong: " + e.message, "bad");
    } finally {
      $("accept").disabled = false;
    }
  });
  $("show-mapping").addEventListener("click", showMapping);
  $("job").addEventListener("change", () => { forgetMatch(); showJob(); });
  $("nj-make").addEventListener("click", makeJob);
  $("nj-schema").addEventListener("change", showSchema);
  $("os-save").addEventListener("click", saveSchema);
  $("ex-draft").addEventListener("click", draftExample);
  $("ex-save").addEventListener("click", saveExample);
  $("ex-file").addEventListener("change", () => { const f = $("ex-file").files[0]; if (f && !$("ex-name").value) $("ex-name").value = fileNameFor(f.name).replace(/(\.[A-Za-z0-9]+){1,2}$/, "").slice(0, 60); });
  $("os-delete").addEventListener("click", deleteSchema);
  $("os-file").addEventListener("change", () => {
    const f = $("os-file").files[0];
    if (!f) return;
    if (f.size > 200000) { say("os-msg", "That file is larger than 200 KB; a schema is a small file.", "bad"); return; }
    const reader = new FileReader();
    reader.onload = () => { $("os-text").value = String(reader.result); say("os-msg", "Loaded " + f.name + ". Press Save my schema.", ""); };
    reader.readAsText(f);
  });
  $("delete-job").addEventListener("click", deleteJob);
  $("refresh").addEventListener("click", () => { loadOutputs(); loadUploads(); });
  $("rotate").addEventListener("click", async () => {
    if (!confirm("Replace this token? The old one stops working at once, so update every place that uses it.")) return;
    const r = await call("POST", "/tokens/rotate");
    if (r.status !== 201) { say("token-msg", refusalText(r.status, r.json), "bad"); return; }
    token = r.json.token;
    sessionStorage.setItem("token", token);
    $("new-token").textContent = token;
    $("new-token").hidden = false;
    say("token-msg", "Your new token is below. It is shown once: copy it into your password manager now. The old token no longer works.", "ok");
  });
  $("signout").addEventListener("click", () => { sessionStorage.removeItem("token"); token = ""; location.reload(); });
  try { $("format").value = localStorage.getItem("format") || ""; } catch (e) { /* storage not allowed */ }
  token = sessionStorage.getItem("token") || "";
  if (token) signIn(true);
}

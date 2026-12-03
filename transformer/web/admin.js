(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  let token = "";  // kept in memory only: a reload asks for it again

  function say(id, text, kind) {
    const el = $(id);
    el.textContent = text;
    el.className = "msg" + (kind ? " " + kind : "");
  }

  async function call(method, path, body) {
    const init = {method, headers: {Authorization: "Bearer " + token}};
    if (body !== undefined) init.body = JSON.stringify(body);
    const response = await fetch(path, init);
    let json = null;
    if ((response.headers.get("Content-Type") || "").indexOf("application/json") === 0) json = await response.json();
    return {status: response.status, json};
  }

  function problem(r) {
    if (r.status === 429) return "Too many wrong tries from here. Wait a while and try again.";
    if (r.json && r.json.error) return r.json.error;
    return "That did not work (" + r.status + ").";
  }

  async function unlock() {
    say("signin-msg", "");
    token = $("token").value.trim();
    if (!token) return;
    const r = await call("GET", "/invitations");
    if (r.status !== 200) {
      token = "";
      say("signin-msg", r.status === 403 ? "That is a customer token, not the administrator token." : r.status === 401 ? "That token does not unlock this page." : problem(r), "bad");
      return;
    }
    $("token").value = "";
    $("signin").hidden = true;
    $("work").hidden = false;
    show(r.json.invitations);
    loadCustomers();
  }

  async function loadCustomers() {
    const r = await call("GET", "/customers");
    if (r.status !== 200) return;
    const list = $("customers");
    list.textContent = "";
    for (const c of r.json.customers) {
      const o = document.createElement("option");
      o.value = typeof c === "string" ? c : c.customer || c.name || "";
      list.appendChild(o);
    }
  }

  function cell(row, text) {
    const td = document.createElement("td");
    td.textContent = text;
    row.appendChild(td);
    return td;
  }

  function show(invitations) {
    const rows = $("rows");
    rows.textContent = "";
    const newest = (invitations || []).slice().sort((a, b) => b.id - a.id);
    $("list").hidden = !newest.length;
    say("list-msg", newest.length ? "" : "No invitations yet.");
    for (const x of newest) {
      const tr = document.createElement("tr");
      cell(tr, x.customer + (x.scope !== "customer" ? " (" + x.scope + ")" : ""));
      cell(tr, x.label || "");
      cell(tr, x.status);
      cell(tr, (x.expires_at || "").replace("T", " ").slice(0, 16));
      cell(tr, x.accepted_version != null ? "yes, version " + x.accepted_version : x.status === "claimed" ? "no" : "");
      const last = cell(tr, "");
      if (x.status === "pending") {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "quiet";
        b.textContent = "Revoke";
        b.addEventListener("click", () => revoke(x.id));
        last.appendChild(b);
      }
      rows.appendChild(tr);
    }
  }

  async function refresh() {
    const r = await call("GET", "/invitations");
    if (r.status === 200) show(r.json.invitations);
    else say("list-msg", problem(r), "bad");
  }

  async function revoke(id) {
    const r = await call("DELETE", "/invitations/" + encodeURIComponent(id));
    if (r.status === 200) refresh();
    else say("list-msg", problem(r), "bad");
  }

  async function make() {
    say("make-msg", "");
    $("made").hidden = true;
    const customer = $("customer").value.trim();
    const hours = Number($("hours").value);
    if (!customer) return say("make-msg", "Give the account a name.", "bad");
    if (!Number.isInteger(hours) || hours < 1 || hours > 720) return say("make-msg", "Hours must be a whole number from 1 to 720.", "bad");
    const r = await call("POST", "/invitations", {customer, hours, label: $("label").value.trim(), create_customer: true});
    if (r.status !== 201) return say("make-msg", problem(r), "bad");
    $("link").textContent = r.json.url || location.origin + r.json.path;
    $("made").hidden = false;
    say("make-msg", (r.json.new_customer ? "Made the new account " + r.json.customer + " and a link, valid until " : "Made for " + r.json.customer + ", valid until ") + (r.json.expires_at || "").replace("T", " ").slice(0, 16) + ".", "ok");
    loadCustomers();
    refresh();
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText($("link").textContent);
      say("make-msg", "Copied.", "ok");
    } catch (e) {
      say("make-msg", "Copying did not work here: select the link and copy it by hand.", "bad");
    }
  }

  $("unlock").addEventListener("click", unlock);
  $("token").addEventListener("keydown", (e) => { if (e.key === "Enter") unlock(); });
  $("make").addEventListener("click", make);
  $("copy").addEventListener("click", copy);
  $("refresh").addEventListener("click", refresh);
})();

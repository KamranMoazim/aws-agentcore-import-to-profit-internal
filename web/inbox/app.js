// TrueMargin exception inbox. Plain JavaScript, no build step.
// Sign-in: Cognito hosted UI, authorization code flow with PKCE (no client secret in the browser).
// Tokens live in sessionStorage only, so closing the tab signs you out.
"use strict";

let cfg, types = {};
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function b64url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function signIn() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem("pkce", JSON.stringify({ verifier, state }));
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  const q = new URLSearchParams({ response_type: "code", client_id: cfg.clientId, redirect_uri: cfg.redirectUri,
    scope: "openid email profile", state, code_challenge: challenge, code_challenge_method: "S256" });
  location.assign(`${cfg.authDomain}/oauth2/authorize?${q}`);
}

async function finishSignIn(code, state) {
  const saved = JSON.parse(sessionStorage.getItem("pkce") || "{}");
  if (!saved.state || saved.state !== state) throw new Error("sign-in state did not match; try again");
  const res = await fetch(`${cfg.authDomain}/oauth2/token`, { method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "authorization_code", client_id: cfg.clientId, code,
                                redirect_uri: cfg.redirectUri, code_verifier: saved.verifier }) });
  if (!res.ok) throw new Error("sign-in failed");
  const tok = await res.json();
  sessionStorage.setItem("token", tok.access_token);
  sessionStorage.removeItem("pkce");
  history.replaceState(null, "", cfg.redirectUri);
}

async function api(path, opts = {}) {
  const res = await fetch(cfg.apiUrl + path, { ...opts,
    headers: { authorization: `Bearer ${sessionStorage.getItem("token")}`, "content-type": "application/json" } });
  if (res.status === 401) { sessionStorage.removeItem("token"); return signIn(); }
  const body = await res.json();
  if (!res.ok) throw new Error((body.errors || ["request failed"]).join("; "));
  return body;
}

function money(minor, cur) {
  if (minor == null) return "";
  return `${cur || ""} ${(minor / 100).toLocaleString("en-US", { minimumFractionDigits: 2 })}`.trim();
}

function slaText(v) {
  if (["resolved", "dismissed"].includes(v.status)) return "";
  if (v.status === "waiting") return `<span class="muted">paused, waiting on ${esc(v.waitingOn)}</span>`;
  const h = Math.round(Math.abs(v.slaLeftSeconds) / 3600);
  return v.breached ? `<span class="late">${h}h over, ${esc(v.escalatedTo)}</span>` : `${h}h left`;
}

async function loadList() {
  const scope = document.querySelector("input[name=scope]:checked").value;
  const q = new URLSearchParams();
  if (scope === "all") q.set("all", "1");
  if ($("#closed").checked) q.set("closed", "1");
  const { items } = await api(`/exceptions?${q}`);
  const late = items.filter((v) => v.breached).length;
  $("#summary").textContent = `${items.length} open${late ? `, ${late} past SLA` : ""}`;
  $("#rows").innerHTML = items.map((v) => `
    <tr class="item" data-id="${v.id}">
      <td><span class="sev ${esc(v.severity)}" title="${esc(v.severity)}"></span></td>
      <td>${esc(v.title)}<br><span class="tag">${esc(v.typeTitle)}</span></td>
      <td>${esc(v.owner.replace("_", " "))}</td>
      <td>${esc(money(v.amountMinor, v.currency))}</td>
      <td>${esc(v.age)}</td>
      <td>${slaText(v)}</td>
      <td>${esc(v.status.replace("_", " "))}</td>
    </tr>`).join("");
  document.querySelectorAll("tr.item").forEach((tr) => tr.addEventListener("click", () => showDetail(tr.dataset.id)));
}

async function showDetail(id) {
  document.querySelectorAll("tr.item").forEach((tr) => tr.classList.toggle("sel", tr.dataset.id === String(id)));
  const d = await api(`/exceptions/${id}`);
  const t = d.typeInfo;
  const resolutions = t.resolutions.map((r) => `<option value="${esc(r.code)}" data-needs="${esc(r.needs.join(","))}"
      data-dismissal="${r.dismissal}">${esc(r.code.replaceAll("_", " "))}</option>`).join("");
  $("#detail").hidden = false;
  $("#detail").innerHTML = `
    <h2>${esc(d.title)}</h2>
    <p class="muted">${esc(t.title)} · owner ${esc(d.owner)} · raised ${esc(new Date(d.raisedAt).toLocaleString())}
       · age ${esc(d.age)} · ${slaText(d)}</p>
    <pre>${esc(d.detail)}</pre>
    <p><strong>Resolved means:</strong> ${esc(t.resolvedMeans)}</p>
    ${d.evidence && d.evidence.seeded ? `<p class="muted">Stand-in until day ${esc(d.evidence.raised_for_real_on_day)} raises this for real.</p>` : ""}
    <h3>History</h3>
    <ol class="history">${d.events.map((e) => `<li>${esc(new Date(e.at).toLocaleString())} · ${esc(e.actor)}
        · ${esc(e.action)}${e.resolution ? ` (${esc(e.resolution)})` : ""}${e.details && e.details.decidedBy
          ? ` for ${esc(e.details.decidedBy)}` : ""}${e.note ? `: ${esc(e.note)}` : ""}</li>`).join("")}</ol>
    <div id="approval"></div>
    ${d.canAct && !["resolved", "dismissed"].includes(d.status) ? `
    <form id="act">
      <select name="action">
        <option value="comment">Comment</option>
        ${d.status === "open" ? '<option value="wait">Waiting on someone</option>' : ""}
        ${d.status === "waiting" ? '<option value="resume">Resume</option>' : ""}
        ${["open", "proposed"].includes(d.status) ? '<option value="resolve">Resolve</option><option value="dismiss">Dismiss</option>' : ""}
      </select>
      <select name="resolution" hidden>${resolutions}</select>
      <div id="needs"></div>
      <input name="waitingOn" placeholder="waiting on: supplier, forwarder, broker..." hidden>
      <textarea name="note" rows="3" placeholder="What happened, and why"></textarea>
      <button>Save</button>
      <p class="error" id="err"></p>
    </form>` : ""}`;
  if (d.status === "awaiting_approval") await showApproval(id);
  const form = $("#act");
  if (!form) return;
  const sync = () => {
    const a = form.action.value;
    form.resolution.hidden = !["resolve", "dismiss"].includes(a);
    form.waitingOn.hidden = a !== "wait";
    const opt = form.resolution.selectedOptions[0];
    $("#needs").innerHTML = form.resolution.hidden || !opt ? "" :
      opt.dataset.needs.split(",").filter(Boolean).map((n) => `<input name="d_${esc(n)}" placeholder="${esc(n.replaceAll("_", " "))}">`).join("");
  };
  form.action.addEventListener("change", sync);
  form.resolution.addEventListener("change", sync);
  sync();
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const details = {};
    form.querySelectorAll("input[name^=d_]").forEach((i) => { details[i.name.slice(2)] = i.value; });
    try {
      await api(`/exceptions/${id}/events`, { method: "POST", body: JSON.stringify({
        action: form.action.value, note: form.note.value, resolution: form.resolution.hidden ? "" : form.resolution.value,
        waitingOn: form.waitingOn.value, details }) });
      await loadList(); await showDetail(id);
    } catch (e) { $("#err").textContent = e.message; }
  });
}

// ---- day 24: the approval packet ----------------------------------------------------------------

function cell(v) { return v == null ? "" : esc(String(v)); }

function crop(c) {
  // BDA gives the page and a box as fractions of the page. The box is drawn on an outline of the
  // page, and the link opens the stored PDF at that page for five minutes.
  const b = c.box;
  const link = c.url ? `<a href="${esc(c.url)}#page=${esc(c.page)}" target="_blank" rel="noopener noreferrer">open page ${esc(c.page)}</a>`
    : `page ${esc(c.page)}`;
  return `<figure class="crop">
      <div class="page"><span class="box" data-box="${esc([b.left, b.top, b.width, b.height].join(","))}"></span></div>
      <figcaption><strong>${esc(c.value)}</strong><br>${esc(c.path)}${c.confidence != null ? ` · ${Math.round(c.confidence * 100)}%` : ""}
        <br>${esc(c.fileName)} · ${link}</figcaption></figure>`;
}

async function showApproval(id) {
  let p;
  try { p = await api(`/exceptions/${id}/approval`); } catch (e) {
    $("#approval").innerHTML = `<p class="muted">${esc(e.message)}</p>`; return;
  }
  const prop = p.proposal;
  const fills = prop.leftForApprover.map((k) => `<input name="f_${esc(k)}" placeholder="${esc(k.replaceAll("_", " "))}">`).join("");
  const options = p.resolutions.map((r) => `<option value="${esc(r.code)}" data-needs="${esc(r.needs.join(","))}"
      ${r.code === prop.resolution ? "selected" : ""}>${esc(r.code.replaceAll("_", " "))}</option>`).join("");
  $("#approval").innerHTML = `
    <div class="approval">
      <h3>Waiting on the ${esc(p.approval.requiredRole.replace("_", " "))}</h3>
      <p class="muted">${esc(p.approval.reason)}. Asked by ${esc(p.approval.requestedBy)}.</p>
      ${p.diff.rows.length ? `<table class="diff"><thead><tr>${p.diff.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead>
        <tbody>${p.diff.rows.map((r) => `<tr>${r.map((v) => `<td>${cell(v)}</td>`).join("")}</tr>`).join("")}</tbody></table>` : ""}
      <h4>The agent proposes: ${esc(prop.resolution.replaceAll("_", " "))}</h4>
      <p>${esc(prop.reasoning)}</p>
      <p class="muted">${esc(prop.by)}${prop.model ? ` · ${esc(prop.model)}` : ""} · ${Object.entries(prop.details)
        .map(([k, v]) => `${esc(k)}: ${v == null || v === "" ? "<em>left for you</em>" : esc(String(v))}`).join(" · ")}</p>
      <h4>Evidence it cites</h4>
      <ul class="evidence">${p.evidence.map((e) => `<li class="${e.missing ? "late" : ""}"><code>${esc(e.ref)}</code>
          ${esc(e.label)}${e.missing ? " (not found: check before approving)" : ""}</li>`).join("")}</ul>
      ${p.crops.length ? `<h4>Where it is on the page</h4><div class="crops">${p.crops.map(crop).join("")}</div>` : ""}
      <p><strong>Decision rights:</strong> ${esc(p.policy.reason)}</p>
      <p><strong>If you approve:</strong> ${esc(p.onApprove)}</p>
      ${p.earlier.length ? `<h4>Before you</h4><ul>${p.earlier.map((e) => `<li>${esc(e.by)} · ${esc(e.kind)}: ${esc(e.note)}</li>`).join("")}</ul>` : ""}
      ${p.similar.length ? `<h4>Similar cases this year</h4><ul>${p.similar.map((s) => `<li>${esc(s.title)} · ${esc(s.resolution || "")}
          ${s.amount ? `· ${esc(s.amount)}` : ""} · ${esc(s.how)} by ${esc(s.decidedBy || "")}${s.sameSupplier ? " · same supplier" : ""}</li>`).join("")}</ul>` : ""}
      ${p.canDecide ? `
      <form id="decide">
        <div class="decisions">
          <label><input type="radio" name="decision" value="approve" checked> Approve</label>
          <label><input type="radio" name="decision" value="edit"> Edit, then approve</label>
          <label><input type="radio" name="decision" value="reject"> Reject</label>
          ${p.canEscalate ? '<label><input type="radio" name="decision" value="escalate"> Escalate to the controller</label>' : ""}
        </div>
        <div id="fills">${fills}</div>
        <div id="edit" hidden><select name="resolution">${options}</select><div id="editNeeds"></div></div>
        <textarea name="note" rows="2" placeholder="Why (needed to edit, reject or escalate)"></textarea>
        <button>Record my decision</button>
        <p class="error" id="decideErr"></p>
      </form>` : `<p class="muted">${esc(p.whyNot)}</p>`}
    </div>`;
  // The inbox's CSP blocks inline style attributes; setting the style from script is allowed.
  document.querySelectorAll(".crop .box").forEach((el) => {
    const [l, t, w, h] = el.dataset.box.split(",").map(Number);
    Object.assign(el.style, { left: `${l * 100}%`, top: `${t * 100}%`, width: `${Math.max(w * 100, 1)}%`,
      height: `${Math.max(h * 100, 1)}%` });
  });
  const form = $("#decide");
  if (!form) return;
  const sync = () => {
    const d = form.decision.value;
    $("#fills").hidden = !["approve", "edit"].includes(d);
    $("#edit").hidden = d !== "edit";
    const opt = form.resolution.selectedOptions[0];
    $("#editNeeds").innerHTML = !opt ? "" : opt.dataset.needs.split(",").filter(Boolean)
      .filter((n) => !prop.leftForApprover.includes(n))
      .map((n) => `<input name="e_${esc(n)}" placeholder="${esc(n.replaceAll("_", " "))}" value="${esc(prop.details[n] ?? "")}">`).join("");
  };
  form.querySelectorAll("input[name=decision]").forEach((r) => r.addEventListener("change", sync));
  form.resolution.addEventListener("change", sync);
  sync();
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const decision = form.decision.value;
    const body = { decision, packetHash: p.packetHash, note: form.note.value, fills: {}, details: {} };
    form.querySelectorAll("input[name^=f_]").forEach((i) => { if (i.value) body.fills[i.name.slice(2)] = i.value; });
    if (decision === "edit") {
      body.resolution = form.resolution.value;
      form.querySelectorAll("input[name^=e_]").forEach((i) => {
        const k = i.name.slice(2);
        body.details[k] = k === "amount_minor" ? Math.round(Number(i.value)) : i.value;
      });
    }
    try {
      await api(`/exceptions/${id}/approval`, { method: "POST", body: JSON.stringify(body) });
      await loadList(); await showDetail(id);
    } catch (e) { $("#decideErr").textContent = e.message; }
  });
}

async function main() {
  cfg = await (await fetch("config.json")).json();
  const q = new URLSearchParams(location.search);
  if (q.get("code")) await finishSignIn(q.get("code"), q.get("state"));
  if (!sessionStorage.getItem("token")) return signIn();
  const me = await api("/me");
  $("#who").textContent = `${me.id.replace("user:", "")} · ${me.roles.join(", ")}`;
  document.querySelectorAll("input[name=scope], #closed").forEach((i) => i.addEventListener("change", loadList));
  await loadList();
}

main().catch((e) => { document.body.insertAdjacentHTML("beforeend", `<p class="error">${esc(e.message)}</p>`); });

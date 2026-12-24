/* Compact approval card. Fixed code on purpose: the model never decides what a user approves. */
(() => {
  "use strict";
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = String(text);
    return n;
  };
  const CSS = `
  .apc{max-width:560px;margin-top:10px;border:1px solid var(--approval-line);border-radius:10px;background:var(--approval-bg);padding:12px 14px;font-size:13px}
  .apc-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .apc-head{justify-content:space-between;margin-bottom:8px}
  .apc-pill{font-size:10px;border:1px solid currentColor;border-radius:99px;padding:2px 8px;color:var(--muted)}
  .apc-grid{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:4px 14px;overflow-wrap:anywhere}
  .apc-key,.apc details{color:var(--muted)}
  .apc-chip{border:1px solid var(--line);border-radius:6px;padding:1px 7px}
  .apc-warn{margin-top:8px;color:#d9822b}
  .apc-actions{margin-top:10px}
  .apc-actions button{padding:6px 14px}
  .apc-status{margin-top:8px}
  .apc pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:11px;max-height:180px;overflow:auto}`;

  function render(parent, action, sessionId, title) {
    if (!document.getElementById("apc-style")) {
      const s = el("style", "", CSS); s.id = "apc-style"; document.head.append(s);
    }
    const ctx = action.context || null;
    const card = el("section", "approval-card-v2 approval-card apc");
    card.style.width = "auto";
    const head = el("div", "apc-row apc-head"), pill = el("span", "apc-pill", "Not executed");
    head.append(el("b", "", ctx ? "Grant device access" : title), pill);

    const grid = el("div", "apc-grid");
    const row = (key, value) => {
      const v = el("div", "apc-row");
      (Array.isArray(value) ? value : [value]).forEach(x => v.append(x instanceof Node ? x : el("span", "", x)));
      grid.append(el("span", "apc-key", key), v);
    };
    if (ctx) {
      row("User", ctx.user.name + (ctx.user.email ? " · " + ctx.user.email : "") + " (ID " + ctx.user.id + ")");
      row("Add", ctx.add.map(d => el("span", "apc-chip", d.name + " · ID " + d.id)));
      row("Access", ctx.current_count + " → " + (ctx.current_count + ctx.add.length) + " devices");
      if (ctx.skipped.length) row("Skipped", "Already has access: " + ctx.skipped.join(", "));
    } else {
      row("Request", (action.method || "WRITE") + " " + (action.path || ""));
      row("Change", JSON.stringify(action.body || {}));
    }
    card.append(head, grid);
    if (ctx && ctx.cross_org) card.append(el("div", "apc-warn", "⚠ The user and a device belong to different organizations."));

    const tech = el("details"); tech.append(el("summary", "", "Technical details"),
      el("pre", "", JSON.stringify({ method: action.method, path: action.path, query: action.query, body: action.body }, null, 2)));
    const actions = el("div", "apc-row apc-actions");
    const approve = el("button", "primary", "Approve"), reject = el("button", "reject", "Reject");
    actions.append(approve, reject);
    const status = el("div", "apc-status"); status.setAttribute("aria-live", "polite");
    card.append(actions, status, tech);

    async function decide(decision) {
      approve.disabled = reject.disabled = true;
      status.textContent = decision === "approve" ? "Applying…" : "Rejecting…";
      try {
        const response = await fetch("/api/actions/" + encodeURIComponent(action.action_id) + "/" + decision, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || result.error || "Request failed");
        const ok = !!result.ok;
        actions.remove();
        // The answer text can share a container with this card, so clear only the text node.
        const scope = card.closest(".msg") || parent;
        const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
        for (let node; (node = walker.nextNode());) {
          if (node.textContent.includes("choose Approve and execute")) node.textContent = "";
        }
        if (decision === "reject") {
          pill.textContent = ok ? "Rejected" : "Not rejected";
          status.textContent = ok ? "Nothing was changed." : (result.message || "Could not reject the request.");
          return;
        }
        pill.textContent = ok ? "Done" : "Failed";
        status.textContent = !ok ? "Not confirmed: " + String(result.error || result.message || "unknown error").split("<")[0].slice(0, 160).trim()
          : ctx ? "✓ NinjaOne confirmed. " + ctx.add.map(d => d.name).join(", ") + " added for " + ctx.user.name + "."
          : "✓ NinjaOne confirmed the change.";
        const reply = el("details"); reply.append(el("summary", "", "NinjaOne response"), el("pre", "", JSON.stringify(result, null, 2)));
        card.append(reply);
      } catch (error) {
        status.textContent = "Request failed: " + error.message + ". Check NinjaOne before retrying.";
        approve.disabled = reject.disabled = false;
      }
    }
    approve.onclick = () => decide("approve");
    reject.onclick = () => decide("reject");
    parent.append(card);
  }
  window.NinjaApproval = { render };
})();

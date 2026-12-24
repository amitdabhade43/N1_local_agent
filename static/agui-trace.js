/* Compact run tracker: one live status line, expandable to readable steps. */
(() => {
  "use strict";
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = String(text);
    return n;
  };
  const humanize = s => {
    const t = String(s || "").replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/_/g, " ").trim().toLowerCase();
    return t.charAt(0).toUpperCase() + t.slice(1);
  };
  const secs = ms => (ms / 1000).toFixed(1) + " s";
  const CSS = `
  .agt{margin:0 0 12px;font-size:13px;max-width:100%}
  .agt>summary{display:flex;align-items:center;gap:9px;cursor:pointer;list-style:none;color:var(--muted);padding:4px 0}
  .agt>summary::-webkit-details-marker{display:none}
  .agt>summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  .agt>summary::after{content:"";width:6px;height:6px;border-right:1.5px solid;border-bottom:1.5px solid;transform:rotate(-45deg)}
  .agt[open]>summary::after{transform:rotate(45deg)}
  .agt-icon{width:14px;height:14px;flex:none;display:grid;place-items:center;font-size:12px;border-radius:50%}
  .agt-run>.agt-icon{border:2px solid var(--line);border-top-color:var(--accent);animation:agt-spin .8s linear infinite}
  .agt-ok>.agt-icon::before{content:"✓";color:var(--green)}
  .agt-fail>.agt-icon::before{content:"!";color:#e5737f;font-weight:700}
  .agt-body{border-left:1px solid var(--line);margin:4px 0 0 7px;padding:2px 0 2px 16px}
  .agt-step{display:flex;align-items:center;gap:9px;padding:4px 0}
  .agt-time{margin-left:auto;color:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
  .agt-extra .ninja-genui-desc{max-height:2.9em;overflow:hidden}
  @keyframes agt-spin{to{transform:rotate(360deg)}}
  @media (prefers-reduced-motion:reduce){.agt-run>.agt-icon{animation:none}}`;
 
  function create(parent) {
    if (!document.getElementById("agt-style")) {
      const s = el("style", "", CSS); s.id = "agt-style"; document.head.append(s);
    }
    const root = el("details", "agt"), head = el("summary", "agt-run");
    const label = el("span", "", "Understanding your request");
    label.setAttribute("aria-live", "polite");
    head.append(el("span", "agt-icon"), label);
    const body = el("div", "agt-body"), list = el("div"), extra = el("div", "agt-extra");
    body.append(list, extra); root.append(head, body); parent.prepend(root);
    const started = performance.now(), tools = new Map();
    let lookups = 0, failed = 0;
 
    function step(text) {
      const row = el("div", "agt-step agt-run"), name = el("span", "", text), time = el("span", "agt-time");
      row.append(el("span", "agt-icon"), name, time); list.append(row);
      return { row, name, time, t0: performance.now() };
    }
    function finish(s, ok) {
      s.row.className = "agt-step " + (ok ? "agt-ok" : "agt-fail");
      const d = performance.now() - s.t0; s.time.textContent = d >= 100 ? secs(d) : "";
    }
    function end(ok, text) { head.className = ok ? "agt-ok" : "agt-fail"; label.textContent = text; }
 
    function handle(e) {
      if (e.type === "TOOL_CALL_START") {
        const s = step(humanize(e.toolCallName)); s.tool = e.toolCallName; tools.set(e.toolCallId, s);
        label.textContent = s.name.textContent;
      } else if (e.type === "TOOL_CALL_ARGS") {
        const s = tools.get(e.toolCallId); if (!s) return;
        let a = {}; try { a = JSON.parse(e.delta); } catch {}
        if (s.tool === "search_api") s.name.textContent = "Searched the API reference";
        else if (a.method && a.method !== "GET") s.write = a.method + " " + a.path;
        else if (a.operation_id) {
          s.name.textContent = humanize(a.operation_id);
          if (/^(patch|post|put|create|update|assign|add|set)/i.test(a.operation_id)) {
            s.write = s.name.textContent.replace(/^(Patch|Post|Put) /, "");
          }
        }
        label.textContent = s.name.textContent;
      } else if (e.type === "TOOL_CALL_RESULT") {
        const s = tools.get(e.toolCallId); if (!s) return;
        let ok = !/^\s*\{\s*"(error|detail)"|"ok":\s*false/.test(e.content || "");
        if (s.write) {
          ok = /"approval_required":\s*true/.test(e.content || "");
          s.name.textContent = (ok ? "Prepared change: " : "Change not prepared: ") + s.write;
        }
        if (s.tool !== "search_api") lookups++;
        if (!ok) failed++;
        finish(s, ok); tools.delete(e.toolCallId); label.textContent = "Reviewing results";
      } else if (e.type === "CUSTOM" && e.name === "ninja.approval") {
        finish(step("Change prepared, waiting for your approval"), true);
      } else if (e.type === "RUN_FINISHED") {
        tools.forEach(s => finish(s, false));
        const parts = [lookups + (lookups === 1 ? " step" : " steps"), secs(performance.now() - started)];
        if (failed) parts.unshift(failed + " failed");
        end(!failed, (failed ? "Finished with errors: " : "Completed: ") + parts.join(", "));
      } else if (e.type === "RUN_ERROR") {
        tools.forEach(s => finish(s, false)); end(false, "Run failed");
      }
    }
    return { handle, extra };
  }
  window.NinjaTrace = { create };
})();

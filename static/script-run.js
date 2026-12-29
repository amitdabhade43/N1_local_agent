/* "run script" panel: pick a script, run-as and devices, then one approval. No model involved. */
(() => {
  "use strict";
  const el = (tag, text, css) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = String(text);
    if (css) n.style.cssText = css;
    return n;
  };
  async function api(step, body, query = "") {
    const r = await fetch("/api/script-run/" + step + query, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json();
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
    return data;
  }
  const FIELD = "display:block;width:100%;padding:6px 8px;margin:3px 0 10px;box-sizing:border-box";

  function mount(parent, sessionId) {
    const card = el("section", undefined, "max-width:560px;border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-size:13px");
    const field = (label, control) => {
      const l = el("label", label, "display:block"); control.style.cssText = FIELD; l.append(control); return l;
    };
    const os = el("select"), runNote = el("div", "Enter devices to load run-as options.", "margin:-6px 0 10px;color:var(--muted)"), script = el("select"), params = el("div"), runAs = el("select"), targets = el("textarea");
    const review = el("button", "Review and execute", "padding:6px 14px"), note = el("div", "Loading scripts…", "margin-top:8px");
    const approval = el("div");
    note.setAttribute("aria-live", "polite"); review.type = "button"; review.disabled = true;
    targets.rows = 3; targets.placeholder = "System names or device IDs, separated by commas or new lines";
    runAs.append(new Option("Default", ""));
    card.append(el("b", "Run script", "display:block;margin-bottom:8px"), field("Operating system", os), field("Script", script), params,
      field("Run as", runAs), runNote, field("Devices (example: PC-01, 32, PC-03, or one per line)", targets), review, note, approval);
    parent.append(card);
    const signIn = el("button", "Sign in to NinjaOne", "padding:5px 12px;margin-bottom:8px"), who = el("div", "", "margin-bottom:8px");
    signIn.type = "button";
    const signOut = el("button", "Sign out", "padding:3px 10px;margin-bottom:8px");
    signOut.type = "button"; card.firstChild.after(who, signIn, signOut);
    const auth = async step => {
      const response = await fetch("/api/ninja-auth/" + step, { method: "POST" });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || ("Local Agent authentication request failed (" + response.status + ")."));
      return data;
    };
    const refresh = async () => {
      try {
        const ok = (await auth("status")).signed_in;
        who.textContent = ok ? "Signed in to NinjaOne." : "Not signed in. Sign in before approving a run.";
        signIn.hidden = ok; signOut.style.display = ok ? "" : "none";
        return ok;
      } catch (e) {
        who.textContent = "Local Agent sign-in unavailable: " + e.message;
        signIn.hidden = false; signOut.style.display = "none";
        return false;
      }
    };
    signIn.onclick = async () => {
      // Open the tab synchronously from the click so popup blockers do not discard OAuth state.
      const authTab = window.open("about:blank", "_blank");
      if (!authTab) {
        who.textContent = "The sign-in tab was blocked. Allow popups for this Local Agent page and try again.";
        return;
      }
      authTab.opener = null;
      try {
        const result = await auth("login");
        if (!result.url) throw new Error("The Local Agent did not return an OAuth sign-in URL.");
        authTab.location.replace(result.url);
        const timer = setInterval(async () => {
          if (!card.isConnected) { clearInterval(timer); return; }
          if (await refresh()) {
            clearInterval(timer);
            await loadScripts();
            loadRunAs();
          }
        }, 2000);
      } catch (e) {
        authTab.close();
        who.textContent = "Sign-in could not start: " + e.message;
      }
    };
    signOut.onclick = async () => {
      await auth("logout");
      await refresh();
      resetScriptCatalog();
      note.textContent = "Signed out. Sign in to load the approved script library.";
    };
    let list = [], scriptsLoaded = false, scriptsLoading = false;
    const refs = () => targets.value.split(/[,;\n]+/).map(x => x.trim()).filter(Boolean);
    const inputs = () => [...params.querySelectorAll("[data-name]")];
    const values = () => Object.fromEntries(inputs().filter(i => i.value).map(i => [i.dataset.name, i.value]));

    script.onchange = () => {
      const s = list.find(x => String(x.id) === script.value);
      params.replaceChildren(...(s ? s.variables : []).map(v => {
        const choices = Array.isArray(v.valueList) ? v.valueList : [];
        const input = el(choices.length ? "select" : "input");
        if (choices.length) input.append(new Option("", ""), ...choices.map(c => new Option(c.name ?? c.value ?? c, c.value ?? c.name ?? c)));
        else if (/password|secret/i.test(v.type || "")) input.type = "password";
        input.dataset.name = v.id || v.name;
        input.value = v.defaultValue ?? "";
        return field((v.name || v.id) + (v.required ? " *" : ""), input);
      }));
      review.disabled = !s;
      loadRunAs();
    };
    let latest = 0, timer;
    async function loadRunAs() {
      const call = ++latest, keep = runAs.value;
      runAs.replaceChildren(new Option("Default", ""));
      if (!script.value || !refs().length) { runNote.textContent = "Enter devices to load run-as options."; return; }
      runNote.textContent = "Loading run-as options…";
      try {
        const o = await api("options", { script_id: +script.value, devices: refs() });
        if (call !== latest) return;
        runAs.append(...o.run_as.map(r => {
          const common = r.available_on.length === o.devices.length;
          const label = r.name + (common ? "" : " — not available on every selected device");
          const option = new Option(label, r.id);
          option.disabled = !common;
          return option;
        }));
        if ([...runAs.options].some(x => x.value === keep && !x.disabled)) runAs.value = keep;
        const reported = o.run_as.filter(r => r.reported_by_ninjaone).length;
        const builtins = o.run_as.filter(r => r.documented_builtin).length;
        runNote.textContent = o.run_as.length
          ? o.run_as.length + " run-as choice(s) available (" + reported
            + " reported by NinjaOne; " + builtins
            + " documented platform built-in(s) included). Options unavailable on every selected device are disabled."
          : "No run-as credential roles or documented platform defaults are available for these devices.";
        note.textContent = o.devices.map(d => d.name + " (ID " + d.id + (d.os ? ", " + d.os : "") + ")").join(", ")
          + (o.incompatible.length ? " · Script not compatible with: " + o.incompatible.join(", ") : "");
      } catch (e) { if (call === latest) runNote.textContent = e.message; }
    }
    targets.oninput = () => { clearTimeout(timer); timer = setTimeout(loadRunAs, 800); };


    const fillScripts = () => {
      const shown = list.filter(s => !os.value || s.os.includes(os.value));
      script.replaceChildren(new Option("Select a script (" + shown.length + ")", ""),
        ...shown.map(s => new Option(s.name + " · " + s.language + (s.os.length ? " · " + s.os.join("/") : ""), s.id)));
      script.onchange();
    };
    os.onchange = fillScripts;


    review.onclick = async () => {
      review.disabled = true; note.textContent = "Validating…";
      try {
        const batch = await api("prepare", { session_id: sessionId, script_id: +script.value,
          devices: refs(), parameters: values(), run_as: runAs.value });
        note.textContent = "";
        card.querySelectorAll("input,select,textarea").forEach(n => { n.disabled = true; });
        review.hidden = true;
        showApproval(batch);
      } catch (e) { note.textContent = e.message; review.disabled = false; }
    };

    function showApproval(batch) {
      const box = el("div", undefined, "border:1px solid var(--approval-line);background:var(--approval-bg);border-radius:8px;padding:10px 12px");
      const count = batch.devices.length + (batch.devices.length === 1 ? " device" : " devices");
      const shown = inputs().filter(i => i.value).map(i => i.dataset.name + "=" + (i.type === "password" ? "••••" : i.value));
      const status = el("div", "Not executed.", "margin-top:8px"), actions = el("div", undefined, "display:flex;gap:8px;margin-top:8px");
      const approve = el("button", "Approve for " + count, "padding:6px 14px"), reject = el("button", "Reject", "padding:6px 14px");
      approve.className = "primary"; reject.className = "reject"; actions.append(approve, reject);
      box.append(el("b", "Approval required: " + batch.script + " on " + count),
        el("div", "Run as: " + runAs.selectedOptions[0].text + " · Parameters: " + (shown.join(", ") || "none")),
        el("div", batch.devices.map(d => d.name + " (ID " + d.id + ")").join(", ")), actions, status);
      approval.append(box);
      async function decide(step) {
        approve.disabled = reject.disabled = true; status.textContent = "Working…";
        try {
          const started = Date.now() / 1000;
          const out = await api(step, { session_id: sessionId }, "?batch_id=" + encodeURIComponent(batch.batch_id));
          actions.remove();
          if (step === "reject") { status.textContent = "Rejected. Nothing was run."; return; }
          showResults(box, status, batch.script, out.results, started);
        } catch (e) {
          status.textContent = e.message; approve.disabled = reject.disabled = false;
        }
      }
      approve.onclick = () => decide("approve");
      reject.onclick = () => decide("reject");
    }

    function showResults(box, status, name, results, started) {
      status.textContent = results.filter(r => r.ok).length + " of " + results.length + " submitted to NinjaOne.";
      const rows = results.map(r => {
        const state = el("b", r.ok ? "Submitted" : "Failed"), out = el("div", r.error, "white-space:pre-wrap");
        const line = el("div", undefined, "border-top:1px solid var(--line);padding:5px 0");
        line.append(el("span", r.name + " · "), state, out); box.append(line);
        return { r, state, out };
      });
      const check = el("button", "Check results", "padding:5px 12px;margin-top:6px");
      check.onclick = async () => {
        check.disabled = true;
        for (const row of rows.filter(x => x.r.ok)) {
          try {
            const res = await api("result", { device_id: row.r.id, script_name: name, since: started });
            row.state.textContent = res.result; row.out.textContent = res.output;
          } catch (e) { row.out.textContent = e.message; }
        }
        check.disabled = false;
      };
      if (results.some(r => r.ok)) box.append(check);
    }

    function resetScriptCatalog() {
      list = [];
      scriptsLoaded = false;
      os.replaceChildren(new Option("All", ""));
      script.replaceChildren(new Option("Sign in to load scripts", ""));
      params.replaceChildren();
      runAs.replaceChildren(new Option("Default", ""));
      review.disabled = true;
    }

    async function loadScripts() {
      if (scriptsLoaded || scriptsLoading) return;
      scriptsLoading = true;
      note.textContent = "Loading approved script library…";
      try {
        const data = await api("scripts", {});
        list = Array.isArray(data.scripts) ? data.scripts : [];
        os.replaceChildren(new Option("All", ""),
          ...[...new Set(list.flatMap(s => s.os))].sort().map(x => new Option(x, x)));
        fillScripts();
        scriptsLoaded = true;
        note.textContent = list.length ? "" : "No active scripts were returned by NinjaOne.";
      } catch (e) {
        note.textContent = e.message;
      } finally {
        scriptsLoading = false;
      }
    }

    refresh().then(ok => {
      if (ok) loadScripts();
      else {
        resetScriptCatalog();
        note.textContent = "Sign in to NinjaOne to load the approved script library.";
      }
    });
  }
  window.NinjaScriptRun = { mount };
})();

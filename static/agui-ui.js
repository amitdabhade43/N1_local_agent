/* Safe, allowlisted Generative UI renderers for NinjaOne AG-UI events.
   No eval, arbitrary HTML, remote component loading, or model-supplied scripts. */
(() => {
  "use strict";
  const esc = value => value == null ? "" : String(value);
  const subagentNames = new Map();
  function renderTask(parent, task) {
    style();
    let wrap=parent.querySelector(".ninja-subagents");
    if(!wrap){wrap=el("section","ninja-subagents");wrap.append(el("div","ninja-team-head","Agent collaboration · parent and child tasks"));parent.append(wrap);}
    const id=task.task_id||"";
    const row=el("div","ninja-subagent-row");
    row.dataset.subagentId=id;
    row.dataset.status=task.status||"queued";
    const left=el("div");
    left.append(el("b","","↳ "+(task.name||"Specialist")));
    left.append(el("div","ninja-genui-desc",task.description||"Child task"));
    left.append(el("div","ninja-genui-desc",task.parent_task_id?"Parent task: "+task.parent_task_id:"Parent orchestrator task"));
    const detail=task.error||task.result||((task.dependencies||[]).length?"Dependencies: "+task.dependencies.join(", "):"No dependencies · parallel child");
    left.append(el("div","ninja-genui-desc",detail));
    row.append(left);
    row.append(el("span","ninja-genui-tag",task.status||"queued"));
    if(id){const old=wrap.querySelector('[data-subagent-id="'+CSS.escape(id)+'"]');if(old)old.replaceWith(row);else wrap.append(row);}else wrap.append(row);
    const rows=[...wrap.querySelectorAll(".ninja-subagent-row")];
    let summary=wrap.querySelector(".ninja-task-summary");
    if(!summary){summary=el("div","ninja-team-note");summary.className="ninja-team-note ninja-task-summary";wrap.append(summary);}
    const count=status=>rows.filter(item=>item.dataset.status===status).length;
    summary.textContent=rows.length+" child task(s) · "+count("running")+" running · "+count("completed")+" completed · "+count("failed")+" failed";
  }
  const performanceEvents = [];
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = esc(text);
    return node;
  };
  const style = () => {
    if (document.getElementById("ninja-agui-ui-style")) return;
    const css = document.createElement("style");
    css.id = "ninja-agui-ui-style";
    css.textContent = `
      .ninja-genui,.ninja-team,.ninja-subagents{margin-top:13px;border:1px solid var(--line);border-radius:12px;background:var(--panel);overflow:hidden;max-width:100%}
      .ninja-genui-head,.ninja-team-head{padding:12px 14px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;gap:10px;align-items:center}
      .ninja-genui-title{font-size:14px;font-weight:700}.ninja-genui-desc{font-size:11px;color:var(--muted);margin-top:3px}
      .ninja-genui-tag{font-size:10px;border:1px solid var(--line);border-radius:20px;padding:4px 8px;color:var(--muted);white-space:nowrap}
      .ninja-genui-body{padding:12px}.ninja-genui-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(100px,1fr));gap:8px;margin-bottom:12px}
      .ninja-genui-metric{border:1px solid var(--line);border-radius:9px;padding:9px;background:var(--panel2)}
      .ninja-genui-metric b{font-size:19px;display:block}.ninja-genui-metric span{font-size:10px;color:var(--muted)}
      .ninja-genui-tablewrap{overflow:auto;border:1px solid var(--line);border-radius:9px}
      .ninja-genui table{border-collapse:collapse;width:100%;font-size:11px;min-width:360px}
      .ninja-genui th,.ninja-genui td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);max-width:260px;overflow-wrap:anywhere}
      .ninja-genui th{background:var(--panel2);font-size:10px;color:var(--muted);font-weight:700}
      .ninja-genui tr:last-child td{border-bottom:0}
      .ninja-genui-foot{font-size:10px;color:var(--muted);padding:9px 12px;border-top:1px solid var(--line)}
      .ninja-performance{margin-top:9px;border-radius:11px}
      .ninja-performance .ninja-genui-head{padding:9px 12px;flex-direction:row;align-items:center}
      .ninja-performance-title{font-size:12px;font-weight:700;letter-spacing:.01em}
      .ninja-performance-total{font-size:11px;font-weight:700;color:var(--accent);font-variant-numeric:tabular-nums}
      .ninja-performance-summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;padding:9px 10px}
      .ninja-performance-stat{min-width:0;border:1px solid var(--line);border-radius:8px;padding:7px 8px;background:var(--panel2)}
      .ninja-performance-stat b{display:block;font-size:14px;line-height:1.25;font-variant-numeric:tabular-nums;white-space:nowrap}
      .ninja-performance-stat span{display:block;margin-top:2px;font-size:9px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
      .ninja-performance-more{border-top:1px solid var(--line);padding:0 10px 8px}
      .ninja-performance-more>summary{cursor:pointer;list-style:none;padding:7px 1px 3px;font-size:10px;color:var(--muted)}
      .ninja-performance-more>summary::-webkit-details-marker{display:none}
      .ninja-performance-more>summary:after{content:"＋";float:right}
      .ninja-performance-more[open]>summary:after{content:"−"}
      .ninja-performance-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;padding-top:6px}
      .ninja-performance-grid .ninja-genui-metric{padding:7px 8px;border-radius:8px;min-width:0}
      .ninja-performance-grid .ninja-genui-metric b{font-size:13px;overflow-wrap:anywhere}
      .ninja-performance-grid .ninja-genui-metric span{font-size:9px}
      .ninja-performance-note{font-size:9px;color:var(--muted);padding:7px 1px 0}
      @media(max-width:520px){.ninja-performance .ninja-genui-head{align-items:center;flex-direction:row}.ninja-performance-summary{gap:5px;padding:8px}.ninja-performance-stat{padding:6px}.ninja-performance-stat b{font-size:13px}}
      .ninja-team-grid{padding:12px;display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:8px}
      .ninja-agent-card{border:1px solid var(--line);border-radius:9px;padding:10px;background:var(--panel2)}
      .ninja-agent-card b{font-size:12px;display:block}.ninja-agent-card span{font-size:10px;color:var(--muted);display:block;margin-top:4px}
      .ninja-agent-status{display:inline-block!important;width:max-content;border-radius:20px;padding:3px 7px;margin-top:8px!important;background:var(--user-bg);color:var(--accent)!important}
      .ninja-team-note{padding:0 12px 12px;font-size:10px;color:var(--muted)}
      .ninja-subagent-row{padding:9px 12px;border-top:1px solid var(--line);font-size:11px;display:flex;justify-content:space-between;gap:8px}
      .ninja-genui-status{display:grid;gap:8px;margin:0 0 12px}.ninja-genui-statusrow{display:grid;grid-template-columns:90px 1fr 28px;gap:8px;align-items:center;font-size:10px}
      .ninja-operation-result .ninja-genui-head{align-items:center}
      .ninja-operation-status{font-size:11px;font-weight:700;color:var(--green);border:1px solid var(--line);border-radius:20px;padding:4px 9px;white-space:nowrap}
      .ninja-operation-summary{font-size:14px;font-weight:650;margin:0 0 10px}
      .ninja-operation-field{display:flex;justify-content:space-between;gap:14px;padding:7px 0;border-top:1px solid var(--line);font-size:12px}
      .ninja-operation-field span:first-child{color:var(--muted)}
      .ninja-operation-field span:last-child{text-align:right;overflow-wrap:anywhere}
      .ninja-operation-details{border-top:1px solid var(--line);margin-top:9px;padding-top:8px;font-size:11px}
      .ninja-operation-details summary{cursor:pointer;color:var(--muted)}

      .ninja-genui-statusbar{height:7px;background:var(--panel2);border-radius:8px;overflow:hidden}.ninja-genui-statusbar span{height:100%;display:block;background:var(--accent);border-radius:8px}
      .ninja-genui-timeline{display:grid;gap:0}.ninja-genui-timelineitem{padding:10px 10px 10px 16px;border-left:2px solid var(--line);position:relative}
      .ninja-genui-timelineitem:before{content:"";position:absolute;left:-5px;top:14px;width:8px;height:8px;border-radius:50%;background:var(--accent)}
      .ninja-genui-timelineitem b{font-size:11px;display:block}.ninja-genui-timelineitem span{font-size:10px;color:var(--muted);display:block;margin-top:3px}
      @media(max-width:520px){.ninja-genui-head{align-items:flex-start;flex-direction:column}.ninja-genui table{min-width:300px}}
    `;
    document.head.append(css);
  };
  function renderTeam(parent, team) {
    style();
    if (!parent || !team || !Array.isArray(team.specialists)) return;
    const wrap = el("section", "ninja-team");
    const head = el("div", "ninja-team-head");
    const title = el("b", "", "Specialist team");
    const tag = el("span", "ninja-genui-tag", "Multi-specialist plan");
    head.append(title, tag);
    const grid = el("div", "ninja-team-grid");
    const orchestrator = team.orchestrator || {name:"Native orchestrator",status:"active"};
    const lead = el("div", "ninja-agent-card");
    lead.append(el("b", "", orchestrator.name || "Native orchestrator"),
                el("span", "", "Coordinates the request and shared evidence"),
                el("span", "ninja-agent-status", orchestrator.status || "active"));
    grid.append(lead);
    const selected = new Set(team.specialists.map(agent => agent.name));
    const catalog = Array.isArray(team.catalog) && team.catalog.length ? team.catalog : team.specialists;
    catalog.forEach(agent => {
      const card = el("div", "ninja-agent-card");
      const isSelected = selected.has(agent.name);
      card.append(el("b", "", agent.label || agent.name || "Specialist"),
                  el("span", "", agent.description || (agent.read_only ? "Read-only specialist" : "Foreground specialist")),
                  el("span", "ninja-agent-status", isSelected ? "Selected · shared run" : "Available · not selected"));
      grid.append(card);
    });
    wrap.append(head, grid, el("div", "ninja-team-note",
      team.note || "The team is selected by the orchestrator. Independent read-only API lookups may be delegated to bounded child tasks; only those actual delegations appear in the task list."));
    parent.append(wrap);
  }
  function renderComponent(parent, spec) {
    style();
    if (!parent || !spec || spec.schema !== "ninjaone.ui.v1") return;
    const allowed = new Set(["device_table","health_dashboard","activity_timeline","patch_status","user_access_matrix","generic_table","device_detail","relationship_graph","investigation_report","operation_result"]);
    if (!allowed.has(spec.component) || !Array.isArray(spec.records)) return;
    const columns = Array.isArray(spec.columns) ? spec.columns.slice(0,8) : [];
    const records = spec.records.slice(0,200);
    if (spec.component === "operation_result") {
      const result = records[0] || {};
      const wrap = el("section", "ninja-genui ninja-operation-result");
      const head = el("div", "ninja-genui-head");
      const titleBlock = el("div");
      titleBlock.append(el("div", "ninja-genui-title", spec.title || "Change result"));
      head.append(titleBlock, el("span", "ninja-operation-status", result.status || "Confirmed"));
      const body = el("div", "ninja-genui-body");
      body.append(el("p", "ninja-operation-summary", result.operation || "The approved change was processed."));
      const identity = [result.firstName, result.lastName].filter(Boolean).join(" ") || result.email || result.userId || result.id;
      if (identity) body.append(operationField("User", identity));
      const devices = result.deviceId || result.accessibleDeviceIds || result.assignedDeviceIds;
      if (devices) body.append(operationField("Device", devices));
      if (spec.description) body.append(el("p", "ninja-genui-desc", spec.description));
      const technical = el("details", "ninja-operation-details");
      technical.append(el("summary", "", "Technical details"));
      [["Method", result.method], ["API endpoint", result.endpoint], ["User ID", result.userId], ["Device IDs", result.accessibleDeviceIds || result.assignedDeviceIds || result.deviceId]]
        .filter(([, value]) => value !== undefined && value !== null && value !== "")
        .forEach(([label, value]) => technical.append(operationField(label, value)));
      if (technical.querySelector(".ninja-operation-field")) body.append(technical);
      wrap.append(head, body);
      parent.append(wrap);
      return;
    }
    const wrap = el("section", "ninja-genui");
    const head = el("div", "ninja-genui-head");
    const titleBlock = el("div");
    titleBlock.append(el("div","ninja-genui-title",spec.title || "NinjaOne results"));
    if (spec.description) titleBlock.append(el("div","ninja-genui-desc",spec.description));
    head.append(titleBlock,el("span","ninja-genui-tag",spec.completeness==="partial"?"Partial evidence":"Generated from verified data"));
    const body = el("div","ninja-genui-body");
    const metrics = spec.metrics || {};
    const metricGrid = el("div","ninja-genui-metrics");
    metricGrid.append(metricCard(metrics.total > records.length ? "Shown of " + metrics.total : "Records",metrics.records ?? records.length));
    if (metrics.status_counts && typeof metrics.status_counts === "object") {
      Object.entries(metrics.status_counts).slice(0,4).forEach(([key,value])=>metricGrid.append(metricCard(key,value)));
    }
    body.append(metricGrid);
    if (spec.component === "operation_result") {
      const result = records[0] || {};
      const status = String(result.status || "Confirmed");
      const panel = el("div","ninja-genui-status");
      panel.append(el("b","",status));
      if (spec.description) panel.append(el("p","ninja-genui-desc",spec.description));
      Object.entries(result).filter(([key])=>key!=="status").slice(0,12).forEach(([key,value])=>{
        panel.append(el("div","ninja-subagent-row",key.replaceAll("_"," ")+": "+esc(value)));
      });
      body.append(panel);
    } else if (spec.component === "device_detail") {
      records.forEach(record=>{const detail=el("div","ninja-genui-metric");Object.entries(record||{}).slice(0,16).forEach(([key,value])=>{const line=el("div","",key+": "+esc(value));line.style.padding="4px 0";detail.append(line)});body.append(detail);});
    } else if (spec.component === "relationship_graph") {
      const graph=el("div","ninja-genui-status");
      records.forEach((record,index)=>{const node=el("div","ninja-genui-metric");const label=record.name||record.systemName||record.email||record.id||("Record "+(index+1));node.append(el("b","",label));Object.entries(record||{}).filter(([key])=>!["name","systemName","email","id"].includes(key)).slice(0,5).forEach(([key,value])=>node.append(el("span","",key+": "+esc(value))));graph.append(node);if(index<records.length-1)graph.append(el("div","ninja-genui-desc","Additional record in this result set · relationship not inferred"));});body.append(graph);
    } else if (spec.component === "investigation_report") {
      const report=el("div","ninja-genui-status");report.append(el("b","","Evidence summary"));report.append(el("p","ninja-genui-desc",records.length+" verified record(s) supplied by "+(Array.isArray(spec.sources)?spec.sources.join(", "):"NinjaOne read operations")+"."));Object.entries(metrics.status_counts||{}).slice(0,8).forEach(([key,value])=>report.append(el("div","ninja-subagent-row",key+": "+value)));body.append(report);
    } else if (spec.component === "health_dashboard" && metrics.status_counts) {
      const statusWrap=el("div","ninja-genui-status");
      const total=Object.values(metrics.status_counts).reduce((sum,value)=>sum+Number(value||0),0)||1;
      Object.entries(metrics.status_counts).slice(0,8).forEach(([label,value])=>{
        const row=el("div","ninja-genui-statusrow");
        row.append(el("span","",label));
        const bar=el("div","ninja-genui-statusbar"),fill=el("span");
        fill.style.width=Math.max(0,Math.min(100,Number(value||0)*100/total))+"%";
        bar.append(fill);row.append(bar,el("b","",value));statusWrap.append(row);
      });
      body.append(statusWrap);
    }
    if (["device_detail","relationship_graph","investigation_report"].includes(spec.component)) {
      // These components rendered their own structured body above.
    } else if (spec.component === "activity_timeline") {
      const timeline=el("div","ninja-genui-timeline");
      records.forEach(record=>{
        const item=el("div","ninja-genui-timelineitem");
        const heading=record.activityType||record.type||record.subject||record.message||record.name||"Activity";
        const time=record.activityTime||record.timestamp||record.createdAt||record.date||"";
        const detail=record.message||record.description||record.summary||"";
        item.append(el("b","",heading));
        if(time)item.append(el("span","",time));
        if(detail && detail!==heading)item.append(el("span","",detail));
        timeline.append(item);
      });
      body.append(timeline);
    } else if (columns.length) {
      body.append(dataTable(columns, records));
    } else {
      body.append(el("p","ninja-genui-desc","The verified response contained no displayable columns."));
    }
    const sourceText = Array.isArray(spec.sources) ? spec.sources.join(", ") : "";
    wrap.append(head,body,el("div","ninja-genui-foot",
      (spec.component.replaceAll("_"," ")+" · "+records.length+" record(s) · "+(sourceText||"verified NinjaOne read result"))));
    parent.append(wrap);
  }
  // Searchable table that starts with 10 rows.
  function dataTable(columns, records) {
    const nameKey = columns.find(k => k === "name" || k === "systemName");
    const used = columns.filter(k => records.some(r => r[k] !== undefined && r[k] !== null && r[k] !== ""));
    const keys = nameKey ? [nameKey, ...used.filter(k => k !== nameKey)] : used;
    const label = k => k.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/^./, c => c.toUpperCase());
    const show = (k, v) => {
      if (v === undefined || v === null || v === "") return "—";
      if (typeof v === "boolean") return v ? "Yes" : "No";
      if (typeof v === "number" && v > 1e9 && v < 1e11 && /(On|Time|At|Date)$/.test(k)) return new Date(v * 1000).toLocaleDateString();
      return v;
    };
    const box = el("div"), search = el("input"), count = el("span", "ninja-genui-desc");
    const tableWrap = el("div", "ninja-genui-tablewrap"), table = el("table"), thead = el("thead"), tr = el("tr"), tbody = el("tbody");
    const pager = el("div"), prev = el("button", "", "‹ Previous"), next = el("button", "", "Next ›"), pageText = el("span", "ninja-genui-desc");
    search.type = "search"; search.placeholder = "Filter…"; search.setAttribute("aria-label", "Filter results");
    search.style.cssText = "width:100%;max-width:260px;margin:8px 10px 8px 0;padding:5px 9px";
    pager.style.cssText = "display:flex;align-items:center;gap:10px;margin-top:8px";
    [prev, next].forEach(b => { b.type = "button"; b.style.cssText = "padding:4px 12px"; });
    pager.append(prev, pageText, next);
    keys.forEach(k => { const th = el("th", "", label(k)); th.style.overflowWrap = "normal"; tr.append(th); });
    thead.append(tr); table.append(thead, tbody); tableWrap.append(table);
    table.style.cssText = "word-break:normal;overflow-wrap:normal";
    let page = 0;
    const draw = () => {
      const q = search.value.trim().toLowerCase();
      const hits = records.filter(r => !q || keys.some(k => String(show(k, r[k])).toLowerCase().includes(q)));
      const pages = Math.max(1, Math.ceil(hits.length / 10));
      page = Math.max(0, Math.min(page, pages - 1));
      const visible = hits.slice(page * 10, page * 10 + 10);
      tbody.replaceChildren(...visible.map(r => {
        const row = el("tr");
        keys.forEach(k => { const td = el("td", "", show(k, r[k])); td.style.cssText = "word-break:normal;overflow-wrap:normal"; row.append(td); });
        return row;
      }));
      count.textContent = hits.length + (hits.length === 1 ? " match" : " matches");
      pageText.textContent = "Page " + (page + 1) + " of " + pages;
      prev.disabled = page === 0; next.disabled = page >= pages - 1;
      prev.style.opacity = prev.disabled ? ".45" : "1"; next.style.opacity = next.disabled ? ".45" : "1";
      pager.hidden = pages === 1;
      if (pages === 1) pager.style.display = "none"; else pager.style.display = "flex";
    };
    search.oninput = () => { page = 0; draw(); };
    prev.onclick = () => { page--; draw(); };
    next.onclick = () => { page++; draw(); };
    draw();
    box.append(search, count, tableWrap, pager);
    return box;
  }
  function operationField(label, value) {
    const row = el("div", "ninja-operation-field");
    row.append(el("span", "", label), el("span", "", Array.isArray(value) ? value.join(", ") : value));
    return row;
  }
  function metricCard(label,value) {
    const card=el("div","ninja-genui-metric");
    card.append(el("b","",value),el("span","",label));
    return card;
  }
  function renderSubagent(parent, event) {
    style();
    let wrap=parent.querySelector(".ninja-subagents");
    if(!wrap){wrap=el("section","ninja-subagents");wrap.append(el("div","ninja-team-head","Delegated specialist tasks"));parent.append(wrap);}
    const id=event.subagentRunId || event.subagent_run_id;
    if(id && event.type==="SUBAGENT_STARTED" && event.name)subagentNames.set(id,event.name);
    const displayName=event.name || subagentNames.get(id) || "Specialist";
    const row=el("div","ninja-subagent-row");
    row.dataset.subagentId=id || "";
    const detail = event.result || event.message || event.description || "Independent read-only task";
    const left = el("div");
    left.append(el("b","","↳ "+displayName),el("div","ninja-genui-desc",detail));
    row.append(left);
    row.append(el("span","ninja-genui-tag",event.type==="SUBAGENT_FINISHED"?"Completed":event.type==="SUBAGENT_ERROR"?"Failed":"Running"));
    if(id){const old=wrap.querySelector('[data-subagent-id="'+CSS.escape(id)+'"]');if(old)old.replaceWith(row);else wrap.append(row);}else wrap.append(row);
  }

  function renderPerformance(parent, metric) {
    style();
    performanceEvents.push(metric || {});
    let card=parent.querySelector(".ninja-performance");
    if(!card){
      card=el("section","ninja-genui ninja-performance");
      const head=el("div","ninja-genui-head");
      head.append(el("span","ninja-performance-title","Execution performance"),el("span","ninja-performance-total","—"));
      card.append(head,el("div","ninja-performance-body"));
      parent.append(card);
    }
    const totals={llmMs:0,apiMs:0,runMs:0,llmCalls:0,apiCalls:0,promptTokens:0,completionTokens:0,totalTokens:0,hasUsage:false};
    performanceEvents.forEach(item=>{
      const stage=String(item.stage||"");
      const ms=Number(item.elapsed_ms||0);
      if(stage==="llm_inference"||stage==="llm_agent"){totals.llmMs+=ms;if(stage==="llm_inference")totals.llmCalls+=1;}
      if(stage==="ninjaone_tool"||stage==="mcp_openapi_read"){totals.apiMs+=ms;totals.apiCalls+=1;}
      if(stage==="run_total")totals.runMs=ms;
      if(stage==="llm_usage"&&Number.isFinite(Number(item.total_tokens))){
        totals.hasUsage=true;
        totals.promptTokens+=Number(item.prompt_tokens||0);
        totals.completionTokens+=Number(item.completion_tokens||0);
        totals.totalTokens+=Number(item.total_tokens||0);
      }
    });
    const duration=totals.runMs>0?(totals.runMs>=1000?(totals.runMs/1000).toFixed(1)+" s":Math.round(totals.runMs)+" ms"):"—";
    card.querySelector(".ninja-performance-total").textContent=duration;
    const body=card.querySelector(".ninja-performance-body");
    body.replaceChildren();
    const summary=el("div","ninja-performance-summary");
    summary.append(
      performanceStat(duration,"Total time"),
      performanceStat(totals.apiCalls,"API calls"),
      performanceStat(totals.llmCalls,"LLM calls")
    );
    const more=el("details","ninja-performance-more");
    more.append(el("summary","","Detailed metrics"));
    const grid=el("div","ninja-performance-grid");
    grid.append(
      metricCard("LLM time",Math.round(totals.llmMs)+" ms"),
      metricCard("API time",Math.round(totals.apiMs)+" ms"),
      metricCard("API operations",totals.apiCalls),
      metricCard("LLM calls",totals.llmCalls)
    );
    if(totals.hasUsage){
      grid.append(
        metricCard("Prompt tokens",totals.promptTokens),
        metricCard("Completion tokens",totals.completionTokens),
        metricCard("Total tokens",totals.totalTokens)
      );
    }else{
      grid.append(metricCard("Token usage","Not reported"));
    }
    more.append(grid);
    body.append(summary,more);
  }
  function performanceStat(value,label){
    const item=el("div","ninja-performance-stat");
    item.append(el("b","",value),el("span","",label));
    return item;
  }
  function reset(){subagentNames.clear();performanceEvents.length=0;}
  window.NinjaAgUi = {renderTeam,renderComponent,renderSubagent,renderTask,renderPerformance,reset};
})();

// The catalog module's part of the page (notesearch/modules/catalog): the Catalog page, with
//   #/catalog                         the projects and the latest changes, or search results (q, kind, project, filters)
//   #/catalog?id=<node>&project=<p>   one node: what it is, its owners, its attributes and its relationships
//   #/catalog?id=<node>&v=impact      impact analysis: what depends on it, downstream, by project, with paths
//   #/catalog?v=changes               what changed, crawl by crawl
// plus catalog sources in Ask answers and catalog nodes in the quick search. Loaded after app.js, whose helpers
// (h, api, go, mount, ...) it uses; it adds itself through Hub.
(() => {
  // app.js's h(), but children may be nested lists to any depth (h() flattens one level); put() fills an element so
  const kids = xs => xs.flat(Infinity).filter(x => x !== null && x !== undefined && x !== false);
  const h0 = window.h, h = (tag, attrs, ...c) => h0(tag, attrs, kids(c));
  const put = (el, ...c) => el.replaceChildren(...kids(c));
  document.head.append(h("style", null, `
    .cat-tabs { display: flex; gap: 6px; margin: 4px 0 12px; flex-wrap: wrap; }
    .cat-kind { text-transform: lowercase; }
    .cat-attrs { display: grid; grid-template-columns: max-content 1fr; gap: 4px 14px; margin: 8px 0 14px; font-size: 13px; }
    .cat-attrs dt { color: var(--muted); }
    .cat-attrs dd { margin: 0; overflow-wrap: anywhere; }
    .cat-edges { margin: 4px 0 14px; padding: 0; list-style: none; }
    .cat-edges li { padding: 5px 0; border-bottom: 1px solid var(--line, rgba(127,127,127,.15)); font-size: 13px; }
    .cat-edges .meta { margin-top: 2px; }
    .cat-path { margin: 4px 0 0 0; font-size: 12px; color: var(--muted); }
    .cat-path span + span::before { content: " → "; }
    .cat-project { margin-top: 16px; }
    .cat-sure-Inference { color: var(--warn); }
    .cat-sure-Observed { color: var(--accent); }
    .cat-kinds { display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 12.5px; color: var(--muted); }
    .cat-change-body { white-space: pre-wrap; font-size: 12.5px; margin: 6px 0 0; }
  `));

  // attribute filters: [parameter, what it is, shown when true, shown when false]
  const FILTERS = [["pii", "Personal data", "has personal data", "no personal data"],
                   ["documented", "Documented", "documented", "undocumented"],
                   ["stale", "Stale", "stale", "not stale"],
                   ["observed", "Telemetry", "seen in telemetry", "not seen in telemetry"]];
  const day = iso => fmtDate((iso || "").slice(0, 10));
  const SHOWN_KINDS = ["service", "endpoint", "table", "field", "event", "topic", "queue", "consumer", "entry", "cosmos",
                       "setting", "label", "dependency", "datastore", "azure", "change"];
  const plural = (n, word) => `${num(n)} ${word}${n === 1 ? "" : "s"}`;
  const link = (id, label, project, extra = {}) => h("a", { href: `#/catalog?${new URLSearchParams({ id, ...(project ? { project } : {}), ...extra })}` }, label);
  const sure = c => c && c !== "Exact" ? h("span", { class: `badge cat-sure-${c}`, title: c === "Inference" ? "Derived from names or patterns, not declared: check before relying on it" : "Seen only in telemetry, not in the code" }, c.toLowerCase()) : null;
  const orgBadge = (name, many) => many && name ? h("span", { class: "badge" }, name) : null;

  function tabs(active) {
    const t = (v, label, href) => h("a", { class: "chip" + (active === v ? " active" : ""), href }, label);
    return h("div", { class: "cat-tabs" }, t("", "Projects and search", "#/catalog"), t("changes", "Changes", "#/catalog?v=changes"));
  }

  function emptyCatalog(out, err) {
    if (err && err.status === 503) {
      put(out, h("div", { class: "empty" }, "No catalog has been uploaded yet. After the catalog crawler runs on your work computer, the collector sends its output: ",
        h("code", null, "py -m notesearch.collect catalog --hub … --token-file … --config crawl-config.json --org …"), "."));
      return true;
    }
    return false;
  }

  // ------------------------------------------------------------ projects and search
  async function viewSearch(params) {
    const q = params.get("q") || "", kind = params.get("kind") || "", project = params.get("project") || "";
    const flags = Object.fromEntries(FILTERS.map(([k]) => [k, params.get(k) || ""]));
    const input = h("input", { type: "search", name: "q", value: q, autocomplete: "off", "aria-label": "Search the catalog",
      placeholder: "Names, ids or words, e.g. orders-events, CustomerEmail, \"written by\"" });
    const kindSel = h("select", { name: "kind" }, h("option", { value: "" }, "Any kind"),
      SHOWN_KINDS.map(k => h("option", { value: k, selected: k === kind }, k)));
    const projInput = h("input", { name: "project", value: project, placeholder: "e.g. orders", size: 14 });
    const form = h("form", { onsubmit: e => { e.preventDefault(); submit(); } },
      h("div", { class: "searchbar" }, input, h("button", { class: "btn primary", type: "submit" }, "Search")),
      h("div", { class: "filters" }, h("label", null, "Kind", kindSel), h("label", null, "Project", projInput),
        FILTERS.map(([k, label, yes, no]) => {
          const sel = h("select", { name: k }, h("option", { value: "" }, "Any"),
            h("option", { value: "true", selected: flags[k] === "true" }, yes),
            h("option", { value: "false", selected: flags[k] === "false" }, no));
          sel.addEventListener("change", submit);
          return h("label", null, label, sel);
        })));
    kindSel.addEventListener("change", submit);
    function submit() {
      const p = Object.fromEntries([...new FormData(form)].filter(([, v]) => v));
      go("catalog", p);
    }
    const out = h("div");
    mount(h("div", { class: "list-inner" }, tabs(""), form, out));
    const filtering = q || kind || project || Object.values(flags).some(Boolean);
    if (!filtering) { input.focus(); return landing(out); }
    loading(out, "Searching the catalog…");
    try {
      const r = await api("/catalog/search", { q, kind, project, limit: 50, facets: 1, ...flags });
      const many = new Set(r.results.map(x => x.org_name)).size > 1;
      const facets = searchFacets(r.facets, Object.fromEntries(params));
      if (!r.results.length) return put(out, facets || "", h("div", { class: "empty" }, "Nothing matched. Try fewer words, an id, or a kind or project on its own."));
      put(out, h("div", { class: "summary-line" }, `${plural(r.total, "match")}${r.total > r.results.length ? `, the first ${r.results.length}` : ""}`),
        facets || "",
        h("ul", { class: "results" }, r.results.map(x => h("li", { class: "card" },
          h("div", { class: "card-title" }, x.kind === "change" ? h("span", null, x.name) : link(x.id, x.name, x.project)),
          h("div", { class: "meta" }, h("span", { class: "badge meaning cat-kind" }, x.kind), x.project ? h("span", null, x.project) : h("span", null, "shared"),
            orgBadge(x.org_name, many), x.date ? h("span", null, day(x.date)) : null,
            x.kind !== "change" ? h("span", { class: "heading" }, x.id) : null,
            x.url ? h("a", { href: x.url, target: "_blank", rel: "noopener noreferrer" }, "Source ↗") : null),
          x.summary ? h("div", { class: "snippet" }, x.summary) : null))));
    } catch (err) { if (!emptyCatalog(out, err)) failed(out, err); }
  }

  function searchFacets(facets, p) {
    if (!facets || (!facets.kind.length && !facets.project.length)) return null;
    const go2 = changes => go("catalog", Object.fromEntries(Object.entries({ ...p, ...changes }).filter(([, v]) => v)));
    const group = (label, vals, key) => vals.length ? h("div", { class: "facet-group" }, h("span", { class: "facet-label" }, label),
      vals.slice(0, 12).map(([v, n]) => h("button", { type: "button", class: "chip" + (p[key] === v ? " active" : ""),
        title: p[key] === v ? "All again" : `Only ${v}`, onclick: () => go2({ [key]: p[key] === v ? "" : v }) },
        `${v} `, h("span", { class: "count" }, num(n))))) : null;
    return h("div", { class: "facets" }, group("Kind", facets.kind, "kind"), group("Project", facets.project, "project"));
  }

  async function landing(out) {
    loading(out, "Loading the catalog…");
    try {
      const [r, ch] = await Promise.all([api("/catalog/projects"), api("/catalog/changes", { limit: 5 }).catch(() => ({ changes: [] }))]);
      if (!r.projects.length) return emptyCatalog(out, { status: 503 });
      const many = new Set(r.projects.map(p => p.org_name)).size > 1;
      const kindsLine = kinds => h("div", { class: "cat-kinds" }, SHOWN_KINDS.filter(k => kinds[k] && k !== "change")
        .map(k => h("span", null, `${num(kinds[k])} ${k}`)));
      put(out, 
        h("div", { class: "panel-title" }, plural(r.projects.length, "project")),
        h("ul", { class: "results" }, r.projects.map(p => h("li", { class: "card" },
          h("div", { class: "card-title" }, link(p.service, p.name, p.name), " ", orgBadge(p.org_name, many),
            p.errors ? h("span", { class: "badge warn", title: "The crawler reported errors for this project" }, plural(p.errors, "error")) : null),
          h("div", { class: "meta" }, p.branch ? h("span", null, `branch ${p.branch}`) : null, p.commit ? h("span", { class: "heading" }, p.commit) : null,
            p.crawled_at ? h("span", null, `crawled ${day(p.crawled_at)}`) : p.commit_date ? h("span", null, `commit of ${day(p.commit_date)}`) : null,
            h("a", { href: `#/catalog?${new URLSearchParams({ id: p.service, project: p.name, v: "impact" })}` }, "Impact"),
            h("a", { href: `#/catalog?${new URLSearchParams({ project: p.name, kind: "endpoint" })}` }, "Endpoints"),
            h("a", { href: `#/catalog?${new URLSearchParams({ project: p.name, kind: "table" })}` }, "Tables")),
          kindsLine(p.kinds)))),
        Object.keys(r.shared).length ? h("div", { class: "card" }, h("div", { class: "card-title" }, "Shared topics and queues"), kindsLine(r.shared),
          h("div", { class: "meta" }, h("a", { href: "#/catalog?kind=topic" }, "Topics"), h("a", { href: "#/catalog?kind=queue" }, "Queues"))) : null,
        ch.changes.length ? h("div", { class: "panel-title" }, "Latest changes") : null,
        ch.changes.length ? changeList(ch.changes, false) : null);
    } catch (err) { if (!emptyCatalog(out, err)) failed(out, err); }
  }

  // ------------------------------------------------------------ one node
  function attrValue(v) {
    if (v === true) return "yes";
    if (v === false) return "no";
    if (Array.isArray(v)) {
      if (v.length && typeof v[0] === "object") return h("div", null, v.slice(0, 60).map(x => h("div", null,
        Object.entries(x).filter(([k, y]) => y !== null && y !== "" && y !== false && !(k === "rules" && x.filter)).map(([k, y]) => k === "name" ? String(y) : `${k}: ${y === true ? "yes" : typeof y === "object" ? JSON.stringify(y) : y}`).join(" · "))),
        v.length > 60 ? h("div", { class: "small" }, `… and ${v.length - 60} more`) : null);
      return v.join(", ");
    }
    if (v && typeof v === "object") return Object.entries(v).map(([k, y]) => `${k}: ${typeof y === "object" ? JSON.stringify(y) : y}`).join(" · ");
    return String(v);
  }

  async function viewNode(params) {
    const id = params.get("id"), project = params.get("project") || "";
    const out = h("div");
    mount(h("div", { class: "list-inner" }, tabs("node"), out));
    loading(out);
    try {
      const n = await api("/catalog/node", { id, project });
      const attrs = Object.entries(n.attrs || {}).filter(([k]) => k !== "labelGaps");  // the summary says it in words
      const groups = Object.entries(n.edges);
      const codeLink = n.source_file && moduleViews.code
        ? h("a", { href: `#/code?${new URLSearchParams({ q: n.source_file.split("/").pop(), path: n.source_file })}`, title: "Look for this file in the Code page" }, "In Code") : null;
      put(out, 
        h("header", { class: "note-head" }, h("h1", null, n.name),
          h("div", { class: "note-meta" }, h("span", { class: "badge meaning cat-kind" }, n.kind),
            n.project ? link(`service:${n.project}`, n.project, n.project) : h("span", null, "shared"),
            n.org_name ? h("span", null, n.org_name) : null, h("span", { class: "heading" }, n.id))),
        h("div", { class: "meta" },
          h("a", { class: "btn small primary", href: `#/catalog?${new URLSearchParams({ id: n.id, ...(n.project ? { project: n.project } : {}), v: "impact" })}` }, "What depends on this?"),
          n.url ? h("a", { class: "btn small", href: n.url, target: "_blank", rel: "noopener noreferrer" }, "Source ↗") : null, codeLink),
        n.summary ? h("p", null, n.summary) : null,
        n.description && n.description !== n.summary ? h("p", { class: "small" }, n.description) : null,
        h("dl", { class: "cat-attrs" },
          n.owners ? [h("dt", null, "Owners"), h("dd", null, n.owners)] : null,
          n.source_file ? [h("dt", null, "Source"), h("dd", null, `${n.source_file}${n.source_line ? ":" + n.source_line : ""}`)] : null,
          n.also_in.length ? [h("dt", null, "Also in"), h("dd", null, n.also_in.map((p, i) => [i ? ", " : "", link(n.id, p, p)]))] : null,
          attrs.map(([k, v]) => [h("dt", null, k.replace(/_/g, " ")), h("dd", null, attrValue(v))])),
        groups.length ? null : h("div", { class: "empty" }, "No relationships."),
        groups.map(([label, edges]) => [
          h("div", { class: "panel-title" }, `${label} `, h("span", { class: "small" }, n.edge_counts[label] > edges.length ? `(${edges.length} of ${n.edge_counts[label]})` : `(${edges.length})`)),
          h("ul", { class: "cat-edges" }, edges.map(e => h("li", null, link(e.node, e.name || e.node, e.project), " ", sure(e.resolution),
            h("div", { class: "meta" }, e.project && e.project !== n.project ? h("span", null, e.project) : null,
              e.how ? h("span", null, e.how) : null, e.environment ? h("span", null, e.environment) : null,
              ["consumer", "subscription", "operation", "purpose", "reason", "setting", "mechanism", "messageType"].filter(k => e[k]).map(k => h("span", null, `${k}: ${e[k]}`))))))]));
    } catch (err) { if (!emptyCatalog(out, err)) failed(out, err); }
  }

  // ------------------------------------------------------------ impact
  async function viewImpact(params) {
    const id = params.get("id"), project = params.get("project") || "";
    const inferred = params.get("inferred") !== "0", observed = params.get("observed") !== "0", depth = params.get("depth") || "";
    const set = changes => go("catalog", Object.fromEntries(Object.entries({ ...Object.fromEntries(params), ...changes }).filter(([, v]) => v !== "")));
    const out = h("div");
    const controls = h("div", { class: "filters" });
    mount(h("div", { class: "list-inner" }, tabs("impact"), controls, out));
    loading(out, "Following what depends on it…");
    try {
      const r = await api("/catalog/impact", { id, depth, inferred: inferred ? "" : "0", observed: observed ? "" : "0" });
      const depthSel = h("select", { onchange: e => set({ depth: e.target.value }) },
        Array.from({ length: r.max_depth }, (_, i) => h("option", { value: i + 1, selected: i + 1 === r.depth }, `${i + 1} hop${i ? "s" : ""}`)));
      controls.replaceChildren(
        h("label", null, "Follow up to", depthSel),
        h("label", { class: "check", title: "Relationships derived from names or patterns rather than declared" },
          h("input", { type: "checkbox", checked: inferred, onchange: e => set({ inferred: e.target.checked ? "" : "0" }) }), " Inferred"),
        h("label", { class: "check", title: "Relationships seen only in telemetry" },
          h("input", { type: "checkbox", checked: observed, onchange: e => set({ observed: e.target.checked ? "" : "0" }) }), " Observed"));
      const s = r.start;
      const head = h("header", { class: "note-head" }, h("h1", null, "What depends on ", link(s.id, s.name, s.project || project)),
        h("div", { class: "note-meta" }, h("span", { class: "badge meaning cat-kind" }, s.kind), s.project ? h("span", null, s.project) : null,
          h("span", null, `${plural(r.total, "affected node")} in ${plural(Object.keys(r.projects).length, "project")}`),
          r.capped ? h("span", { class: "badge warn", title: "Raise the limits in Settings › System" }, `stopped at ${num(r.max_nodes)} nodes`) : null));
      if (!r.total) return put(out, head, h("div", { class: "empty" }, "Nothing depends on it within these hops."));
      const names = {};
      for (const hits of Object.values(r.projects)) for (const x of hits) names[x.node] = x.name;
      names[s.id] = s.name;
      const projects = Object.entries(r.projects).sort(([a, x], [b, y]) => (a === s.project ? -1 : b === s.project ? 1 : y.length - x.length));
      put(out, head, projects.map(([p, hits]) => h("div", { class: "cat-project" },
        h("div", { class: "panel-title" }, p, " ", h("span", { class: "small" }, `(${hits.length})`)),
        hits[0]?.owners ? h("div", { class: "small" }, hits[0].owners) : null,
        h("ul", { class: "cat-edges" }, hits.sort((a, b) => a.depth - b.depth).map(x => h("li", null,
          x.kind === "external" ? h("span", null, x.name) : link(x.node, x.name, p.startsWith("(") ? "" : p), " ", sure(x.certainty),
          h("div", { class: "meta" }, h("span", { class: "badge cat-kind" }, x.kind), h("span", null, x.relation), h("span", null, `${x.depth} hop${x.depth === 1 ? "" : "s"}`),
            x.owners && x.owners !== hits[0].owners ? h("span", null, x.owners) : null,
            x.url ? h("a", { href: x.url, target: "_blank", rel: "noopener noreferrer" }, "Source ↗") : null),
          x.path.length > 1 ? h("div", { class: "cat-path", title: "How it is reached" },
            h("span", null, names[x.path[0].from] || x.path[0].from), x.path.map(hop => h("span", { title: `${hop.type}: ${hop.how}` }, `${names[hop.to] || hop.to}${hop.resolution !== "Exact" ? ` (${hop.resolution.toLowerCase()})` : ""}`))) : null))))));
    } catch (err) { if (!emptyCatalog(out, err)) failed(out, err); }
  }

  // ------------------------------------------------------------ changes
  function changeList(changes, open) {
    return h("ul", { class: "results" }, changes.map(c => {
      const body = c.body ? h("pre", { class: "cat-change-body", hidden: !open }, c.body) : null;
      return h("li", { class: "card", onclick: body ? () => { body.hidden = !body.hidden; } : null },
        h("div", { class: "card-title" }, link(`service:${c.project}`, c.project, c.project), h("span", { class: "heading" }, ` · ${day(c.date)}`)),
        h("div", { class: "meta" }, c.from_commit ? h("span", { class: "heading" }, `${c.from_commit.slice(0, 8)} → ${c.to_commit.slice(0, 8)}`) : null),
        h("div", { class: "snippet" }, c.summary), body);
    }));
  }

  async function viewChanges(params) {
    const project = params.get("project") || "", since = params.get("since") || "";
    const form = h("form", { class: "filters", onsubmit: e => { e.preventDefault(); go("catalog", { v: "changes", ...Object.fromEntries([...new FormData(form)].filter(([, v]) => v)) }); } },
      h("label", null, "Project", h("input", { name: "project", value: project, size: 14 })),
      h("label", null, "Since", h("input", { type: "date", name: "since", value: since })),
      h("button", { class: "btn small", type: "submit" }, "Show"));
    const out = h("div");
    mount(h("div", { class: "list-inner" }, tabs("changes"), form, out));
    loading(out);
    try {
      const r = await api("/catalog/changes", { project, since, limit: 100 });
      put(out, r.changes.length ? changeList(r.changes, false) : h("div", { class: "empty" }, "No changes in that range."));
    } catch (err) { if (!emptyCatalog(out, err)) failed(out, err); }
  }

  Hub.view("catalog", params => {
    const v = params.get("v") || "";
    if (v === "changes") return viewChanges(params);
    if (params.get("id")) return v === "impact" ? viewImpact(params) : viewNode(params);
    return viewSearch(params);
  });
  // a catalog node cited by Ask
  Hub.opener("catalog", (src, label) => src.catalog_id
    ? h("a", { href: `#/catalog?${new URLSearchParams({ id: src.catalog_id, ...(src.project ? { project: src.project } : {}) })}` }, label)
    : h("span", null, label));
  // the quick search: a few matching nodes
  Hub.quickSearch(async q => {
    const r = await api("/catalog/search", { q, limit: 4 });
    return { label: "Catalog", items: r.results.filter(x => x.kind !== "change").map(x => {
      const href = `#/catalog?${new URLSearchParams({ id: x.id, ...(x.project ? { project: x.project } : {}) })}`;
      return { target: { href, open: () => { location.hash = href; } }, title: x.name, detail: `${x.kind} · ${x.project || "shared"}` };
    }) };
  });
})();

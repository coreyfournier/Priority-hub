// The code module's part of the page (notesearch/modules/code): the Code page (search over indexed code), a code file
// in the reading pane, code files opened from Ask answers, and code in the quick search. Loaded after app.js, whose
// helpers (h, api, go, mount, ...) it uses; it adds itself through Hub.
(() => {
  let repoCache = null;

  async function viewCode(params) {
    const q = params.get("q") || "", repo = params.get("repo") || "", path = params.get("path") || "", language = params.get("lang") || "";
    const wholeWords = params.get("words") === "1";
    if (!repoCache) repoCache = await api("/repos").then(r => r.repos).catch(() => []);
    // in more than one organization: each repository and file says whose
    // a repository in two of your organizations is named with its organization (its ref), as search names it
    const ident = r => repoCache.filter(x => x.key === r.key).length > 1 ? r.ref : r.key;
    const orgBadge = name => new Set(repoCache.map(r => r.org)).size > 1 && name ? h("span", { class: "badge" }, name) : null;
    const input = h("input", { type: "search", name: "q", value: q, placeholder: "Identifiers or text, e.g. TransferService FailOpen", autocomplete: "off", "aria-label": "Search code",
      title: "Every word must be in the file. OR (in capitals) for alternatives, parentheses to group: (TransferService OR PaymentService) FailOpen" });
    const groups = {};
    for (const r of repoCache) (groups[r.project || "Other repositories"] ||= []).push(r);
    const repoSel = h("select", { name: "repo" }, h("option", { value: "" }, "All repositories"),
      Object.entries(groups).sort(([a], [b]) => a.localeCompare(b)).map(([g, rs]) => h("optgroup", { label: g },
        rs.map(r => h("option", { value: ident(r), selected: ident(r) === repo }, `${r.label}${r.status !== "active" ? ` (${r.status})` : ""} · ${r.full_name}${ident(r) === r.ref ? ` · ${r.org_name}` : ""}`)))));
    const form = h("form", { onsubmit: e => { e.preventDefault(); go("code", Object.fromEntries(new FormData(form))); } },
      h("div", { class: "searchbar" }, input, h("button", { class: "btn primary", type: "submit" }, "Search code")),
      h("div", { class: "filters" },
        h("label", null, "Repository", repoSel),
        h("label", null, "Path contains", h("input", { name: "path", value: path, placeholder: "e.g. src/Payments or .sql" })),
        h("label", null, "Language", h("input", { name: "lang", value: language, placeholder: "e.g. C#", size: 10 })),
        h("label", { class: "check", title: "Only files where each term is a whole word of a name: SSN in EmployeeSsn or ssn_last4, not in className" },
          h("input", { type: "checkbox", name: "words", value: "1", checked: wholeWords, onchange: () => q && form.requestSubmit() }), " Whole words")));
    repoSel.addEventListener("change", () => q && form.requestSubmit());
    const out = h("div");
    mount(h("div", { class: "list-inner" }, form, out));
    if (!repoCache.length) {
      out.replaceChildren(h("div", { class: "empty" }, "No repositories are searchable yet. Choose them in Admin › Repositories."));
      return;
    }
    if (!q) {
      input.focus();
      out.replaceChildren(h("div", { class: "panel-title" }, "Searchable repositories"),
        h("ul", { class: "results" }, repoCache.map(r => h("li", { class: "card", onclick: () => { repoSel.value = ident(r); input.focus(); } },
          h("div", { class: "card-title" }, r.label, h("span", { class: "heading" }, ` · ${r.full_name}`), " ", orgBadge(r.org_name)),
          h("div", { class: "meta" }, r.project ? h("span", null, `${r.project} ${r.version}`.trim()) : null,
            r.status !== "active" ? h("span", { class: "badge warn" }, r.status) : null,
            h("span", null, `branch ${r.branch || r.default_branch}`), h("span", null, r.files ? `${num(r.files)} files` : "not indexed yet"),
            r.aliases.length ? h("span", null, "aka " + r.aliases.join(", ")) : null),
          r.description || r.source_description ? h("div", { class: "snippet" }, r.description || r.source_description) : null))));
      return;
    }
    loading(out, "Searching code…");
    try {
      const r = await api("/code/search", { q, repo, path, language, limit: 30, facets: 1, words: wholeWords ? 1 : "" });
      const facets = codeFacets(r.facets, { q, repo, path, lang: language, words: wholeWords ? "1" : "" });
      if (!r.results.length) return out.replaceChildren(facets || "", h("div", { class: "empty" }, "No files matched. Each term must appear in the file (3+ characters)."));
      const words = q.toLowerCase().match(/"[^"]+"|\S+/g).map(w => w.replace(/"/g, "")).filter(w => w.length > 1);
      out.replaceChildren(h("div", { class: "summary-line" }, `${r.total} file${r.total === 1 ? "" : "s"}, best first`),
        facets || "",
        h("ul", { class: "results" }, r.results.map(f => h("li", { class: "card code-card" },
          h("div", { class: "card-title" }, h("a", { href: "#", onclick: e => { e.preventDefault(); showCodeFile(f.repo, f.path, f.snippets[0]?.line, words); } }, f.path)),
          h("div", { class: "meta" }, h("span", { class: "badge meaning" }, f.repo_label), orgBadge(f.org_name),
            f.project ? h("span", null, `${f.project} ${f.version}`.trim()) : null,
            f.status !== "active" ? h("span", { class: "badge warn" }, f.status) : null,
            f.language ? h("span", null, f.language) : null,
            f.matches || !f.in_path?.length ? h("span", null, `${f.matches} matching lines`) : null,
            f.in_path?.length ? h("span", { class: "badge", title: "Found in the file's path, not its text: the start of the file is shown" },
              `in the path: ${f.in_path.join(", ")}`) : null,
            f.match === "partial" ? h("span", { class: "badge", title: "The term is only inside another word here (like SSN in className). Tick Whole words to leave these out." }, "partial") : null,
            f.url ? h("a", { href: f.url, target: "_blank", rel: "noopener noreferrer" }, "Open ↗") : null),
          f.snippets.map(sn => codeBlock(sn.text, sn.line, words))))));
    } catch (err) { failed(out, err); }
  }

  // Matching files per repository and language: each narrows the search to it; the chosen one, clicked again, clears it
  function codeFacets(facets, p) {
    if (!facets || (!facets.repo.length && !facets.language.length)) return null;
    const go2 = changes => go("code", Object.fromEntries(Object.entries({ ...p, ...changes }).filter(([, v]) => v)));
    const plus = facets.capped ? "+" : "";
    const group = (label, vals, key) => vals.length ? h("div", { class: "facet-group" }, h("span", { class: "facet-label" }, label),
      vals.slice(0, 10).map(([v, show, n]) => h("button", { type: "button", class: "chip" + (p[key] === v ? " active" : ""),
        title: p[key] === v ? "All again" : `Only ${show}`, onclick: () => go2({ [key]: p[key] === v ? "" : v }) },
        `${show} `, h("span", { class: "count" }, `${n}${plus}`)))) : null;
    return h("div", { class: "facets" }, group("Repository", facets.repo, "repo"),
      group("Language", facets.language.map(([v, n]) => [v, v, n]), "lang"));
  }

  function codeBlock(text, firstLine, words, focusLine) {
    const re = words && words.length ? new RegExp(`(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi") : null;
    return h("pre", { class: "code" }, text.split("\n").map((line, i) => h("div", { class: "code-line" + (firstLine + i === focusLine ? " focus" : ""), "data-line": firstLine + i },
      h("span", { class: "ln" }, String(firstLine + i)),
      h("span", { class: "lc" }, re ? line.split(re).map((part, j) => (j % 2 ? h("mark", null, part) : part)) : line))));
  }

  async function showCodeFile(repo, path, line, words) {
    openPeek();
    notePane.hidden = false;
    layout.classList.add("reading");
    loading(notePane);
    try {
      const f = await api("/code/file", { repo, path });
      const block = codeBlock(f.text, 1, words, line);
      notePane.replaceChildren(
        h("div", { class: "note-tools" },
          h("button", { class: "btn small", onclick: closeNote }, "✕ Close"),
          f.url ? h("a", { class: "btn small", href: f.url, target: "_blank", rel: "noopener noreferrer" }, "Open in host ↗") : null),
        h("header", { class: "note-head" }, h("h1", null, f.path), h("div", { class: "note-meta" }, h("span", null, f.repo_label), h("span", null, f.language || ""), h("span", null, `${num(f.lines)} lines`))),
        block);
      const target = block.querySelector(`[data-line="${line}"]`);
      if (target) target.scrollIntoView({ block: "center" });
    } catch (err) { failed(notePane, err); }
  }


  Hub.view("code", viewCode);
  // a code file cited by Ask
  Hub.opener("code", (src, label) => h("a", { href: "#", onclick: e => { e.preventDefault(); showCodeFile(src.repo, src.path, null, []); } }, label));
  // the quick search: a few matching files, shown after the notes
  Hub.quickSearch(async q => {
    const r = await api("/code/search", { q, limit: 3 });
    return { label: "Code", items: r.results.map(f => ({
      target: { href: `#/code?${new URLSearchParams({ q, repo: f.repo, path: f.path })}`, open: () => showCodeFile(f.repo, f.path, f.snippets[0]?.line, terms(q)) },
      title: f.path.split("/").pop(), detail: `${f.repo_label} · ${f.path}` })) };
  });
})();

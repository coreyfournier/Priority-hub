"""HTML to text, as a reader sees the page: no stylesheets, scripts or head; browser whitespace; Note Station unchanged."""
from notesearch import textproc

ARTIFACT = """<!doctype html><html><head><title>Fraud Signal Run</title><meta charset="utf-8">
<style>:root{--bg:#fff} body { margin: 0 }</style></head>
<body>
  <nav><a href="#cases">Cases</a> <a href="#signals">Signals</a></nav>
  <header>
    <h1>Fraud Signal Run</h1>
    <p>Contains user IDs from
       production.   Treat it like a case file.</p>
  </header>
  <section><h2>How it works</h2>
    <ul><li>Transfer burst</li><li></li><li>Card churn</li></ul>
    <table><tr><th>Band</th><th>Count</th></tr><tr><td>High</td><td>12</td></tr></table>
    <pre>score = sum(w * s)
  for each signal</pre>
    <p>See <a href="https://example.com/runbook">the runbook</a>.</p>
  </section>
  <script>window.DATA = {"cases": [1, 2, 3]}; console.log("x")</script>
  <template><p>hidden template</p></template>
  <script type="application/json">{"cut off at the size limit": """

text = textproc.html_to_text(ARTIFACT)
print(text)
for gone in [":root", "margin: 0", "window.DATA", "console.log", "hidden template", "cut off", "<", "(#cases)"]:
    assert gone not in text, gone
for kept in ["Fraud Signal Run", "Contains user IDs from production. Treat it like a case file.", "How it works",
             "- Transfer burst", "- Card churn", "Band", "High", "score = sum(w * s)\n  for each signal",
             "the runbook (https://example.com/runbook)", "Cases Signals"]:
    assert kept in text, kept
assert "\n-\n" not in text and not any(l.startswith("  ") and not l.startswith("  for each") for l in text.splitlines()), text
assert text.count("Fraud Signal Run") == 1, "the head's title isn't repeated"

# Note Station's own HTML (a div per line, checkboxes, links) reads as before
NS = ('<div><b>Goals</b></div><div><input class="syno-notestation-editor-checkbox" type="checkbox">Write the notes</div>'
      '<div><input class="syno-notestation-editor-checkbox syno-notestation-editor-checkbox-checked" type="checkbox">Tag the build</div>'
      '<div>See <a href="https://example.com/spec">the spec</a></div><table><tr><td>Step</td><td>Owner</td></tr></table>')
ns = textproc.html_to_text(NS)
print("---\n" + ns)
assert ns.splitlines()[:3] == ["Goals", "[ ] Write the notes", "[x] Tag the build"], ns
assert "See the spec (https://example.com/spec)" in ns and "| Step | Owner" in ns, ns
assert textproc.HTML_TEXT_VERSION == "2"
print("ALL HTML TEXT CHECKS PASSED")

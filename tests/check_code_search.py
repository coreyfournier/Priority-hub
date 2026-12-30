"""Code search on its own index (repos/code_index.py): any 3+ character piece of text in a file or its path, every term
required, trigrams that only come together by chance left out, the path weighted above the content, the filters,
each person's code their own, the index kept in step as files arrive and go, rebuilt after a restart in the middle of
a sync, and code.db from before (with SQLite's full-text table) moved over."""
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), CODE_LOCAL_DIR=str(ROOT / "local"))

from notesearch.modules.code import search as codesearch  # noqa: E402
from notesearch.core import QueryError  # noqa: E402
from notesearch import access  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.modules.code.hub import open_store  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


def wait_ready(code):
    assert code.index_ready.wait(60), "the index was never ready"


def publish(code):
    snap = f"{time.time_ns()}"
    dest = ROOT / "pub" / "code" / "snapshots" / snap
    dest.mkdir(parents=True)
    code.publish(dest)
    (ROOT / "pub" / "code" / "CURRENT").write_text(snap)


ORG = {1: 1, 2: 2}  # each person's organization


def sync(code, key, files, user=1):
    s = code.begin(ORG[user], "github", key, "c1", user)
    code.add_files(s, files, user)
    return code.end(s, "", user)


def publish_access(db):
    (ROOT / "pub").mkdir(exist_ok=True)
    (ROOT / "pub" / access.ACCESS_FILE).write_text(json.dumps(access.access_document(db)))


db = HubDB(ROOT / "hub" / "hub.db")
priya = db.add_user("Priya Shah")["id"]
assert priya == 2
db.repo("orgs").create("Contoso")  # organization 2: Priya's
db.repo("orgs").set_member(2, 2, "admin")
publish_access(db)
repos = open_repositories(db)
code = open_store(ROOT / "hub" / "code.db", repos)
wait_ready(code)
for user in (1, 2):
    repos.discovered(ORG[user], "github", user, [{"key": "github:acme/app", "full_name": "acme/app", "name": "app"},
                               {"key": "github:acme/lib", "full_name": "acme/lib", "name": "lib"}])
    repos.update(ORG[user], ["github:acme/app", "github:acme/lib"], {"searchable": True, "index_code": True})
sync(code, "github:acme/app", [
    {"path": "src/users.py", "language": "Python", "content": "def getUserById(user_id):\n    return db.get(user_id)\n"},
    {"path": "src/other.py", "language": "Python", "content": "user = 1\nherby = 2  # all the trigrams are here, but apart\n"},
    {"path": "docs/notes.md", "language": "Markdown", "content": "Nothing to see.\n"},
])
sync(code, "github:acme/lib", [{"path": "lib/UserByIdCache.cs", "language": "C#", "content": "class Cache {}\n"}])
sync(code, "github:acme/app", [{"path": "secret.py", "content": "def getUserById(): other_persons_code()\n"}], user=2)
publish(code)

found = lambda q, **k: [(r["repo"], r["path"]) for r in codesearch.search(q, user=1, **k)["results"]]
got = found("UserBy")
ok(set(got) == {("github:acme/app", "src/users.py"), ("github:acme/lib", "lib/UserByIdCache.cs")},
   "a piece of an identifier, in content or path; trigrams only together by chance are left out", got)
ok(got[0] == ("github:acme/lib", "lib/UserByIdCache.cs"), "a match in the path ranks first", got)
ok(found("getuserbyid") == [("github:acme/app", "src/users.py")], "case doesn't matter")
ok(found("UserBy user_id") == [("github:acme/app", "src/users.py")], "every term is needed")
ok(found("UserBy", repo="lib") == [("github:acme/lib", "lib/UserByIdCache.cs")], "one repository")
ok(found("UserBy", language="python") == [("github:acme/app", "src/users.py")], "one language")
ok(found("UserBy", path="src/*.py") == [("github:acme/app", "src/users.py")], "a path pattern")
ok(found("other_persons_code") == [], "someone else's code is theirs")
r = codesearch.search("UserBy", user=1)["results"][0]
ok(r["matches"] >= 0 and r["snippets"] is not None, "results keep their snippets", r)
try:
    codesearch.search("db", user=1)
    ok(False, "terms under 3 characters alone are refused")
except QueryError:
    ok(True, "")
ok(codesearch.read_file("app", "src/users.py", user=1)["path"] == "src/users.py", "a file is still read whole")

# a later sync: a file gone and a file changed
sync(code, "github:acme/app", [
    {"path": "src/users.py", "language": "Python", "content": "def getAccountById(account_id):\n    pass\n"},
    {"path": "docs/notes.md", "language": "Markdown", "content": "Nothing to see.\n"},
])
publish(code)
ok(found("UserBy") == [("github:acme/lib", "lib/UserByIdCache.cs")], "changed and removed files leave the index")
ok(found("AccountBy") == [("github:acme/app", "src/users.py")], "changed files are found by their new text")

# a repository no longer searchable: its code goes, from the index too
repos.update(1, ["github:acme/lib"], {"searchable": False})
publish(code)
ok(found("UserBy") == [], "a repository taken out of search")

# a restart in the middle of a sync: the index no longer matches code.db, so it is rebuilt
s = code.begin(1, "github", "github:acme/app", "c2", 1)
code.add_files(s, [{"path": "src/new.py", "content": "def freshFunction(): pass\n"}], 1)
code.index.delete_repo(1, "github:acme/app")  # as if the index lost what it had been sent
code.conn.close()
code = open_store(ROOT / "hub" / "code.db", repos)
wait_ready(code)
ok(code.index.count() == code.conn.execute("SELECT count(*) FROM files").fetchone()[0], "rebuilt from code.db")
publish(code)
ok(found("freshFunction") == [("github:acme/app", "src/new.py")], "and searchable again")

# code.db from before organizations (and before the search index moved out): its SQLite full-text table and triggers
# go, the repository list moves to hub.db (each person's to their organization, settings kept), files go to the
# organization, the indexing state to code_state, and the index is built from the files
old = ROOT / "old" / "code.db"
old.parent.mkdir()
conn = sqlite3.connect(old)
conn.executescript("""
CREATE TABLE repos (user_id INTEGER NOT NULL, key TEXT NOT NULL, connector TEXT NOT NULL, host TEXT NOT NULL,
    full_name TEXT NOT NULL, name TEXT NOT NULL, web_url TEXT NOT NULL DEFAULT '', default_branch TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0, fork INTEGER NOT NULL DEFAULT 0, source_description TEXT NOT NULL DEFAULT '',
    pushed_at TEXT NOT NULL DEFAULT '', external TEXT NOT NULL DEFAULT '{}', first_seen REAL NOT NULL,
    last_seen REAL NOT NULL, searchable INTEGER NOT NULL DEFAULT 0, index_code INTEGER NOT NULL DEFAULT 1,
    aliases TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', same_as TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '', indexed_commit TEXT NOT NULL DEFAULT '', indexed_branch TEXT NOT NULL DEFAULT '',
    indexed_at REAL, files INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
    code_message TEXT NOT NULL DEFAULT '', PRIMARY KEY (user_id, key));
CREATE TABLE files (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, repo TEXT NOT NULL, path TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL, content TEXT NOT NULL, sync TEXT NOT NULL DEFAULT '',
    UNIQUE (user_id, repo, path));
INSERT INTO repos (user_id, key, connector, host, full_name, name, first_seen, last_seen, searchable, aliases,
    indexed_commit, indexed_branch, files) VALUES
    (1, 'github:acme/app', 'gh', 'github', 'acme/app', 'app', 1, 1, 1, '["Shop"]', 'abc', 'main', 1),
    (2, 'github:acme/app', 'gh', 'github', 'acme/app', 'app', 1, 1, 0, '[]', '', '', 0);
INSERT INTO files (user_id, repo, path, language, size, content) VALUES (2, 'github:acme/app', 'y.py', 'Python', 5, 'x=1');
""")
conn.executescript("""
CREATE VIRTUAL TABLE files_fts USING fts5(path, content, content='files', content_rowid='id', tokenize='trigram');
CREATE TRIGGER files_ai AFTER INSERT ON files BEGIN
    INSERT INTO files_fts (rowid, path, content) VALUES (new.id, new.path, new.content);
END;
""")
conn.execute("INSERT INTO files (user_id, repo, path, language, size, content) VALUES (1, 'github:acme/app', 'x.py', "
             "'Python', 10, 'legacyThing = 1')")
conn.commit()
conn.close()
olddb = HubDB(ROOT / "old" / "hub.db")
olddb.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Sam Rivera', 0, 1)")
olddb.conn.commit()
oldrepos = open_repositories(olddb, legacy=old)
moved = open_store(old, oldrepos, lambda u: {1: 1}.get(u) or olddb.repo("orgs").org_of_origin(u))
wait_ready(moved)
names = {r[0] for r in moved.conn.execute("SELECT name FROM sqlite_master")}
ok("files_fts" not in names and "files_ai" not in names, "the old full-text table and triggers are gone", names)
ok("repos" not in names and "code_state" in names, "code.db's list is gone; its indexing state is in code_state", names)
ok(moved.index.count() == 2, "the index is built from the files already there")
sams = olddb.repo("orgs").org_of_origin(2)
ok(sams and sams != 1 and [m["role"] for m in olddb.repo("orgs").members(sams)] == ["admin"],
   "another person's data goes to an organization made for them, with them as its admin", sams)
mine = oldrepos.repo("github:acme/app", 1)
ok(mine and mine["aliases"] == ["Shop"] and mine["searchable"] and mine["connector_user"] == 1,
   "the owner's list is the first organization's, settings kept", mine)
ok(not oldrepos.repo("github:acme/app", sams)["searchable"], "theirs is their organization's")
ok(moved.state(1)["github:acme/app"]["indexed_commit"] == "abc", "indexing state kept", moved.state(1))
ok(moved.conn.execute("SELECT org_id FROM files WHERE path = 'y.py'").fetchone()[0] == sams,
   "their files are their organization's")
ok(open_repositories(olddb, legacy=old).repo("github:acme/app", 1)["aliases"] == ["Shop"], "moving happens once")
# facets: confirmed matches per repository and language, over every repository and language
repos.update(1, ["github:acme/lib"], {"searchable": True, "index_code": True})
sync(code, "github:acme/lib", [{"path": "lib/UserByIdCache.cs", "language": "C#", "content": "class Cache {}\n"}])
sync(code, "github:acme/app", [
    {"path": "src/users.py", "language": "Python", "content": "def getUserById(user_id): pass\n"},
    {"path": "src/other.py", "language": "Python", "content": "user = 1\nherby = 2\n"},
])
publish(code)
r = codesearch.search("UserBy", user=1, facets=True)
ok(r["facets"]["repo"] == [["github:acme/app", "app", 1], ["github:acme/lib", "lib", 1]], "per repository", r["facets"])
ok(sorted(r["facets"]["language"]) == [["C#", 1], ["Python", 1]], "per language (chance trigrams not counted)",
   r["facets"])
r = codesearch.search("UserBy", repo="lib", user=1, facets=True)
ok(len(r["results"]) == 1 and len(r["facets"]["repo"]) == 2, "counts ignore the repository filter", r)
ok("facets" not in codesearch.search("UserBy", user=1), "only when asked")
# whole words inside identifiers: SSN is a word in EmployeeSsn and ssn_last4, only part of one in className
from notesearch.modules.code.search import word_match  # noqa: E402
for term, text, want in [("SSN", "EmployeeSsn", True), ("SSN", "ssn_last4 = 1", True), ("SSN", "SSN_KEY", True),
                         ("ssn", "const SSN = 1", True), ("SSN", 'className="x"', False), ("SSN", "lessNumber", False),
                         ("UserBy", "getUserById", True), ("Parser", "XMLParser", True), ("XML", "XMLParser", True),
                         ("Repay", "Repayments", False), ("by", "getUserById", True)]:
    ok(word_match(term, text) == want, f"{term} in {text}", word_match(term, text))
classy = [{"path": f"ui/View{i}.tsx", "language": "TypeScript",
           "content": "".join(f'<div className="row{j}">x</div>\n' for j in range(40))} for i in range(30)]
sync(code, "github:acme/app", classy + [
    {"path": "src/Employee.cs", "language": "C#", "content": "class Employee {\n  string Ssn;\n}\n"}])
publish(code)
r = codesearch.search("SSN", user=1, limit=5)["results"]
ok(r[0]["path"] == "src/Employee.cs" and r[0]["match"] == "word", "a whole-word file first, though many files hold className",
   [x["path"] for x in r])
ok(all(x["match"] == "partial" for x in r[1:]), "the className files after it, marked partial", r[1:])
ok([x["path"] for x in codesearch.search("SSN", user=1, whole_words=True)["results"]] == ["src/Employee.cs"],
   "whole words only")
ok(codesearch.search("SSN", user=1)["results"][0]["snippets"][0]["text"].count("Ssn") == 1, "the snippet shows the word")

# OR and parentheses: the query as alternatives, side by side binding tighter than OR
G = codesearch._groups
ok(G("a b OR c") == [["a", "b"], ["c"]], "words side by side bind tighter than OR", G("a b OR c"))
ok(G("(aaa OR bbb) ccc") == [["aaa", "ccc"], ["bbb", "ccc"]], "parentheses group", G("(aaa OR bbb) ccc"))
ok(G("(aaa OR bbb) (ccc OR ddd)") == [["aaa", "ccc"], ["aaa", "ddd"], ["bbb", "ccc"], ["bbb", "ddd"]], "two groups multiply")
ok(G("((aaa OR bbb) ccc) OR ddd") == [["aaa", "ccc"], ["bbb", "ccc"], ["ddd"]], "groups nest")
ok(G("aaa AND bbb") == [["aaa", "bbb"]] and G("aaa or bbb") == [["aaa", "or", "bbb"]], "AND changes nothing; only OR in capitals is the operator")
ok(G('"x OR y" zzz') == [["x OR y", "zzz"]], "quoted text is literal", G('"x OR y" zzz'))
ok(G(r'"say \"hi\"" Parser') == [['say "hi"', "Parser"]], "\\\" is a quote inside quotes", G(r'"say \"hi\"" Parser'))
ok(G(r'"C:\\temp\\" OR "[\"id\"]"') == [["C:\\temp\\"], ['["id"]']], "\\\\ is a backslash", G(r'"C:\\temp\\" OR "[\"id\"]"'))
ok(G(r'path\to say"hi') == [["path\\to", 'say"hi']], "outside quotes a backslash and a lone quote are plain text", G(r'path\to say"hi'))
ok(G("print(x) foo() list[0]") == [["print(x)", "foo()", "list[0]"]], "brackets in code stay in the term", G("print(x) foo() list[0]"))
ok(G("(getUser(id) OR setUser(id))") == [["getUser(id)"], ["setUser(id)"]], "a call inside a group", G("(getUser(id) OR setUser(id))"))
ok(G("aaa OR aaa") == [["aaa"]], "the same alternative twice counts once")
ok(G("aaa) bbb") == [["aaa)", "bbb"]], "a ) with no ( before it is code text", G("aaa) bbb"))
for bad, words in (("(aaa OR bbb", "not closed"), ("aaa OR", "both sides"), ("OR aaa", "both sides"),
                   (" ".join(f"(a{i}a OR b{i}b)" for i in range(5)), "combinations")):
    try:
        G(bad); ok(False, f"refused: {bad}")
    except QueryError as e:
        ok(words in str(e), f"refused with a reason: {bad}", str(e))
ok(found("Employee OR UserByIdCache") == [("github:acme/app", "src/Employee.cs"), ("github:acme/lib", "lib/UserByIdCache.cs")],
   "a file matching any alternative, in the order written", found("Employee OR UserByIdCache"))
ok(found("(Employee OR Cache) Ssn") == [("github:acme/app", "src/Employee.cs")], "a group with a term both need",
   found("(Employee OR Cache) Ssn"))
r = [x for x in codesearch.search("Employee OR Ssn", user=1)["results"] if x["path"] == "src/Employee.cs"]
ok(len(r) == 1 and r[0]["matches"] == 2 and r[0]["match"] == "word", "a file found by two alternatives shows once",
   [(x["matches"], x["match"]) for x in r])
r = codesearch.search("Employee OR UserByIdCache", user=1, facets=True)
ok(sorted(x[0] for x in r["facets"]["repo"]) == ["github:acme/app", "github:acme/lib"], "facets count every alternative", r["facets"])
try:
    codesearch.search("Employee OR db", user=1); ok(False, "short alternative refused")
except QueryError as e:
    ok("each alternative" in str(e), "every alternative needs a 3-character word", str(e))
ok(found("secret OR other_persons_code") == [], "alternatives keep to the person's own code")
ok(("github:acme/app", "src/Employee.cs") in found(r'"[\"id\"]" OR Employee') and ("github:acme/app", "src/Employee.cs") in found(r'path\to"x OR Employee'),
   "an alternative holding a quote or a backslash is searched as written")

# a term found only in the file's path says so, and shows the start of the file
sync(code, "github:acme/app", [{"path": "src/Transfer/TransferService.cs", "language": "C#", "content": "class TransferService {\n  void Run() {}\n}\n"},
                              {"path": "src/api.py", "language": "Python", "content": "route('api/users/login')\n"}])
publish(code)
r = codesearch.search("Transfer/Transfer", user=1)["results"]
ok(len(r) == 1 and r[0]["in_path"] == ["Transfer/Transfer"] and r[0]["matches"] == 0 and r[0]["snippets"][0]["line"] == 1
   and "class TransferService" in r[0]["snippets"][0]["text"], "matched by the path: says so, with the start of the file", r)
r = codesearch.search("api/users/login", user=1)["results"]
ok(len(r) == 1 and r[0]["in_path"] == [] and r[0]["matches"] == 1, "matched in the text: nothing about the path", r)
r = codesearch.search("Transfer Run", user=1)["results"]
ok(r and r[0]["in_path"] == [] and r[0]["matches"] == 2, "a term in both the path and the text counts as in the text", r)
print(f"{checks} checks: ALL CODE SEARCH CHECKS PASSED")

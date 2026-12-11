"""A page linked in several spellings (tracking parameters, #fragment, trailing slash, upper-case host) is one link:
fetched and summarized once, and found again by every section that links it."""
import sqlite3

from notesearch.repos.notes_snapshot import SqliteNotesSnapshot

from notesearch.enrich.enrichers import Links
from notesearch.textproc import Section, normalize_url, section_links

same = ["https://Example.com/docs/page/", "https://example.com/docs/page#install", "https://example.com:443/docs/page",
        "https://example.com/docs/page?utm_source=teams&utm_medium=chat", "https://example.com/docs/page?fbclid=x"]
assert {normalize_url(u) for u in same} == {"https://example.com/docs/page"}, {normalize_url(u) for u in same}
assert normalize_url("https://example.com/search?q=a+b&page=2&utm_campaign=x") == "https://example.com/search?q=a+b&page=2"
assert normalize_url("http://example.com:8080/") == "http://example.com:8080"
assert normalize_url("https://example.com/a?id=1") != normalize_url("https://example.com/a?id=2")
assert normalize_url("mailto:sam@example.com") == "mailto:sam@example.com"
assert normalize_url("https://[bad") == "https://[bad"

sec = Section.__new__(Section)
sec.links = [("https://example.com/docs/page#x", "Docs"), ("mailto:a@b.c", "mail")]
sec.text = "See https://example.com/docs/page/. Also https://other.org/x?utm_source=y, done."
assert section_links(sec) == [("https://example.com/docs/page", "Docs"), ("https://other.org/x", "")], section_links(sec)

db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE links (section_id TEXT, url TEXT)")
db.executemany("INSERT INTO links VALUES (?, ?)", [("s1", same[0]), ("s2", same[1]), ("s3", same[3]), ("s4", "https://other.org/x")])
keys = [i.key for i in Links.__new__(Links).inputs(SqliteNotesSnapshot.on(db), {}, None)]
assert keys == ["https://example.com/docs/page", "https://other.org/x"], keys
print("links once ok")

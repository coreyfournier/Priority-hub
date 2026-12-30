"""A malformed address in a note (a stray "[", a port out of range) is refused as bad_url, not a crashed batch."""
from notesearch.enrich import links

for url in ("http://[oops/page", "https://example.com:99999/a"):
    try:
        links._check_url(url, [])
    except links.Refused as e:
        assert str(e).startswith("bad_url"), e
    else:
        raise AssertionError(f"{url} was not refused")
print("all good")

"""Data access: every read and write of a database goes through a repository.

Feature code (Focus, Ask, reviews, tokens, the indexer, the enricher, ...) never writes SQL. It calls a repository:
an interface (a typing.Protocol in a `repos` package: notesearch/repos, hub/repos, enrich/repos) that says what the
feature needs in its own terms, with an implementation per storage engine. Today every implementation is SQLite
(`Sqlite...` classes; hub.db's are built on `persistence.sqlite.SqliteDatabase`); another engine, such as SQL Server,
would add its own implementations of the same interfaces, chosen in one place per database (see the "Data access"
section of ARCHITECTURE.md).

Rules:
- SQL, schema and engine-specific syntax (INSERT OR ..., ON CONFLICT, PRAGMA, rowid, FTS5) live only in repository
  implementations. tests/check_repositories.py fails if SQL appears anywhere else.
- Repositories return plain values: dicts, lists, numbers, strings. Never cursors or sqlite3.Row.
- A repository method is one unit of work: it commits before it returns. The exception is the indexer's notes.db
  (repos/notes.py), where one sync is one unit of work: its methods don't commit, the indexer calls commit() once.
"""

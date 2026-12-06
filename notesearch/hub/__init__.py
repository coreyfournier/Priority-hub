"""Hub: the writable side of NoteSearch.

- Ingestion: collectors (notesearch.collect) push items from Outlook, Teams, Zoom, Confluence, Azure DevOps and
  transcript folders here, and fetch their connector settings from here.
- Notes: the new note store (Markdown files with history), edited through the web UI.
- Publishing: a snapshot (sources.db) of everything that should be searched, which the indexer reads as a second
  source next to Note Station. New notes are left out until "index_notes" is turned on.
"""

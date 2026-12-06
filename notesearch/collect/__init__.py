"""Collectors: pull items from work sources and push them to the NoteSearch hub.

Standard library only (Outlook desktop also needs pywin32), so it runs on a work PC without installing anything:

    py -m notesearch.collect --hub http://nas.local:8767 --name work-pc --token-file %USERPROFILE%\\.notesearch\\token

Which connectors run, their settings and their secrets are configured on the Admin page and fetched from the hub;
each connector's "runs on" names the collector that runs it. See notesearch/collect/README.md.
"""

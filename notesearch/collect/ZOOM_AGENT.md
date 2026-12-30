# Zoom through Claude: an agent that copies new meetings into NoteSearch

Use this when your company won't let you create a Zoom app but you do have Claude's Zoom connector. A Claude Code
session on your work PC checks Zoom on a schedule, and pushes each new transcript and AI Companion summary to the hub.
From there it is handled like any other transcript: search, next steps, links to note sections, Ask.

## One-time setup

1. **Make a connector to receive the items.** Admin › Sources and connectors › Add a connector: type `push`
   ("Pushed by an agent or script"), name `zoom-agent`, and save. There is nothing else to set: it only labels what the
   agent sends, and no collector runs it.
2. **Have the token on the work PC** in `%USERPROFILE%\.notesearch\token` (the same file the collector uses).
3. **Turn on the Zoom connector in Claude Code** on the work PC, and check it works: ask it to list yesterday's meetings.

## Running it

In a Claude Code session on the work PC (while you're on the VPN), paste:

```
/loop 1h <the prompt below>
```

Model: `sonnet`

The session must stay open. To run without a session, run `install-tasks.ps1` from this folder (see README.md), or set up Windows Task Scheduler every hour with
`claude -p --model sonnet "<the prompt below>"`, after allowing the Zoom tools and PowerShell in Claude Code's settings so it doesn't stop
to ask.

## The prompt

```
Copy new Zoom meetings into my NoteSearch server. Work step by step and do not skip the checks.

Setup
- State file: %USERPROFILE%\.notesearch\zoom-agent\state.json, shaped {"last_check": "<ISO time>", "done": {"<id>": "<ISO time>"}}.
  If it is missing, create it with last_check = 7 days ago and an empty done map.
- Outbox folder: %USERPROFILE%\.notesearch\zoom-agent\outbox (create it if missing).
- Hub: {HUB_URL}/ingest/v1/items, with the header "Authorization: Bearer <token>", where the token is
  the contents of %USERPROFILE%\.notesearch\token. Never print the token or write it anywhere else.

1. With the Zoom connector, list my meetings that ended between last_check minus 2 days and now (transcripts are often
   ready a while after a meeting ends, so look back the extra 2 days).
2. For each meeting, get its transcript and its AI Companion meeting summary, whichever exist. Skip any whose id is
   already in "done". Skip, without failing, meetings that have neither.
3. For each one, write a JSON file to the outbox (UTF-8), named <id with unsafe characters replaced by _>.json:
   {"connector": "zoom-agent", "items": [{
      "id": "<meeting UUID>|transcript"  (or "<meeting UUID>|summary"),
      "kind": "transcript"  (for a summary: "meeting"),
      "format": "vtt" if the transcript is WebVTT, otherwise "text",
      "title": "<meeting topic>"  (for a summary: "Summary: <meeting topic>"),
      "body": "<the transcript or summary>",
      "url": "<the meeting or recording link, if any>",
      "container": "Zoom"  (for a summary: "Zoom AI summary"),
      "people": ["<participant names, if known>"],
      "occurred": "<meeting start time, ISO 8601 with time zone>",
      "metadata": {"meeting_id": "<numeric meeting id>", "via": "claude-zoom-connector", "complete": true}
   }]}
   The body must be the transcript exactly as Zoom returned it: every line, every speaker label and every timestamp.
   Never summarize, shorten, reword or fix it. If the Zoom tool gives a file or a download link, save that file's
   contents rather than retyping the text. For a plain-text transcript, keep one "Speaker Name: what they said" per line.
   If you could not get all of it (the tool truncated it, or it was too long to copy whole), still send what you have,
   but set "complete": false and add "problem": "<what happened>" in metadata.
   For a summary, include its overview, each topic, and its next steps as a "Next steps:" list with one "- " line each,
   keeping owners' names. Leave out any part Zoom returns as empty or missing: never write "null", "None" or an empty
   heading in the body.
4. Send each outbox file with PowerShell:
   Invoke-RestMethod -Method Post -Uri {HUB_URL}/ingest/v1/items -ContentType "application/json; charset=utf-8" -Headers @{Authorization = "Bearer " + (Get-Content "$env:USERPROFILE\.notesearch\token" -Raw).Trim()} -InFile <file>
   A good reply looks like {"added": 1, "updated": 0, ..., "rejected": []}. If it succeeded with nothing rejected,
   delete the file and add the id to "done" with the current time. If the item was rejected or the hub could not be
   reached, leave the file in the outbox and keep going. When the hub answers with an error, its reply body is JSON
   with an "error" message that says what is wrong (for example, that the zoom-agent connector doesn't exist yet):
   read it (in PowerShell, catch the error and read $_.ErrorDetails.Message) and quote it in your report.
5. At the start of every run, first resend any files still in the outbox the same way.
6. Set last_check to the time this run started (only if you got the meeting list from Zoom) and save the state file.
7. Finish with one short line: how many meetings you checked, how many items you sent, and any that failed and why.
   Do not show transcript text in that report.

Only read from Zoom. Never change, delete or share anything in Zoom, and never send meeting content anywhere except
the hub address above.
```

## Checking it

- Admin › Sources and connectors › **Recently received** shows each meeting as it arrives, and the `zoom-agent` row
  counts the items.
- Open a long meeting in the reader and compare the end of the transcript with Zoom's. If the agent marked one
  `"complete": false`, its metadata says what went wrong.
- Running it again sends nothing new: items are keyed by meeting, so a resend updates the same item instead of making a
  copy.

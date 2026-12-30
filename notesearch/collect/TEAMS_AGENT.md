# Teams through Claude: an agent that copies chats, meeting transcripts and your calendar into NoteSearch

Use this when you can't register an app in Microsoft Entra (which the `graph` connector needs) but you do have
Claude's Microsoft 365 connector. A Claude Code session on your work PC checks Teams on a schedule and pushes new chat
messages and meeting transcripts to the hub. They are then handled like everything else: search, Focus, next steps
from transcripts, links to note sections, Ask.

It also copies your calendar (yesterday to a week ahead), so each day's meetings appear on the Today page, ready
for notes. Mail is not part of this: the Outlook desktop connector brings that in.

## One-time setup

1. **Make a connector to receive the items.** Admin › Sources and connectors › Add a connector: type `push`
   ("Pushed by an agent or script"), name `teams-agent`, and save. There is nothing else to set.
2. **Have the token on the work PC** in `%USERPROFILE%\.notesearch\token` (the same file the collector uses).
3. **Check the Microsoft 365 connector works in Claude Code** on the work PC: ask it to show your most recent Teams
   chat messages, and to find the transcript of a recent Teams meeting. Note what it can and can't reach.

## Running it

In a Claude Code session on the work PC (while you're on the VPN), paste:

```
/loop 60m <the prompt below>
```

Model: `sonnet`

Switch the session to Sonnet first (`/model sonnet`): the copying is mechanical, and on Opus this agent used most of
the work PC's tokens. The session must stay open. To run without a session, run `install-tasks.ps1` from this folder
(see README.md): it uses the interval and model above. Or set up Windows Task Scheduler every 60 minutes with
`claude -p --model sonnet "<the prompt below>"`, after allowing the Microsoft 365 tools and PowerShell in Claude Code's settings so it
doesn't stop to ask. If you run the Zoom agent too, they can share one session: run them one after the other.

## The prompt

```
Copy new Teams chat messages and Teams meeting transcripts into my NoteSearch server. Work step by step and do not
skip the checks.

Setup
- State file: %USERPROFILE%\.notesearch\teams-agent\state.json, shaped
  {"last_check": "<ISO time>", "done": {"<id>": "<ISO time>"}, "channels": [...], "files": {"<contentUrl>": "<lastModified>"}}. If it is missing, create it with last_check = 3 days
  ago and an empty done map. When you (or any helper script) write it back, keep every key that is there, including
  ones not named here: dropping "channels" or "files" makes those parts start over.
- Sent copies folder: %USERPROFILE%\.notesearch\teams-agent\sent (create it if missing). The state file's "sent" map
  (add it if missing) has one entry per chat or channel day already sent: {"<item id>": {"last": "<ISO time of the
  newest message in it>", "file": "<file name in the sent folder>"}}. Remove entries (and their files) for days more
  than 3 days old.

How to read (this keeps each run small)
- Do every read yourself, in this session. Never start a subagent or a Task for it, and never write helper scripts
  to parse transcripts or tool output.
- List first, then read only what is new. List chats with their last-updated time (teams_list_chats) and open only
  chats updated after last_check minus 1 hour. For a chat or channel day already in "sent", read only the messages
  newer than its "last": take the saved copy from the sent folder, add the new messages to the end of its body, set
  "modified" to the newest message's time, and send that. Read the whole day only when it is not in "sent" yet or its
  saved copy is missing.
- Use the message text the listing gives you. Call read_resource only for a message the listing shows cut off or
  empty, or a card or attachment whose contents the listing doesn't show. Never re-read a message the listing gave
  you in full.
- Outbox folder: %USERPROFILE%\.notesearch\teams-agent\outbox (create it if missing).
- Hub: {HUB_URL}/ingest/v1/items, with the header "Authorization: Bearer <token>", where the token
  is the contents of %USERPROFILE%\.notesearch\token. Never print the token or write it anywhere else.

Part A: chats (one item per chat per day)
1. With the Microsoft 365 connector, find my Teams chats (one-to-one, group and meeting chats) that have messages since
   last_check minus 1 hour.
2. For each such chat, and for each calendar day (in the {TIME_ZONE} time zone) that has new messages, get ALL of
   that day's messages in that chat, not only the new ones: the hub replaces the day's item each time, so a partial
   day would lose the earlier messages. Leave out system events (joined, left, renamed) and deleted messages.
3. Write one JSON file per chat and day to the outbox (UTF-8), named <id with unsafe characters replaced by _>.json:
   {"connector": "teams-agent", "items": [{
      "id": "<chat id>|<YYYY-MM-DD>",
      "kind": "chat",
      "format": "text",
      "title": "<chat topic, or 'Chat with <other members' names>'> (<YYYY-MM-DD>)",
      "body": one line per message, oldest first: "HH:MM Sender Name: message text"
              (24-hour time, {TIME_ZONE}; message text as plain text, every word as written; for a file or image
              say "[file: name]" or "[image]" (with the image's alt text or caption if there is one: "[image: text]");
              for a reply that quotes another message, keep only the new text),
              CODE SNIPPETS, CODE BLOCKS, LOOPS AND OTHER RICH MESSAGES: write their full contents on the lines after
              the message line, each indented by two spaces, exactly as written. If a message's text comes back
              empty or unavailable, look that one message up again on its own (and its attachments) before giving
              up; only then write "[content not available: <what kind of message it seems to be, e.g. code snippet>]",
              MESSAGES FROM APPS, BOTS AND WORKFLOWS (automated reports, alerts, Power Automate, connectors): the
              sender is the app's or workflow's name (never "Unknown"; if no name is available, use "Workflow").
              Their content is usually an Adaptive Card or attachment, not the message text: write the card's
              title on the message line, then EVERYTHING the card shows on the following lines, each indented by
              two spaces: every heading, every fact as "Label: value", every table row as "cell | cell | cell"
              (header row first), every list item, and every number with its unit or % sign exactly as shown.
              Never summarize or shorten a card; if you cannot read its contents, write "  [card contents not
              available]" on the next line,
      "url": "<link to the chat, if available>",
      "container": "Teams chat",
      "people": ["<every member's and sender's display name>"],
      "occurred": "<first message's time, ISO 8601 with time zone>",
      "modified": "<last message's time, ISO 8601 with time zone>",
      "metadata": {"chat_id": "<chat id>", "via": "claude-m365-connector", "complete": true}
   }]}
   If you could not get all of the day's messages, still send what you have, with "complete": false and
   "problem": "<what happened>" in metadata.

Part A2: Teams channels (one item per channel per day)
3a. Get the channels to copy from the hub, fresh on every run (the list changes in the hub's settings, not here):
      Invoke-RestMethod -Uri {HUB_URL}/ingest/v1/agent-config -Headers @{Authorization = "Bearer " + (Get-Content "$env:USERPROFILE\.notesearch\token" -Raw).Trim()}
    Its "teams_channels" is a list of channel names. If it is empty, skip Part A2. If the hub can't be reached, skip
    Part A2 and say so in your report. Otherwise, with the Microsoft 365 connector,
    find each of these channels by its name, in any team I'm a member of, and its posts and replies since last_check
    minus 1 hour. For a channel that isn't yet in the state file's "channels" list (add that list if it's missing),
    go back 2 days instead, and once it has been sent, add its name to the list. Only these channels: never copy any
    other channel.
3b. For each such channel and each calendar day ({TIME_ZONE}) with new posts or replies, get ALL of that day's posts
    and replies in the channel, and write one JSON file to the outbox exactly as in step 3, except:
      "id": "<team id>/<channel id>|<YYYY-MM-DD>",
      "title": "<channel name> (<YYYY-MM-DD>)",
      "container": "Teams channel",
      "body": as in step 3, oldest first; a reply goes on its own line after the post it answers, as
              "HH:MM Sender Name: (reply) text". Alerts and other app or workflow posts follow MESSAGES FROM APPS:
              the card's title on the message line (for example "Alert '<name>' was fired"), then every fact the
              card shows on the indented lines below it,
      "people": ["<every sender's display name>"],
      "metadata": {"team": "<team name>", "channel": "<channel name>", "channel_id": "<channel id>",
                   "via": "claude-m365-connector", "complete": true}
    If the connector can't read channels, skip Part A2 and say so in your report.

Part A3: files shared in chats and channels (one item per file)
3c. In the messages you read for Parts A and A2, look at each attachment with "contentType": "reference" whose name
    ends in .pdf, .docx, .doc, .xlsx, .xls, .pptx, .ppt, .txt, .csv, .md or .json (any letter case). Skip one whose
    "contentUrl" is already in the state file's "files" map with the same
    lastModified time you find below. Also skip any larger than 20 MB, if the search result gives a size.
    If the state file has no "files" map yet (the first run with this part), also look back 14 days: search my chats
    and channels for messages with file attachments since then, and handle those files the same way. Then add an
    empty "files" map, so this look-back happens only once.
3d. Its contentUrl is a https:// web address, which read_resource does not accept. Find the file instead: run
    sharepoint_search with the attachment's exact name, and take the result whose web URL equals the contentUrl once
    both are URL-decoded (%20 and a space are the same). Never take a result whose web URL differs: a file of the
    same name in another place is a different file. Open that result's file:/// URI with read_resource. If no result
    matches, or the file can't be read, leave it out of the "files" map (it is tried again next run) and count it in
    your report.
3e. Write one JSON file to the outbox per file:
   {"connector": "teams-agent", "items": [{
      "id": "file|<the URL-decoded contentUrl>",
      "kind": "document",
      "format": "text",
      "title": "<file name>",
      "body": "<the file's text exactly as read_resource returned it: every page, never summarized, shortened or
               reworded>",
      "url": "<the contentUrl>",
      "container": "<the chat's topic or 'Chat with <names>', or the channel name>",
      "people": ["<the name of who shared it>"],
      "occurred": "<the time of the message that shared it, ISO 8601 with time zone>",
      "modified": "<the file's lastModified time from the search result, or the message time>",
      "metadata": {"chat_id": "<chat id>" (or "channel_id": "<channel id>" for a channel), "message_id": "<id>",
                   "shared_by": "<name>", "file_url": "<the contentUrl>", "via": "claude-m365-connector",
                   "complete": true}
   }]}
   If you could not get all of its text, still send what you have, with "complete": false and "problem": "<what
   happened>" in metadata. Once the hub accepts it, add its contentUrl to "files" with its lastModified time. The
   same file shared again (same contentUrl) replaces the earlier copy in the hub, so it is never duplicated.

Part B: meeting transcripts
4. Find Teams meetings I attended that ended since last_check minus 2 days (transcripts are often ready a while after a
   meeting ends) and have a transcript. Skip any whose id is already in "done".
5. For each, write a JSON file to the outbox:
   {"connector": "teams-agent", "items": [{
      "id": "<transcript id, or meeting id>|transcript",
      "kind": "transcript",
      "format": "vtt" if the transcript is WebVTT, otherwise "text",
      "title": "Transcript: <meeting subject>",
      "body": "<the transcript>",
      "url": "<the meeting or recording link, if any>",
      "container": "Teams meeting",
      "people": ["<attendee names, if known>"],
      "occurred": "<meeting start time, ISO 8601 with time zone>",
      "metadata": {"meeting_id": "<meeting id>", "via": "claude-m365-connector", "complete": true}
   }]}
   The body must be the transcript exactly as Teams returned it: every line, every speaker name and every timestamp.
   Never summarize, shorten, reword or fix it. If the tool gives a file or a download link, save that file's contents
   rather than retyping the text. For a plain-text transcript, keep one "Speaker Name: what they said" per line.
   If you could not get all of it, still send what you have, with "complete": false and "problem": "<what happened>"
   in metadata.
   If the connector can't reach transcripts at all, skip Part B and say so in your report.

Part C: calendar (one item per event, for the Day page)
5a. With the Microsoft 365 connector, list my calendar events from the start of yesterday to 7 days from now
    ({TIME_ZONE}). Include meetings I organize, accept or haven't answered, all-day events, and each occurrence of a
    recurring meeting as its own event. Send every one each run: the hub replaces an event it already has, so a moved,
    renamed or cancelled meeting is corrected.
5b. Write one JSON file to the outbox with all of them (several items in one file is fine):
   {"connector": "teams-agent", "items": [{
      "id": "calendar|<start, ISO 8601>|<subject>",
      "kind": "meeting",
      "format": "text",
      "container": "Calendar",
      "title": "<subject>",
      "body": "When: <start ISO 8601 with time zone> to <end ISO 8601 with time zone>\nOrganizer: <name>\nAttendees: <names, comma separated>\nLocation: <location>\n\n<the invitation's text as plain text, without the join instructions boilerplate>",
      "url": "<the event's web link, if any>",
      "people": ["<organizer and every attendee's display name>"],
      "occurred": "<start, ISO 8601 with time zone>",
      "modified": "<the event's last modified time, if known>",
      "metadata": {"start": "<start ISO 8601 with time zone>", "end": "<end ISO 8601 with time zone>",
                   "all_day": <true or false>, "location": "<location>", "join_url": "<Teams or Zoom join link, if any>",
                   "organizer": "<name>", "my_response": "<accepted, tentative, declined, none or organizer>",
                   "cancelled": <true if the event is cancelled, else false>, "series_id": "<recurring series id, if any>",
                   "via": "claude-m365-connector"}
   }]}
   Build the id exactly as shown, from the start time and subject (not the event's long id, which comes out
   differently between runs), so an event sent again replaces its earlier copy. Use the event's real start and end
   times; never round them. For an all-day event, start and end are midnight
   {TIME_ZONE} of its first day and of the day after its last.
   If the connector can't reach the calendar, skip Part C and say so in your report.

Sending
6. At the start of every run, first resend any files still in the outbox the same way as below.
7. Send each outbox file with PowerShell:
   Invoke-RestMethod -Method Post -Uri {HUB_URL}/ingest/v1/items -ContentType "application/json; charset=utf-8" -Headers @{Authorization = "Bearer " + (Get-Content "$env:USERPROFILE\.notesearch\token" -Raw).Trim()} -InFile <file>
   A good reply looks like {"added": 1, "updated": 0, ..., "rejected": []}. If it succeeded with nothing rejected,
   move a chat or channel day's file to the sent folder and record it in "sent" (its newest message's time and the
   file name); delete any other file; for a transcript add its id to "done" with the current time, and for a shared file add its
   contentUrl to "files" (step 3e). If the item was rejected or the
   hub could not be reached, leave the file in the outbox and keep going. When the hub answers with an error, its reply
   body is JSON with an "error" message that says what is wrong (for example, that the teams-agent connector doesn't
   exist yet): read it (in PowerShell, catch the error and read $_.ErrorDetails.Message) and quote it in your report.
8. Set last_check to the time this run started (only if you got the chat list from Microsoft 365) and save the state
   file.
9. Finish with one short line: how many chats, channels, transcripts, shared files and calendar events you checked,
   how many items you sent, and any that failed and why. Do not show message, transcript, file or event text in that
   report.

Only read from Microsoft 365. Never send, change, react to or delete anything in Teams or elsewhere in Microsoft 365,
and never send its content anywhere except the hub address above.
```

## Checking it

- Admin › Sources and connectors: the `teams-agent` row shows **receiving**, the item count and when the last one
  arrived; **Recently received** lists the chats and transcripts.
- Search for a phrase from today's chat: it should come back as a "Teams chat" result for today's date.
- Open a long meeting transcript in the reader and compare its end with the one in Teams. If the agent marked one
  `"complete": false`, its metadata says what went wrong.
- Files shared in chats come in as "Document" results, labelled with the chat's name; **Search this chat** finds
  what is inside them too. Only files someone shared as a link to OneDrive or SharePoint (the normal way in Teams)
  can be read; scanned PDFs have no text.
- Running it again doesn't make copies: a chat day, transcript or calendar event that is sent again replaces the earlier
  one.
- The **Today** page shows today's meetings from the calendar; a Zoom recording of one appears under it.

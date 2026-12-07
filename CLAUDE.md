# Working on Priority Hub

## No personal information in source control

This repository is public. Never commit personal or company information, in code, tests, docs, comments, commit
messages or example data. That includes:

- names of real people (the owner, coworkers, customers), email addresses, usernames and handles
- the company's name, its products, internal project and repository names, ticket and PR numbers, meeting or chat
  titles, and anything quoted from real notes, chats, emails, transcripts or tickets
- addresses that identify the owner's setup: IP addresses, hostnames and domains, NAS paths beyond the defaults,
  time zone, hardware specifics
- tokens, keys, passwords and anything from `.env`

Instead:

- Use made-up names and companies in tests and examples (Sam Rivera, Priya Shah, Acme, Contoso) and generic hosts
  (`nas.local`, `example.com`, private ranges like `192.168.1.20`).
- Keep real values in settings or `.env`, not code: the hub address the agents use is the `agent_hub_url` setting
  (`{HUB_URL}` in the agent prompts), the time zone is `TZ` in `.env` (`{TIME_ZONE}`).
- Before committing, search the change for real names, the company, domains and IP addresses. If something real was
  committed, remove it from history before it is pushed; once pushed, tell the owner.

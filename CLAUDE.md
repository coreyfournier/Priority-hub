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

## Branches and deploys

`main` is production. Each feature or fix goes on its own branch (`feature/<name>`, `fix/<name>`) cut from `main`, and
reaches `main` through a pull request with CI green.

Production is deployed only from `main`, through `tools/deploy_guard.py`:

1. `python tools/deploy_guard.py check VERSION --export DIR` refuses unless the checkout is `main`, clean, the same
   as `origin/main`, CI passed on that commit and `vVERSION` isn't tagged yet. It then writes that commit's files
   to DIR (`git archive`), and the deploy builds from DIR, never from a working copy.
2. After the deploy works: `python tools/deploy_guard.py tag VERSION` tags the commit and pushes the tag.

The GPU machine's stack builds from `main` too.

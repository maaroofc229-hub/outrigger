"""outrigger: a generic runtime for ops commands that run against remote systems.

Modules so far:
- run: run a command, with observers told first and a dry-run mode.
- pick: an fzf picker with a numbered fallback.
- envfile: read KEY=VALUE env files into os.environ without sourcing a shell.
- gcloud: check whether the gcloud login is usable.
- request_print: print a request as a curl command, with secrets masked.

Nothing here knows about any particular service, region, or environment. Callers pass those in.
"""

__version__ = "0.1.0"

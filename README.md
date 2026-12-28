# outrigger

A generic runtime for ops commands that run against remote systems: run a command with observers told first
(and a dry-run mode), pick from a list with fzf or a numbered fallback, read `KEY=VALUE` env files, check that a
gcloud login works, print a request as a curl command with secrets masked, record the requests and commands a run made, with
a dry-run mode that stubs them and blocks local writes outside the paths the tool names, and an HTTP client that
builds a CA bundle with the macOS keychain and honors a verify switch (see `http_client.configure`).

Nothing here knows about any particular service, region, or environment. A tool built on it passes those in,
including the bookkeeping paths and key hosts that request_log needs (see `request_log.configure`).

## Install

    uv pip install git+https://github.com/maaroofc229-hub/outrigger

## Journal

The journal of what ran and what changed is `opsjournal`, not part of this package. Install it with the
`journal` extra and use it directly:

    uv pip install "outrigger[journal] @ git+https://github.com/maaroofc229-hub/outrigger"

## Test

    uv run --with pytest --with ruff python -m pytest -q
    uv run --with ruff ruff check src tests

Private while it is being built.

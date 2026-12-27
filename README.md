# outrigger

A generic runtime for ops commands that run against remote systems: run a command with observers told first
(and a dry-run mode), pick from a list with fzf or a numbered fallback, read `KEY=VALUE` env files, check that a
gcloud login works, and print a request as a curl command with secrets masked.

Nothing here knows about any particular service, region, or environment. A tool built on it passes those in.

## Install

    uv pip install git+https://github.com/maaroofc229-hub/outrigger

## Test

    uv run --with pytest --with ruff python -m pytest -q
    uv run --with ruff ruff check src tests

Private while it is being built.

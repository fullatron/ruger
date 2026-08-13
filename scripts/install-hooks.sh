#!/bin/sh
# Point git at scripts/githooks, so the pre-commit credential check runs.
#
#     sh scripts/install-hooks.sh
#     git config --unset core.hooksPath     # to undo
#
# core.hooksPath rather than copying into .git/hooks: the hook then lives in the
# repo, is reviewable in a diff, and one command re-arms it after a fresh clone.
# A hook copied into .git/hooks is a hook exactly one machine has, which is the
# same reason the launchd plists are templates.

set -e

REPO=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO"

chmod +x scripts/githooks/*
git config core.hooksPath scripts/githooks

echo "hooks:  $(git config core.hooksPath)"
echo
echo "pre-commit refuses a staged .env and the key shapes Ruger uses:"
echo "  Telegram, Anthropic, Notion, Featherless, Google, OpenAI, and any"
echo "  hardcoded *_TOKEN / *_API_KEY assignment."
echo
echo "bypass: git commit --no-verify"

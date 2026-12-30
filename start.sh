#!/usr/bin/env bash
cd "$(dirname "$0")"
export PATH="$HOME/.deno/bin:$PATH"
exec .venv/bin/python server.py

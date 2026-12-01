#!/bin/bash
exec /usr/bin/python3 -I "$(dirname "$0")/slack-reply-due.py" "$@"

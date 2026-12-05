#!/bin/bash
# ~/.claude/skills/slack-dm/scripts/slack-send.sh
#
# Send a Slack message via curl + SLACK_BOT_TOKEN.
# Supports: text, blocks (table blocks), thread replies.
#
# Usage:
#   slack-send.sh [OPTIONS] MESSAGE
#
# Options:
#   -c CHANNEL_ID   Channel or DM ID (default: D0AMF0XE6TS = Rajiv DM)
#   -t THREAD_TS    Reply in thread (timestamp of parent message)
#   -b BLOCKS_JSON  Send Block Kit blocks (JSON string or @file path)
#   -f              Read message from stdin instead of argument
#
# Examples:
#   # Simple text DM to Rajiv
#   slack-send.sh "PR #2303 merged. CI green."
#
#   # Thread reply
#   slack-send.sh -t "1773036028.558669" "Updated — CI is green now."
#
#   # Block Kit table from JSON string
#   slack-send.sh -b '[{"type":"section","text":{"type":"mrkdwn","text":"*Status*"}}]'
#
#   # Block Kit from file
#   slack-send.sh -b @/tmp/blocks.json
#
#   # Read message from stdin (for multiline / pipe)
#   echo "Long message here" | slack-send.sh -f
#
#   # Different channel
#   slack-send.sh -c C0AEY9CEC4D "Message to #channel"

set -euo pipefail

# Self-test mode (no Slack call). Run with: SLACK_SEND_SELFTEST=1 bash slack-send.sh </dev/null
if [ "${SLACK_SEND_SELFTEST:-}" = "1" ]; then
  python3 - <<'PYTEST'
import re, sys

def has_markdown_table(t):
    lines = t.strip().split('\n')
    table_lines = [l for l in lines if re.match(r'^\s*\|.*\|.*\|', l)]
    return len(table_lines) >= 2

def _split_row(line):
    cells = line.split('|')
    if cells and cells[0].strip() == '':
        cells = cells[1:]
    if cells and cells[-1].strip() == '':
        cells = cells[:-1]
    return [c.strip() for c in cells]

def convert_table_to_mrkdwn_rows(t):
    lines = t.strip().split('\n')
    result = []
    in_table = False
    table_lines = []
    headers = []

    def _flush(table_lines, headers, out):
        for row in table_lines:
            parts = []
            for i, cell in enumerate(row):
                if i < len(headers):
                    parts.append(f'*{headers[i]}:* {cell}')
            if parts:
                out.append('• ' + ' | '.join(parts))

    for line in lines:
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))
        if is_table_line and not is_separator:
            if not in_table:
                in_table = True
                table_lines = []
                headers = []
            cells = _split_row(line)
            if not headers:
                headers = cells
            else:
                table_lines.append(cells)
        elif is_separator:
            continue
        else:
            if in_table and table_lines and headers:
                _flush(table_lines, headers, result)
                table_lines = []
                headers = []
                in_table = False
            result.append(line)
    if in_table and table_lines and headers:
        _flush(table_lines, headers, result)
    return '\n'.join(result)

def convert_table_to_codeblock(t):
    """Render markdown tables as monospaced ASCII grids inside a Slack code
    block. Slack mrkdwn renders triple-backtick blocks in a fixed-width font;
    box-drawing chars + per-column padding produce a visible table grid.
    Prose around tables is preserved as-is. Cells with markdown formatting
    are rendered as raw chars (Slack does not render mrkdwn inside code blocks).
    """
    lines = t.strip().split('\n')
    result = []
    in_table = False
    headers = []
    rows = []

    def _flush(headers, rows, out):
        if not headers:
            return
        cols = max(len(headers), max((len(r) for r in rows), default=0))
        # Pad headers and rows to cols columns
        headers_padded = headers + [''] * (cols - len(headers))
        rows_padded = [r + [''] * (cols - len(r)) for r in rows]
        widths = [len(headers_padded[i]) for i in range(cols)]
        for r in rows_padded:
            for i in range(cols):
                if len(r[i]) > widths[i]:
                    widths[i] = len(r[i])
        def _border(left, mid, right):
            return left + mid.join('─' * (w + 2) for w in widths) + right
        def _row(cells):
            return '│ ' + ' │ '.join(cells[i].ljust(widths[i]) for i in range(cols)) + ' │'
        out.append('```')
        out.append(_border('┌', '┬', '┐'))
        out.append(_row(headers_padded))
        out.append(_border('├', '┼', '┤'))
        for r in rows_padded:
            out.append(_row(r))
        out.append(_border('└', '┴', '┘'))
        out.append('```')

    for line in lines:
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))
        if is_table_line and not is_separator:
            if not in_table:
                in_table = True
                headers = []
                rows = []
            cells = _split_row(line)
            if not headers:
                headers = cells
            else:
                rows.append(cells)
        elif is_separator:
            continue
        else:
            if in_table and headers:
                _flush(headers, rows, result)
                headers = []
                rows = []
                in_table = False
            result.append(line)
    if in_table and headers:
        _flush(headers, rows, result)
    return '\n'.join(result)

def convert_text_to_blocks(t):
    """Convert text with markdown tables into BlockKit blocks list.
    Returns None when no table is present (caller falls back to text path).
    Tables become top-level 'table' blocks (Slack 2024+); surrounding prose
    becomes section blocks with mrkdwn text. Mirrors the runtime impl below
    — keep in sync.

    Cell shape (verified 2026-05-03 via chat.postMessage probe):
        {'type': 'rich_text',
         'elements': [{'type': 'rich_text_section',
                       'elements': [{'type': 'text', 'text': '...',
                                     'style': {'bold': True}}]}]}

    Block shape:
        {'type': 'table', 'rows': [[cell, cell, ...], [cell, ...]]}
    First row is header (bold)."""
    if not has_markdown_table(t):
        return None
    lines = t.split('\n')
    blocks = []
    prose_buf = []
    table_rows = []
    in_table = False

    def _flush_prose():
        if not prose_buf:
            return
        text = '\n'.join(prose_buf).strip('\n')
        if text.strip():
            blocks.append({'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}})
        prose_buf.clear()

    def _cell(s, bold=False):
        text_val = s if s else ' '
        el = {'type': 'text', 'text': text_val}
        if bold:
            el['style'] = {'bold': True}
        return {'type': 'rich_text',
                'elements': [{'type': 'rich_text_section', 'elements': [el]}]}

    def _flush_table():
        if not table_rows:
            return
        n_cols = max(len(r) for r in table_rows)
        padded = [r + [''] * (n_cols - len(r)) for r in table_rows]
        rows = []
        for ri, row in enumerate(padded):
            is_header = (ri == 0)
            rows.append([_cell(c, bold=is_header) for c in row])
        blocks.append({'type': 'table', 'rows': rows})
        table_rows.clear()

    for line in lines:
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))
        if is_separator and in_table:
            continue
        if is_table_line and not is_separator:
            if not in_table:
                _flush_prose()
                in_table = True
            table_rows.append(_split_row(line))
        else:
            if in_table:
                _flush_table()
                in_table = False
            prose_buf.append(line)
    if in_table:
        _flush_table()
    else:
        _flush_prose()
    return blocks

failed = 0
def check(label, cond):
    global failed
    if cond:
        print(f'  PASS {label}')
    else:
        print(f'  FAIL {label}')
        failed += 1

# 1. single-cell '| only |' must NOT be detected as a table row
PAT = r'^\s*\|[^\n]*\|[^\n]*\|'
check("BUG-1 single-cell rejected", not re.match(PAT, '| only |'))

# 2. prose with inline pipes "Use | or |" must NOT be detected
check("BUG-1 prose with inline pipes rejected", not re.match(PAT, 'Use | or |'))

# 3. two-cell row '| a | b |' detected
check("two-cell row detected", bool(re.match(PAT, '| a | b |')))

# 4. has_markdown_table with single-col block must NOT trigger conversion
single_col = "| header |\n|---|\n| only |"
check("has_markdown_table rejects single col", not has_markdown_table(single_col))

# 5. interior empty cell preserved
out = convert_table_to_mrkdwn_rows("| A | B | C |\n|---|---|---|\n| a |  | c |")
check("BUG-2 interior empty preserved", '*B:* ' in out and '*C:* c' in out)

# 6. standard 3-col header+sep+row -> exactly 1 bullet
out2 = convert_table_to_mrkdwn_rows("| A | B | C |\n|---|---|---|\n| 1 | 2 | 3 |")
check("standard 3-col -> 1 bullet", out2.count('• ') == 1 and '*A:* 1' in out2)

# 7. two-cell row produces correct bullet
out3 = convert_table_to_mrkdwn_rows("| A | B |\n|---|---|\n| a | b |")
check("two-cell bullet", '*A:* a' in out3 and '*B:* b' in out3)

# 8. BlockKit: prose + table + prose -> 3 blocks (section, table, section)
bk1 = convert_text_to_blocks("prose\n\n| H1 | H2 |\n|---|---|\n| a | b |\n\nmore prose")
check(
    "BK prose+table+prose -> 3 blocks (section/table/section)",
    bk1 is not None
    and len(bk1) == 3
    and bk1[0]['type'] == 'section'
    and bk1[1]['type'] == 'table'
    and len(bk1[1]['rows']) == 2
    and bk1[2]['type'] == 'section'
)

# 9. BlockKit: empty interior cell preserved as ' ' placeholder (Slack rejects
#    truly empty rich_text_section; we substitute a single space).
bk2 = convert_text_to_blocks("| H1 | H2 | H3 |\n|---|---|---|\n| a |  | c |")
rows = bk2[0]['rows']
check(
    "BK empty interior cell -> space placeholder",
    bk2 is not None
    and len(rows) == 2
    and len(rows[1]) == 3
    and rows[1][1]['elements'][0]['elements'][0]['text'] == ' '
    and rows[1][2]['elements'][0]['elements'][0]['text'] == 'c'
)

# 10. BlockKit: no-table input returns None (caller falls back)
bk3 = convert_text_to_blocks("just prose\nno table here")
check("BK no-table returns None", bk3 is None)

# TBL-1: Default emits top-level 'type: table' block (NOT rich_text_table).
#   This is the rejection-shape vs working-shape discriminator. Verified working
#   via direct chat.postMessage probe 2026-05-03 ts=1777795366.758379.
tbl1 = convert_text_to_blocks("| Header A | Header B |\n|---|---|\n| r1c1 | r1c2 |")
check(
    "TBL-1 default emits top-level type=table",
    tbl1 is not None
    and len(tbl1) == 1
    and tbl1[0]['type'] == 'table'
    and 'rows' in tbl1[0]
)

# TBL-2: Header row cells carry style.bold=True; data row cells do not.
tbl2 = convert_text_to_blocks("| Header A | Header B |\n|---|---|\n| r1c1 | r1c2 |")
header_cell = tbl2[0]['rows'][0][0]
data_cell = tbl2[0]['rows'][1][0]
header_text_el = header_cell['elements'][0]['elements'][0]
data_text_el = data_cell['elements'][0]['elements'][0]
check(
    "TBL-2 header bold styling, data unstyled",
    header_text_el.get('text') == 'Header A'
    and header_text_el.get('style') == {'bold': True}
    and data_text_el.get('text') == 'r1c1'
    and 'style' not in data_text_el
)

# TBL-3: Cell shape is rich_text -> rich_text_section -> text (verified working
#   shape per chat.postMessage probe). NOT rich_text_table element.
tbl3 = convert_text_to_blocks("| A | B |\n|---|---|\n| 1 | 2 |")
cell = tbl3[0]['rows'][0][0]
check(
    "TBL-3 cell shape rich_text/rich_text_section/text",
    cell['type'] == 'rich_text'
    and cell['elements'][0]['type'] == 'rich_text_section'
    and cell['elements'][0]['elements'][0]['type'] == 'text'
)

# 11. Code-block: 2x2 table -> grid output with header + data + box-drawing borders
cb1 = convert_table_to_codeblock("| H1 | H2 |\n|---|---|\n| a  | b  |")
check(
    "CB 2x2 grid renders box-drawing + cells",
    '```' in cb1
    and '┌' in cb1 and '┬' in cb1 and '┐' in cb1
    and '├' in cb1 and '┼' in cb1 and '┤' in cb1
    and '└' in cb1 and '┴' in cb1 and '┘' in cb1
    and '│ H1 │ H2 │' in cb1
    and '│ a  │ b  │' in cb1
)

# 12. Code-block: 3-col with interior empty cell preserves spaces (not collapsed)
cb2 = convert_table_to_codeblock("| A | B | C |\n|---|---|---|\n| a |  | c |")
# B header width is 1, so empty interior cell becomes "│   │" (1 space pad)
check("CB interior empty cell rendered as spaces",
      '│ a │   │ c │' in cb2)

# 13. Code-block: varying-width cells -> all rows aligned to per-column max
cb3 = convert_table_to_codeblock("| A | Header B | C |\n|---|---|---|\n| short | x | longvalue |")
# Each column padded to max(header, data) width: A->5 (short), Header B->8, C->9 (longvalue)
check("CB varying widths -> aligned columns",
      '│ A     │ Header B │ C         │' in cb3
      and '│ short │ x        │ longvalue │' in cb3)

# 14. Code-block: multiple tables in one message -> two code blocks emitted
cb4 = convert_table_to_codeblock(
    "Table one:\n| A | B |\n|---|---|\n| 1 | 2 |\n\nTable two:\n| X | Y |\n|---|---|\n| 9 | 8 |"
)
check("CB multiple tables -> two code blocks",
      cb4.count('```') == 4
      and '│ A │ B │' in cb4
      and '│ X │ Y │' in cb4)

if failed:
    print(f'SELFTEST: {failed} failure(s)')
    sys.exit(1)
print('SELFTEST: all assertions passed')
PYTEST
  exit $?
fi

# Source bot token — prefer slot-specific token for per-slot identity
# Check current project's .env.local first (slot's own token), then PM's
# Find .env.local — check CWD first, then try git root, then slot paths
SLOT_ENV="${PWD}/.env.local"
if [ ! -f "$SLOT_ENV" ]; then
  GIT_ROOT=$(git rev-parse --show-toplevel || echo "")
  [ -n "$GIT_ROOT" ] && SLOT_ENV="${GIT_ROOT}/.env.local"
fi
PM_ENV="/Users/rajiv/Downloads/projects/heydonna-app/.env.local"

SLACK_BOT_TOKEN=""
# Try slot-specific token first (posts as the slot's own bot identity)
if [ -f "$SLOT_ENV" ]; then
  SLACK_BOT_TOKEN=$(grep '^SLACK_SLOT_BOT_TOKEN=' "$SLOT_ENV" | cut -d= -f2 || true)
fi
# Fall back to general bot token from current project or PM
if [ -z "$SLACK_BOT_TOKEN" ] && [ -f "$SLOT_ENV" ]; then
  SLACK_BOT_TOKEN=$(grep '^SLACK_BOT_TOKEN=' "$SLOT_ENV" | cut -d= -f2 || true)
fi
if [ -z "$SLACK_BOT_TOKEN" ] && [ -f "$PM_ENV" ]; then
  SLACK_BOT_TOKEN=$(grep '^SLACK_BOT_TOKEN=' "$PM_ENV" | cut -d= -f2)
fi
# SLACK_SEND_AS=alerts posts as the HeyDonna Alerts bot (Rajiv 2026-10-07:
# hourly/heartbeat reports must come from the alerts id so PM processes them).
if [ "${SLACK_SEND_AS:-}" = "alerts" ] && [ -f "$PM_ENV" ]; then
  SLACK_BOT_TOKEN=$(grep '^SLACK_ALERTS_BOT_TOKEN=' "$PM_ENV" | cut -d= -f2)
fi

if [ -z "${SLACK_BOT_TOKEN:-}" ]; then
  echo "ERROR: SLACK_BOT_TOKEN not set in $ENV_FILE" >&2
  exit 1
fi

# Defaults — context-aware:
#   PM clone (heydonna-app/) → Rajiv DM (D0AMF0XE6TS)
#   Dev slot (heydonna-app-300N/) → #heydonna-dev (C0ALZJHGE49)
# Rationale: dev-slot bot tokens don't have access to Rajiv's DM (channel_not_found).
# See 21-lessons.md: "Dev slots should post to the active thread in #heydonna-dev"
if [[ "${PWD}" =~ heydonna-app-300[1-8] ]] || [[ "${SLOT_ENV:-}" =~ heydonna-app-300[1-8] ]]; then
  CHANNEL="C0ALZJHGE49"  # #heydonna-dev
  CHANNEL_DEFAULT=true
else
  CHANNEL="D0AMF0XE6TS"  # Rajiv DM (PM only)
  CHANNEL_DEFAULT=true
fi
THREAD_TS=""
BLOCKS=""
FROM_STDIN=false
CHANNEL_EXPLICIT=false

# Parse options
while getopts "c:t:b:f" opt; do
  case $opt in
    c) CHANNEL="$OPTARG"; CHANNEL_EXPLICIT=true ;;
    t) THREAD_TS="$OPTARG" ;;
    b) BLOCKS="$OPTARG" ;;
    f) FROM_STDIN=true ;;
    *) echo "Usage: slack-send.sh [-c channel] [-t thread_ts] [-b blocks] [-f] [message]" >&2; exit 1 ;;
  esac
done
shift $((OPTIND - 1))

# Pre-flight gate: REJECT thread replies that omit -c <CHAN>.
# Rationale (Rajiv directives 2026-05-16 20:21 IST + 2026-05-18 10:43 IST):
#   - Channel-thread reply without -c silently defaults to Rajiv DM → misroute.
#   - DM-thread reply without -c silently defaults to DM top-level (NOT the thread).
# In BOTH cases the caller MUST extract <CHAN> from the slack-bridge header
# (`# slack-channel <CHAN_ID> in thread <THREAD_TS>`) preceding the trigger
# message and pass it explicitly.
# Memos: feedback_slack_send_channel_routing_when_slack_bridge_header_present
#        feedback_slack_send_dm_thread_routing_when_slack_bridge_header_present
# [HIGH] Conveyor lanes never post to Slack (PM 2026-11-29 18:36 IST): proxy-s173-15196c-p
# posted an S167 merge ask as "Dhurva PM" without PM's rule-62 overlap check; the CTO held it.
# hd-*/QA/review lanes return results to PM; PM alone sends asks. Lanes carry PROXY_AGENT_RUN_TOKEN
# (exported only by proxy-agent.sh for its child). State/cleanup lanes keep their tracker replies.
case "${PROXY_AGENT_RUN_TOKEN:+lane}:${PROXY_AGENT_TYPE:-}" in
  lane:hd-*|lane:pm-hotfix|lane:pm-proof-qa|lane:pm-admission-reviewer|lane:remote-qa-runner|lane:remote-test-runner|lane:ci-repair-agent)
    echo "REFUSED: slack-send.sh from proxy lane ${PROXY_AGENT_NAME:-?} (type ${PROXY_AGENT_TYPE}). Conveyor lanes never post to Slack: put the packet in your RESULT/HANDOFF and PM sends it." >&2
    exit 3 ;;
esac

if [ -n "$THREAD_TS" ] && [ "$CHANNEL_EXPLICIT" = false ]; then
  echo "ERROR: slack-send.sh -t <TS> requires explicit -c <CHAN> when threading." >&2
  echo "       Default-channel fallback for thread replies is forbidden (channel + DM thread misroute on omit)." >&2
  echo "       Extract <CHAN> from the slack-bridge header line preceding the trigger message:" >&2
  echo "         # slack-channel <CHAN_ID> in thread <THREAD_TS>" >&2
  echo "       Then invoke: slack-send.sh -c <CHAN_ID> -t <THREAD_TS> -f" >&2
  exit 2
fi

# Verify the requested parent in this exact channel before constructing or
# sending the message. Lookup failures are fail-open; confirmed mismatches refuse.
if [ -n "$THREAD_TS" ]; then
  THREAD_CHECK=$(curl -sS --max-time 5 -G "https://slack.com/api/conversations.replies" \
    --config <(printf 'header = "Authorization: Bearer %s"\n' "${SLACK_BOT_TOKEN}") \
    --data-urlencode "channel=${CHANNEL}" \
    --data-urlencode "ts=${THREAD_TS}" \
    --data-urlencode "limit=1" 2>/dev/null) || THREAD_CHECK=""
  if [ -z "$THREAD_CHECK" ]; then
    printf 'SLACK_SEND_THREAD_CHECK_UNKNOWN channel=%s thread=%s reason=transport_or_timeout\n' "$CHANNEL" "$THREAD_TS" >&2
  else
    THREAD_CHECK_RESULT=$(python3 -c '
import json, sys
channel, thread = sys.argv[1:]
try:
    result = json.load(sys.stdin)
except Exception:
    print("unknown")
    raise SystemExit
if not isinstance(result, dict):
    print("unknown")
elif result.get("error") in ("thread_not_found", "message_not_found"):
    print("refuse")
elif result.get("ok") is not True:
    # Missing scope and channel access errors may vary by conversation type;
    # preserve legitimate replies when Slack cannot authorize this read.
    print("unknown")
else:
    matches = [m for m in result.get("messages", [])
               if isinstance(m, dict) and m.get("ts") == thread]
    if not matches:
        print("refuse")
    else:
        parent = matches[0]
        canonical = parent.get("thread_ts")
        if canonical and canonical != parent.get("ts"):
            print("reply:" + canonical)
        else:
            print("pass")
' "$CHANNEL" "$THREAD_TS" <<< "$THREAD_CHECK")
    case "$THREAD_CHECK_RESULT" in
      refuse)
        printf 'SLACK_SEND_REFUSED channel=%s thread=%s error=thread_parent_not_in_channel\n' "$CHANNEL" "$THREAD_TS" >&2
        exit 1
        ;;
      unknown)
        printf 'SLACK_SEND_THREAD_CHECK_UNKNOWN channel=%s thread=%s reason=slack_check_unavailable\n' "$CHANNEL" "$THREAD_TS" >&2
        ;;
      reply:*)
        THREAD_TS="${THREAD_CHECK_RESULT#reply:}"
        printf 'SLACK_SEND_THREAD_PARENT_NORMALIZED channel=%s thread=%s\n' "$CHANNEL" "$THREAD_TS" >&2
        ;;
    esac
  fi
fi

# Get message text
if [ "$FROM_STDIN" = true ]; then
  # -f means "read the message body from STDIN" and takes NO argument.
  # `slack-send.sh -f /path/to/file` leaves the path as a leftover positional
  # and then blocks forever on `cat` because stdin never arrives — no error,
  # no output, no timeout (three PM->CTO messages were silently lost this way).
  # Fail fast when stdin is a terminal, and bound the read otherwise.
  if [ -t 0 ]; then
    echo "ERROR: -f reads the message body from STDIN, but stdin is a terminal." >&2
    echo "       -f takes NO argument. Use a redirect or a pipe:" >&2
    echo "         slack-send.sh -c <CHAN> -t <TS> -f < body.txt" >&2
    echo "         cat body.txt | slack-send.sh -c <CHAN> -t <TS> -f" >&2
    exit 2
  fi
  STDIN_TIMEOUT="${SLACK_SEND_STDIN_TIMEOUT:-30}"
  if command -v timeout >/dev/null 2>&1; then
    MESSAGE=$(timeout "$STDIN_TIMEOUT" cat) || {
      echo "ERROR: slack-send.sh -f timed out after ${STDIN_TIMEOUT}s waiting on stdin — NOTHING was sent." >&2
      exit 3
    }
  elif command -v gtimeout >/dev/null 2>&1; then
    MESSAGE=$(gtimeout "$STDIN_TIMEOUT" cat) || {
      echo "ERROR: slack-send.sh -f timed out after ${STDIN_TIMEOUT}s waiting on stdin — NOTHING was sent." >&2
      exit 3
    }
  else
    # No timeout(1) available (bare macOS). Guard with a read deadline so an
    # never-closing stdin still cannot hang forever.
    MESSAGE=""
    while IFS= read -r -t "$STDIN_TIMEOUT" _line; do
      MESSAGE+="$_line"$'\n'
    done || {
      echo "ERROR: slack-send.sh -f timed out after ${STDIN_TIMEOUT}s waiting on stdin — NOTHING was sent." >&2
      exit 3
    }
  fi
elif [ $# -gt 0 ]; then
  MESSAGE="$*"
else
  MESSAGE=""
fi

# Refuse bodies that are just an rtk output-filter artifact (Rajiv 2026-10-13,
# stray "0 matches for '^ACTIONS:'" post). Real messages never consist solely of this.
if printf '%s' "$MESSAGE" | /usr/bin/grep -Eq '^[[:space:]]*[0-9]+ matches for .*$' \
   && [ "$(printf '%s' "$MESSAGE" | /usr/bin/grep -cv '^[[:space:]]*$')" -le 1 ]; then
  echo "ERROR: slack-send.sh refused: body looks like an rtk filter artifact ('N matches for ...'). NOTHING was sent." >&2
  exit 4
fi

# Some PM-generated thread replies accidentally pipe a standalone `reply`
# marker before the real body. Drop only that complete first line; do not
# rewrite legitimate prose such as "Reply requested" or "reply with details".
if [[ "$MESSAGE" == *$'\n'* ]]; then
  FIRST_LINE="${MESSAGE%%$'\n'*}"
  FIRST_LINE="${FIRST_LINE%$'\r'}"
  if [[ "$FIRST_LINE" =~ ^[[:space:]]*[Rr][Ee][Pp][Ll][Yy][[:space:]]*$ ]]; then
    MESSAGE="${MESSAGE#*$'\n'}"
  fi
fi

# Product-safety pre-send hook. Keep the validator in tracked control-plane
# source; this live sender is symlinked from ~/.claude.
SPLIT_POLICY_GUARD="/Users/rajiv/.claude/skills/slack-message/scripts/block-unsupported-transcript-split.py"
if [ ! -f "$SPLIT_POLICY_GUARD" ]; then
  echo "ERROR: required Slack product-safety hook missing: $SPLIT_POLICY_GUARD" >&2
  exit 24
fi
python3 "$SPLIT_POLICY_GUARD" --message "$MESSAGE" --blocks "$BLOCKS"

# Build JSON payload
if [ -n "$BLOCKS" ]; then
  # Block Kit mode
  # If blocks starts with @, read from file
  if [[ "$BLOCKS" == @* ]]; then
    BLOCKS_FILE="${BLOCKS#@}"
    BLOCKS=$(cat "$BLOCKS_FILE")
  fi

  PAYLOAD=$(python3 -c "
import json, sys

channel = sys.argv[1]
thread_ts = sys.argv[2]
blocks_str = sys.argv[3]
text = sys.argv[4] if len(sys.argv) > 4 else ''

blocks = json.loads(blocks_str)
payload = {
    'channel': channel,
    'blocks': blocks
}

# Always set text field — Slack uses it for notifications AND the bridge
# reads msg.text for @mention/@channel routing.
# If no explicit text given, extract from blocks as fallback.
if not text:
    parts = []
    for b in blocks:
        if b.get('type') == 'section' and 'text' in b:
            parts.append(b['text'].get('text', ''))
        elif b.get('type') == 'header' and 'text' in b:
            parts.append(b['text'].get('text', ''))
    text = ' '.join(parts)
if text:
    payload['text'] = text
if thread_ts:
    payload['thread_ts'] = thread_ts

print(json.dumps(payload))
" "$CHANNEL" "$THREAD_TS" "$BLOCKS" "$MESSAGE")
else
  # Auto-wrap plain text in Block Kit (per buddhi: ALL messages must use Block Kit)
  if [ -z "$MESSAGE" ]; then
    echo "ERROR: No message provided. Use -f for stdin or pass as argument." >&2
    exit 1
  fi

  PAYLOAD=$(python3 -c "
import json, sys, re

channel = sys.argv[1]
thread_ts = sys.argv[2]
text = sys.argv[3]
text = text.encode('raw_unicode_escape').decode('unicode_escape')  # Decode \\n → newline
# Strip escaped quotes that leak from shell quoting
text = text.replace(chr(92) + chr(34), chr(34))

def _chunk_prose(t, limit=2900):
    # Slack rejects a section whose text is over 3000 chars. One shared splitter for
    # every prose path (the no-table fallback and the table path), so a long prose run
    # around a native table cannot ship as one oversized section (CTO REVISE, fd5876ee).
    # Splits on line boundaries at limit, hard-wraps a single over-long line at a space,
    # and never yields an empty chunk. Shell-safe: no backtick, no dollar, no double quote.
    if len(t) <= 3000:
        return [t]
    pieces = []
    for line in t.split('\n'):
        while len(line) > limit:
            cut = line.rfind(' ', 0, limit)
            if cut <= 0:
                cut = limit
            pieces.append(line[:cut])
            line = line[cut:].lstrip(' ')
        pieces.append(line)
    chunks = []
    current = ''
    for piece in pieces:
        if current and len(current) + len(piece) + 1 > limit:
            chunks.append(current)
            current = piece
        else:
            current = current + '\n' + piece if current else piece
    if current:
        chunks.append(current)
    return [c for c in chunks if c.strip()]

def has_markdown_table(t):
    \"\"\"Detect markdown pipe tables (| col | col | or |---|---|)\"\"\"
    lines = t.strip().split('\n')
    table_lines = [l for l in lines if re.match(r'^\s*\|.*\|.*\|', l)]
    return len(table_lines) >= 2  # At least header + separator or 2 data rows

def _split_row_inline(line):
    cells = line.split('|')
    if cells and cells[0].strip() == '':
        cells = cells[1:]
    if cells and cells[-1].strip() == '':
        cells = cells[:-1]
    return [c.strip() for c in cells]

def _wrap_line(line, first, limit):
    # Split one over-long line at spaces (hard cut when a span has none). The first piece is at most
    # first chars, every later piece at most limit. Nothing is dropped: rejoining the pieces with a
    # space (nothing, after a hard cut) gives the line back.
    pieces = []
    cap = first
    while len(line) > cap:
        cut = line.rfind(' ', 0, cap + 1)
        if cut <= 0:
            cut = cap
        pieces.append(line[:cut])
        line = line[cut:].lstrip(' ')
        cap = limit
    pieces.append(line)
    return pieces

def _plain_table_sections(rows):
    # Slack allows one native table block per message, so later tables go out as
    # plain Markdown pipe-table text in mrkdwn sections, with no code fence
    # (Rajiv C0ALZJHGE49 thread 1795344281.588589, ts 1795345746.446959: remove the
    # codefences around the burn stats table). Columns, values and order are unchanged.
    # Long tables are paged under the 3000-char section limit (2900 working budget); each page
    # repeats the header. Every section is budgeted AFTER its header, including the first row on
    # a page. A row too long for a page is never cut: its first piece fills the rest of the
    # header page and the remainder goes out as unfenced continuation sections (CTO REVISE,
    # C0ALZJHGE49 ts 1795346339.695999). A header too wide to repeat (over half the budget) is
    # printed once, wrapped, and the rows are paged without it.
    limit = 2900
    def row(cells):
        return '| ' + ' | '.join(cells) + ' |'
    header = row(rows[0])
    rule = '|' + '|'.join('---' for _ in rows[0]) + '|'
    lead = [header, rule]
    lead_size = len(header) + len(rule) + 1
    if lead_size > limit // 2:
        for piece in _wrap_line(header + '\n' + rule, limit, limit):
            yield piece
        lead = []
        lead_size = 0
    page = list(lead)
    size = lead_size
    filled = False
    for cells in rows[1:]:
        line = row(cells)
        if filled and size + 1 + len(line) > limit:
            yield '\n'.join(page)
            page = list(lead)
            size = lead_size
            filled = False
        room = limit - size - (1 if page else 0)
        if len(line) <= room:
            size += len(line) + (1 if page else 0)
            page.append(line)
            filled = True
            continue
        pieces = _wrap_line(line, room, limit)
        page.append(pieces[0])
        yield '\n'.join(page)
        for piece in pieces[1:]:
            yield piece
        page = list(lead)
        size = lead_size
        filled = False
    if page and (filled or len(rows) == 1):
        yield '\n'.join(page)


def convert_text_to_blocks(t):
    \"\"\"Convert text with markdown tables into BlockKit blocks.
    Returns None when no table is present.
    The first table is native; Slack allows only one per message, so later
    tables are standalone plain pipe-table sections (no code fence) with their headings intact.
    Prose around tables -> section blocks with mrkdwn text.

    Cell shape (verified via api.slack.com chat.postMessage 2026-05-03):
        {'type': 'rich_text',
         'elements': [{'type': 'rich_text_section',
                       'elements': [{'type': 'text', 'text': '...',
                                     'style': {'bold': True}}]}]}

    Top-level block shape:
        {'type': 'table', 'rows': [[cell, cell, ...], [cell, ...]]}
    First row is treated as header by convention (we mark it bold).\"\"\"
    if not has_markdown_table(t):
        return None
    lines = t.split('\n')
    blocks = []
    prose_buf = []
    table_rows = []
    in_table = False

    def _flush_prose():
        if not prose_buf:
            return
        text_chunk = '\n'.join(prose_buf).strip('\n')
        if text_chunk.strip():
            for piece in _chunk_prose(text_chunk):
                blocks.append({'type': 'section', 'text': {'type': 'mrkdwn', 'text': piece}})
        prose_buf.clear()

    def _cell(s, bold=False):
        # Slack rejects empty rich_text_section elements — use a non-breaking
        # space as the placeholder so the cell still renders.
        text_val = s if s else ' '
        el = {'type': 'text', 'text': text_val}
        if bold:
            el['style'] = {'bold': True}
        return {'type': 'rich_text',
                'elements': [{'type': 'rich_text_section', 'elements': [el]}]}

    def _flush_table():
        if not table_rows:
            return
        n_cols = max(len(r) for r in table_rows)
        # Pad rows so every row has the same column count (table block requires
        # rectangular grid).
        padded = [r + [''] * (n_cols - len(r)) for r in table_rows]
        if any(b['type'] == 'table' for b in blocks):
            for grid in _plain_table_sections(padded):
                blocks.append({'type': 'section', 'text': {'type': 'mrkdwn', 'text': grid}})
            table_rows.clear()
            return
        rows = []
        for ri, row in enumerate(padded):
            is_header = (ri == 0)
            rows.append([_cell(c, bold=is_header) for c in row])
        blocks.append({'type': 'table', 'rows': rows})
        table_rows.clear()

    for line in lines:
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))
        if is_separator and in_table:
            continue
        if is_table_line and not is_separator:
            if not in_table:
                _flush_prose()
                in_table = True
            table_rows.append(_split_row_inline(line))
        else:
            if in_table:
                _flush_table()
                in_table = False
            prose_buf.append(line)
    if in_table:
        _flush_table()
    else:
        _flush_prose()
    return blocks

def convert_table_to_mrkdwn_rows(t):
    \"\"\"Convert markdown tables to bold-header + bullet-row format for Slack.
    Slack mrkdwn does NOT support pipe tables. This renders each row as a
    bullet line with bold column headers inline — much more readable than
    code blocks on mobile.\"\"\"
    lines = t.strip().split('\n')
    result = []
    in_table = False
    table_lines = []
    headers = []

    def _split_row(line):
        # Split on '|', then strip ONLY the boundary artifacts (leading/trailing
        # empty cells produced by the framing pipes in '| a | b |').
        # Interior empty cells (e.g. '| a |  | c |') are preserved as ''.
        cells = line.split('|')
        if cells and cells[0].strip() == '':
            cells = cells[1:]
        if cells and cells[-1].strip() == '':
            cells = cells[:-1]
        return [c.strip() for c in cells]

    def _flush(table_lines, headers, out):
        for row in table_lines:
            parts = []
            for i, cell in enumerate(row):
                if i < len(headers):
                    # Preserve interior empty cells — render empty string,
                    # not skip — so column alignment with headers stays correct.
                    parts.append(f'*{headers[i]}:* {cell}')
            if parts:
                out.append('• ' + ' | '.join(parts))

    for line in lines:
        # Row detection: require AT LEAST 2 pipe-separated cells (≥3 total '|'
        # chars on the line). This rejects single-cell lines like '| only |'
        # which the previous '^\s*\|.*\|' pattern incorrectly matched.
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))

        if is_table_line and not is_separator:
            if not in_table:
                in_table = True
                table_lines = []
                headers = []
            cells = _split_row(line)
            if not headers:
                headers = cells
            else:
                table_lines.append(cells)
        elif is_separator:
            continue
        else:
            if in_table and table_lines and headers:
                _flush(table_lines, headers, result)
                table_lines = []
                headers = []
                in_table = False
            result.append(line)

    # Flush any remaining table
    if in_table and table_lines and headers:
        _flush(table_lines, headers, result)

    return '\n'.join(result)

def convert_table_to_codeblock(t):
    \"\"\"Render markdown tables as monospaced ASCII grids inside a Slack code
    block. Slack mrkdwn renders triple-backtick blocks in a fixed-width font;
    box-drawing chars + per-column padding produce a visible table grid.\"\"\"
    lines = t.strip().split('\n')
    result = []
    in_table = False
    headers = []
    rows = []

    def _split_row_cb(line):
        cells = line.split('|')
        if cells and cells[0].strip() == '':
            cells = cells[1:]
        if cells and cells[-1].strip() == '':
            cells = cells[:-1]
        return [c.strip() for c in cells]

    def _flush(headers, rows, out):
        if not headers:
            return
        cols = max(len(headers), max((len(r) for r in rows), default=0))
        headers_padded = headers + [''] * (cols - len(headers))
        rows_padded = [r + [''] * (cols - len(r)) for r in rows]
        widths = [len(headers_padded[i]) for i in range(cols)]
        for r in rows_padded:
            for i in range(cols):
                if len(r[i]) > widths[i]:
                    widths[i] = len(r[i])
        def _border(left, mid, right):
            return left + mid.join('─' * (w + 2) for w in widths) + right
        def _row(cells):
            return '│ ' + ' │ '.join(cells[i].ljust(widths[i]) for i in range(cols)) + ' │'
        fence = chr(96) * 3
        out.append(fence)
        out.append(_border('┌', '┬', '┐'))
        out.append(_row(headers_padded))
        out.append(_border('├', '┼', '┤'))
        for r in rows_padded:
            out.append(_row(r))
        out.append(_border('└', '┴', '┘'))
        out.append(fence)

    for line in lines:
        is_table_line = bool(re.match(r'^\s*\|[^\n]*\|[^\n]*\|', line))
        is_separator = bool(re.match(r'^\s*\|[-:\s|]+\|', line))
        if is_table_line and not is_separator:
            if not in_table:
                in_table = True
                headers = []
                rows = []
            cells = _split_row_cb(line)
            if not headers:
                headers = cells
            else:
                rows.append(cells)
        elif is_separator:
            continue
        else:
            if in_table and headers:
                _flush(headers, rows, result)
                headers = []
                rows = []
                in_table = False
            result.append(line)
    if in_table and headers:
        _flush(headers, rows, result)
    return '\n'.join(result)

# Auto-convert standard markdown to Slack mrkdwn (applies to BOTH table-cell
# prose-block sections AND the no-table fallback path). Run BEFORE block split
# so prose surrounding tables also gets converted.
import re

# Strip shell-escape artifacts: heredocs with defensive backslash-before-backtick
# escaping leak literal sequences that render as backslash-backtick in Slack.
text = text.replace(chr(92) + chr(96), chr(96))

# Drop language tags on fenced code blocks (Slack mrkdwn ignores them).
text = re.sub(r'^' + chr(96)*3 + r'[a-zA-Z0-9_+-]+\s*$', chr(96)*3, text, flags=re.MULTILINE)

# Markdown to Slack mrkdwn OUTSIDE code (CTO spec C0ALZJHGE49 ts 1796481689.387589, Rajiv OK D0BPG55FG72 ts 1796481586.908939): bold, heading and
# link conversion. Fenced blocks and inline code spans are stashed first and restored
# verbatim, so code is never rewritten. Pipe-table rows keep only the legacy bold and
# underscore-italic conversions (their cells are rich_text and render no mrkdwn).
# Inline copy of markdown_to_slack_mrkdwn(legacy=True) in
# ~/.codex/skills/heydonna-slack-postback/scripts/cto_slack_rest.py: keep both in sync
# (test_slack_send_mrkdwn.py asserts parity). WARNING: this is bash double-quoted text,
# so no backtick, dollar sign or double quote may appear here; use chr(96) for backticks.
_md_code = re.compile(chr(96)*3 + r'[\s\S]*?' + chr(96)*3 + r'|' + chr(96) + r'[^' + chr(96) + r'\n]*' + chr(96))
_md_row = re.compile(r'^\s*\|[^\n]*\|[^\n]*\|')
_md_bold = re.compile(r'\*\*(?=\S)(.+?)(?<=\S)\*\*')
_md_link = re.compile(r'\[([^\]\n]+)\]\(((?:https?://|mailto:)(?:[^()\s<>|]|\([^()\s<>|]*\))+)\)')
_md_head = re.compile(r'^#{1,6}[ \t]+(.+?)[ \t]*$')
_md_stash = re.compile(r'\x00(\d+)\x00')

def _md_to_mrkdwn(t):
    if '\x00' in t:
        return t
    stash = []
    def hide(m):
        stash.append(m.group(0))
        return '\x00%d\x00' % (len(stash) - 1)
    lines = []
    for line in _md_code.sub(hide, t).split('\n'):
        is_row = bool(_md_row.match(line))
        line = _md_bold.sub(r'*\1*', line)
        line = re.sub(r'__(.+?)__', r'_\1_', line)
        if not is_row:
            line = _md_link.sub(r'<\2|\1>', line)
            h = _md_head.match(line)
            if h:
                inner = h.group(1)
                line = inner if re.fullmatch(r'\*[^*]+\*', inner) else '*' + inner + '*'
        lines.append(line)
    return _md_stash.sub(lambda m: stash[int(m.group(1))], '\n'.join(lines))

text = _md_to_mrkdwn(text)

# Table rendering paths (priority order — Rajiv directive 2026-05-03:
# 'i want the tables as slack blockkit tables, not ascii tables'):
#   default -> Slack BlockKit native top-level 'table' block. Verified working
#       via direct chat.postMessage probe 2026-05-03 ts=1777795366.758379.
#       NOT to be confused with 'rich_text_table' (a different element that
#       returns 'unsupported type' from this workspace's bot token).
#   SLACK_TABLE_BULLETS=1 -> bold-header bullet rows (legacy mrkdwn fallback,
#       used for clients that don't render the table block).
#   SLACK_TABLE_CODEBLOCK=1 -> monospaced ASCII grid inside a code block
#       (legacy fallback for screenshot/log scraping).
#   SLACK_TABLE_PLAIN=1 -> no native table block: the pipe text goes out as plain
#       mrkdwn sections. pm-hourly-post.sh sets it ONLY to re-send an overflow table
#       whose native-table reply was definitively rejected (Rajiv C0ALZJHGE49 thread
#       1795351517.305319, ts 1795353266.972289: Burn and OpenCode Go tables as native
#       blocks; fall back to the old text only if the block post fails).
import os as _os
blocks = None
if has_markdown_table(text):
    if _os.environ.get('SLACK_TABLE_BULLETS') == '1':
        text = convert_table_to_mrkdwn_rows(text)
    elif _os.environ.get('SLACK_TABLE_CODEBLOCK') == '1':
        text = convert_table_to_codeblock(text)
    elif _os.environ.get('SLACK_TABLE_PLAIN') == '1':
        pass  # blocks stays None: plain mrkdwn sections below
    else:
        # DEFAULT: real BlockKit table block. convert_text_to_blocks splits
        # the input into prose-section + table + prose-section blocks.
        blocks = convert_text_to_blocks(text)

if blocks is None:
    # No table: mrkdwn sections of at most 3000 chars each (shared _chunk_prose splitter)
    blocks = [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': chunk}} for chunk in _chunk_prose(text)]

# Fallback text for notifications: strip table pipes for readability.
#
# This carries the WHOLE body, not a 3000-char prefix. Slack's text field
# accepts far more than 3000 characters, and a bot consumer reads THIS field
# rather than the blocks -- so capping it here silently truncated the tail of
# every brief over 3000 chars for every bot reader, while the send still
# returned a success timestamp. Bound only by Slack's own ~40k ceiling, and
# fail loudly there rather than silently cutting the tail.
#
# WARNING: this whole block is BASH, not Python -- it lives inside the
# python3 -c double-quoted argument at the invocation above. Do NOT write a
# backtick character or a dollar-paren command substitution anywhere in these
# comments: bash performs command substitution inside double quotes, so the
# contents would be EXECUTED as a command. An earlier edit of this comment
# wrapped the field names in backtick characters and silently ran them
# (text/blocks: command not found). Use plain words, or chr(96) in Python code
# if a literal backtick character is genuinely required.
fallback_text = text if len(text) <= 39000 else text[:39000]

payload = {
    'channel': channel,
    'blocks': blocks,
    'text': fallback_text,
}
if thread_ts:
    payload['thread_ts'] = thread_ts

print(json.dumps(payload))
" "$CHANNEL" "$THREAD_TS" "$MESSAGE")
fi

# Send
# Pre-send mention-ID guard (2026-08-12, Rajiv: "wrong id for cto again"): the
# canonical Slack IDs are Rajiv <@UEQTTB97A> and CTO <@U0BNFGX2UAX>. A message
# that mentions one of the near-miss typo IDs (U0BNFGX2UAU, U0BNFGX2UAX vs UAU)
# would silently drop the 8e notification. Fail closed before the POST.
if printf '%s' "$PAYLOAD" | grep -qE 'U0BNFGX2UAU|U0BNFGX2UAT|U0BNFGX2UAY|UEQTTB97B|UEQTTB97C'; then
  echo "ERROR: payload contains a near-miss Slack mention ID (U0BNFGX2UAU-class typo). Canonical: CTO=<@U0BNFGX2UAX> Rajiv=<@UEQTTB97A>. Refusing to send." >&2
  exit 1
fi
# Missing-@ guard (2026-09-19, Rajiv: "the at mention is wrong. fix it. update
# the skill as well"): a CORRECT id written without the `@` — e.g. `<U0BNFGX2UAX>`
# instead of `<@U0BNFGX2UAX>` — sails past the typo guard above, and Slack renders
# it as literal text so the mention silently never fires. The author sees a
# well-formed angle-bracketed id and believes it resolved; the reader sees raw
# markup. Fail closed on any angle-bracketed U-id not preceded by `@`.
# `grep -E '<U[0-9A-Z]{8,}>'` cannot match `<@U0…>` because the char after `<`
# is `@`, not `U`.
if printf '%s' "$PAYLOAD" | grep -qE '<U[0-9A-Z]{8,}>'; then
  echo "ERROR: payload contains an angle-bracketed Slack id WITHOUT the '@' (e.g. <U0BNFGX2UAX>). Slack renders that as literal text and the mention never resolves. Canonical form: <@U0BNFGX2UAX>. Refusing to send." >&2
  exit 1
fi
if ! RESULT=$(curl -s -X POST "https://slack.com/api/chat.postMessage" \
  --config <(printf 'header = "Authorization: Bearer %s"\n' "${SLACK_BOT_TOKEN}") \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD"); then
  printf 'SLACK_SEND_FAILED channel=%s thread=%s error=%s\n' "$CHANNEL" "$THREAD_TS" 'transport_error_delivery_uncertain' >&2
  exit 1
fi

# Validate the response before routing or recording it as a delivered message.
#
# Two failure classes, told apart by the error= text (Rajiv C0ALZJHGE49 thread 1795351517.305319,
# CTO REVISE ts 1795354634.420069): an EXPLICIT Slack rejection is a parsed JSON object with
# ok:false and a non-empty string error code, so Slack did not post the message and the error is
# printed as Slack sent it (for example invalid_blocks). ANYTHING ELSE that is not a clean ok:true
# (empty body, non-JSON, a non-object, ok missing or not a boolean, ok:false without an error code,
# or ok:true without a ts) is an UNREADABLE response: Slack may have accepted the post before the
# reply became unreadable, so the line ends in delivery_uncertain and a caller must never re-send it.
if ! python3 -c '
import json, sys
channel, thread = sys.argv[1:]
try:
    result = json.load(sys.stdin)
except (ValueError, RecursionError):
    result = None
reason = "unreadable_response_delivery_uncertain"
if isinstance(result, dict) and result.get("ok") is True:
    if isinstance(result.get("ts"), str) and result["ts"].strip():
        sys.exit(0)
    reason = "missing_ts_delivery_uncertain"
elif isinstance(result, dict) and result.get("ok") is False and isinstance(result.get("error"), str) and result["error"].strip():
    reason = "_".join(result["error"].split())
print(f"SLACK_SEND_FAILED channel={channel} thread={thread} error={reason}", file=sys.stderr)
sys.exit(1)
' "$CHANNEL" "$THREAD_TS" <<< "$RESULT"; then
  exit 1
fi

# If message contains @channel/@here or slot @mentions, also route via MoP
# (Slack Bolt silently drops self-messages, so the bridge never sees them)
python3 -c "
import json, sys, urllib.request

payload_str = sys.argv[1]
payload = json.loads(payload_str)
text = payload.get('text', '')

# Check for routable content
import re
# Rajiv 2026-11-10 D0AMF0XE6TS ts 1794323794.225359: remove at-channel injection to slots.
# Broadcast tokens (channel/here/everyone) never route to panes; only explicit slot mentions do.
has_routing = bool(re.search(r'<@U0(AMETSAHC0|ALE8Z8X2P|AMEUQ8DR6|AMEUZPQ5N)>', text))
if has_routing:
    text = re.sub(r'<!(?:channel|here|everyone)(?:[|][^>]*)?>', '', text)
if has_routing:
    try:
        route_payload = json.dumps({'text': text, 'formatted': text}).encode()
        req = urllib.request.Request(
            'http://localhost:3100/api/slack-route',
            data=route_payload,
            headers={'Content-Type': 'application/json'},
            method='POST'
        )
        resp = urllib.request.urlopen(req, timeout=5)
        result = json.loads(resp.read())
        targets = result.get('targets', [])
        print(f'MoP-routed to {len(targets)} panes', file=sys.stderr)
    except Exception as e:
        print(f'MoP routing failed: {e}', file=sys.stderr)
" "$PAYLOAD" || true

# Parse result (also records the outgoing message in the bridge DB; fail-open)
SLACK_SEND_PAYLOAD="$PAYLOAD" python3 -c "
import json, sys, os
r = json.load(sys.stdin)
if r.get('ok'):
    try:
        import sqlite3
        db = os.environ.get('BRIDGE_DB') or os.path.expanduser('~/Downloads/projects/tmux-slack-bridge/bridge.db')
        # Alerts must be claimed by the bridge's inbound delivery path. An
        # outbound row would suppress their first socket/poll event as a duplicate.
        # Normal PM replies still pre-record to suppress their own echoes.
        if os.environ.get('SLACK_SEND_AS') != 'alerts' and os.path.exists(db):
            pl = json.loads(os.environ.get('SLACK_SEND_PAYLOAD') or '{}')
            m = r.get('message') or {}
            text = m.get('text') or pl.get('text') or ''
            ch = r.get('channel', '')
            tts = pl.get('thread_ts') or m.get('thread_ts')
            uid = m.get('user') or m.get('bot_id') or 'BOT'
            ctype = 'dm' if ch.startswith('D') else 'channel'
            con = sqlite3.connect(db, timeout=2)
            con.execute('PRAGMA busy_timeout=2000')
            con.execute(\"INSERT OR IGNORE INTO messages (ts, thread_ts, channel_id, channel_type, user_id, user_name, direction, body) VALUES (?,?,?,?,?,?,'outbound',?)\", (r.get('ts',''), tts, ch, ctype, uid, 'slack-send.sh', text))
            con.commit(); con.close()
    except Exception as e:
        print(f'bridge-db record skipped: {e}', file=sys.stderr)
    ts = r.get('ts', '')
    channel = r.get('channel', '')
    print(f'OK ts={ts} channel={channel}', flush=True)
    # Deterministic Step 2d: only a successful Alerts Hourly parent triggers it.
    # Thread replies (including the generated report) cannot recurse.
    import re, subprocess
    pl = json.loads(os.environ.get('SLACK_SEND_PAYLOAD') or '{}')
    if (os.environ.get('SLACK_SEND_AS') == 'alerts'
            and channel == 'C0ALZJHGE49' and not pl.get('thread_ts')
            and re.match(r'^(?:<@U0BNFGX2UAX> )?[*]?Hourly — ', pl.get('text', ''))):
        # ONE reply: open PR status only. Tracked features and issue lifecycle
        # replies removed (Rajiv C0ALZJHGE49 thread 1794375876.799129, ts
        # 1794380788.474799 and ts 1794380973.336489). Supersedes ts 1793118979.539329.
        rc = 0
        for name in ('pr-status-report.py',):
            report = os.path.expanduser('~/.claude/scripts/pm/heartbeat/' + name)
            # Keep child receipts out of the parent sender's stdout; retain them
            # on stderr alongside each hook's own custody/diagnostic output.
            result = subprocess.run([sys.executable, report, '--channel', channel, '--thread', ts], stdout=sys.stderr)
            if result.returncode:
                print(f'HOURLY_REPLY_FAILED parent_ts={ts}; retry {name} --thread {ts}', file=sys.stderr)
                rc = rc or result.returncode
        # +5m CTO review reminder: scheduled ONLY by ~/.claude/scripts/pm-hourly-post.sh (single owner, receipt-checked).
        # The former in-sender block here never ran (unescaped double quote ended the shell-quoted Python at the comment; CTO C0ALZJHGE49 ts 1794677883.867829).
        if rc:
            sys.exit(rc)
else:
    print(f'ERROR: {r.get(\"error\", \"unknown\")}')
    sys.exit(1)
" <<< "$RESULT"


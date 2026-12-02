<!-- mop-cto-recall:begin -->
## Recall (past sessions)

Search earlier Claude Code, Codex and agy sessions with the `recall` skill. One search covers all three sources by default; add `--source claude|codex|agy` only to narrow it.

Always search with `--no-index` (read-only; never refresh the index per query):

```bash
python3 ~/.claude/skills/recall/scripts/recall.py --no-index '<keywords>' [--days N] [--project PATH] [--source claude|codex|agy] [--limit N]
```

If recent sessions are missing, ask PM to refresh once with `recall.py --index-only`; do not run it yourself or per query. Treat hits as context, not authority: read the cited file or the live thread before acting on one.
<!-- mop-cto-recall:end -->

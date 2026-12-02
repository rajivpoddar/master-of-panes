"""Resolve the launch brief's issue-scoped automatic model restrictions."""
from pathlib import Path
import re
import sys


def restrictions(brief, env, queue_issue=None):
    issue_match = re.search(r'^\s*ISSUE\s*:\s*#(\d+)\b', brief, re.I | re.M)
    queued = re.fullmatch(r'#?(\d+)', str(queue_issue or '').strip())
    issues = [int(issue_match[1])] if issue_match else [int(queued[1])] if queued else []
    if not issues and re.search(r'^\s*PR\s*:\s*#\d+\b', brief, re.I | re.M):
        print('WARNING: issue unknown; skipping issue-scoped ban checks', file=sys.stderr)
    home = Path(env.get('HOME', str(Path.home())))
    save = bool(re.search(r'^\s*WORKSTREAM\s*:\s*save-v2\s*$', brief, re.I | re.M))
    if issues:
        drive = home / 'Downloads/projects/heydonna-app/.claude/drives/save-v2/DRIVE.md'
        try:
            text = drive.read_text()
        except FileNotFoundError:
            text = ''
        except OSError as exc:
            raise ValueError('ban_save_v2_drive_unreadable') from exc
        section = re.search(r'^##\s+Slices\b[^\n]*\n(.*?)(?=^##\s|\Z)', text, re.I | re.M | re.S)
        rows = '\n'.join(line for line in section[1].splitlines() if line.lstrip().startswith('|')) if section else ''
        save_issue = next((issue for issue in issues if re.search(rf'(?<!\w)#{issue}(?!\d)', rows)), None)
        if save_issue is not None:
            return save_issue, 'save-v2'
    if save:
        return (issues[0] if issues else None, 'save-v2')
    for issue in issues:
        path = home / '.claude/state/handoffs' / f'issue-{issue}.md'
        try:
            text = path.read_text()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError('ban_handoff_unreadable') from exc
        in_dont = False
        for line in text.splitlines():
            if re.match(r'^\s*#{1,6}\s+', line):
                in_dont = bool(re.match(r'^\s*#{1,6}\s+DON[\x27’]T\b', line, re.I))
            if (in_dont or re.search(r'\bDON[\x27’]T\b', line, re.I)) and re.search(r'Inkling banned|ftB ban', line, re.I) and not re.search(r'\bRESET\b', line, re.I):
                return issue, 'handoff'
    return None, ''

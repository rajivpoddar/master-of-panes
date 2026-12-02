"""Resolve the launch brief's issue-scoped automatic model restrictions."""
import json
from pathlib import Path
import re
import subprocess


def restrictions(brief, env):
    issue_match = re.search(r'^\s*ISSUE\s*:\s*#(\d+)\b', brief, re.I | re.M)
    pr_match = re.search(r'^\s*PR\s*:\s*#(\d+)\b', brief, re.I | re.M)
    issues = [int(issue_match[1])] if issue_match else []
    if not issues and pr_match:
        try:
            result = subprocess.run(['gh', 'pr', 'view', pr_match[1], '--repo', 'Scribie/heydonna-app',
                                     '--json', 'closingIssuesReferences'], capture_output=True, text=True,
                                    timeout=10, env=env, check=True)
            issues = [int(ref['number']) for ref in json.loads(result.stdout)['closingIssuesReferences']]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            raise ValueError('ban_issue_lookup_failed') from exc
    home = Path(env.get('HOME', str(Path.home())))
    save = bool(re.search(r'^\s*WORKSTREAM\s*:\s*save-v2\s*$', brief, re.I | re.M))
    if issues:
        drive = home / 'Downloads/projects/heydonna-app/.claude/drives/save-v2/DRIVE.md'
        try:
            text = drive.read_text()
        except OSError as exc:
            raise ValueError('ban_save_v2_drive_unreadable') from exc
        save_issue = next((issue for issue in issues if re.search(rf'(?<!\w)#{issue}(?!\d)', text)), None)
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

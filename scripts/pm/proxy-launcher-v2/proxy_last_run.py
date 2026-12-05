"""Best-effort abnormal-exit footer for issue handoffs."""
import datetime as dt
import fcntl
import os
from pathlib import Path
import re
import subprocess
import tempfile


BEGIN = '<!-- SYSTEM LAST RUN BEGIN -->'
END = '<!-- SYSTEM LAST RUN END -->'
SECRET_LIKE = re.compile(r'(?i)(bearer\s+[a-z0-9._~+/=-]{20,}|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{10,})')


def snapshot(brief, env):
    directory = Path(env.get('PROXY_HANDOFF_DIR') or Path.home() / '.claude/state/handoffs')
    text = Path(brief).read_text()
    issue = (env.get('PROXY_AGENT_ISSUE') or '').strip().lstrip('#')
    if not re.fullmatch(r'\d{3,7}', issue):
        match = re.search(r'^\s*ISSUE\s*:\s*#?(\d{3,7})\b', text, re.I | re.M)
        issue = match[1] if match else ''
    if not issue:
        match = re.search(r'^\s*PR\s*:\s*#?(\d{3,7})\b', text, re.I | re.M)
        if match:
            try:
                linked = (directory / f'pr-{match[1]}.issue').read_text().strip()
                issue = linked if re.fullmatch(r'\d{3,7}', linked) else ''
            except FileNotFoundError:
                pass
    if not issue:
        return None
    path = directory / f'issue-{issue}.md'
    return path, version(path)


def version(path):
    try:
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    except FileNotFoundError:
        return None


def pushed_head(cwd):
    try:
        result = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--verify', '@{upstream}'],
                                capture_output=True, text=True, timeout=10, check=True)
        value = result.stdout.strip()
        return value if re.fullmatch(r'[0-9a-f]{40,64}', value) else 'unknown'
    except (OSError, subprocess.SubprocessError):
        return 'unknown'


def write(snapshot_value, job, rc, reason, plan):
    if snapshot_value is None or (rc == 0 and not reason):
        return False
    path, before = snapshot_value
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if version(path) != before:
            return False
        text = path.read_text() if before is not None else (
            f'# HANDOFF issue #{path.stem.removeprefix("issue-")}\n\n'
            '## DONE\n- none yet\n\n## OPEN\n- Inspect the interrupted lane.\n\n'
            '## NEXT\n- Inspect the LAST RUN reclaim paths before resuming.\n\n'
            "## DECIDED + WHY\n- none yet\n\n## DON'T\n- none yet\n")
        # Replace only a complete system-owned block; never delete user prose.
        text = re.sub(r'(?ms)^' + re.escape(BEGIN) + r'\n.*?^' + re.escape(END) + r'\n?', '', text).rstrip()
        def safe(value):
            return SECRET_LIKE.sub('[redacted]', re.sub(r'[\r\n]+', ' ', str(value or 'unknown')))[:400]
        reclaim = plan.note() if plan is not None else 'worktree=unknown'
        footer = (f'{BEGIN}\n## SYSTEM LAST RUN\n'
                  f'- lane/model: {safe(job.get("name"))} / {safe(job.get("model"))}\n'
                  f'- rc/reason: {rc} / {safe(reason)}\n'
                  f'- pushed HEAD: {pushed_head(job.get("cwd") or ".")}\n'
                  f'- reclaim: {safe(reclaim)}; worktree={safe(job.get("cwd"))}\n'
                  f'- UTC: {dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}\n{END}\n')
        fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'w') as f:
                f.write((text + '\n\n' if text else '') + footer)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True

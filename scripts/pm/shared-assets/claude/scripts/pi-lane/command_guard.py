#!/usr/bin/env -S python3 -I
"""Pre-execution shell command guard for the pi lane (Rajiv D0AMF0XE6TS thread 1795816379.294849, ts 1795829175.965249, option C).

Refuses, before the command runs, with ONE plain line:
  * rm with recursive+force (rm -rf / -fr / -r -f / --recursive --force), find ... -delete;
  * git reset --hard;
  * git push --force | -f | --force-with-lease (and +refspec force pushes);
  * prod deploys: convex deploy, modal deploy, wrangler deploy, gh workflow run deploy*, and any convex command with
    --prod or the prod deployment name beloved-cardinal-941;
  * (Rajiv C0ALZJHGE49 thread 1795864215.406099, ts 1795873892.404669, parity with the Claude Code lane deny list):
    - any rm whose path operand is not inside /tmp (relative paths resolve against the lane cwd, tracking `cd`;
      unresolvable operands such as $VAR, ~, {a,b} are refused) -> use /Users/rajiv/.local/bin/trash <path>;
    - git restore, git checkout -- <path>, git clean -f / --force;
    - gh run cancel, gh run rerun, gh workflow run (any workflow).
Everything else is allowed.

CLI (used by guard-extension.ts): command text on stdin -> exit 0 = allow; exit 3 = refuse, reason on stdout;
any other exit = guard failure (the caller fails closed).

This is an accident guard, not a sandbox: it reads the command string the way a shell would (quotes, escapes, && || ; |
newlines, $( ), backticks, <( ), ( ), { }, bash -c / eval / heredoc-to-shell, env/sudo/xargs/npx-style wrappers,
find -exec) but cannot see through variables, script files or remote shells (see the pi-lane tests for the exact scope).
"""
import os
import re
import sys

PROD_CONVEX = "beloved-cardinal-941"
MAX_DEPTH = 8

REFUSE_RC = 3

SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash"}
KEYWORDS = {"!", "if", "then", "else", "elif", "do", "while", "until", "{", "}", "time", "coproc"}
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIR_OPS = ("<<<", "<<-", "<<", ">>", "&>>", "&>", ">|", "<&", ">&", "<>", "<", ">")


class Cmd:
    __slots__ = ("words", "nested", "heredocs")

    def __init__(self):
        self.words = []      # unquoted/unescaped words (redirections removed)
        self.nested = []     # script texts from $( ), backticks, <( ), >( ), unquoted heredoc expansions
        self.heredocs = []   # heredoc bodies (data unless the consumer is a shell)


# ----------------------------------------------------------------------------------------------------------------------
# tokenizer
# ----------------------------------------------------------------------------------------------------------------------

def _scan_paren(s, i):
    """s[i] is just after '('. Return index of the matching ')' (or len(s)), honouring quotes, escapes and nesting."""
    depth, n = 1, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == '"':
            i += 1
            while i < n and s[i] != '"':
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _scan_backtick(s, i):
    """s[i] is just after the opening backtick. Return (text, index after closing backtick)."""
    out, n = [], len(s)
    while i < n and s[i] != "`":
        if s[i] == "\\" and i + 1 < n and s[i + 1] in "`\\$":
            out.append(s[i + 1])
            i += 2
            continue
        out.append(s[i])
        i += 1
    return "".join(out), i + 1


def _expansions_in(text):
    """Command substitutions inside an unquoted heredoc body (they are executed)."""
    found, i, n = [], 0, len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
        elif text.startswith("$(", i):
            j = _scan_paren(text, i + 2)
            found.append(text[i + 2:j])
            i = j + 1
        elif text[i] == "`":
            body, i = _scan_backtick(text, i + 1)
            found.append(body)
        else:
            i += 1
    return found


def parse(s):
    """Split a shell script into simple commands."""
    cmds, cur, word, in_word = [], Cmd(), [], False
    pending_heredocs = []  # (Cmd, delimiter, strip_tabs, expands)
    redir_target_for = None  # "heredoc:<strip>" or "file" when the next word is a redirection target
    i, n = 0, len(s)

    def end_word():
        nonlocal word, in_word, redir_target_for
        if not in_word:
            return
        text = "".join(word)
        word, in_word = [], False
        if redir_target_for is not None:
            kind, strip = redir_target_for
            redir_target_for = None
            if kind == "heredoc":
                quoted = text_was_quoted[0]
                pending_heredocs.append((cur, text, strip, not quoted))
            elif kind == "herestring":  # `bash <<< "cmd"` runs the string when the consumer is a shell
                cur.heredocs.append(text)
            return
        cur.words.append(text)

    def end_cmd():
        nonlocal cur
        end_word()
        if cur.words or cur.nested or cur.heredocs or any(p[0] is cur for p in pending_heredocs):
            cmds.append(cur)
        cur = Cmd()

    text_was_quoted = [False]

    def mark_quoted():
        text_was_quoted[0] = True

    while i < n:
        c = s[i]
        if c in " \t":
            end_word()
            i += 1
        elif c == "\n":
            end_cmd()
            i += 1
            if pending_heredocs:
                lines = s[i:].split("\n")
                consumed = 0
                for owner, delim, strip, expands in pending_heredocs:
                    body = []
                    while consumed < len(lines):
                        line = lines[consumed]
                        consumed += 1
                        if (line.lstrip("\t") if strip else line) == delim:
                            break
                        body.append(line)
                    text = "\n".join(body)
                    owner.heredocs.append(text)
                    if expands:
                        owner.nested.extend(_expansions_in(text))
                i += sum(len(x) + 1 for x in lines[:consumed])
                pending_heredocs.clear()
        elif c == "#" and not in_word:
            while i < n and s[i] != "\n":
                i += 1
        elif c == "\\":
            if i + 1 < n and s[i + 1] == "\n":
                i += 2
                continue
            if i + 1 < n:
                word.append(s[i + 1])
                in_word = True
                mark_quoted()
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            j = n if j < 0 else j
            word.append(s[i + 1:j])
            in_word = True
            mark_quoted()
            i = j + 1
        elif c == '"':
            in_word = True
            mark_quoted()
            i += 1
            while i < n and s[i] != '"':
                if s[i] == "\\" and i + 1 < n:
                    if s[i + 1] in '"\\$`':
                        word.append(s[i + 1])
                    elif s[i + 1] != "\n":
                        word.append(s[i:i + 2])
                    i += 2
                elif s.startswith("$(", i):
                    j = _scan_paren(s, i + 2)
                    cur.nested.append(s[i + 2:j])
                    word.append("$(...)")
                    i = j + 1
                elif s[i] == "`":
                    body, i = _scan_backtick(s, i + 1)
                    cur.nested.append(body)
                    word.append("$(...)")
                else:
                    word.append(s[i])
                    i += 1
            i += 1
        elif c == "$" and s.startswith("$'", i):
            j, buf = i + 2, []
            while j < n and s[j] != "'":
                if s[j] == "\\" and j + 1 < n:
                    buf.append(s[j + 1])
                    j += 2
                else:
                    buf.append(s[j])
                    j += 1
            word.append("".join(buf))
            in_word = True
            mark_quoted()
            i = j + 1
        elif c == "$" and s.startswith("$(", i):
            j = _scan_paren(s, i + 2)
            cur.nested.append(s[i + 2:j])
            word.append("$(...)")
            in_word = True
            i = j + 1
        elif c == "$" and s.startswith("${", i):
            j = s.find("}", i)
            j = n - 1 if j < 0 else j
            word.append(s[i:j + 1])
            in_word = True
            i = j + 1
        elif c == "`":
            body, i = _scan_backtick(s, i + 1)
            cur.nested.append(body)
            word.append("$(...)")
            in_word = True
        elif c in "<>" and i + 1 < n and s[i + 1] == "(":
            j = _scan_paren(s, i + 2)
            cur.nested.append(s[i + 2:j])
            word.append("<(...)")
            in_word = True
            i = j + 1
        elif c in "<>" or (c == "&" and s.startswith("&>", i)):
            if in_word and "".join(word).isdigit():  # fd number such as 2>
                word, in_word = [], False
            else:
                end_word()
            op = next(o for o in REDIR_OPS if s.startswith(o, i))
            i += len(op)
            if op in ("<<", "<<-"):
                redir_target_for = ("heredoc", op == "<<-")
                text_was_quoted[0] = False
            elif op == "<<<":
                redir_target_for = ("herestring", False)
            else:
                redir_target_for = ("file", False)
            # `>&2` / `<&3`: the fd target is part of the operator
            if op in (">&", "<&") and i < n and (s[i].isdigit() or s[i] == "-"):
                while i < n and (s[i].isdigit() or s[i] == "-"):
                    i += 1
                redir_target_for = None
        elif c in ";|&()":
            end_cmd()
            two = s[i:i + 2]
            i += 2 if two in ("&&", "||", ";;", "|&") else 1
        else:
            word.append(c)
            in_word = True
            i += 1
    end_cmd()
    return cmds


# ----------------------------------------------------------------------------------------------------------------------
# checks
# ----------------------------------------------------------------------------------------------------------------------

def _base(w):
    return os.path.basename(w) if w else w


def _skip_opts(words, i, value_opts):
    """Skip option words starting at words[i]; options in value_opts consume one value unless written -x=v."""
    while i < len(words):
        w = words[i]
        if w == "--":
            return i + 1
        if not w.startswith("-") or w == "-":
            return i
        i += 2 if (w in value_opts) else 1
    return i


def _strip_pkg_version(name):
    if name.startswith("@"):
        head, sep, rest = name[1:].partition("/")
        if not sep:
            return name
        return "@" + head + "/" + rest.split("@", 1)[0]
    return name.split("@", 1)[0]


RUNNER_VALUE_OPTS = {"-p", "--package", "-c", "--call", "--cache", "--prefix", "--registry", "-w", "--workspace"}
KNOWN_BINS = {"convex", "wrangler", "modal", "gh", "git", "rm", "find"}


def unwrap(words):
    """Strip env assignments, shell keywords and command wrappers. Returns (assignments, words)."""
    assigns = []
    for _ in range(40):
        while words and ASSIGN_RE.match(words[0]):
            assigns.append(words[0])
            words = words[1:]
        if not words:
            return assigns, words
        prog = _base(words[0])
        rest = words[1:]
        if words[0] in KEYWORDS:
            words = rest
        elif prog in ("command", "builtin", "exec", "nohup", "setsid", "caffeinate", "chronic", "unbuffer"):
            words = rest[_skip_opts(rest, 0, set()):]
        elif prog in ("sudo", "doas"):
            words = rest[_skip_opts(rest, 0, {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t"}):]
        elif prog == "env":
            i = 0
            while i < len(rest):
                if rest[i] in ("-u", "--unset", "-C", "--chdir"):
                    i += 2
                elif rest[i].startswith("-") and rest[i] != "-":
                    i += 1
                elif ASSIGN_RE.match(rest[i]):
                    assigns.append(rest[i])
                    i += 1
                else:
                    break
            words = rest[i:]
        elif prog in ("nice", "ionice", "stdbuf"):
            words = rest[_skip_opts(rest, 0, {"-n", "-c", "-i", "-o", "-e", "-p"}):]
        elif prog == "timeout":
            i = _skip_opts(rest, 0, {"-s", "--signal", "-k", "--kill-after"})
            words = rest[i + 1:]  # drop DURATION
        elif prog == "xargs":
            words = rest[_skip_opts(rest, 0, {"-I", "-i", "-n", "-P", "-L", "-s", "-d", "-E", "-a", "--max-args",
                                              "--max-procs", "--delimiter", "--arg-file"}):]
        elif prog == "rtk":
            words = rest[1:] if rest[:1] == ["proxy"] else rest
        elif prog in ("npx", "bunx", "pnpx", "uvx"):
            i = _skip_opts(rest, 0, RUNNER_VALUE_OPTS)
            words = [_strip_pkg_version(rest[i])] + rest[i + 1:] if i < len(rest) else []
        elif prog in ("pnpm", "yarn", "npm", "bun", "uv", "poetry", "pipenv", "rye", "pdm", "conda") and rest:
            i = _skip_opts(rest, 0, RUNNER_VALUE_OPTS)
            sub = rest[i] if i < len(rest) else ""
            if sub in ("exec", "dlx", "x", "run"):
                j = _skip_opts(rest, i + 1, RUNNER_VALUE_OPTS)
                words = [_strip_pkg_version(rest[j])] + rest[j + 1:] if j < len(rest) else []
            elif _base(_strip_pkg_version(sub)) in KNOWN_BINS:
                words = [_strip_pkg_version(sub)] + rest[i + 1:]
            else:
                return assigns, words
        elif prog.startswith("python") and rest[:1] == ["-m"] and len(rest) >= 2 and rest[1] in ("modal", "convex"):
            words = rest[1:]
        else:
            return assigns, words
    return assigns, words


def _positionals(words, value_opts=()):
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if w == "--":
            out.extend(words[i + 1:])
            break
        if w.startswith("-") and w != "-":
            i += 2 if w in value_opts else 1
            continue
        out.append(w)
        i += 1
    return out


# cwd the guard assumes for relative paths: set by check() (default os.getcwd(), the lane worktree) and moved by `cd`.
_state = {"cwd": None}
TMP_ROOT = os.path.realpath("/tmp")  # /private/tmp on macOS, so /tmp and /private/tmp are the same place


def _resolve(path, cwd):
    """Absolute symlink-resolved form of a literal path word, or None when the shell would expand it into something
    this guard cannot know ($VAR, $( ), ~, brace expansion, <( ), or a relative path with no known cwd)."""
    if not path or "$" in path or "{" in path or "<(" in path or path.startswith("~"):
        return None
    if not os.path.isabs(path):
        if cwd is None:
            return None
        path = os.path.join(cwd, path)
    return os.path.realpath(path)


def _inside_tmp(path, cwd):
    real = _resolve(path, cwd)
    return real is not None and real.startswith(TMP_ROOT + os.sep)


def _track_cd(args):
    pos = _positionals(args)
    if not pos or pos[0] == "-":  # bare cd goes to $HOME, `cd -` to $OLDPWD: unknown, so relative paths stop resolving
        _state["cwd"] = None
    else:
        _state["cwd"] = _resolve(pos[0], _state["cwd"])


def _check_rm(args):
    recursive = force = False
    for w in args:
        if w == "--":
            break
        if w.startswith("--"):
            recursive |= w == "--recursive"
            force |= w == "--force"
        elif w.startswith("-") and len(w) > 1:
            recursive |= any(ch in w[1:] for ch in "rR")
            force |= "f" in w[1:]
    if recursive and force:
        return "rm -rf (recursive force delete) is blocked; use /Users/rajiv/.local/bin/trash <path> or ask PM"
    for path in _positionals(args):
        if not _inside_tmp(path, _state["cwd"]):
            return "rm outside /tmp is blocked; use /Users/rajiv/.local/bin/trash <path>"
    return None


def _find_start_paths(args):
    i = 0
    while i < len(args) and args[i] in ("-H", "-L", "-P"):
        i += 1
    start = []
    while i < len(args) and not args[i].startswith("-") and args[i] not in ("!", "(", ")"):
        start.append(args[i])
        i += 1
    return start or ["."]


def _check_find(args, depth):
    if "-delete" in args:
        return "find -delete is blocked; use trash on an explicit path or ask PM"
    i = 0
    while i < len(args):
        if args[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            j = i + 1
            sub = []
            while j < len(args) and args[j] not in (";", "+", "\\;"):
                sub.append(args[j])
                j += 1
            if "{}" in sub:  # `{}` stands for every file under find's start paths: judge those paths instead
                sub = [w for w in sub if w != "{}"] + _find_start_paths(args)
            reason = check_words(sub, depth + 1)
            if reason:
                return reason
            i = j
        i += 1
    return None


GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}


def _check_git(args):
    i = 0
    while i < len(args):
        w = args[i]
        if w in GIT_VALUE_OPTS:
            i += 2
        elif w.startswith("-"):
            i += 1
        else:
            break
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    cut = rest.index("--") if "--" in rest else len(rest)
    opts = rest[:cut]
    if sub == "reset" and "--hard" in opts:
        return "git reset --hard is blocked (discards work); use git stash or a new branch, or ask PM"
    if sub == "restore":
        return "git restore is blocked (discards working-tree changes); use git stash or ask PM"
    if cut < len(rest) - 1 and sub == "checkout":  # `--` followed by at least one path
        return "git checkout -- <path> is blocked (discards working-tree changes); use git stash or ask PM"
    if sub == "clean" and any(w == "--force" or re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", w) for w in opts):
        return "git clean -f is blocked (deletes untracked files); use /Users/rajiv/.local/bin/trash <path> or ask PM"
    if sub == "push":
        for w in rest:
            if w in ("--force", "-f") or w.startswith("--force-with-lease"):
                return "git push --force/-f/--force-with-lease is blocked; push normally or ask PM"
            if re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", w):
                return "git push --force/-f/--force-with-lease is blocked; push normally or ask PM"
            if w.startswith("+") and len(w) > 1:
                return "git push +refspec (force push) is blocked; push normally or ask PM"
    return None


def _check_gh(args):
    pos = _positionals(args, {"-R", "--repo", "-r", "--ref", "-f", "--raw-field", "-F", "--field", "--json", "-q", "--jq",
                              "-t", "--template", "--hostname"})
    if pos[:2] == ["workflow", "run"]:
        if len(pos) >= 3 and _base(pos[2]).lower().startswith("deploy"):
            return "gh workflow run deploy* (prod deploy) is blocked; deploys go through PM/CTO"
        return "gh workflow run is blocked; workflow dispatch goes through PM/CTO"
    if pos[:2] in (["run", "cancel"], ["run", "rerun"]):
        return "gh run cancel/rerun is blocked; CI run control goes through PM/CTO"
    return None


def _check_convex(args, assigns):
    pos = _positionals(args, {"--deployment", "--deployment-name", "-d", "--url", "--admin-key", "--env-file",
                              "--preview-name", "--component"})
    blob = " ".join(args + assigns)
    if pos and pos[0] == "deploy":
        return "convex deploy (prod deploy) is blocked; deploys go through PM/CTO"
    if "--prod" in args:
        return "convex --prod (production deployment) is blocked; production access goes through PM"
    if PROD_CONVEX in blob:
        return f"convex against {PROD_CONVEX} (production deployment) is blocked; production access goes through PM"
    return None


def _check_modal(args):
    pos = _positionals(args, {"-e", "--env"})
    if pos and pos[0] == "deploy":
        return "modal deploy (prod deploy) is blocked; deploys go through PM/CTO"
    return None


def _check_wrangler(args):
    pos = _positionals(args, {"-c", "--config", "-e", "--env"})
    if pos[:1] == ["publish"] or "deploy" in pos[:2]:
        return "wrangler deploy (prod deploy) is blocked; deploys go through PM/CTO"
    return None


# ----------------------------------------------------------------------------------------------------------------------
# big-file slice walking (Rajiv D0AMF0XE6TS thread 1795968067.967389, ts 1795968396.736289: "add pretool use to block sed
# and redirect to sg/rg"). The 3rd slice of the same >2,000-line file within the lane's recent window is refused.
# State: one small JSON per lane (PROXY_AGENT_NAME) under ~/.claude/state/pi-lane/slices/. Fails open on state errors.
# ----------------------------------------------------------------------------------------------------------------------
import json as _json
import time as _time

SLICE_PROGS = {"sed", "head", "tail", "cat", "awk", "nl", "__pi_read__"}
SLICE_BIG_LINES = 2000
SLICE_MAX_PER_FILE = 2
SLICE_WINDOW = 10
SLICE_TTL_S = 1800
_SLICE_DIR = os.path.expanduser("~/.claude/state/pi-lane/slices")


def _line_count(path):
    try:
        if os.path.getsize(path) > 64 * 1024 * 1024:
            return SLICE_BIG_LINES + 1
        with open(path, "rb") as fh:
            return sum(chunk.count(b"\n") for chunk in iter(lambda: fh.read(1 << 20), b""))
    except OSError:
        return 0


def _slice_files(args):
    out = []
    for a in args:
        if not a or a.startswith("-") or a.startswith("+") or a.isdigit():
            continue
        p = a if os.path.isabs(a) else os.path.join(_state.get("cwd") or os.getcwd(), a)
        if os.path.isfile(p):
            out.append(os.path.realpath(p))
    return out


SLICE_ADJ_GAP = 60  # a slice starting within 60 lines after the previous one's end continues a walk


def _slice_range(prog, args):
    """(start, end) lines a slice command reads, or None when it isn't a ranged read."""
    if prog == "sed":
        for a in args:
            m = re.fullmatch(r"(\d+)(?:,(\d+))?p", a.strip("'\""))
            if m:
                s = int(m.group(1))
                return s, int(m.group(2) or s)
        return None
    if prog == "head":
        for i, a in enumerate(args):
            m = re.fullmatch(r"-n?(\d+)", a) or (a == "-n" and i + 1 < len(args) and re.fullmatch(r"(\d+)", args[i + 1]))
            if m:
                return 1, int(m.group(1))
        return 1, 10
    if prog == "tail":
        for i, a in enumerate(args):
            v = args[i + 1] if a == "-n" and i + 1 < len(args) else (a[2:] if a.startswith("-n") else None)
            if v and v.startswith("+") and v[1:].isdigit():
                return int(v[1:]), 10 ** 9
        return None
    if prog == "awk":
        nums = [int(x) for x in re.findall(r"NR\s*[<>=]+\s*(\d+)", " ".join(args))]
        return (min(nums), max(nums)) if len(nums) >= 2 else None
    if prog == "__pi_read__":
        try:
            off, lim = int(args[1]), int(args[2])
            return off, off + max(lim, 1)
        except (IndexError, ValueError):
            return None
    return None


def _check_slice(prog, args):
    rng = _slice_range(prog, args)
    if rng is None:
        return None
    files = [f for f in _slice_files(args[:1] if prog == "__pi_read__" else args) if _line_count(f) > SLICE_BIG_LINES]
    if not files:
        return None
    lane = re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("PROXY_AGENT_NAME") or "unknown")
    path = os.path.join(_SLICE_DIR, lane + ".json")
    now = _time.time()
    try:
        state = _json.load(open(path)) if os.path.exists(path) else {}
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    for f in files:
        prev = state.get(f)
        walk = 1
        if prev and now - prev.get("t", 0) < SLICE_TTL_S:
            ps, pe = prev.get("s", 0), prev.get("e", 0)
            if (rng[0] > ps and pe - 5 <= rng[0] <= pe + SLICE_ADJ_GAP) or (rng[0] <= ps and rng[1] >= ps - SLICE_ADJ_GAP and rng[1] < ps):
                walk = prev.get("walk", 1) + 1
        if walk > SLICE_MAX_PER_FILE:
            name = os.path.basename(f)
            return (f"walking {name} ({_line_count(f)} lines) chunk after chunk is blocked; find the code with "
                    f"sg -p '<pattern>' {name} or rg -n '<name>' {name}, then read only that function's line range")
        state[f] = {"s": rng[0], "e": rng[1], "t": now, "walk": walk}
    try:
        os.makedirs(_SLICE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            _json.dump(state, fh)
        os.replace(tmp, path)
    except OSError:
        pass
    return None

def check_words(words, depth=0, nested=(), heredocs=()):
    """Return a refusal reason for one simple command, or None."""
    if depth > MAX_DEPTH:
        return None
    assigns, words = unwrap(words)
    for text in nested:
        reason = check_script(text, depth + 1)
        if reason:
            return reason
    if not words:
        return None
    prog, args = _base(words[0]), words[1:]
    if prog in ("cd", "pushd"):
        _track_cd(args)
        return None
    if prog == "popd":
        _state["cwd"] = None
        return None
    if prog in SLICE_PROGS:
        reason = _check_slice(prog, args)
        if reason:
            return reason
    if prog == "rm":
        return _check_rm(args)
    if prog == "find":
        return _check_find(args, depth)
    if prog == "git":
        return _check_git(args)
    if prog == "gh":
        return _check_gh(args)
    if prog == "convex":
        return _check_convex(args, assigns)
    if prog == "modal":
        return _check_modal(args)
    if prog == "wrangler":
        return _check_wrangler(args)
    if prog == "eval":
        return check_script(" ".join(args), depth + 1)
    if prog in SHELLS:
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] != "--":
            flag = args[i]
            i += 1
            if not flag.startswith("--") and "c" in flag[1:] and i < len(args):
                return check_script(args[i], depth + 1)
        if not [a for a in args[i:] if a != "--"]:
            for body in heredocs:  # `bash <<EOF ... EOF` runs the body
                reason = check_script(body, depth + 1)
                if reason:
                    return reason
    return None


def check_script(script, depth=0):
    if depth > MAX_DEPTH:
        return None
    for cmd in parse(script):
        reason = check_words(cmd.words, depth, cmd.nested, cmd.heredocs)
        if reason:
            return reason
    return None


def check(command, cwd=None):
    """Public API: None when allowed, else a one-line refusal reason prefixed with 'pi-guard:'.
    cwd is where relative rm paths resolve (default: the process cwd, which is the lane worktree)."""
    try:
        _state["cwd"] = os.path.realpath(cwd) if cwd is not None else os.getcwd()
    except OSError:
        _state["cwd"] = None
    reason = check_script(command or "")
    return f"pi-guard: refused before execution: {reason}" if reason else None


def main():
    sys.stdin.reconfigure(errors="replace")
    reason = check(sys.stdin.read())
    if reason:
        print(reason.replace("\n", " "))
        return REFUSE_RC
    return 0


if __name__ == "__main__":
    sys.exit(main())

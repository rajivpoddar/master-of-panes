#!/usr/bin/env python3
"""PreToolUse SSH destination fence for proxy lanes."""
import json
import os
import re
import shlex
import sys

VALUE_FLAGS = set('bcDEeFIiJLlmOopPQRSWw')
SIMPLE_FLAGS = set('1246AaCfGgKkMNnqsTtVvXxYy')
TOOLS = {'ssh', 'scp', 'sftp'}
SEPARATORS = {';', '&&', '||', '|', '&', '(', ')', '\n'}
FORBIDDEN_OPTIONS = {'proxycommand', 'localcommand', 'permitlocalcommand'}


def is_local(value):
    value = value.strip().lower()
    if value.startswith('ssh://'):
        value = value[6:].split('/', 1)[0]
    value = value.rsplit('@', 1)[-1]
    if value.startswith('['):
        value = value[1:].split(']', 1)[0]
    elif value.count(':') == 1:
        value = value.split(':', 1)[0]
    return value in {'localhost', '::1', '0.0.0.0', '192.168.68.111', 'heydonna', 'heydonna.local'} or value.startswith('127.')


def bad_option(value):
    parts = re.split(r'\s*=\s*|\s+', value.strip(), maxsplit=1)
    key = parts[0].lower()
    val = parts[1] if len(parts) > 1 else ''
    if key in FORBIDDEN_OPTIONS:
        return True
    return key in {'hostname', 'proxyjump'} and any(is_local(v) for v in val.split(','))


def check_argv(args, tool):
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            i += 1
            break
        if not arg.startswith('-') or arg == '-':
            break
        opt = arg[1:2]
        if opt in VALUE_FLAGS:
            value = arg[2:]
            if not value:
                i += 1
                if i == len(args):
                    return True
                value = args[i]
            if opt == 'J' and any(is_local(v) for v in value.split(',')):
                return True
            if opt == 'o' and bad_option(value):
                return True
        elif any(c not in SIMPLE_FLAGS for c in arg[1:]):
            # Unknown options and argument-taking flags in clusters are ambiguous.
            return True
        i += 1
    if i >= len(args):
        return True
    if tool == 'ssh':
        return is_local(args[i])
    # scp/sftp accept remote operands in addition to their options.
    for operand in args[i:]:
        if operand.startswith('ssh://') or ':' in operand:
            if is_local(operand):
                return True
        elif tool == 'sftp' and is_local(operand):
            return True
    return False


def is_nested_command(word):
    try:
        lexer = shlex.shlex(word, posix=True, punctuation_chars=';&|()\n')
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace('\n', '')
        lexer.commenters = ''
        return list(lexer) != [word]
    except ValueError:
        return True


def blocked(command, depth=0):
    if depth > 8:
        return bool(re.search(r'\b(?:ssh|scp|sftp)\b', command))
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()\n')
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace('\n', '')
        lexer.commenters = ''
        words = list(lexer)
    except ValueError:
        return bool(re.search(r'\b(?:ssh|scp|sftp)\b', command))
    groups = []
    group = []
    for word in words:
        if word in SEPARATORS:
            groups.append(group)
            group = []
        else:
            group.append(word)
    groups.append(group)
    for group in groups:
        for index, word in enumerate(group):
            if os.path.basename(word) in TOOLS:
                if check_argv(group[index + 1:], os.path.basename(word)):
                    return True
                break
        else:
            # Shell -c strings (and other nested command strings) are tokenized too.
            for word in group:
                if re.search(r'\b(?:ssh|scp|sftp)\b', word) and is_nested_command(word) and blocked(word, depth + 1):
                    return True
    return False


def main():
    try:
        payload = json.load(sys.stdin)
        command = payload.get('tool_input', {}).get('command', '')
        if not isinstance(command, str) or blocked(command):
            print('SSH fence: local destination or ambiguous SSH command refused', file=sys.stderr)
            return 2
    except (ValueError, TypeError, AttributeError):
        print('SSH fence: invalid tool input', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())

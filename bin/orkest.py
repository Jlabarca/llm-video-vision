"""Deterministic helpers for the single /ork agent workflow."""
import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import platform
import posixpath
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I drops the script directory

from orkest_core import (BRANCH_FILE, ID, KEY_FILE, WRITE_CAPABILITY, allocate_id, branch_allowed, detect_layout,
                         fence_step, id_number, next_action, parse_branch_policy, parse_tracker, phase_section, read_key, resolve_target, tracker_filename, tracker_key,
                         tracker_layout, tracker_stem, tracker_suffix, upsert_section, drop_section_line,
                         merge_repeated_sections,
                         python_name)

BIN = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location('orkest_migration_runtime', BIN / 'orkest-migrate.py')
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)


GIT_TIMEOUT_S = 600.0  # generous: a commit runs the project's hooks


def git_timeout():
    """Longest wait for one helper Git call (ORKEST_GIT_TIMEOUT_S, default 600 s)."""
    try:
        value = float(os.environ.get('ORKEST_GIT_TIMEOUT_S') or GIT_TIMEOUT_S)
    except ValueError:
        return GIT_TIMEOUT_S
    return value if value > 0 else GIT_TIMEOUT_S


def bounded(argv, **kwargs):
    """subprocess.run with the helper's Git bound; a timeout becomes a refusal naming the command, so the call
    ends `blocked` instead of hanging the session."""
    try:
        return subprocess.run(argv, timeout=git_timeout(), **kwargs)
    except subprocess.TimeoutExpired:
        shown = ' '.join(str(part) for part in argv if str(part) not in ('-C', '--literal-pathspecs'))
        raise ValueError('Git timed out after %gs: %s' % (git_timeout(), shown[:200]))


# Where a repository lives never changes during one helper call, but the run loop asks it hundreds of times
# (195 of a checkpoint test's 353 Git starts, 2026-12-05). Answer those from the first reply.
LOCATION_QUERIES = {('rev-parse', '--absolute-git-dir'), ('rev-parse', '--git-common-dir'),
                    ('rev-parse', '--show-toplevel')}
_locations = {}


def git(repo, *args, optional=False):
    key = (str(repo), args) if args in LOCATION_QUERIES else None
    if key in _locations:
        return _locations[key]
    result = bounded(['git', '-C', str(repo), '--literal-pathspecs', *args],
                     capture_output=True, text=True, encoding='utf-8', errors='replace')
    if result.returncode and not optional:
        raise ValueError(result.stderr.strip() or 'Git operation failed')
    if key and result.returncode == 0:
        _locations[key] = result.stdout.strip()
    return result.stdout.strip() if result.returncode == 0 else ''


def status_raw(repo):
    """`git status --porcelain` exactly as printed: git() strips, which would eat the first line's leading space."""
    result = bounded(['git', '-C', str(repo), 'status', '--porcelain', '--untracked-files=all'], capture_output=True,
                     text=True, encoding='utf-8', errors='replace')
    return result.stdout if result.returncode == 0 else ''


def metadata(repo):
    git_dir = Path(git(repo, 'rev-parse', '--absolute-git-dir')).resolve()
    result = git_dir / 'orkest'
    try:
        result.resolve().relative_to(git_dir)
    except ValueError:
        raise ValueError('Run metadata escapes this worktree')
    if result.is_symlink():
        raise ValueError('Symlink run metadata is not supported')
    return result


def state_path(repo, key):
    path = metadata(repo) / 'runs' / (key + '.json')
    try:
        path.resolve().relative_to(metadata(repo))
    except ValueError:
        raise ValueError('Run state escapes this worktree')
    return path


def read_json(path, default=None):
    return json.loads(migration.read_text(path)) if path.is_file() else default


def read_doc(path, default):
    """A living document's exact text (bytes decoded, so CRLF stays CRLF), or `default` when absent."""
    return migration.patiently(path.read_bytes).decode('utf-8') if path.is_file() else default


def follow_newlines(prefix, text):
    """`text` (= prefix.rstrip() + an LF-built append) with the append in the prefix's newline style."""
    head = prefix.rstrip()
    if '\r\n' not in prefix or not text.startswith(head):
        return text
    return head + text[len(head):].replace('\r\n', '\n').replace('\n', '\r\n')


def save_json(path, value):
    migration.atomic_write(path, (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))


def session_id(options):
    return (options.get('session') or os.environ.get('CODEX_SESSION_ID') or
            os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('GROK_SESSION_ID'))


def lane(options):
    if os.environ.get('GHOST_AFK_RUN') or os.environ.get('ORKEST_AFK_RUN'):
        return 'unattended'
    return options.get('lane', 'interactive')


DETACHED = 'HEAD'  # what a detached checkout is recorded as; git refuses a branch of this name


def current_branch(repo):
    return git(repo, 'symbolic-ref', '--quiet', '--short', 'HEAD', optional=True) or DETACHED


def linked_worktree(repo):
    """True in a `git worktree add` checkout, which has its own HEAD and index; False in the main one."""
    own = Path(git(repo, 'rev-parse', '--absolute-git-dir')).resolve()
    return own != (repo / git(repo, 'rev-parse', '--git-common-dir')).resolve()


def descends_from(repo, commit):
    """A branch name pins a run to its line of work; a detached HEAD has none, so the run's base commit does."""
    return bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', commit, 'HEAD'],
                          capture_output=True).returncode == 0


GOAL_HEADING = re.compile(r'(?i)^#{1,6}[ \t]+.*\bdone[ -]when\b')
GOAL_ITEM = re.compile(r'^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S')


def goal_file(repo, name, base, session):
    """H-6 (GDE-24): the goal file a person committed, which alone lets the unattended lane bootstrap a tracker.

    It must be tracked at HEAD and unchanged in the index and the worktree; its last commit must precede the run
    (`base`, the run's start) and carry neither this session's Session-Id nor the runner's Orkest-Run trailer; it must
    hold a heading with "Done when" followed by a numbered or bulleted list. Returns path, blob, commit and the list's
    lines as written; raises a Rule 24 refusal naming the file otherwise."""
    name = str(name or '').replace('\\', '/').strip()

    def refuse(why):
        raise ValueError('Rule 24: goal file ' + (name or '(none)') + ' ' + why + '; an unattended run bootstraps only '
                         'from a goal a person committed')
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*', name) or
            '..' in name.split('/')):
        refuse('must be a plain repository-relative path (letters, digits, `_`, `.`, `-`, `/`)')
    if name in SHARED_DOCS or name in RETIRED_DOCS or name.startswith('docs/orkest/'):
        refuse('is a document the harness writes itself')
    listed = git(repo, 'ls-tree', 'HEAD', '--', name, optional=True).split()
    if len(listed) < 3 or listed[1] != 'blob':
        refuse('is not committed at HEAD')
    if listed[0] not in ('100644', '100755'):
        refuse('must be a regular file at HEAD, not a link')
    blob = listed[2]
    path = repo / name
    if (git(repo, 'diff', '--name-only', 'HEAD', '--', name, optional=True) or path.is_symlink() or
            not path.is_file()):
        refuse('changed since its last commit (index or worktree)')
    commit = git(repo, 'log', '-1', '--format=%H', 'HEAD', '--', name)

    def ancestor(of):
        return bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', commit, of],
                       capture_output=True).returncode == 0
    if base and commit != base and not ancestor(base):
        refuse('was committed during this run (after its start)')
    # The run commits on its own branch only, so a goal it wrote itself (even with a bare `git commit`) is never on
    # the integration branch. A runner that writes the goal names its launch commit in ORKEST_RUN_BASE instead.
    anchor = (os.environ.get('ORKEST_RUN_BASE') or '').strip()
    if anchor:
        if not git(repo, 'rev-parse', '--verify', '--quiet', anchor + '^{commit}', optional=True):
            refuse('cannot be anchored: ORKEST_RUN_BASE names no commit')
        where = 'the runner\'s ORKEST_RUN_BASE ' + anchor[:12]
    else:
        try:
            branch = integration_branch(repo)
        except ValueError:
            branch = None
        if not branch:
            refuse('cannot be anchored: no integration branch, and no ORKEST_RUN_BASE')
        if branch == current_branch(repo):
            # H-8 (GDE-26): with the run branch as the only local branch, inference names the run's own branch, on
            # which the run's own commits would count as the person's.
            refuse('cannot be anchored: the integration branch found is the run\'s own branch ' + branch +
                   '; the runner names its launch commit in ORKEST_RUN_BASE')
        remote = 'refs/remotes/origin/' + branch
        anchor = remote if git(repo, 'rev-parse', '--verify', '--quiet', remote, optional=True) else 'refs/heads/' + branch
        where = anchor.replace('refs/heads/', '').replace('refs/remotes/', '')
    if not ancestor(anchor):
        refuse('was not committed on ' + where + ' (a goal the run commits itself never counts)')
    message = git(repo, 'show', '-s', '--format=%B', commit)
    run_id = (os.environ.get('ORKEST_RUN_ID') or '').strip()
    if (session and re.search(r'(?mi)^Session-Id:[ \t]*' + re.escape(session) + r'[ \t]*$', message)) or (
            run_id and re.search(r'(?mi)^Orkest-Run:[ \t]*' + re.escape(run_id) + r'[ \t]*$', message)):
        refuse('was last committed by this run')
    items = done_when_items(git(repo, 'cat-file', 'blob', blob))
    if not items:
        refuse('has no "Done when" heading followed by a numbered or bulleted list')
    return dict(path=name, blob=blob, commit=commit, items=items)


def done_when_items(text):
    """The lines of the first numbered or bulleted list under a heading with "Done when", as written."""
    items, inside, fence = [], False, None
    text = (text or '').lstrip('\ufeff')
    for line in text.splitlines():
        delimiter, after = fence_step(line, fence)
        if delimiter or fence is not None:
            fence = after
            if items:
                break
            continue
        if re.match(r'^#{1,6}[ \t]', line):
            if items:
                break
            inside = bool(GOAL_HEADING.match(line))
            continue
        if not inside or not line.strip():
            continue
        if GOAL_ITEM.match(line) or (items and line[:1] in ' \t'):
            items.append(line.rstrip())
        elif items:
            break
    return items


TICKET_FILE = '/orkest/ticket.md'  # where a run container receives its ticket's description (D-90)
TICKET_GOAL = 'ticket:'


def ticket_description_file(repo):
    """The file holding the run's ticket description, or None: `ORKEST_TICKET_FILE`, else `/orkest/ticket.md`.

    The runner writes it outside the repository from the board; a file inside the checkout could be the run's own
    work, so it is refused, as is a named file that is missing."""
    named = (os.environ.get('ORKEST_TICKET_FILE') or '').strip()
    path = Path(named or TICKET_FILE)
    if not path.is_file():
        if named:
            raise ValueError('Rule 24: ORKEST_TICKET_FILE names no file: ' + named)
        return None
    try:
        path.resolve().relative_to(Path(repo).resolve())
    except ValueError:
        return path
    raise ValueError('Rule 24: the ticket description ' + str(path) + ' is inside the repository; the runner writes '
                     'it outside, from the board')


GENERIC_HEADING = re.compile(
    r'(?i)(what|why|how|what to build|goals?|context|description|summary|background|overview|task|ticket|problem|'
    r'(problem|user) (statement|story)|requirements?|motivation|scope|details|notes?|objectives?|introduction|intro|'
    r'purpose|features?|requests?|bug|issue|story|proposal|acceptance criteria)')


def run_title(ticket, description):
    """GDE-32: the ticket's own title as the runner gives it, or None: `ORKEST_TICKET_TITLE`, else `run.title` in the
    `run.json` it writes beside the description (`ORKEST_RUN_JSON` names another path). A description holds no title."""
    title = os.environ.get('ORKEST_TICKET_TITLE') or ''
    if not title.strip():
        try:
            raw = Path(os.environ.get('ORKEST_RUN_JSON') or description.parent / 'run.json').read_text(encoding='utf-8-sig')
            run = json.loads(raw)['run']
            title = str(run.get('title') or '')
            if str(run.get('workLabel') or '').upper() != ticket and not title.upper().startswith(ticket + ':'):
                return None  # another ticket's run
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
    title = re.sub(r'(?i)^' + re.escape(ticket) + r'\s*[:\u2014\u2013-]\s*', '', ' '.join(title.split()))
    return title[:200] or None


def described_title(lines):
    """A title the description itself opens with: a heading, or a short line alone. A paragraph is not one."""
    at = next((i for i, line in enumerate(lines) if line.strip()), None)
    if at is None or GOAL_HEADING.match(lines[at]):
        return None
    line, heading = lines[at].strip(), re.match(r'\s*#{1,6}\s', lines[at])
    if not heading and re.match(r'[-+>|<!=]|\*\s|\*\*\*|\d+[.)]\s|```|~~~', line):
        return None  # a list, a quote, a rule, a comment, a table or a code block
    name = re.sub(r'^\d+[.)]\s+', '', re.sub(r'^#+\s*|[*`]+', '', line)).strip()
    if not re.search(r'\w', name) or GENERIC_HEADING.fullmatch(name.rstrip(' :.!?')):
        return None
    alone = at + 1 >= len(lines) or not lines[at + 1].strip()
    return name if heading or (alone and len(name) <= 60 and name[-1] not in '.:;,') else None


def first_sentence(text, limit=100):
    """The first sentence of a text's first paragraph on one line, cut between words: a phase's name without a title."""
    prose = next((' '.join(part.split()) for part in re.split(r'\n\s*\n', text)
                  if part.strip() and not part.lstrip().startswith('#')), '')
    sentence = re.split(r'(?<=[.!?])\s', prose, maxsplit=1)[0].rstrip('.')
    return sentence if len(sentence) <= limit else sentence[:limit + 1].rsplit(' ', 1)[0].rstrip(',;:')


def ticket_goal(repo, ticket):
    """D-90 (v0.1-475): the description of the ticket the run started from, standing in for a goal file.

    Returns path (`ticket:<KEY>`), ticket, sha256, title, what (the text before the Done-when list) and items (the
    Done-when lines as written); refuses a missing description or one with no Done-when list."""
    if not ticket:
        raise ValueError('Rule 24: a ticket goal needs ORKEST_TICKET')
    path = ticket_description_file(repo)
    if not path:
        raise ValueError('Rule 24: ticket ' + ticket + ' has no description file (ORKEST_TICKET_FILE or ' + TICKET_FILE +
                         ')')
    raw = path.read_bytes()
    if len(raw) > 262144:
        raise ValueError('Rule 24: the description of ticket ' + ticket + ' is over 256 KiB')
    text = raw.decode('utf-8').lstrip('\ufeff').replace('\r\n', '\n')
    items = done_when_items(text)
    if not items:
        raise ValueError('Rule 24: the description of ticket ' + ticket + ' has no "Done when" heading followed by a '
                         'numbered or bulleted list')
    lines = text.split('\n')
    heading = next((i for i, line in enumerate(lines) if GOAL_HEADING.match(line)), len(lines))
    named = run_title(ticket, path) or described_title(lines)
    what = '\n'.join(line for line in lines[:heading] if not re.match(r'^#\s', line)).strip()
    return dict(path=TICKET_GOAL + ticket, ticket=ticket, sha256=hashlib.sha256(raw).hexdigest(),
                title=named or first_sentence(what) or ticket, named=bool(named), what=what, items=items)


def done_when_lines(items):
    """A Done-when list as one clean line per item."""
    joined = []
    for item in items:  # a wrapped item's next lines belong to it
        if GOAL_ITEM.match(item) or not joined:
            joined.append(item)
        else:
            joined[-1] += ' ' + item.strip()
    boxes = [re.sub(r'^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?', '', item).strip() for item in joined]
    return [re.sub(r'\s+', ' ', box) for box in boxes if box]


def ticket_draft(goal, name):
    """A tracker draft built from a ticket description: one phase, one box per Done-when line."""
    boxes = done_when_lines(goal['items'])
    what = goal['what'] or goal['title']
    return ('---\nid: ORK-PENDING\n---\n# ORK-PENDING: ' + name + '\n\n'
            '## AI Continuation Prompt\n\nBuilt from ticket ' + goal['ticket'] + ' (' + goal['title'] + '). What to '
            'build, as the ticket says:\n\n' + '\n'.join('> ' + line if line else '>' for line in what.split('\n')) +
            '\n\nRead the project rules, docs/PROJECT.md and the source this touches before the plan.\n\n'
            '## Open Questions\n\n_(none yet)_\n\n'
            '## Architecture\n\nThe plan records the design and the exact files before the first edit.\n\n'
            '## Current State\n\nPlan-only. No implementation or test result is claimed by this draft.\n\n'
            '## Known Bugs\n\n_(none yet)_\n\n'
            '## What Needs Testing\n\nEach box below, as the ticket\'s Done-when list states it.\n\n'
            '## Implementation Status\n\n| Phase | State | Tier | Effort | Description |\n|---|---|---|---|---|\n'
            '| ORK-PENDING.1 | [ ] not started | med | high | ' + goal['title'].replace('|', '/') + ' |\n\n'
            '## Checklist\n\n### Phase 1 — ' + goal['title'] + '\n\n> verify: unit\n> requires:\n>   skip_budget: 0\n\n' +
            ''.join('- [ ] ORK-PENDING.1.%d — %s\n' % (index, box) for index, box in enumerate(boxes, 1)) +
            '\n## Key Files Reference\n\n| File | Role |\n|---|---|\n| (the plan names them) | |\n\n'
            '## Architecture Notes\n\nThe ticket\'s description is the goal; `## Acceptance (ticket)` quotes its '
            'Done-when list.\n')


SPLIT_PARTS = 6  # GDE-32: a ticket that lists this many parts gets its draft as a file to split into phases


def ticket_parts(goal):
    """How many parts a ticket's text lists before its Done-when list: its longest top-level list, or its numbered
    headings (`### 2. Flight`, `### Part 2`)."""
    longest = count = last = 0
    headings, open_list = {}, False
    fence, blank = None, True
    for line in goal['what'].split('\n'):
        item = re.match(r'(?:[-*+]|(\d+)[.)])[ \t]+\S', line)
        if re.match(r'\s*(```|~~~)', line):
            fence = not fence
        elif fence:
            continue
        elif item:
            number = int(item.group(1) or 0)
            # A paragraph between two items ends a bulleted list; a numbered one goes on at its next number.
            count = count + 1 if open_list or (number and number == last + 1) else 1
            open_list, last = True, number
            longest = max(longest, count)
        elif line.startswith('#'):
            open_list, last = False, 0
            part = re.match(r'(?i)(#{2,6})[ \t]+(?:\d+[.):][ \t]|(?:part|step)[ \t]+\d+)', line)
            if part:
                headings[part.group(1)] = headings.get(part.group(1), 0) + 1
        elif blank and line.strip() and not line[0].isspace():
            open_list = False
        blank = not line.strip()
    return max([longest, *headings.values()])


def split_draft(repo, goal, write=True):
    """A long ticket's draft tracker as a file in the Git dir, for the agent to split before bootstrap; else None.

    Never overwritten, so a restarted run finds the draft it already edited; the name holds the description's hash."""
    if ticket_parts(goal) < SPLIT_PARTS:
        return None
    path = metadata(repo) / 'drafts' / (goal['ticket'].lower() + '-' + goal['sha256'][:8] + '.md')
    if not path.is_file():
        if not write:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        migration.atomic_write(path, ticket_draft(goal, ticket_name(goal)).encode('utf-8'))
    return path


def split_answer(goal, path):
    """The answer fields that hand a long ticket's draft to the agent: what to do with it and the flags that use it."""
    return dict(split=str(ticket_parts(goal)) + ' parts are listed, and one phase for all of them shows no progress '
                'until the end. First edit the draft ' + str(path) + ' into 2 to 6 phases in build order (each a status '
                'row and a heading with its own `> verify:` line and numbered boxes; keep every box), then run '
                'next_command. Unedited, it gives one phase.', draft=str(path), name=ticket_name(goal))


def ticket_name(goal):
    """An uppercase description token from the ticket's title, else its key; never the first words of a paragraph."""
    if not goal.get('named'):
        return goal['ticket'].replace('-', '_')
    words = re.findall(r'[A-Za-z0-9]+', goal['title'])[:5]
    name = '_'.join(word.upper() for word in words)
    return name if re.fullmatch(r'[A-Z][A-Z0-9_]*', name or '') else goal['ticket'].replace('-', '_')


def goal_section(goal):
    """The tracker's acceptance section: the goal named, its blob (or the ticket and its description's hash), and
    its done-when lines quoted as written."""
    if goal.get('ticket') and goal['path'].startswith(TICKET_GOAL):
        return ('## Acceptance (ticket)\n\n> ticket: ' + goal['ticket'] + '\n> ticket-sha256: ' + goal['sha256'] +
                '\n>\n' + ''.join('> ' + line + '\n' for line in goal['items']) + '\n')
    return ('## Acceptance (goal)\n\n> goal: ' + goal['path'] + '\n> goal-blob: ' + goal['blob'] + '\n>\n' +
            ''.join('> ' + line + '\n' for line in goal['items']) + '\n')


def goal_guard(repo, tracker, goal=None):
    """H-6 (GDE-24): a tracker bootstrapped from a goal file refuses verify, checkpoint and promote once that file
    differs from the blob recorded at bootstrap, at HEAD or in the index or worktree. The run reads its goal only.

    `goal` is the run state's record (path, blob, items), which the run cannot edit through the tracker: with it the
    tracker must still hold exactly the section bootstrap wrote, once. Without it the tracker's record is used."""
    text = migration.read_text(repo / tracker['path'])
    tickets = re.findall(r'(?m)^## Acceptance \(ticket\)[ \t]*\r?$', text)
    if (goal and goal.get('ticket')) or (not goal and tickets):
        # D-90: the ticket's description lives with the runner; the tracker keeps the section bootstrap wrote, once.
        if len(tickets) != 1 or (goal and goal_section(goal).rstrip('\n') not in text.replace('\r\n', '\n')):
            raise ValueError('Rule 24: the tracker\'s ## Acceptance (ticket) section no longer matches what bootstrap '
                             'wrote from ticket ' + ((goal or {}).get('ticket') or '') + '; restore it')
        return
    headings = re.findall(r'(?m)^## Acceptance \(goal\)[ \t]*$', text)
    if goal:
        if len(headings) != 1 or goal_section(goal).rstrip('\n') not in text.replace('\r\n', '\n'):
            raise ValueError('Rule 24: the tracker\'s ## Acceptance (goal) section no longer matches what bootstrap '
                             'wrote from ' + goal['path'] + '; restore it')
        name, blob = goal['path'], goal['blob']
    else:
        section = re.search(r'(?ms)^## Acceptance \(goal\)[ \t]*\n(.*?)(?=^## |\Z)', text)
        if not section:
            return
        if len(headings) != 1:
            raise ValueError('Rule 24: the tracker holds more than one ## Acceptance (goal) section')
        name = re.search(r'(?m)^> goal:[ \t]*(\S+)[ \t]*$', section.group(1))
        blob = re.search(r'(?m)^> goal-blob:[ \t]*([0-9a-f]{40,64})[ \t]*$', section.group(1))
        if not name or not blob:
            raise ValueError('Rule 24: the tracker\'s goal record (goal, goal-blob) is incomplete')
        name, blob = name.group(1), blob.group(1)
    if (git(repo, 'rev-parse', '--verify', '--quiet', 'HEAD:' + name, optional=True) != blob or
            git(repo, 'diff', '--name-only', 'HEAD', '--', name, optional=True) or not (repo / name).is_file()):
        raise ValueError('Rule 24: goal file ' + name + ' changed since bootstrap (blob ' + blob[:12] + '); the run '
                         'reads its goal and never changes it: restore it, or a person re-plans the tracker')


def session_flag(options, session):
    """` --session <id>` when the helper made the session itself: nothing in the environment would name it again."""
    if session and not session_id(dict(options, session=None)):
        return ' --session ' + session
    return ''


def helper_command(repo):
    """The helper's own command line prefix, as `next_command` spells it."""
    return python_name() + ' -X utf8 ' + quoted([Path(__file__).resolve().as_posix(), '--repo',
                                                        Path(migration.repository(repo)).as_posix()])


def draft_flags(answer):
    return ' --name ' + answer['name'] + ' --input-file ' + quoted([Path(answer['draft']).as_posix()]) if answer.get('draft') else ''


def goal_pointer(repo, options):
    """H-6 (GDE-24): what an unattended `next` with no run answers when a goal file can start one, else None."""
    session = session_id(options)
    # With no session variable (a container), the pending run is the single run-lock holder's (GDE-25).
    pending = read_session_json(repo, 'pending', session)
    goal = (pending.get('options') or {}).get('goal')
    ticket = env_ticket()
    if lock_fields(repo, pending.get('session')).get('target') != '<bootstrap>' or (
            ticket and goal and goal.startswith(TICKET_GOAL) and goal != TICKET_GOAL + ticket):
        goal = None  # that start was released or belongs to another ticket; `bootstrap` would refuse
    if goal and goal.startswith(TICKET_GOAL):
        try:
            found = ticket_goal(repo, goal[len(TICKET_GOAL):])
            draft = split_draft(repo, found, write=False)
            extra = split_answer(found, draft) if draft else {}
        except (ValueError, OSError):
            extra = {}  # bootstrap itself refuses a description that is gone or changed
        return dict(extra, action='bootstrap', goal=goal, session=pending.get('session'),
                    reason='Bootstrap the tracker from ' + goal + '\'s description (or pass your own grounded draft)',
                    next_command=helper_command(repo) + session_flag(options, pending.get('session')) +
                    ' bootstrap' + draft_flags(extra) + ' --lane unattended')
    if goal:
        return dict(action='bootstrap', goal=goal, session=pending.get('session'),
                    reason='Draft the tracker from ' + goal + ' and bootstrap it',
                    next_command=helper_command(repo) + session_flag(options, pending.get('session')) +
                    ' bootstrap --lane unattended --goal ' + goal + ' --name <NAME> --input-file <draft.md>')
    if ticket:
        bound = bound_trackers(repo, ticket)
        if len(bound) > 1:
            return dict(action='ask', reason=several_bound(ticket, bound))
        if bound and bound[0]['errors']:
            return dict(action='ask', reason=broken_bound(ticket, bound[0]))
        if layout(repo)['needs_migration']:  # an unattended `start` only refuses here
            return dict(action='migration-required', reason='This repository still has its old tracker layout; a person '
                        'runs one attended start (or Update) to migrate it before ' + ticket + ' can run unattended')
        try:
            found = ticket_description_file(repo) and ticket_goal(repo, ticket)
        except (ValueError, OSError, UnicodeDecodeError):
            found = None
        if found:
            branch = current_branch(repo)
            word = options.get('staffing') or (unfinished_start(repo, ticket).get('options') or {}).get('staffing')
            word = ' ' + word if word else ''
            return dict(action='bootstrap', goal=found['path'], reason=(
                ('No run yet; ticket ' + ticket + ' has tracker ' + bound[0]['path'] + ': start resumes it' if bound else
                 'No run yet; ticket ' + ticket + ' has a description with a Done-when list: start from it, and '
                 'bootstrap builds the tracker from it') +
                ('' if word else '. When the request asks for one worker or a team, put `solo` or `team` after the '
                 'ticket id')),
                next_command=helper_command(repo) + ' start ' + ticket + word + ' --lane unattended' +
                ('' if branch == DETACHED else ' --own-branch ' + branch))
    names = sorted((p.name for p in repo.iterdir() if p.is_file() and re.fullmatch(r'(?i)goal[^/\\]*\.md', p.name)),
                   key=lambda n: (n != 'GOAL.md', n.lower()))
    head = git(repo, 'rev-parse', 'HEAD')
    for name in names:
        try:
            goal = goal_file(repo, name, head, session)
        except ValueError:
            continue
        branch = current_branch(repo)
        return dict(action='bootstrap', goal=goal['path'], reason=(
            'No run yet; ' + goal['path'] + ' is a committed goal with a Done-when list: start from it, then '
            '`bootstrap --goal ' + goal['path'] + '`'),
            next_command=helper_command(repo) + ' start <description> --lane unattended --goal ' + goal['path'] +
            ('' if branch == DETACHED else ' --own-branch ' + branch))
    return None


def runner_branch():
    """H-2 (GDE-23): the branch a runner (Orkest's launcher, a Paperclip task) declared for this session, or None.

    It is read from the session's environment only, so nothing is written to or committed in BRANCH_FILE."""
    value = (os.environ.get('ORKEST_RUN_BRANCH') or '').strip()
    return value if value and value != DETACHED else None


FRONT = re.compile(r'\A(﻿?---[ \t]*\r?\n)(.*?)(\r?\n---[ \t]*(?:\r?\n|\Z))', re.S)
TICKET = re.compile(r'[A-Za-z][A-Za-z0-9]{0,15}-[0-9]{1,9}')


def front_matter(text):
    """The tracker's front matter as {key: value} (simple `key: value` lines; quotes stripped)."""
    match = FRONT.match(text or '')
    values = {}
    for line in (match.group(2).splitlines() if match else []):
        key, sep, value = line.partition(':')
        if sep and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', key.strip()):
            values[key.strip()] = value.strip().strip('\'"')
    return values


def with_front_matter(text, updates):
    """`text` with `updates` set in its front matter (None removes a key); other lines keep their order and bytes."""
    match = FRONT.match(text)
    if not match:
        # A tracker without front matter (an old layout) gets a block with just these keys.
        newline = '\r\n' if '\r\n' in text else '\n'
        lines = [key + ': ' + str(value) for key, value in updates.items() if value is not None]
        if not lines:
            return text
        bom = '\ufeff' if text.startswith('\ufeff') else ''
        return bom + '---' + newline + newline.join(lines) + newline + '---' + newline + text[len(bom):]
    newline = '\r\n' if '\r\n' in match.group(0) else '\n'
    lines, seen = [], set()
    for line in match.group(2).splitlines():
        key = line.partition(':')[0].strip()
        if key in updates:
            seen.add(key)
            if updates[key] is not None:
                lines.append(key + ': ' + str(updates[key]))
            continue
        lines.append(line)
    lines.extend(key + ': ' + str(value) for key, value in updates.items() if key not in seen and value is not None)
    return match.group(1) + newline.join(lines) + match.group(3) + text[match.end():]


TIERS = ('lean', 'full')
LEAN_BOXES = 25  # H-7: a goal under this many boxes runs lean unless its draft names a tier


def run_tier(repo, tracker):
    """H-7 (GDE-26): 'lean' or 'full' from the tracker's front matter; a tracker without `tier:` is full."""
    try:
        text = migration.read_text(migration.checked_path(repo, tracker['path']))
    except (OSError, ValueError):
        return 'full'
    return 'lean' if front_matter(text).get('tier') == 'lean' else 'full'


SURFACES = ('ui', 'cli', 'none')
# H-10: dependencies that put a screen in front of a person (the project has a UI a check can look at).
UI_PACKAGES = ('react', 'react-dom', 'vue', 'svelte', 'next', 'nuxt', 'vite', '@playwright/test', 'playwright', 'phaser',
               'three', 'solid-js', '@angular/core', 'electron', 'pixi.js')
VISIBLE = re.compile(r'(?m)^>[ \t]*visible:[ \t]*(screen|screenshot|transcript)[ \t]+(\S+)[ \t]*$')
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp', '.gif')


def detect_surface(repo):
    """H-10 (GDE-26): 'ui', 'cli' or 'none': what a person of this project looks at, from its manifests."""
    try:
        package = json.loads(migration.checked_path(repo, 'package.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):  # UnicodeDecodeError is a ValueError: an undecodable manifest counts as absent
        package = None
    if isinstance(package, dict):
        names = set()
        for key in ('dependencies', 'devDependencies', 'peerDependencies'):
            if isinstance(package.get(key), dict):
                names.update(package[key])
        if names.intersection(UI_PACKAGES):
            return 'ui'
    if any((repo / name).is_file() for name in ('index.html', 'public/index.html', 'src/index.html')):
        return 'ui'
    if isinstance(package, dict) and package.get('bin'):
        return 'cli'
    try:
        pyproject = (repo / 'pyproject.toml').read_text(encoding='utf-8-sig')
    except (OSError, ValueError):
        pyproject = ''
    if re.search(r'(?m)^\[(project\.scripts|tool\.poetry\.scripts)\]', pyproject):
        return 'cli'
    if (repo / 'Cargo.toml').is_file() and (repo / 'src/main.rs').is_file():
        return 'cli'
    if (repo / 'go.mod').is_file() and ((repo / 'main.go').is_file() or (repo / 'cmd').is_dir()):
        return 'cli'
    return 'none'


def names_target(command, target):
    """True when one argument of `command` is `target`: the argument itself, its path before `::`, or a dotted
    test id under it (`tools.test_x` names `tools.test_x.T.test_y`). Never a substring of a word."""
    target = target.strip()
    if not target:
        return False
    for arg in command:
        value = str(arg).replace('\\', '/')
        for candidate in (value, value.split('::', 1)[0], value.partition('=')[2]):
            if candidate and (candidate == target or candidate.endswith('/' + target) or
                              candidate.startswith(target + '.') and '/' not in target):
                return True
    return False


def visible_checks(repo, tracker, scope, records):
    """H-10 (GDE-26): {phase: [check]} for the `> visible:` lines of each phase in `scope`, each with `satisfied`.

    screen <target>: an accepted green receipt of these phases ran a command naming <target> (an e2e test).
    screenshot|transcript <path>: the file is committed at HEAD, not empty, and changed since the phase's base."""
    text = migration.read_text(repo / tracker['path'])
    head = git(repo, 'rev-parse', 'HEAD')
    receipts = [r for record in records.values() for r in record.get('tests') or []
                if r.get('accepted') and r.get('expected') == 'green']
    found = {}
    for number in scope:
        checks = []
        for kind, target in VISIBLE.findall(phase_section(text, number) or ''):
            check = dict(kind=kind, target=target, satisfied=False)
            if kind == 'screen':
                ran = next((r for r in receipts if names_target(r.get('command') or [], target)), None)
                if ran:
                    check.update(satisfied=True, receipt=ran['id'])
                else:
                    check['why'] = 'no accepted green run names ' + target
            else:
                listed = git(repo, 'ls-tree', '-l', head, '--', target, optional=True).split()
                base = records[number].get('base')
                if len(listed) < 4 or listed[1] != 'blob':
                    check['why'] = target + ' is not committed'
                elif listed[3] in ('-', '0'):
                    check['why'] = target + ' is empty'
                elif kind == 'screenshot' and not target.lower().endswith(IMAGE_SUFFIXES):
                    check['why'] = target + ' is not an image'
                elif base and not git(repo, 'diff', '--name-only', base, head, '--', target, optional=True):
                    check['why'] = target + ' was not changed in this phase'
                else:
                    check.update(satisfied=True, blob=listed[2])
            checks.append(check)
        found[number] = checks
    return found


def tracker_closed(repo, tracker):
    """D-87 (GDE-26): 'agent', 'override' or None, from the tracker's front matter `closed:`."""
    try:
        return front_matter(migration.read_text(migration.checked_path(repo, tracker['path']))).get('closed') or None
    except (OSError, ValueError, KeyError):
        return None


def check_closed(repo, tracker, options):
    """A closed tracker takes no run: an override close refuses every start, an agent's close every unattended one
    (a person may still promote it). Reverting the close commit reopens it."""
    closed = tracker_closed(repo, tracker) if tracker else None
    if closed == 'override' or (closed and lane(options) == 'unattended'):
        raise ValueError('Tracker ' + (tracker['id'] or tracker['path']) + ' is closed' +
                         (' by override' if closed == 'override' else ' by its agent') +
                         ' (closed: ' + closed + '); revert its close commit to reopen it')


def run_commits(repo, base):
    """The run's work commits since `base`, oldest first: [{sha, subject}]."""
    rows = git(repo, 'log', '--reverse', '--format=%H%x09%s', base + '..HEAD', optional=True) if base else ''
    return [dict(sha=sha, subject=subject) for sha, _, subject in (row.partition('\t') for row in rows.splitlines())
            if sha]


def close_command(repo, query, options):
    """D-87 (GDE-26): close a tracker as one git commit of its front matter.

    `--as agent`: the run closes the tracker it holds, only when sure (every box evidenced, every phase bookkept, a
    passing fresh-clone gate on HEAD covering every phase, and an audit report that passes every Done-when line). Otherwise it writes
    nothing and answers `ask`: why, and the run's work commits (sha and subject) for a person's manual check.
    `--as override --by <person>`: a person closes it whatever is left; unchecked boxes stay unchecked, listed as
    waived. An override is never evidence: promotion still needs every box."""
    repo = migration.repository(repo)
    kind = options.get('close_as')
    if kind not in ('agent', 'override'):
        raise ValueError('close needs --as agent or --as override')
    session = session_id(options)
    if kind == 'agent':
        active = read_session_json(repo, 'active', session)
        state = read_json(state_path(repo, active['key']), {}) if active.get('key') else {}
        tracker = next((t for t in discover(repo) if t['path'] == state.get('target')), None)
        if not tracker or state.get('session') != session or lock_fields(repo, session).get('target') != tracker['path']:
            raise ValueError('An agent closes only the tracker its own run holds; start it first')
        if query and query.casefold() not in ((tracker['id'] or '').casefold(), tracker['path'].casefold(),
                                              tracker_key(tracker['path'])):
            raise ValueError('This run holds ' + (tracker['id'] or tracker['path']) + ', not ' + query)
        if lane(options) != state['options']['lane']:
            raise ValueError('Execution lane changed; restart through preflight')
        preflight(repo, tracker, state['options'])
    else:
        if lane(options) == 'unattended':
            raise ValueError('Rule 24: a close by override is a person\'s act; the unattended lane never overrides')
        if not (options.get('by') or '').strip():
            raise ValueError('close --as override needs --by <person>: an override records who closed it')
        resolution = resolve_target(query, discover(repo), None, project_key(repo))
        if resolution['action'] != 'run':
            raise ValueError('close --as override needs one live tracker id or name; ' +
                             ('several match: ' + ', '.join(resolution['candidates']) if resolution['candidates']
                              else 'none matches ' + repr(query)))
        matches = [t for t in discover(repo) if t['path'] == resolution['target']['path']]
        tracker, state = matches[0], None
        holder = target_holder(repo, tracker['path'])
        if holder:
            raise ValueError('A run holds ' + (tracker['id'] or tracker['path']) + ' (session ' + holder + '); it '
                             'releases first, or a person stops it')
    text, before = migration.read_text(repo / tracker['path']), (repo / tracker['path']).read_bytes()
    if front_matter(text).get('closed'):
        raise ValueError((tracker['id'] or tracker['path']) + ' is already closed (closed: ' + front_matter(text)['closed'] +
                         ')')
    if git(repo, 'status', '--porcelain', '--', tracker['path']):
        raise ValueError(tracker['path'] + ' has uncommitted edits; commit or drop them before closing')
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    ident = tracker['id'] or tracker_stem(tracker['path'])
    if kind == 'agent':
        reasons, records = [], state.get('phases') or {}
        for box in tracker['boxes']:
            if not box['done']:
                reasons.append('box ' + box['id'] + ' has no evidence')
            elif not box['adopted'] and not valid_commit(repo, (records.get(box['phase']) or {}).get('commits', {}).get(box['id'])):
                reasons.append('box ' + box['id'] + ' has no checkpoint commit in this run')
        for number in planned_phases(tracker):
            if not valid_commit(repo, (records.get(number) or {}).get('bookkeeping')):
                reasons.append('phase ' + number + ' has no QA and bookkeeping commit')
        covered, missing = fresh_gates_for(repo, state, tracker)
        if missing:
            reasons.append('no passing fresh-clone gate on HEAD covers ' + missing_text(repo, state, missing))
        owned = sorted(set().union(*[set(r.get('paths') or []) for r in records.values()])) if records else []
        if owned and git(repo, 'status', '--porcelain', '--', *owned):
            reasons.append('owned files have uncommitted edits')
        report = None
        if not reasons:  # anything else unfinished is asked first; then the audit must be there
            report, failed = audit_report(repo, state, tracker, options.get('input_file'), 'close --as agent')
            reasons.extend('the audit says ' + row['verdict'] + ' on "' + row['line'] + '": ' + row['evidence'] for row in failed)
        if reasons:
            commits = run_commits(repo, state.get('base'))
            return dict(action='ask', tracker=tracker['path'], checks=reasons, commits=commits, reason=(
                'Not sure ' + ident + ' is done: ' + '; '.join(reasons) + '. Asking for a manual check of these ' +
                str(len(commits)) + ' commits instead of closing.'))
        gate = latest_fresh_gate(covered)
        if not gate:  # nothing planned to prove (every phase adopted): no fresh gate covers the run
            commits = run_commits(repo, state.get('base'))
            return dict(action='ask', tracker=tracker['path'], checks=['no fresh-clone gate covers the run'],
                        commits=commits, reason='Not sure ' + ident + ' is done: no fresh-clone gate covers the run. '
                        'Asking for a manual check of these ' + str(len(commits)) + ' commits instead of closing.')
        by = (os.environ.get('ORKEST_RUN_ID') or '').strip() or 'session ' + session
        why = (options.get('reason') or '').strip() or ('every box evidenced; fresh gate ' + gate['id'] + ' passed on ' +
                                                         gate['head_at_end'][:12])
        fields = {'closed': 'agent', 'closed-by': by, 'closed-at': now, 'closed-reason': ' '.join(why.split()),
                  'closed-gate': gate['id']}
        message = 'docs(orkest): close ' + ident + ' (agent): every box evidenced, fresh gate ' + gate['id'] + ' passed'
        saved = state['options']
        deferred = unwritten_drafts(repo, state, tracker)
        if deferred:  # GDE-32: the run's closing note and its close are one commit
            text = run_note(repo, state, tracker, deferred)[0]
        text = follow_newlines(text, text.rstrip() + '\n\n## Audit\n\n' + audit_text(report))
    else:
        by = ' '.join(options['by'].split())
        why = ' '.join((options.get('reason') or '').split())
        fields = {'closed': 'override', 'closed-by': by, 'closed-at': now, 'closed-reason': why or None}
        waived = [box['id'] for box in tracker['boxes'] if not box['done']]
        message = 'docs(orkest): close ' + ident + ' by override (' + by + ')' + (': ' + why if why else '')
        saved = dict(lane='interactive')
        session = session or 'close-override-' + str(uuid.uuid4())
    new = with_front_matter(text, fields)
    if kind == 'override':
        new = new.rstrip() + ('\n\n## Closed by override\n\nClosed ' + now[:10] + ' by ' + by +
                              (': ' + why if why else '') + '. Not evidence (D-87): the unchecked boxes are waived, '
                              'not done; promotion still needs every box.\n\n' +
                              (''.join('- ' + box + ' — waived\n' for box in waived) or '- (no unchecked box)\n'))
    migration.atomic_write(repo / tracker['path'], new.encode('utf-8'))
    try:
        commit = scoped_commit(repo, saved, message, [tracker['path']], session, ticket=tracker['id'] or tracker['path'])
    except (ValueError, OSError):
        migration.atomic_write(repo / tracker['path'], before)
        raise
    result = dict(action='done', committed=True, commit=commit, closed=kind, tracker=tracker['path'], by=by)
    if kind == 'agent':
        for number in deferred:
            state['phases'][number]['run_logbook'] = state['run_bookkeeping'] = commit
        stamp_tracker(state.get('phases', {}), new)
        state['closed'] = commit
        save_json(state_path(repo, run_key(tracker)), state)
        release(repo, options)
    else:
        result['waived'] = waived
    return result


def env_ticket():
    """H-9 (GDE-26): the ticket the runner says started this run (`ORKEST_TICKET`), validated, or None."""
    value = (os.environ.get('ORKEST_TICKET') or '').strip()
    if not value:
        return None
    if not TICKET.fullmatch(value):
        raise ValueError('ORKEST_TICKET must be a ticket id such as MM-215, not ' + repr(value[:40]))
    return value.upper()


def check_ticket(repo, tracker, ticket):
    """Refuse a tracker already bound to a different ticket than the run's."""
    if ticket and tracker:
        bound = front_matter(migration.read_text(repo / tracker['path'])).get('ticket')
        if bound and bound.upper() != ticket:
            raise ValueError('Tracker ' + (tracker['id'] or tracker['path']) + ' is bound to ticket ' + bound +
                             ', not ' + ticket + ' (ORKEST_TICKET); a tracker belongs to one ticket (D-13)')


def bind_ticket(repo, tracker, ticket, options, session):
    """H-9 (GDE-26): write `ticket:` into an unbound tracker's front matter in its own commit. Returns the commit."""
    path = repo / tracker['path']
    old = migration.read_text(path)
    if front_matter(old).get('ticket') or options.get('no_commit'):
        return None
    if git(repo, 'status', '--porcelain', '--', tracker['path']):
        raise ValueError('Cannot bind ticket ' + ticket + ': ' + tracker['path'] + ' has uncommitted edits')
    migration.atomic_write(path, with_front_matter(old, {'ticket': ticket}).encode('utf-8'))
    try:
        return scoped_commit(repo, options, 'docs(orkest): bind ' + (tracker['id'] or tracker_stem(tracker['path'])) +
                             ' to ticket ' + ticket, [tracker['path']], session)
    except (ValueError, OSError):
        migration.atomic_write(path, old.encode('utf-8'))
        raise


INTEGRATION_NAMES = ('main', 'master', 'develop', 'development')  # never a run's own branch


def own_run_branch(repo, branch, options):
    """H-8 (GDE-26): Rule 24's branch guard for an unattended run on `branch` (not detached).

    The run's own branch comes from `--own-branch`, else `ORKEST_RUN_BRANCH`. When one names it, the checked-out
    branch must be it and must not be the integration branch the project declares in BRANCH_FILE, the origin's default
    branch or a conventional integration name (INTEGRATION_NAMES); the integration branch is not inferred from the
    local branches then (inference took the run branch itself when it was the clone's only local branch,
    Track 3). Only when neither names it is the integration branch inferred, and any other branch is the run's own."""
    named = options.get('own_branch') or runner_branch()
    if named:
        if branch != named:
            raise ValueError('Rule 24: unattended run must remain on its own branch (' + named + ', not ' + branch + ')')
        if branch == branch_policy(repo)['integration']:
            raise ValueError('Rule 24: unattended run must remain on its own branch; ' + branch + ' is the integration '
                             'branch ' + BRANCH_FILE + ' declares')
        remote = git(repo, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD', optional=True)
        if branch in INTEGRATION_NAMES or (remote and branch == remote.split('/', 1)[-1]):
            raise ValueError('Rule 24: unattended run must remain on its own branch; ' + branch + ' is an integration '
                             'branch name, never a run\'s own')
        return branch
    try:
        integration = integration_branch(repo)
    except ValueError as error:
        raise ValueError('Rule 24: unattended run must remain on its own branch; name it with --own-branch or '
                         'ORKEST_RUN_BRANCH (' + str(error) + ')')
    if branch == integration:
        raise ValueError('Rule 24: unattended run must remain on its own branch, not the integration branch ' +
                         integration + '; check out the run\'s branch and name it with --own-branch or ORKEST_RUN_BRANCH')
    return branch


def branch_policy(repo):
    path = migration.checked_path(repo, BRANCH_FILE)
    return parse_branch_policy(migration.read_text(path) if path.is_file() else None)


def integration_branch(repo):
    declared = branch_policy(repo)['integration']
    if declared:
        if declared not in git(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads').splitlines():
            raise ValueError('%s: integration names no local branch: %s' % (BRANCH_FILE, declared))
        return declared
    remote = git(repo, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD', optional=True)
    default = remote.split('/', 1)[-1] if remote else ''
    branches = git(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads').splitlines()
    if not default:
        default = next((name for name in ('main', 'master') if name in branches), '')
    if not default and len(branches) == 1:
        default = branches[0]
    if not default:
        raise ValueError('Cannot establish the integration branch')
    for candidate in ('develop', 'development'):
        if candidate in branches and git(repo, 'rev-list', '--count', candidate + '..' + default) == '0':
            return candidate
    return default


def discover(repo):
    paths = sorted(path for pattern in ('docs/*.md', 'docs/orkest/*.md') for path in repo.glob(pattern)
                   if tracker_layout(path.relative_to(repo).as_posix()))
    trackers = []
    for path in paths:
        name = path.relative_to(repo).as_posix()
        path = migration.checked_path(repo, name)
        if path.is_file():
            trackers.append(parse_tracker(migration.read_text(path), name))
    return trackers


def discover_all(repo):
    """Every tracker the board shows: live ones plus done/, planned/ and parked/ (discover reads live ones only)."""
    trackers = discover(repo)
    for folder in ('done', 'planned', 'parked'):
        for path in sorted(repo.glob('docs/orkest/%s/*.md' % folder)):
            name = path.relative_to(repo).as_posix()
            if tracker_layout(name) and migration.checked_path(repo, name).is_file():
                trackers.append(parse_tracker(migration.read_text(path), name))
    return trackers


def layout(repo):
    paths = git(repo, 'ls-files', '--cached', '--others', '--exclude-standard', '-z').split('\0')
    marker = migration.checked_path(repo, 'docs/orkest/.layout')
    version = None
    if marker.exists():
        raw = migration.read_text(marker).strip()
        if not raw.isdigit():
            raise ValueError('Malformed layout marker')
        version = int(raw)
    return detect_layout(filter(None, paths), version)


def compatibility_verified(repo):
    manifest = read_json(BIN.parent / 'orkest-compatibility.json', {})
    if manifest.get('schema') != 1 or not manifest.get('files'):
        return False
    for name, expected in manifest['files'].items():
        path = migration.checked_path(repo, name)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return False
    return True


# The write format's capability is required: a reader certified only for older
# filenames would silently miss trackers written after migration.
CONSUMER_CAPABILITIES = ('ork-layout-v1', WRITE_CAPABILITY, 'orkest-skill-v1')


def consumer_readiness(repo):
    """Missing registration is unknown; a tracker or a boolean is not deployment proof."""
    config = read_json(migration.checked_path(repo, '.orkest/consumers.json'), {})
    if (not isinstance(config, dict) or type(config.get('schema')) is not int or
            config['schema'] != 1 or not isinstance(config.get('required'), list)):
        return dict(ready=False, reason='Consumer requirements are not explicitly registered')
    if not config['required']:
        return dict(ready=True, reason='Project explicitly declares no external consumer requirements')
    seen = set()
    try:
        for required in config['required']:
            name, revision = required['name'], required['revision']
            if not isinstance(name, str) or not name or name in seen or not re.fullmatch(r'[0-9a-f]{40,64}', revision):
                raise ValueError('Invalid or duplicate consumer identity')
            seen.add(name)
            def artifact(relative, expected):
                if not isinstance(relative, str) or not relative.startswith('.orkest/receipts/'):
                    raise ValueError('Consumer evidence must be project-local receipts')
                data = migration.checked_path(repo, relative).read_bytes()
                if hashlib.sha256(data).hexdigest() != expected:
                    raise ValueError('Consumer evidence bytes changed')
                return data
            receipt = json.loads(artifact(required['receipt'], required['sha256']))
            if (type(receipt.get('schema')) is not int or receipt['schema'] != 1 or receipt.get('consumer') != name or
                    receipt.get('revision') != revision or not isinstance(receipt.get('capabilities', []), list)):
                raise ValueError('Consumer receipt does not certify the required revision and capabilities')
            missing = [token for token in CONSUMER_CAPABILITIES if token not in receipt.get('capabilities', [])]
            if missing:
                raise ValueError(name + ' receipt lacks required capabilities: ' + ', '.join(missing))
            tests, deployed = receipt['tests'], receipt['deployment']
            if (tests.get('revision') != revision or type(tests.get('exit_code')) is not int or
                    tests['exit_code'] != 0 or type(tests.get('passed')) is not int or
                    tests['passed'] <= 0 or type(tests.get('total')) is not int or
                    tests['passed'] != tests['total'] or deployed.get('revision') != revision or
                    deployed.get('verified') is not True):
                raise ValueError('Consumer tests or deployment are incomplete or revision-mismatched')
            for stage in (tests, deployed):
                artifact(stage['evidence'], stage['sha256'])
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as error:
        return dict(ready=False, reason='Consumer compatibility evidence rejected: ' + str(error))
    return dict(ready=True, reason='All registered consumers have matching test and deployment receipts')


def preflight(repo, tracker, options):
    branch = current_branch(repo)
    if git(repo, 'diff', '--name-only', '--diff-filter=U'):
        raise ValueError('Unresolved merge conflicts')
    if lane(options) == 'unattended':
        if not tracker and not options.get('goal'):
            raise ValueError('Rule 24: unattended runs require their explicit existing target')
        if branch == DETACHED:
            # The AFK worker and the runner sandbox use `git worktree add --detach`: that worktree is the run's own.
            if options.get('own_branch') or not linked_worktree(repo):
                raise ValueError('Rule 24: a detached HEAD is a run\'s own only in a linked worktree with no '
                                 '--own-branch; otherwise check out the run\'s own branch')
        else:
            own_run_branch(repo, branch, options)
        if tracker and any(box['human'] and not box['checked'] for box in tracker['boxes']):
            raise ValueError('Rule 24: unchecked human box blocks the whole tracker')
        text = migration.read_text(repo / tracker['path']) if tracker else ''
        if re.search(r'(?im)^>\s*agent-blocked\b', text):
            raise ValueError('Rule 24: repo-scope agent-blocked tracker')
    elif branch == DETACHED:
        raise ValueError('Wrong branch: HEAD is detached; check out the live integration branch %s' %
                         integration_branch(repo))
    elif branch != runner_branch() and not branch_allowed(branch, integration_branch(repo), branch_policy(repo)):
        raise ValueError('Wrong branch: use the live integration branch %s, or declare this branch in %s' % (
            integration_branch(repo), BRANCH_FILE))
    if tracker:
        text = migration.read_text(repo / tracker['path'])
        if tracker['errors']:
            raise ValueError('Invalid tracker: ' + '; '.join(tracker['errors']))
        if re.search(r'(?m)^\s*\*\*Resolution:\*\*\s*(?:___\s*)?$', text):
            raise ValueError('Open Questions must be resolved before running')
    for name in ('scheduler.json', '.orkest/scheduler.json'):
        config = read_json(repo / name, {})
        for shift in config.get('shifts', []):
            target = tracker['path'] if tracker else ''
            if (shift.get('enabled') is True and target in shift.get('targetImpls', []) and
                    shift.get('enabledUntil', '') > datetime.datetime.now(datetime.timezone.utc).isoformat()):
                raise ValueError('Tracker is an armed scheduler target: ' + shift.get('setupId', 'unknown'))


def run_key(tracker):
    value = tracker['id'] or tracker_stem(tracker['path'])
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', value):
        raise ValueError('Invalid tracker state key')
    return value


def safe_token(text):
    """A file-name-safe spelling of a session id or tracker stem (`:` is not allowed on Windows)."""
    return re.sub(r'[^A-Za-z0-9_.-]', '_', text)[:80]


def lock_name(target, session):
    """The per-run lock file: one per tracker (`<stem>-<hash>.lock`), one per session for a bootstrap."""
    if target == '<bootstrap>':
        return 'bootstrap-' + safe_token(session) + '.lock'
    return (safe_token(Path(target).stem)[:60] + '-' +
            hashlib.sha256(target.casefold().encode('utf-8')).hexdigest()[:8] + '.lock')


def read_lock(path):
    try:
        return dict(re.findall(r'(?m)^([a-z_]+):\s*([^\n]*)$', migration.read_text(path)))
    except OSError:
        return {}  # released between the listing and the read


def roadmap_columns(repo, promoted=None):
    """column_of for orkest_roadmap: the tracker's board column and stage; `promoted` (a path) counts as done."""
    def column_of(tracker):
        if promoted and tracker['path'] == promoted:
            return 'done', 'promoted'
        return tracker_board(repo, tracker)
    return column_of


def roadmap_command(repo, options):
    """`roadmap`: rewrite the generated block of the roadmap from the trackers and commit only that file.

    Interactive only; refused over uncommitted edits to the roadmap; `--dry` returns the text and writes nothing."""
    import orkest_roadmap
    path = options.get('roadmap_path') or orkest_roadmap.default_path(repo)
    migration.checked_path(repo, path)
    if lane(options) == 'unattended':
        raise ValueError('Rule 24: unattended runs never refresh the roadmap')
    if git(repo, 'status', '--porcelain', '--untracked-files=all', '--', path):
        raise ValueError(path + ' has uncommitted edits; commit or discard them, then refresh')
    result = orkest_roadmap.refresh(repo, discover_all(repo), roadmap_columns(repo), path, create=options.get('create'),
                                    project=repo.name)
    out = dict(action='roadmap', path=path, changed=result['changed'], stale=result['stale'],
               problem=result['problem'])
    if result['problem'] or not result['changed'] or options.get('dry'):
        if options.get('dry') and result['text']:
            out['text'] = result['text']
        return out
    session = session_id(options)
    if not session:
        raise ValueError('The roadmap commit needs a session id (--session or the engine variable)')
    target = migration.checked_path(repo, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    before = target.read_bytes() if target.is_file() else None
    migration.atomic_write(target, result['text'].encode('utf-8'))
    try:
        out['commit'] = scoped_commit(repo, options, 'docs(orkest): refresh the ' + ('project doc' if path.endswith(
                                      'PROJECT.md') else 'roadmap') + ' from the trackers', [path],
                                      session, ticket='')
    except (ValueError, OSError):
        if before is None:
            target.unlink()
        else:
            migration.atomic_write(target, before)
        raise
    return out


def family_report(repo, options):
    """`family`: the session tree with closure verdicts (orkest_family), from the agent's session export, closing
    reports, this checkout's run locks and live gates. Read-only: nothing is messaged or archived."""
    import orkest_family
    import orkest_gate
    snapshot = orkest_family.read_snapshot(options.get('session_report'))
    reports = orkest_family.read_reports(options.get('closing_reports'))
    locks = {}
    for path in run_lock_paths(repo):
        fields = read_lock(path)
        for key in ('session', 'cli_session'):
            if fields.get(key):
                locks[fields[key]] = fields.get('target') or path.name
    gates = {}
    for entry in orkest_gate.listing(repo, sys.modules[__name__]):
        if entry.get('state') in ('running', 'queued') and entry.get('session'):
            gates[entry['session']] = entry['id']
    result = orkest_family.family(snapshot, reports, locks, gates, str(repo), options.get('root'))
    if options.get('close_plan'):
        if snapshot is None:
            raise ValueError('A close plan needs --session-report: without the session list nothing is finished')
        result['close_plan'] = orkest_family.close_plan(result, options.get('approved'))
    return result


def run_lock_paths(repo):
    """Every run lock of this checkout: the legacy single `run.lock` (before v0.1-467) first, then `locks/*.lock`."""
    legacy = metadata(repo) / 'run.lock'
    folder = metadata(repo) / 'locks'
    return ([legacy] if legacy.is_file() else []) + (sorted(folder.glob('*.lock')) if folder.is_dir() else [])


def own_lock(repo, session):
    """(path, fields) of the run lock `session` holds, or (None, {}). A session runs one tracker at a time."""
    if session:
        for path in run_lock_paths(repo):
            fields = read_lock(path)
            if fields.get('session') == session:
                return path, fields
    return None, {}


def target_holder(repo, target):
    """The session holding the run lock for `target` (the legacy run.lock holds every target), or None."""
    for path in run_lock_paths(repo):
        fields = read_lock(path)
        if fields and (path.name == 'run.lock' or fields.get('target') == target):
            return fields.get('session')
    return None


def lock_fields(repo, session=None):
    """The fields of `session`'s run lock; without a session, of the first run lock found (`{}`: none held)."""
    if session:
        return own_lock(repo, session)[1]
    for path in run_lock_paths(repo):
        fields = read_lock(path)
        if fields:
            return fields
    return {}


def write_lock(path, fields, create=False):
    data = ''.join(key + ': ' + value + '\n' for key, value in fields.items())
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('x', encoding='utf-8', newline='\n') as handle:
            handle.write(data)
    else:
        migration.atomic_write(path, data.encode('utf-8'))


def new_lock_fields(repo, session, target, branch=None):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    fields = dict(session=session, target=target, branch=branch or current_branch(repo), started=now,
                  host=platform.node().replace(' ', '_'), heartbeat=now)
    fields.update(family_fields(session))
    return fields


def family_fields(session):
    """Who started this session (`parent_session`, from --parent-session or ORKEST_PARENT_SESSION) and the engine's
    own CLI session id when it differs from the app id, so the family tree can join locks to sessions (v0.1-468)."""
    found = {}
    parent = os.environ.get('ORKEST_PARENT_SESSION', '')
    cli = os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_SESSION_ID') or ''
    for key, value in (('parent_session', parent), ('cli_session', cli if cli != session else '')):
        if re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', value or ''):
            found[key] = value
    return found


def relabel_lock(repo, session, target):
    """Point this session's run lock at `target` (a bootstrap or migration resolved it), keeping its times."""
    path, fields = own_lock(repo, session)
    if not fields:
        raise ValueError('This session holds no run lock to relabel')
    old = fields.get('target')
    fields['target'] = target
    if path.name == 'run.lock':
        write_lock(path, fields)
        return
    destination = metadata(repo) / 'locks' / lock_name(target, session)
    if destination != path:
        migration.check_writer_locks(repo, session, target, recover=True)
        try:
            write_lock(destination, fields, create=True)
        except FileExistsError:
            raise ValueError('Another writer took the run lock for ' + target + ' first')
        path.unlink(missing_ok=True)
    else:
        write_lock(path, fields)
    migration.lock_event(repo, 'lock-relabel', session, target, holder=old)


def state_dir_file(repo, kind, session):
    return metadata(repo) / kind / (safe_token(session) + '.json')


def read_session_json(repo, kind, session):
    """Per-session `active/` or `pending/` state; falls back to the legacy single `<kind>.json` for one release."""
    if session:
        value = read_json(state_dir_file(repo, kind, session), None)
        if value is not None:
            return value
    legacy = read_json(metadata(repo) / (kind + '.json'), None)
    if legacy is not None:
        return legacy
    # No pointer for this session (a person's shell, a gate supervisor, another tool's session id): the one live
    # run, never a guess between several.
    holders = {read_lock(path).get('session') for path in run_lock_paths(repo)} - {None}
    if len(holders) == 1:
        return read_json(state_dir_file(repo, kind, holders.pop()), {})
    folder = metadata(repo) / kind
    files = sorted(folder.glob('*.json')) if folder.is_dir() else []
    return read_json(files[0], {}) if not holders and len(files) == 1 else {}


def save_session_json(repo, kind, session, value):
    path = state_dir_file(repo, kind, session)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, value)
    legacy = metadata(repo) / (kind + '.json')
    if legacy.is_file():
        try:
            old = read_json(legacy, {})
            owner = old.get('session')
            if not owner and old.get('key'):
                owner = read_json(state_path(repo, old['key']), {}).get('session')
        except (ValueError, OSError, KeyError):
            owner = None
        if owner == session:
            legacy.unlink(missing_ok=True)  # this session moved to the per-session file


def drop_session_json(repo, kind, session):
    state_dir_file(repo, kind, session).unlink(missing_ok=True)
    legacy = metadata(repo) / (kind + '.json')
    if legacy.is_file() and read_json(legacy, {}).get('session') == session:
        legacy.unlink()


CREATED_LOCKS = []  # run locks this process created: a failed call releases only these


def lock_refused(repo, session, target, reason, holder=None):
    """Record a refused lock request in the run metrics (best effort, like every lock event)."""
    if holder is None:
        try:
            holder = target_holder(repo, target)
        except (ValueError, OSError):
            holder = None
    migration.lock_event(repo, 'lock-refused', session, target, holder=holder, reason=reason)


def acquire(repo, tracker, options):
    session = session_id(options) or str(uuid.uuid4())
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', session):
        raise ValueError('Session identity must be a single safe token')
    target = tracker['path'] if tracker else '<bootstrap>'
    try:
        migration.check_writer_locks(repo, session, target, recover=True)
    except ValueError:
        lock_refused(repo, session, target, 'held')
        if target != '<bootstrap>':
            enqueue(repo, session, target)
        raise
    dequeue(repo, session, target)
    path, existing = own_lock(repo, session)
    if existing:
        if existing.get('target') != target:
            info = migration.lock_info(path, migration.read_text(path))
            lock_refused(repo, session, target, 'held', existing.get('session'))
            raise ValueError('This session already runs ' + str(existing.get('target')) + ' (' +
                             migration.holder_text(info) + '). This run wants ' + target +
                             '; finish or release that run first (one tracker per session; other sessions may run '
                             'other trackers in parallel). ' + migration.lease_text(info) +
                             '; if you know the owner is gone, run: ' + migration.RECOVER_HINT)
        touch_lock(repo, session)
        return session
    path = metadata(repo) / 'locks' / lock_name(target, session)
    try:
        write_lock(path, new_lock_fields(repo, session, target), create=True)
    except FileExistsError:
        lock_refused(repo, session, target, 'held', read_lock(path).get('session'))
        raise ValueError('Another writer took the run lock for ' + target + ' first; wait for it to finish')
    CREATED_LOCKS.append(session)
    migration.lock_event(repo, 'lock-acquire', session, target)
    return session


def retake_lock(repo, session, target, branch):
    """Re-create this session's own run lock after it was cleared; lose quietly to any other writer."""
    migration.check_writer_locks(repo, session, target, recover=True)  # a legacy or foreign lock still blocks
    try:
        write_lock(metadata(repo) / 'locks' / lock_name(target, session),
                   new_lock_fields(repo, session, target, branch), create=True)
        migration.lock_event(repo, 'lock-retake', session, target)
    except FileExistsError:
        pass  # another session took it between the check and now; the ownership check reports it


def stamp_tracker(phases, text):
    """Record the tracker bytes this run just wrote on every phase record.

    The run owns the whole tracker, and `next` plans every phase before the first box, so a write
    for one phase (plan, checkpoint, bookkeeping) must not look like a foreign edit to another."""
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    for record in phases.values():
        record['tracker_sha256'] = digest


def touch_lock(repo, session):
    """Show the owner is still working: refresh the heartbeat of this session's own run lock.

    The file is read again right before the replace: a lock recovered and taken by another session after the
    first read is never overwritten (a periodic refresh runs beside other sessions' calls)."""
    if not session:
        return
    path, fields = own_lock(repo, session)
    if not fields:
        return
    fields['heartbeat'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    data = ''.join(key + ': ' + value + '\n' for key, value in fields.items()).encode('utf-8')
    try:
        current = dict(re.findall(r'(?m)^([a-z_]+):\s*([^\n]*)$', migration.read_text(path)))
    except OSError:
        return  # released or recovered meanwhile: there is nothing of ours to refresh
    if current.get('session') != session or current.get('target') != fields.get('target'):
        return
    migration.atomic_write(path, data)


def refresh_interval():
    """Seconds between heartbeat refreshes while a call blocks (ORKEST_LOCK_REFRESH_S, default 60)."""
    try:
        value = float(os.environ.get('ORKEST_LOCK_REFRESH_S') or 60)
    except ValueError:
        value = 60.0
    return max(0.05, value) if value > 0 else 60.0


class LockRefresher:
    """Keep the owner's heartbeat fresh while a long call blocks (verify, gate wait); a dead process stops it."""

    def __init__(self, repo, session):
        self.repo, self.session = repo, session
        self.stop = threading.Event()
        self.thread = None

    def run(self):
        while not self.stop.wait(refresh_interval()):
            try:
                touch_lock(self.repo, self.session)
            except Exception:
                pass  # a refresh is best effort; the next call or tick tries again

    def __enter__(self):
        if self.session:
            self.thread = threading.Thread(target=self.run, name='orkest-lock-refresh', daemon=True)
            self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)
        return False


def migrate_aside(repo, session):
    """Migrate the layout in a clean temporary worktree and fast-forward this checkout to it.

    Local edits stay exactly where they are: Git refuses the fast-forward if one overlaps a file the
    migration touches, and then nothing changes. Returns the migration plan."""
    repo = migration.repository(repo)
    git(repo, 'symbolic-ref', '--short', 'HEAD')  # a detached HEAD cannot be fast-forwarded safely
    token = uuid.uuid4().hex[:8]
    root = metadata(repo) / ('aside-' + token)
    temp_branch = 'orkest-aside-' + token
    root.parent.mkdir(parents=True, exist_ok=True)
    git(repo, 'worktree', 'add', '-b', temp_branch, str(root), 'HEAD')
    try:
        plan = migration.build_plan(root, session=session)
        outcome = migration.apply_plan(root, plan, session=session)
        if not outcome.get('committed'):
            raise ValueError('Nothing to migrate aside')
        head = git(root, 'rev-parse', 'HEAD')
        merged = bounded(['git', '-C', str(repo), 'merge', '--ff-only', head], capture_output=True, text=True,
                                encoding='utf-8', errors='replace')
        if merged.returncode:
            raise ValueError('Cannot fast-forward over local changes: ' + (merged.stderr or merged.stdout).strip()[:300])
        import orkest_upgrade
        orkest_upgrade.migration_handover(repo, plan['moves'], sys.modules[__name__])
        return plan
    finally:
        subprocess.run(['git', '-C', str(repo), 'worktree', 'remove', '--force', str(root)], capture_output=True)
        subprocess.run(['git', '-C', str(repo), 'worktree', 'prune'], capture_output=True)
        subprocess.run(['git', '-C', str(repo), 'branch', '-D', temp_branch], capture_output=True)


def recover_locks(repo, options):
    """List the foreign writer locks; with --confirm-inactive remove them, recording each."""
    repo = migration.repository(repo)
    found = migration.writer_locks(repo, session_id(options))
    rows = [dict(info['fields'], lock=str(lock), stale=info['stale'], idle_minutes=int(info['idle'] / 60),
                 title=migration.session_title(info['fields'].get('session', '')))
            for lock, info in found]
    if not options.get('confirm_inactive'):
        return dict(action='locks', locks=rows, note='Nothing removed. Re-run with --confirm-inactive once you know '
                    'every listed owner is gone; a running session must be waited for.')
    for lock, info in found:
        migration.recover_lock(repo, lock, info, 'confirmed-inactive')
    return dict(action='recovered', locks=rows)


def release(repo, options=None, sticky=True):
    """Remove the caller's run lock. An owner's release of its run is recorded in run state (`released_at`), so
    no later step retakes the lock silently; only `start` takes it again. A failed call's cleanup passes
    sticky=False: it gives back only a lock that same call created."""
    repo = migration.repository(repo)
    options = options or {}
    path, fields = own_lock(repo, session_id(options))
    legacy = read_lock(metadata(repo) / 'run.lock')
    if not fields and ((not session_id(options) and lock_fields(repo)) or legacy):
        # Nothing of the caller's to release, and a lock it cannot release (the legacy one holds every target).
        raise ValueError('Only the owning session can release its writer lock')
    if fields:
        path.unlink(missing_ok=True)
        migration.lock_event(repo, 'lock-release', fields.get('session'), fields.get('target'))
    if sticky:
        try:
            active = read_session_json(repo, 'active', session_id(options))
            state_file = state_path(repo, active['key']) if active.get('key') else None
            state = read_json(state_file, {}) if state_file else {}
            if (state and state.get('session') == session_id(options) and
                    (not fields or fields.get('target') == state.get('target'))):
                state['released_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                save_json(state_file, state)
        except (ValueError, OSError, KeyError):
            pass  # the lock is already gone; a run without state has nothing to mark
    waiting = next_in_queue(repo, fields['target']) if fields and fields.get('target') else None
    return dict(action='released', next_in_queue=waiting) if waiting else dict(action='released')


def project_key(repo):
    """The declared project key, or None; an invalid key file is an error, never a silent fallback."""
    path = migration.checked_path(repo, KEY_FILE)
    return read_key(migration.read_text(path)) if path.exists() else None


def writer_lock_report(repo):
    """Every writer lock (the run lock under the Git dir and legacy tracker locks), for tools that preview
    an update or a run without taking a lock themselves. A lock that cannot be read is listed as such."""
    try:
        found = migration.writer_locks(repo, include_own=True)
    except (ValueError, OSError, UnicodeError) as error:
        return [dict(path=None, unreadable=str(error))]
    report = []
    for lock, info in found:
        try:
            shown = lock.relative_to(repo).as_posix()
        except ValueError:
            shown = 'git-dir:orkest/' + lock.name  # a linked worktree's run lock lives outside the tree
        fields = info['fields']
        report.append(dict(path=shown, session=fields.get('session'), target=fields.get('target'),
                           branch=fields.get('branch'), started=fields.get('started'), host=fields.get('host'),
                           idle_min=int(info['idle'] / 60), stale=bool(info['stale']),
                           foreign_host=bool(info['foreign_host'])))
    return report


def inspect(repo, query='', options=None, ticket=None):
    """`ticket`: the query is this ticket's id, so a tracker bound to another ticket is not a match for it."""
    options = options or {}
    repo = migration.repository(repo)
    trackers = discover(repo)
    if ticket:
        trackers = [t for t in trackers if tracker_ticket(repo, t) in ('', ticket)]
    active = read_session_json(repo, 'active', session_id(options)).get('target')
    resolution = resolve_target(query, trackers, active, project_key(repo))
    # A malformed existing document must not become an overwriteable bootstrap target.
    for tracker in trackers:
        if tracker['errors'] and query and query.casefold() in (tracker_key(tracker['path']),
                                                              (tracker['id'] or '').casefold()):
            raise ValueError('Matching tracker is invalid; repair its metadata first')
    result = dict(resolution=resolution, layout=layout(repo),
                  compatibility_verified=compatibility_verified(repo),
                  consumer_readiness=consumer_readiness(repo),
                  branch=current_branch(repo),
                  dirty=bool(git(repo, 'status', '--porcelain', '--untracked-files=all')),
                  writer_locks=writer_lock_report(repo))
    if resolution['action'] == 'run':
        preflight(repo, resolution['target'], options)
        # The board column this tracker's state puts its ticket in (D-68), so a person sees it where they work.
        column, stage = tracker_board(repo, resolution['target'])
        result['board'] = dict(column=column, stage=stage)
    return result


def inspect_for_start(repo, query, options, ticket):
    """`inspect`, with the run's own ticket id resolved too (D-90): it resumes the live tracker bound to the ticket,
    else builds one. `start` inspects again after an Update check and a migration, and each time must resolve alike."""
    if not ticket or (query or '').strip().upper() != ticket:
        return inspect(repo, query, options)
    bound = bound_trackers(repo, ticket)  # before the id: a tracker's own number can equal another ticket's
    if len(bound) == 1:
        target = bound[0]
        if target['errors']:
            raise ValueError(broken_bound(ticket, target))
        result = inspect(repo, target['id'] or tracker_stem(target['path']), options)
        if (result['resolution']['target'] or {}).get('path') != target['path']:
            result['resolution'] = dict(action='run', target=target, candidates=[target['path']])
        result['resolution']['reason'] = 'The tracker bound to ' + ticket
        return result
    result = inspect(repo, query, options, ticket)
    if bound:
        result['resolution'] = dict(action='ask', target=None, candidates=[t['path'] for t in bound],
                                    reason=several_bound(ticket, bound))
    elif result['resolution']['action'] == 'ask':
        result['resolution'] = dict(result['resolution'], action='bootstrap', target=None,
                                    reason='Ticket ' + ticket + ' has no tracker yet; its description builds one')
    return result


def bound_trackers(repo, ticket):
    """The live trackers whose front matter names the ticket."""
    return [t for t in discover(repo) if t['lifecycle'] == 'live' and tracker_ticket(repo, t) == ticket]


def tracker_ticket(repo, tracker):
    return str(front_matter(migration.read_text(repo / tracker['path'])).get('ticket') or '').upper()


def broken_bound(ticket, tracker):
    return ('The tracker bound to ' + ticket + ' (' + tracker['path'] + ') is invalid; repair its metadata first: ' +
            '; '.join(tracker['errors']))


def several_bound(ticket, bound):
    return ('%d live trackers are bound to %s (%s); start the one to continue by its own id' % (
        len(bound), ticket, ', '.join((t['id'] or '?') + ' ' + t['path'] for t in bound)))


def unfinished_start(repo, ticket):
    """The newest start of this ticket on this branch that has no tracker yet, whatever its session: a restarted
    container starts again under a new session id."""
    folder, branch = metadata(repo) / 'pending', current_branch(repo)
    found = []
    for path in (folder.glob('*.json') if folder.is_dir() else []):
        try:
            record = read_json(path, {})
            if record.get('ticket') == ticket and record.get('branch') == branch:
                found.append((path.stat().st_mtime, path.name, record))
        except (ValueError, OSError, AttributeError):
            continue
    return max(found, key=lambda row: row[:2])[2] if found else {}


def start(repo, query='', options=None):
    options = options or {}
    repo = migration.repository(repo)
    ticket = env_ticket()  # H-9: an invalid ORKEST_TICKET or another bound ticket refuses before any lock
    result = inspect_for_start(repo, query, options, ticket)
    if options.get('dry'):
        result.update(action='stopped', reason='Dry run; no writes, locks or migration')
        return result
    resolution = result['resolution']
    if resolution['action'] == 'ask':
        return dict(result, action='ask', reason=resolution['reason'])
    target = resolution['target']
    check_ticket(repo, target, ticket)
    check_closed(repo, target, options)
    hold = holds(repo).get((target.get('id') or target['path'])) if target else None
    if hold:
        # A person moved it to blocked on the board (v0.1-468): no run starts until a person moves it back.
        return dict(result, action='stopped', reason='On hold by %s on the board: %s. Move it out of Blocked to '
                    'release it' % (hold.get('actor') or 'a person', hold.get('reason') or 'no reason given'))
    if options.get('goal') and not target and lane(options) == 'unattended':
        # H-6 (GDE-24): the person's committed goal stands in for the missing tracker; checked before any lock.
        options['goal'] = goal_file(repo, options['goal'], git(repo, 'rev-parse', 'HEAD'), session_id(options))['path']
    elif not target and ticket and not options.get('goal') and ticket_description_file(repo):
        # D-90 (v0.1-475): the description of the ticket the run started from is its goal, in either lane.
        try:
            goal = ticket_goal(repo, ticket)
            options['goal'], options['goal_sha256'] = goal['path'], goal['sha256']
        except (ValueError, OSError) as error:
            if lane(options) == 'unattended':
                raise
            # A person is here to draft the tracker, so a description without a Done-when list is no obstacle.
            options['goal'] = None
            result['ticket_note'] = str(error) + '; draft the tracker as usual'
    else:
        options['goal'] = None
    noted = {key: result[key] for key in ('ticket_note',) if key in result}  # kept over the inspections below
    preflight(repo, target, options)
    import orkest_budget
    budget = orkest_budget.check(repo, options, sys.modules[__name__])
    if budget['action'] == 'stop':
        return dict(result, action='stopped', reason=budget['reason'], budget=budget)
    if not result['layout']['supported']:
        raise ValueError('Unsupported layout version')
    upgrade_deferred = False
    if (repo / 'orkest-upgrade.json').is_file():
        import orkest_upgrade
        upgrade_options = dict(options, execute=lane(options) == 'interactive' and not options.get('no_commit'),
                               session=session_id(options), lane=lane(options))
        upgrade_result = orkest_upgrade.reconcile(repo, repo, upgrade_options, sys.modules[__name__])
        owned = lock_fields(repo, session_id(options))
        if (upgrade_result['status'] == 'writer-active' and owned
                and owned.get('session') == session_id(options)):
            # Resume existing owned work, but never migrate around the shared writer gate.
            upgrade_deferred = True
        elif upgrade_result['status'] == 'lock-held':
            # Another session's run holds back only the repository-wide Update, not this run: defer the Update
            # to a later start and go on. This run's own lock is taken at acquire, per tracker (v0.1-470).
            upgrade_deferred = True
        elif upgrade_result['status'] not in ('complete', 'layout-deferred', 'preview'):
            return dict(result, action='stopped', reason=upgrade_result.get('reason', upgrade_result['status']), upgrade=upgrade_result)
        resolved_query = (target['id'] or tracker_stem(target['path'])) if target else query
        result = dict(inspect_for_start(repo, resolved_query, options, ticket), **noted)
        if result['resolution']['action'] == 'ask':
            return dict(result, action='ask', reason=result['resolution']['reason'])
        target = result['resolution']['target']
        if upgrade_result['status'] == 'lock-held':
            result['upgrade'] = upgrade_result  # why the Update waits; the run itself goes on
    pending = upgrade_deferred and result['layout']['needs_migration']
    if result['layout']['needs_migration']:
        if lane(options) == 'unattended' or not result['compatibility_verified']:
            return dict(result, action='migration-required', reason='Install verified compatibility before migration')
        if result['dirty'] and not options.get('no_commit') and result['consumer_readiness']['ready']:
            # Dirty tree: migrate in a clean temporary worktree instead of refusing new work.
            try:
                migration.check_writer_locks(repo, session_id(options), recover=True)
                migrate_aside(repo, session_id(options) or str(uuid.uuid4()))
                result = dict(inspect_for_start(repo, query, options, ticket), **noted)
                target = result['resolution']['target']
                pending = False
            except (ValueError, OSError, RuntimeError) as error:
                # Fall through to the original deferral; nothing was changed. Say why, so the stop is fixable.
                result = dict(result, aside_error=str(error))
        if result['layout']['needs_migration'] and (result['dirty'] or options.get('no_commit') or
                                                    not result['consumer_readiness']['ready']):
            if not target or target['id'] is not None:
                reason = ('Pending migration only permits existing legacy work. The migration needs a clean '
                          'tree: commit or move aside local changes, or run `' + python_name() + ' bin/orkest-migrate.py '
                          '--repo <root> --apply` in a clean checkout or worktree of this branch as its own '
                          'commit, then start the new work')
                if result.get('aside_error'):
                    # The cause, in the sentence a person reads; `aside_error` keeps it machine-readable too.
                    reason += '. Aside migration failed: ' + ' '.join(result['aside_error'].split())
                return dict(result, action='migration-required', reason=reason)
            pending = True
    session = acquire(repo, target, options)
    options['session'] = session
    # Other runs in this checkout, shown so a person sees the parallel work; overlaps carry the shared paths.
    others = [read_lock(path) for path in run_lock_paths(repo)]
    result['parallel_runs'] = [dict(session=fields.get('session'), target=fields.get('target'))
                               for fields in others if fields and fields.get('session') != session]
    if target:
        overlaps = overlap_warning(repo, session, target['path'])
        if overlaps:
            result['overlap_warning'] = [dict(session=s, target=t, paths=p) for s, t, p in overlaps]
            if recent_overlaps(repo, session) >= OVERLAP_ESCALATE:
                # O8: repeated collisions are no longer a warning; the later run waits or asks its person.
                release(repo, dict(options, session=session), sticky=False)
                return dict(result, action='stopped', session=session, reason=(
                    'This run overlapped other live runs %d times in %d min (%s); wait for them to checkpoint, or ask '
                    'the person whether to continue in parallel' % (recent_overlaps(repo, session), OVERLAP_WINDOW_MIN,
                    '; '.join(o['target'] + ': ' + ', '.join(o['paths'][:3]) for o in result['overlap_warning']))))
    if result['layout']['needs_migration'] and not pending:
        try:
            plan = migration.build_plan(repo, session=session)
            migration.apply_plan(repo, plan, session=session)
            resolved_query = query
            if target:
                moved = next((move for move in plan['moves'] if move['source'] == target['path']), None)
                resolved_query = moved['id'] if moved else target['id'] or query
            result = dict(inspect_for_start(repo, resolved_query, options, ticket), **noted)
            target = result['resolution']['target']
            relabel_lock(repo, session, target['path'] if target else '<bootstrap>')
        except Exception:
            release(repo, dict(options, session=session))
            raise
    saved_options = {key: options.get(key) for key in
                     ('no_commit', 'no_promote', 'stop_at', 'own_branch', 'goal', 'goal_sha256',
                      'staffing', 'subagents')}
    saved_options.update(lane=lane(options), person_invoked=lane(options) == 'interactive', default_run=True)
    state = dict(schema=1, session=session, target=target['path'] if target else None,
                 query=query, branch=result['branch'], base=git(repo, 'rev-parse', 'HEAD'),
                 options=saved_options, facts={'compatibility_verified': result['compatibility_verified']},
                 migration_pending=pending, baseline_status=status_raw(repo),
                 staged_diff_hash=hashlib.sha256(git(repo, 'diff', '--cached').encode('utf-8')).hexdigest(),
                 unstaged_diff_hash=hashlib.sha256(git(repo, 'diff').encode('utf-8')).hexdigest())
    if budget.get('snapshot'):
        state['budget_snapshot'] = budget['snapshot']
    saved_options['harness'] = options.get('harness') or (
        'codex' if os.environ.get('CODEX_SESSION_ID') else 'claude-code' if os.environ.get('CLAUDE_CODE_SESSION_ID') else
        'grok' if os.environ.get('GROK_SESSION_ID') else None)
    if target:
        key = run_key(target)
        previous = read_json(state_path(repo, key), {})
        if (previous.get('target') == target['path'] and previous.get('branch') == state['branch'] and
                (state['branch'] != DETACHED or descends_from(repo, previous.get('base', state['base'])))):
            state['phases'] = previous.get('phases', {})
            state['base'] = previous.get('base', state['base'])
        if previous.get('target') == target['path'] and previous.get('goal'):
            state['goal'] = previous['goal']  # H-6: the goal guard's record survives a restarted run
        if previous.get('target') == target['path'] and not saved_options.get('staffing'):
            # D-91: `solo` or `team` belongs to the task; whether a session has subagents belongs to the session.
            saved_options['staffing'] = (previous.get('options') or {}).get('staffing')
        state['facts'].update(previous.get('facts', {}))
        state['facts']['compatibility_verified'] = result['compatibility_verified']
        save_json(state_path(repo, key), state)
        save_session_json(repo, 'active', session, dict(target=target['path'], key=key))
        if ticket:
            # H-9 (GDE-26): the run's tracker and the ticket that started it are one (D-13, D-68).
            try:
                bound = bind_ticket(repo, target, ticket, saved_options, session)
            except (ValueError, OSError):
                release(repo, dict(options, session=session), sticky=False)
                raise
            if bound:
                stamp_tracker(state.get('phases', {}), migration.read_text(repo / target['path']))
                save_json(state_path(repo, key), state)
                result['ticket_commit'] = bound
            result['ticket'] = ticket
    else:
        if ticket:
            state['ticket'] = ticket
            result['ticket'] = ticket
            if not saved_options.get('staffing'):  # `solo` or `team` belongs to the task, not to a session
                saved_options['staffing'] = (unfinished_start(repo, ticket).get('options') or {}).get('staffing')
        save_session_json(repo, 'pending', session, state)
    initial = 'plan' if target else 'bootstrap'
    if options.get('stop_at') == initial:
        release(repo, dict(options, session=session))
        return dict(result, action='stopped', session=session, reason='Explicit stop before ' + initial)
    if options.get('goal'):
        result = dict(result, goal=options['goal'])
        if not target and options['goal'].startswith(TICKET_GOAL):
            found = ticket_goal(repo, options['goal'][len(TICKET_GOAL):])
            draft = split_draft(repo, found)
            result.update(split_answer(found, draft) if draft else {})
    return dict(result, action=initial, session=session, migration_pending=pending, budget=budget,
                reason='Establish exact phase scope before source edits' if target else 'Draft grounded phases from repository context')


def reserve_tracker_id(repo, counter, identities, key, preview):
    allocation = allocate_id(counter, identities, key)
    if preview:
        return allocation
    common = (repo / git(repo, 'rev-parse', '--git-common-dir')).resolve()
    reservations = common / 'orkest' / 'tracker-numbers'
    if reservations.resolve() != reservations:
        raise ValueError('Tracker reservations must stay in the common Git directory')
    folders = [reservations]
    origin = origin_reservations(repo)
    if origin and origin != reservations:
        folders.insert(0, origin)  # a clone of a local checkout reserves there first, so neither reuses a number
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
    while True:
        number = str(id_number(allocation['id']))
        try:
            # Atomic across linked worktrees and local clones. An interrupted writer leaves a gap, never a reused ID.
            (folders[0] / number).mkdir()
            for folder in folders[1:]:
                (folder / number).mkdir(exist_ok=True)
            return allocation
        except FileExistsError:
            allocation = allocate_id(allocation['next_counter'], identities, key)


def origin_reservations(repo):
    """The tracker reservations of `origin` when it is a checkout on this machine (a local clone's source)."""
    url = git(repo, 'config', '--get', 'remote.origin.url', optional=True)
    if not url or '://' in url or not Path(url).is_dir():
        return None
    common = git(Path(url), 'rev-parse', '--path-format=absolute', '--git-common-dir', optional=True)
    return (Path(common) / 'orkest' / 'tracker-numbers').resolve() if common else None


def bootstrap(repo, options):
    """Persist an agent-grounded draft; never invent architecture or acceptance proof."""
    repo = migration.repository(repo)
    pending = read_session_json(repo, 'pending', session_id(options))
    owner = lock_fields(repo, session_id(options))
    session = session_id(options)
    if not session or owner.get('session') != session or owner.get('target') != '<bootstrap>':
        raise ValueError('Bootstrap requires the owning pending run')
    saved = pending.get('options', {})
    goal = None
    if str(saved.get('goal') or '').startswith(TICKET_GOAL):
        # D-90 (v0.1-475): the run's ticket description, re-read; the ticket stays the one the run started with.
        if lane(options) != saved.get('lane') or (options.get('goal') and options['goal'] != saved['goal']):
            raise ValueError('Rule 24: this run started from ' + saved['goal'] + '; bootstrap it from that ticket')
        if env_ticket() and TICKET_GOAL + env_ticket() != saved['goal']:
            raise ValueError('Rule 24: ORKEST_TICKET changed since start (' + saved['goal'] + ')')
        goal = ticket_goal(repo, saved['goal'][len(TICKET_GOAL):])
        if goal['sha256'] != saved.get('goal_sha256'):
            raise ValueError('Rule 24: the description of ' + saved['goal'] + ' changed since start; start again from '
                             'the current one')
    elif lane(options) == 'unattended' or saved.get('lane') == 'unattended':
        # H-6 (GDE-24): only from the goal file named at start, still committed by a person and unchanged.
        if not options.get('goal') or not saved.get('goal') or lane(options) != saved.get('lane'):
            raise ValueError('Rule 24: unattended bootstrap is forbidden')
        if str(options['goal']).replace('\\', '/').strip() != saved['goal']:
            raise ValueError('Rule 24: goal file ' + str(options['goal']) + ' is not the goal this run started with (' +
                             saved['goal'] + ')')
        goal = goal_file(repo, saved['goal'], pending.get('base'), session)
    preflight(repo, None, saved)
    if git(repo, 'rev-parse', 'HEAD') != pending.get('base'):
        raise ValueError('Repository advanced since bootstrap preflight; restart discovery')
    name = options.get('name') or (ticket_name(goal) if goal and goal.get('ticket') else '')
    if not re.fullmatch(r'[A-Z][A-Z0-9_]*(?:-[A-Z0-9_]+)*', name):
        raise ValueError('Name must be an uppercase description token')
    if options.get('input_file'):
        draft = draft_path(repo, options['input_file']).read_text(encoding='utf-8')
    elif goal and goal.get('ticket'):
        draft = ticket_draft(goal, name)  # D-90: the tracker comes from the ticket's description
    else:
        raise ValueError('A repository-grounded draft is required')
    sections = ('AI Continuation Prompt', 'Open Questions', 'Architecture', 'Current State',
                'Known Bugs', 'What Needs Testing', 'Implementation Status', 'Checklist',
                'Key Files Reference', 'Architecture Notes')
    if any('## ' + section not in draft.splitlines() for section in sections):
        raise ValueError('Draft is missing a required protocol section')
    # A draft generated from the ticket holds the ticket's own words ("Replace with the new API"), not placeholders.
    # They keep that reading when a split renumbers their box.
    bare = lambda line: re.sub(r'^- \[ \] ORK-PENDING(?:\.\d+)+ — ', '- ', line)
    said = set(map(bare, ticket_draft(goal, name).splitlines())) if goal and goal.get('ticket') else set()
    if re.search(r'<TBD>|___|Replace with|YYYY-MM-DD|^- \[[xX]\]', '\n'.join(
            line for line in draft.splitlines() if bare(line) not in said), re.M):
        raise ValueError('Draft contains placeholders or unearned checked boxes')
    if re.search(r'(?m)^\s*\*\*Resolution:\*\*\s*$', draft):
        raise ValueError('Draft has unresolved Open Questions')
    if re.search(r'(?mi)^#{1,6}[ \t]+Acceptance \((goal|ticket)\)', draft):
        raise ValueError('Draft may not hold an Acceptance (goal) or (ticket) section; bootstrap writes it from the '
                         'goal file or the ticket')
    identities = []
    # Descriptions collide casefolded across every tracker suffix and lifecycle folder.
    legacy = [*repo.glob('docs/*.md'), *(repo / 'docs/impl').rglob('*.md')]
    for path in sorted(legacy):
        if tracker_suffix(path.name) == '-IMPL.md' and tracker_key(path.name) == name.casefold():
            raise ValueError('Description collides with an existing or archived tracker')
    for path in sorted((repo / 'docs/orkest').rglob('*.md')):
        if tracker_suffix(path.name) not in ('-ORK.md', '.imp.md'):
            continue
        relative = path.relative_to(repo).as_posix()
        body = migration.read_text(migration.checked_path(repo, relative))
        # Lifecycle directories do not change the identity contract.
        parsed = parse_tracker(body, 'docs/orkest/' + path.name)
        # Allocation needs only a valid identity; box/phase shape drift in older trackers is doctor's finding.
        if parsed['id'] is None:
            raise ValueError('Invalid existing tracker: ' + relative)
        identities.append(parsed['id'])
        if tracker_key(path.name) == name.casefold():
            raise ValueError('Description collides with an existing or archived tracker')
    counter_path = migration.checked_path(repo, 'docs/orkest/.next-id')
    raw = migration.read_text(counter_path).strip() if counter_path.exists() else '1'
    if not raw.isdigit():
        raise ValueError('Invalid next-id counter')
    import orkest_staffing
    draft = orkest_staffing.normalize_tiers(draft)  # D-91: a tier, never a model; refused before a number is taken
    allocation = reserve_tracker_id(repo, int(raw), identities, project_key(repo),
                                    preview=bool(options.get('dry') or saved.get('no_commit')))
    identity = allocation['id']
    target = 'docs/orkest/' + tracker_filename(name)
    body = migration.tracker_content(draft, identity, name).replace('ORK-PENDING', identity)
    date = datetime.date.today().isoformat()
    if re.search(r'(?m)^> Updated:', body):
        body = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + date, body)
    else:
        body = body.replace('# ' + identity + ': ' + name + '\n',
                            '# ' + identity + ': ' + name + '\n\n> Updated: ' + date + '\n', 1)
    ticket = env_ticket() or pending.get('ticket')
    if ticket:
        # H-9 (GDE-26): the ticket that started the run is bound in the new tracker's front matter.
        drafted = front_matter(body).get('ticket')
        if drafted and drafted.upper() != ticket:
            raise ValueError('Draft names ticket ' + drafted + ', but this run belongs to ticket ' + ticket)
        body = with_front_matter(body, {'ticket': ticket})
    tier = front_matter(body).get('tier')
    if tier and tier not in TIERS:
        raise ValueError('Draft names tier ' + tier + '; a tracker\'s tier is lean or full')
    surface = front_matter(body).get('surface')
    if surface and surface not in SURFACES:
        raise ValueError('Draft names surface ' + surface + '; a tracker\'s surface is ui, cli or none')
    detected = detect_surface(repo)
    if surface == 'none' and detected != 'none':
        raise ValueError('Draft names surface none, but this project shows a ' + detected + ' surface; name ' +
                         detected + ' (and a `> visible:` check per phase), or leave surface out')
    if not surface:
        body = with_front_matter(body, {'surface': detected})
    if not tier:
        # H-7 (GDE-26): a small goal runs lean; long, multi-session work keeps the full ceremony.
        boxes = len(parse_tracker(body, target)['boxes'])
        body = with_front_matter(body, {'tier': 'lean' if boxes < LEAN_BOXES else 'full'})
    if goal:
        at = body.find('\n## Implementation Status')
        body = body + '\n' + goal_section(goal) if at < 0 else body[:at + 1] + goal_section(goal) + body[at + 1:]
    parsed = parse_tracker(body, target)
    if parsed['errors'] or not parsed['boxes'] or not 1 <= len(parsed['phases']) <= 6:
        raise ValueError('Invalid draft phases/boxes: ' + '; '.join(parsed['errors']))
    if any(not box['id'].startswith(identity + '.') for box in parsed['boxes']):
        raise ValueError('New tracker boxes must use ORK-PENDING identity')
    preview = bool(saved.get('no_commit'))
    # D-90 (v0.1-475): the tracker is the record. Bootstrap writes no CONTEXT, TODO, docs index or logbook line;
    # the project doc's generated block and the board show the new tracker.
    writes = {}
    writes.update({target: body, 'docs/orkest/.next-id': str(allocation['next_counter']) + '\n',
                   'docs/orkest/.layout': '1\n'})
    # An open edit to a shared doc is committed on its own first; any other dirty write target stays a stop.
    dirty = dirty_paths(repo)
    shared = set() if preview else set(SHARED_DOCS)
    overlap = dirty.intersection(writes) - shared
    if overlap:
        raise ValueError('Bootstrap would mix existing edits in: ' + ', '.join(sorted(overlap)))
    if options.get('dry'):
        return dict(action='stopped', id=identity, paths=list(writes), committed=False, reason='Dry bootstrap preview',
                    would_commit_existing=sorted(dirty.intersection(writes) & shared))
    if commit_existing_shared(repo, saved, session, writes, 'bootstrap'):
        pending['base'] = git(repo, 'rev-parse', 'HEAD')
        save_session_json(repo, 'pending', session, pending)
    before = {name: (repo / name).read_bytes() if (repo / name).exists() else None for name in writes}
    try:
        for filename, content in writes.items():
            migration.atomic_write(migration.checked_path(repo, filename), content.encode('utf-8'))
        commit = None
        if not preview:
            commit = scoped_commit(repo, saved, 'docs(orkest): bootstrap ' + identity + ': ' + name,
                                   list(writes), session, ticket=identity)
    except (ValueError, OSError):
        if git(repo, 'rev-parse', 'HEAD') == pending['base']:
            for filename, content in before.items():
                path = repo / filename
                if path.is_file() and path.read_bytes() == writes[filename].encode('utf-8'):
                    if content is None:
                        path.unlink()
                    else:
                        migration.atomic_write(path, content)
        raise
    pending.update(target=target, bootstrap_commit=commit, bootstrap_preview=preview)
    if goal and goal.get('ticket'):
        pending['goal'] = dict(path=goal['path'], ticket=goal['ticket'], sha256=goal['sha256'], items=goal['items'])
    elif goal:
        pending['goal'] = dict(path=goal['path'], blob=goal['blob'], commit=goal['commit'], items=goal['items'])
    save_json(state_path(repo, identity), pending)
    save_session_json(repo, 'active', session, dict(target=target, key=identity))
    relabel_lock(repo, session, target)
    drop_session_json(repo, 'pending', session)
    if ticket:
        # Earlier starts of this ticket that never got a tracker are over; a live one still holds its lock.
        for path in list((metadata(repo) / 'pending').glob('*.json')):
            try:
                record = read_json(path, {})
                if (record.get('ticket') == ticket and record.get('branch') == pending.get('branch') and
                        not own_lock(repo, record.get('session'))[1]):
                    path.unlink(missing_ok=True)
            except (ValueError, OSError, AttributeError):
                continue
    return dict(action='plan', id=identity, target=target, committed=bool(commit), commit=commit, preview=preview)


TEST_RUNNERS = ('unittest', 'pytest')


def test_target(arg):
    """`arg` as a dotted test name, or None. Paths (`tools/test_x.py`) and pytest node ids
    (`tests/test_p.py::Case::test_a`) become `tools.test_x` and `tests.test_p.Case.test_a`."""
    path, _, node = str(arg).partition('::')
    if path.endswith('.py'):
        path = path[:-3].replace('\\', '/').lstrip('./').replace('/', '.')
    name = '.'.join([path] + [part for part in node.split('::') if part]) if node else path
    if name in TEST_RUNNERS or 'test' not in name.lower() or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', name):
        return None
    return name


def test_targets(argv):
    """The test names a command runs: dotted names with `test` in them (`tools.test_x`, `test_x.Case`)."""
    return [name for name in (test_target(arg) for arg in argv or []) if name]


NODE_TOOLS = ('npm', 'pnpm', 'yarn')
FOLDER_FLAGS = ('--prefix', '-C', '--dir', '--cwd')
SHELLS = ('sh', 'bash', 'dash', 'zsh')
QUIET_FLAGS = ('-B', '-u', '-q', '-v', '-vv', '--silent', '--nologo')
# Options that run fewer tests than named, or none: a gate may use one only as its proof did.
NARROWING = re.compile(r'(-k.*|-m.*|--co|--collect-only|--ignore(-glob)?|--deselect|--lf|--last-failed|--sw|--stepwise|'
                       r'--setup-(plan|only)|--fixtures|--markers|--list\S*|--dry-run|--help|-h|--version)(=.*)?')
# Options of a Python test runner whose next word is a value, not a test.
VALUE_FLAGS = ('--rootdir', '--confcutdir', '-c', '-o', '-p', '-W', '--junitxml', '--basetemp', '-n', '--jobs', '--tier')
CHAIN = '&&'


def program(word):
    """`npm` for `npm`, `npm.cmd` or a full path to it; one name for every Python."""
    name = re.sub(r'\.(exe|cmd|bat)$', '', str(word).replace('\\', '/').rsplit('/', 1)[-1].casefold())
    return 'python' if re.fullmatch(r'py|python[0-9.]*', name) else name


def run_steps(repo, argv, limit):
    """(output, exit code) of a command; a literal `&&` runs the next one only after a pass, as `gate run` does."""
    chain, place, output, end = split_chain(argv), Path(repo), '', time.time() + limit
    if not all(chain):
        raise ValueError("a '&&' argument needs a command on both sides")
    while chain:
        words = chain.pop(0)
        if words[0] == 'cd' and len(words) == 2 and chain:
            place = place / words[1]
            continue
        if CHAIN in argv:
            output += 'orkest gate runs: ' + quoted(words) + '\n'
        result = subprocess.run(direct_argv(words), cwd=str(place), capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=max(1, end - time.time()), shell=False)
        output += result.stdout + result.stderr + ('\n' if chain else '')
        if result.returncode:
            return output, result.returncode
    return output, 0


def split_chain(argv):
    """The commands of an argument list joined by `&&` arguments, each a list of its own words."""
    parts = [[]]
    for word in argv or []:
        if word == CHAIN:
            parts.append([])
        else:
            parts[-1].append(str(word))
    return parts


def script_parts(words):
    """The commands a `sh -c "a && b"` runs, or None when the script could end well without running each of them."""
    at = next((i for i, word in enumerate(words) if re.fullmatch(r'-[a-z]*c', word)), None)
    if program(words[0]) not in SHELLS or at is None or len(words) <= at + 1:
        return None
    script = words[at + 1].strip().replace('2>&1', ' ')
    if '\n' in script:
        return None
    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    if any(token != CHAIN and re.fullmatch(r'[();<>|&]+', token) for token in tokens):
        return None
    parts = split_chain(tokens)
    return None if any(not part or part[0] in ('exit', 'return', 'exec', 'trap', '!') for part in parts) else parts


def command_steps(argv, folder=''):
    """GDE-32: [(folder, words)], what a gate or proof command runs, so two spellings of one command compare equal.

    It opens `&&` chains and plain `sh -c` scripts, follows `cd`, and gives npm, pnpm and yarn one form (`--prefix d`
    or `-C d` is the folder, `run test` and `t` are `test`). What it cannot read with certainty stays one step as it is."""
    parts, steps = split_chain(argv), []
    for words in parts:
        script = script_parts(words) if words else None
        if script:  # its own shell: a `cd` inside moves nothing outside
            steps.extend(command_steps([word for part in script for word in [CHAIN] + part][1:], folder))
            continue
        while words and re.fullmatch(r'(CI|FORCE_COLOR|NO_COLOR)=\S*', words[0]):
            words = words[1:]
        if not words:
            continue
        if words[0] == 'cd' and len(parts) > 1:
            folder = posixpath.normpath(posixpath.join(folder, words[1].replace('\\', '/') if len(words) == 2 else '~'))
            continue
        here, tool = folder, program(words[0])
        if tool in NODE_TOOLS:
            rest, kept, own = list(words[1:]), [], True
            while rest:
                word = rest.pop(0)
                own = own and word != '--'
                flag, equals, value = word.partition('=')
                if own and flag in FOLDER_FLAGS and (equals or rest):
                    here = posixpath.join(here, (value if equals else rest.pop(0)).replace('\\', '/'))
                elif not own or word not in QUIET_FLAGS:
                    kept.append(word)
            if kept[:1] in (['run'], ['run-script']) and kept[1:2] == ['test']:
                kept = kept[1:]
            if tool != 'npm' and kept[:1] == ['build']:
                kept = ['run'] + kept  # pnpm and yarn run a script by its name alone
            words = [tool] + (['test'] + kept[1:] if kept[:1] in (['t'], ['tst']) else kept)
        here = posixpath.normpath(here) if here else ''
        steps.append(('' if here == '.' else here, words))
    return steps


def runs(step, wanted):
    """True when `step` is the command `wanted`: the same runner in the same folder with the same arguments, quiet
    flags aside. An extra argument can run less (`--filter`, `-n`), so it makes another command."""
    (folder, words), (base, proof) = step, wanted
    if folder != base:
        return False
    if program(proof[0]) in NODE_TOOLS:
        return [program(words[0])] + words[1:] == [program(proof[0])] + proof[1:]
    plain = lambda step: [python_step(step)[0]] + [arg for arg in python_step(step)[1] if arg not in QUIET_FLAGS]
    return plain(words) == plain(proof)


def boundary_receipt(record):
    """A phase's latest accepted boundary proof (a receipt of no box), or {}."""
    return next((r for r in reversed(record.get('tests') or []) if r.get('accepted') and r.get('expected') == 'green'
                 and not r.get('box')), {})


def boundary_proof(record, repo=None):
    """The command of a phase's latest accepted boundary proof, or None. With `repo`, paths into that checkout become
    relative to it: a fresh clone must test itself, not the folder it was cloned from."""
    proof = list(boundary_receipt(record).get('command') or [])
    return (inside(repo, proof) if repo else proof) if proof else None


def inside(repo, words):
    """`words` with every path into the checkout relative to it."""
    root = r'[\\/]+'.join(re.escape(part) for part in str(Path(repo)).replace('\\', '/').split('/'))
    within = re.compile(r'(?<![\w.\\/-])' + root + r'(?:(?P<more>[\\/]+(?=[^\s\'"]))|[\\/]*(?=$|[\s\'"]))',
                        re.I if os.name == 'nt' else 0)

    def here(found):
        # A virtual environment is in no clone, so the path to its Python stays.
        if re.match(r'([^\s\'"]*[\\/])?(\.?venv|\.?env|\.tox|\.nox)[\\/]', found.string[found.end():]):
            return found.group()
        return '' if found.group('more') else '.'
    return [within.sub(here, str(word)) for word in words]


def python_step(words):
    """(runner, its arguments) of a command that is, or wraps, a Python test runner: `uv run pytest x`, `python -m
    pytest x` and `pytest x` are all ('pytest', ['x']). Another program is returned under its own name."""
    while len(words) > 1 and re.fullmatch(r'(?!PYTEST_ADDOPTS)[A-Za-z_]\w*=.*', words[0]):
        words = words[1:]
    if program(words[0]) in ('uv', 'poetry', 'pipenv', 'pdm', 'hatch') and words[1:2] == ['run'] and len(words) > 2:
        words = words[2:]
    tool, rest = program(words[0]), list(words[1:])
    if tool == 'python':
        while rest and re.fullmatch(r'-([BbdEIiOPqRSsuvx]+|[XW].*|[23][0-9.]*)', rest[0]):
            rest = rest[2 if rest[0] in ('-X', '-W') else 1:]
        if rest[:1] == ['-m'] and len(rest) > 1:
            tool, rest = rest[1], rest[2:]
        elif rest and re.search(r'test|suite', program(rest[0])):
            tool = 'script'  # a suite runner of the project: `python tools/run_suite.py tools.test_x`
    if tool == 'coverage' and rest[:1] == ['run'] and '-m' in rest:
        return python_step(['python'] + rest[rest.index('-m'):])
    return tool, rest


def step_targets(step):
    """([names], narrowing options) of the Python tests a step runs, each name under its folder. `npm test`, `git log
    tests/test_x.py` and `python -m py_compile` name none."""
    folder, words = step
    tool, rest = python_step(words)
    if tool not in TEST_RUNNERS + ('script',) or rest[:1] == ['discover']:
        return [], set()
    narrow = {' '.join(rest[at:at + 2]) for at, word in enumerate(rest) if NARROWING.fullmatch(word)}
    words = [word for at, word in enumerate(rest) if at == 0 or rest[at - 1] not in VALUE_FLAGS]
    return [posixpath.join(folder, name) for name in test_targets(words)], narrow


def uncovered_targets(record, argv, repo=None):
    """What the phase's latest accepted boundary proof ran and `argv` does not. A module covers the classes and tests
    inside it. A step that names no test module is covered only by the same command; else the whole proof is missing."""
    proof = boundary_proof(record, repo)
    if not proof:
        return []
    steps, missing = command_steps(argv), []
    for wanted in command_steps(proof):
        targets, narrow = step_targets(wanted)
        if not targets and not any(runs(step, wanted) for step in steps):
            return [' '.join(proof)]
        ran = [name for names, options in map(step_targets, steps) if options <= narrow for name in names]
        missing.extend(t for t in targets if not any(t == name or t.startswith(name + '.') for name in ran))
    return missing


def quoted(argv):
    """`argv` as one line that PowerShell and a POSIX shell both read back as the same words."""
    def one(word):
        if re.fullmatch(r'[\w+=:./-]+', word):
            return word
        if "'" not in word:
            return "'" + word + "'"
        return shlex.quote(word) if re.search(r'["$`\\]', word) else '"' + word + '"'
    return ' '.join(one(word) for word in argv)


def package_folder(repo, step):
    """The folder of the Node package a step needs installed, or None when it is not a Node command."""
    folder, words = step
    head = words[0].replace('\\', '/')
    if program(head) in NODE_TOOLS:
        return folder
    if '/node_modules/' in '/' + head:
        return posixpath.normpath(posixpath.join(folder, ('/' + head).split('/node_modules/')[0].lstrip('/')))
    if program(head) not in ('node', 'npx'):
        return None
    named = next((word for word in words[1:] if not word.startswith('-') and (repo / folder / word).exists()), '')
    at = posixpath.dirname(posixpath.join(folder, named.replace('\\', '/')))
    while at and not (repo / at / 'package.json').is_file():
        at = posixpath.dirname(at)
    return at


def setup_chain(repo, proofs):
    """The install commands a fresh clone needs before `proofs`: each Node package's `setup` script, else its lockfile."""
    chain, seen = [], []
    for step in [step for proof in proofs for step in command_steps(proof)]:
        folder = package_folder(repo, step)
        found = None
        while folder is not None and not found:  # a workspace's lockfile is in a folder above the package
            at, here = repo / folder, lambda flag: [flag, folder] if folder not in ('', '.') else []
            if 'setup' in (package_json(repo, folder).get('scripts') or {}):
                found = ['npm'] + here('--prefix') + ['run', 'setup']
            elif (at / 'package-lock.json').is_file():
                found = ['npm'] + here('--prefix') + ['ci']
            elif (at / 'pnpm-lock.yaml').is_file():
                found = ['pnpm'] + here('--dir') + ['install', '--frozen-lockfile']
            elif (at / 'yarn.lock').is_file():
                found = ['yarn'] + here('--cwd') + ['install', '--frozen-lockfile']
            folder = posixpath.dirname(folder) if folder not in ('', '.', '/') else None
        if not found or found in seen:
            continue
        seen.append(found)
        if not any(command_steps(found)[0] in command_steps(proof) for proof in proofs):
            chain.append(found)
    return chain


LOCKFILES = {'package-lock.json': ('npm', '--prefix'), 'pnpm-lock.yaml': ('pnpm', '--dir'), 'yarn.lock': ('yarn', '--cwd')}


def package_json(repo, folder):
    """The `package.json` in `folder`, or {}."""
    try:
        data = json.loads(migration.read_text(repo / folder / 'package.json').lstrip('\ufeff'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def build_folders(repo, record):
    """The nearest Node package with a `build` script above each source file the phase planned or the run committed since
    (GDE-32: a run passed every check with a broken build). Never a `release` script: it may publish."""
    since = git(repo, 'log', '--first-parent', '--no-merges', '--format=', '--name-only', '-z', record['base'] + '..HEAD',
                optional=True) if record.get('base') else ''
    found = []
    for path in sorted(set(record.get('paths') or []) | {name.strip() for name in (since or '').split('\0')}):
        if not path or is_doc_path(path):
            continue
        folder = posixpath.dirname(path)
        while folder and 'build' not in (package_json(repo, folder).get('scripts') or {}):
            folder = posixpath.dirname(folder)
        if folder not in found and 'build' in (package_json(repo, folder).get('scripts') or {}):
            found.append(folder)
    return found


def build_commands(repo, record):
    """The builds a fresh gate must run for a phase: each changed package's own."""
    return [node_tool(repo, folder) + ['run', 'build'] for folder in build_folders(repo, record)]


def workspace_build(repo, folder):
    """The build of the workspace `folder` belongs to, or None. It is printed first because it builds sibling packages in
    order; it never stands for the package's own build, which it may not run."""
    while folder and not any((repo / folder / lock).is_file() for lock in LOCKFILES):
        folder = posixpath.dirname(folder)
        package = package_json(repo, folder)
        if 'build' in (package.get('scripts') or {}) and (
                package.get('workspaces') or (repo / folder / 'pnpm-workspace.yaml').is_file()):
            return node_tool(repo, folder) + ['run', 'build']
    return None


def node_tool(repo, folder):
    """`npm`, `pnpm` or `yarn` for the package in `folder`, by the nearest lockfile above it, with its folder option."""
    above = folder
    while True:
        for lock, (tool, flag) in LOCKFILES.items():
            if (repo / above / lock).is_file():
                return [tool] + ([flag, folder] if folder else [])
        if not above:
            return ['npm'] + (['--prefix', folder] if folder else [])
        above = posixpath.dirname(above)


def gate_gaps(repo, record, argv):
    """What a fresh gate still has to run for a phase: its boundary proof, and the build of what it changed."""
    return uncovered_targets(record, argv, repo) + [
        ' '.join(build) for build in build_commands(repo, record) if not built(build, argv)]


def built(build, argv):
    """True when `argv` runs the build command `build`."""
    return any(runs(step, wanted) for wanted in command_steps(build) for step in (command_steps(argv) if argv else []))


def fresh_argv(repo, records, suite=None):
    """The command a fresh clone runs to cover the phases of `records`, or None without a proof: the package setup, `suite` and
    each recorded boundary proof it does not hold, the builds."""
    proofs = [inside(repo, suite)] if suite else []
    for record in records:
        if suite and not uncovered_targets(record, proofs[0], repo):
            continue
        proof = boundary_proof(record, repo)
        if proof and proof not in proofs:
            proofs.append(proof)
    if not proofs:
        return None
    for record in records:
        builds = [workspace_build(repo, folder) for folder in build_folders(repo, record)] + build_commands(repo, record)
        for build in builds:
            if build and not any(built(build, proof) for proof in proofs):
                proofs.append(build)
    chain = setup_chain(repo, proofs)
    for proof in proofs:
        chain.append(proof)
        moved = posixpath.normpath(posixpath.join('', *[part[1] for part in split_chain(proof)
                                                       if part[0] == 'cd' and len(part) == 2]) or '.')
        if moved != '.' and proof is not proofs[-1]:
            chain.append(['cd', '/'.join('..' for _ in moved.split('/'))])
    return [word for at, part in enumerate(chain) for word in ([CHAIN] if at else []) + part]


def fresh_command(repo, records):
    """The one `gate run --fresh` call that covers the phases of `records`, setup included, or None without a proof."""
    argv = fresh_argv(repo, records)
    return argv and helper_command(repo) + ' gate run --fresh --phase all --name fresh -- ' + quoted(argv)


def fresh_verify(repo, options, state, tracker, record):
    """`verify --phase N --fresh` (GDE-33): the phase's whole suite, once, in a fresh clone of HEAD with its setup and its
    builds. That run is the boundary proof and the close-out gate. A repeated call takes the run the first one started."""
    import orkest_gate
    runtime, phase = sys.modules[__name__], options['phase']
    if options.get('box') or options['expect'] == 'red':
        raise ValueError('--fresh runs the whole suite at the phase boundary. Verify a box, or a red, without --fresh and '
                         'with the tests it affects')
    suite = json.loads(options.get('command_json') or 'null')
    if not isinstance(suite, list) or not suite or any(not isinstance(a, str) or not a for a in suite) or not all(split_chain(suite)):
        raise ValueError('Verification requires a nonempty JSON argument vector')
    unsaved = sorted(dirty_paths(repo).intersection(record['paths']))
    if unsaved:
        raise ValueError('A fresh clone holds only what is committed: commit ' + ', '.join(unsaved) + ' first')
    records = state['phases']
    others = [records[n] for n in planned_phases(tracker) if n != phase and boundary_proof(records.get(n) or {})]
    last = phase == (planned_phases(tracker) or [phase])[-1]  # at the last boundary one clone covers the earlier phases too
    argv = fresh_argv(repo, [dict(record, tests=[])] + (others if last else []), suite)
    again = helper_command(repo) + ' verify --phase ' + phase + ' --fresh --command-json ' + quoted([json.dumps(suite)]) + (
        ' --project ' + quoted([options['project']]) if options.get('project') not in (None, '.') else '') + (
        ' --lane unattended' if state['options'].get('lane') == 'unattended' else '') + ''.join(
        ' %s %s' % (flag, options[key]) for flag, key in (('--skip-budget', 'skip_budget'), ('--deadline-s', 'deadline_s')) if options.get(key) is not None) + (
        ' --rerun' if options.get('rerun') else '')
    taken = {receipt.get('gate_id') for item in records.values() for receipt in item.get('tests') or []}
    head, answer = git(repo, 'rev-parse', 'HEAD'), None
    with LockRefresher(repo, session_id(options)):
        for folder in sorted(orkest_gate.gates_root(repo, runtime).glob('*-fresh-????????'), reverse=True):
            meta = orkest_gate.load(folder / 'run.json') or {}
            if (not meta.get('fresh') or meta.get('argv') != argv or meta.get('head_at_start') != head or
                    meta.get('phase') != phase or str(meta.get('project')) != str(options['project'])):
                continue
            if folder.name in taken:
                break  # the newest run was used already: an older one says nothing after it
            verdict = orkest_gate.reconcile(repo, folder, runtime)
            if not verdict or ((not options.get('rerun') or meta.get('rerun')) and verdict['outcome'] in ('pass', 'fail', 'not-qualifying', 'timeout', 'idle-timeout')):
                answer = orkest_gate.wait(repo, folder.name, options.get('max_wait'), runtime, options)
            break
        if not answer:
            try:
                answer = orkest_gate.run(repo, dict(options, gate_command=argv, name='fresh', fresh=True, replaces_proof=True), runtime)
            except ValueError as error:
                if 'is live' not in str(error):
                    raise
                raise ValueError(str(error) + ' It tests an earlier commit or another command. When it has ended, or was cancelled, '
                                 'repeat this `verify` call.')
    if answer['action'] == 'gate-running':
        answer = dict(answer, next_command=again, reason='The suite is running in a fresh clone. Repeat next_command until it answers')
    return answer


def refuse_whole(repo, options, record, argv):
    """GDE-33: while a box is built, refuse a command that names no test and is known to be slow."""
    import orkest_reuse
    runtime = sys.modules[__name__]
    if options.get('whole'):
        return
    seconds = orkest_reuse.durations(repo, runtime).get(orkest_reuse.digest(orkest_reuse.steps_of(repo, argv, runtime))) or 0
    if seconds < orkest_reuse.SLOW_S or orkest_reuse.names_tests(repo, argv, runtime):
        return
    changed = dirty_paths(repo).intersection(record['paths']) or set(
        git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD').splitlines())
    tests = orkest_reuse.affected_tests(repo, changed, runtime)
    raise ValueError('This command took %d seconds last time and names no test. Check a box with the tests it affects%s. The whole '
                     'suite runs once, at the phase boundary (`verify --phase N`, with `--fresh` in an unattended run). Add --whole '
                     'to run it here anyway' % (seconds, ': ' + ', '.join(tests) if tests else ''))


def refuse_useless_gate(repo, phases, argv, session):
    """Before a `gate run --fresh --phase` starts: refuse a command that covers none of the named, proven phases."""
    try:
        records = active_state(repo, session).get('phases') or {}
    except (ValueError, OSError):
        return
    proven = [records[phase] for phase in phases if boundary_proof(records.get(phase) or {})]
    if proven and all(gate_gaps(repo, record, argv) for record in proven):
        raise ValueError('This gate would cover none of phase ' + ', '.join(phases) + ': a phase counts only when the '
                         'command runs its boundary proof, and the build of the Node packages it changed. This one does: ' + fresh_command(repo, proven) +
                         ' (put whatever else a fresh clone needs before the proof, joined by ' + quoted([CHAIN]) + ')')


# Docs the harness writes for every tracker, so another session's open edit to one is routine, not an ownership
# question. Since D-90 (v0.1-475) that is the project doc's generated block and an existing CAPABILITIES.md; the
# retired CONTEXT/TODO/README/LOGBOOK are never written, and stay listed so a goal file can never be one of them.
SHARED_DOCS = ('docs/PROJECT.md', 'docs/ROADMAP.md', 'docs/CAPABILITIES.md')
RETIRED_DOCS = ('docs/CONTEXT.md', 'docs/TODO.md', 'docs/BACKLOG.md', 'docs/README.md', 'docs/DOCS-PROTOCOL.md',
                'docs/orkest/LOGBOOK.md', 'docs/LOGBOOK.md')


def with_closing_note(text, note):
    """The tracker with `note` added under its one `## Closing note` section (created at the end when missing)."""
    if re.search(r'(?m)^## Closing note[ \t]*\r?$', text):
        return follow_newlines(text, text.rstrip() + '\n' + note)
    return follow_newlines(text, text.rstrip() + '\n\n## Closing note\n' + note)


def tracker_note(heading, sections, date=None):
    """A dated note for the tracker (D-90: the tracker's notes replace the logbook): `### heading — date` and the
    non-empty lists of `sections` (accomplished, decisions, blockers, next)."""
    text = '\n### ' + heading + ' — ' + (date or datetime.date.today().isoformat()) + '\n'
    for key in ('accomplished', 'decisions', 'blockers', 'next'):
        items = [item for item in (sections.get(key) or []) if str(item).strip()]
        if items:
            text += '\n' + key.capitalize() + ':\n\n' + ''.join('- ' + item + '\n' for item in items)
    return text


def dirty_paths(repo):
    """Modified, staged and untracked paths, repository-relative."""
    dirty = set(git(repo, 'diff', '--name-only').splitlines()) | set(git(repo, 'diff', '--cached', '--name-only').splitlines())
    return dirty | set(git(repo, 'ls-files', '--others', '--exclude-standard').splitlines())


def commit_existing_shared(repo, saved, session, paths, step):
    """Commit the uncommitted edits to the shared docs among `paths` as they are, in a commit of their own, so the
    harness write that follows neither mixes them into its commit nor stops. A run that withholds commits commits
    nothing and the caller's mixing check reports them. Returns the committed paths."""
    existing = sorted(dirty_paths(repo).intersection(SHARED_DOCS).intersection(paths))
    if not existing or saved.get('no_commit'):
        return []
    scoped_commit(repo, saved, 'docs(orkest): commit existing edits to ' + ', '.join(existing) + ' before ' + step,
                  existing, session, ticket='')
    return existing


def ticket_of(tracker):
    """The Orkest-Ticket value: the tracker's native id, else its repository-relative path."""
    return (tracker.get('id') or tracker.get('path') or '') if tracker else ''




COMMIT_LOCK_DEPTH = [0]
COMMIT_LOCK_STALE_S = 600


class commit_lock:
    """The checkout's short commit mutex (`<git-dir>/orkest/commit.lock`), re-entrant within one process.

    Parallel runs in one checkout share one index and the shared docs (the project doc's block): each harness
    read-modify-write of those docs and each `git add` + `git commit` holds it, nothing longer (never a test run).
    A holder gone for COMMIT_LOCK_STALE_S is taken over; otherwise the caller waits up to
    ORKEST_COMMIT_LOCK_WAIT_S (default 300) and then stops with the holder named."""

    def __init__(self, repo, session=None):
        self.path = metadata(repo) / 'commit.lock'
        self.session = session or session_id({}) or 'unknown'
        self.owned = False

    def __enter__(self):
        if COMMIT_LOCK_DEPTH[0]:
            COMMIT_LOCK_DEPTH[0] += 1
            return self
        try:
            wait = float(os.environ.get('ORKEST_COMMIT_LOCK_WAIT_S') or 300)
        except ValueError:
            wait = 300.0
        deadline, refused = time.monotonic() + wait, 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                with self.path.open('x', encoding='utf-8', newline='\n') as handle:
                    handle.write('session: ' + self.session + '\npid: ' + str(os.getpid()) + '\nstarted: ' +
                                 datetime.datetime.now(datetime.timezone.utc).isoformat() + '\n')
                break
            except PermissionError:
                # Windows, while the holder's delete is still under way. A folder that stays closed is a real refusal.
                refused += 1
                if refused > 50:
                    raise
                time.sleep(0.1)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue  # released between the attempt and the stat
                if age > COMMIT_LOCK_STALE_S:
                    self.path.unlink(missing_ok=True)
                    continue
                if time.monotonic() > deadline:
                    raise ValueError('Another run holds the commit lock (' + ' '.join(
                        read_lock(self.path).get('session', '?').split()) + ') for ' + str(int(age)) +
                        ' s; retry the step')
                time.sleep(0.2)
        COMMIT_LOCK_DEPTH[0] = 1
        self.owned = True
        return self

    def __exit__(self, *exc):
        COMMIT_LOCK_DEPTH[0] -= 1
        if self.owned and not COMMIT_LOCK_DEPTH[0]:
            migration.patiently(lambda: self.path.unlink(missing_ok=True))  # a waiter may be reading it
        return False


def overlap_warning(repo, session, target):
    """O7: other live runs in this checkout whose recorded phase paths overlap this tracker's; recorded, never a stop.

    Returns [(session, target, shared paths)] and appends one `run-overlap` lock event per overlapping run."""
    found = []
    mine = set()
    try:
        tracker = next((t for t in discover(repo) if t['path'] == target), None)
        if tracker:
            mine = owned_paths(read_json(state_path(repo, run_key(tracker)), {}), None)
        for path in run_lock_paths(repo):
            fields = read_lock(path)
            other = fields.get('target')
            if not fields or fields.get('session') == session or other in (None, '<bootstrap>', target):
                continue
            theirs = next((t for t in discover(repo) if t['path'] == other), None)
            shared = sorted(mine & owned_paths(read_json(state_path(repo, run_key(theirs)), {}), None)) if theirs else []
            if shared:
                found.append((fields.get('session'), other, shared))
                migration.lock_event(repo, 'run-overlap', session, target, holder=fields.get('session'),
                                     reason=', '.join(shared[:5]))
    except (ValueError, OSError, KeyError):
        pass  # a warning is best effort
    return found


OVERLAP_ESCALATE = 3          # O8: this many overlaps for one session within OVERLAP_WINDOW_MIN make it wait or ask
OVERLAP_WINDOW_MIN = 30


def recent_overlaps(repo, session, minutes=OVERLAP_WINDOW_MIN):
    """`run-overlap` and `run-overlap-refused` events this session caused in the last `minutes`."""
    path = metadata(repo) / 'metrics.ndjson'
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    count = 0
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()[-2000:]
    except OSError:
        return 0
    for line in lines:
        try:
            row = json.loads(line)
            if (row.get('event') in ('run-overlap', 'run-overlap-refused') and row.get('session') == session and
                    datetime.datetime.fromisoformat(row['ts']) >= since):
                count += 1
        except (ValueError, KeyError, TypeError):
            continue
    return count


def queue_dir(repo, target):
    return metadata(repo) / 'queue' / lock_name(target, 'queue')[:-5]


def enqueue(repo, session, target):
    """O4: remember that `session` waits for `target`; the holder's release names the oldest waiter."""
    try:
        folder = queue_dir(repo, target)
        folder.mkdir(parents=True, exist_ok=True)
        entry = folder / (safe_token(session) + '.json')
        if not entry.exists():
            save_json(entry, dict(session=session, target=target,
                                  since=datetime.datetime.now(datetime.timezone.utc).isoformat()))
    except (OSError, ValueError):
        pass  # the queue is advisory


def dequeue(repo, session, target):
    try:
        (queue_dir(repo, target) / (safe_token(session) + '.json')).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def next_in_queue(repo, target):
    """The session waiting longest for `target`, or None."""
    folder = queue_dir(repo, target)
    rows = []
    for entry in (folder.glob('*.json') if folder.is_dir() else []):
        try:
            rows.append(read_json(entry, {}))
        except (ValueError, OSError):
            continue
    rows = [row for row in rows if row.get('session')]
    return min(rows, key=lambda row: row.get('since', ''))['session'] if rows else None


def overlapping_dirty(repo, session, paths):
    """Paths among `paths` that an earlier-started live run in this checkout recorded as its own (O7 at checkpoint).

    The run that started first keeps access to a shared path; the later one waits for its checkpoint, so two runs
    that declared the same file never refuse each other."""
    hits = {}
    mine = lock_fields(repo, session).get('started') or '~'
    for path in run_lock_paths(repo):
        fields = read_lock(path)
        other = fields.get('target')
        if not fields or fields.get('session') == session or other in (None, '<bootstrap>'):
            continue
        if (fields.get('started') or '') > mine:
            continue  # it started after this run: this run keeps access
        theirs = next((t for t in discover(repo) if t['path'] == other), None)
        if not theirs:
            continue
        owned = owned_paths(read_json(state_path(repo, run_key(theirs)), {}), None) - set(SHARED_DOCS)
        for name in set(paths) & owned:
            hits[name] = fields.get('session')
    return hits


def scoped_commit(repo, options, message, paths, session, ticket=None):
    with commit_lock(repo, session):
        return locked_commit(repo, options, message, paths, session, ticket)


def locked_commit(repo, options, message, paths, session, ticket=None):
    """ticket=None names the locked tracker; '' (no tracker: simple route, doctor, Update) omits the trailer."""
    helper = BIN / 'workflow-git.py'
    target = lock_fields(repo, session).get('target')
    tracker = next((t for t in discover(repo) if t['path'] == target), None)
    preflight(repo, tracker, options)
    clash = {name: owner for name, owner in overlapping_dirty(repo, session, paths).items()
             if name in dirty_paths(repo)}
    if clash:
        # O7: never commit another live run's open edit; the run that came later waits (the earlier one keeps access).
        migration.lock_event(repo, 'run-overlap-refused', session, target, holder=sorted(set(clash.values()))[0],
                             reason=', '.join(sorted(clash)[:5]))
        raise ValueError('Another live run in this checkout owns uncommitted edits to ' + ', '.join(sorted(clash)) +
                         ' (session ' + ', '.join(sorted(set(clash.values()))) + '); wait for its checkpoint, then '
                         'retry this step')
    if ticket is None:
        ticket = ticket_of(tracker)
    branch = current_branch(repo)
    commit = ['commit', '--branch', branch, '--message', message + '\n\nSession-Id: ' + session, '--paths', *paths]
    if ticket:
        commit[1:1] = ['--ticket', ticket]
    for command in [['preflight', '--branch', branch], commit]:
        result = bounded([sys.executable, '-X', 'utf8', str(helper), *command, '--repo', str(repo)],
                                capture_output=True, text=True, encoding='utf-8', errors='replace')
        if result.returncode:
            raise ValueError(result.stdout.strip() + result.stderr.strip())
    return git(repo, 'rev-parse', 'HEAD')


FOLD_FILES = ('PROJECT.md', 'decisions.md', 'summary.md', 'fold.json')


def fold_command(repo, options):
    """`fold`: draft `docs/PROJECT.md` from `docs/CONTEXT.md` and `docs/ROADMAP.md` (D-90).

    Without `--apply` it writes the draft, the archive text and a summary of what it kept, dropped and archived under
    `<git-dir>/orkest/fold/` and changes nothing in the tree. `--apply` writes exactly that draft, appends the
    archive, turns both sources into one-line pointers and commits those files, refusing when a source, the archive
    or the draft changed since the draft was made, or when PROJECT.md already exists. Interactive only."""
    import orkest_project
    import orkest_roadmap
    if lane(options) == 'unattended':
        raise ValueError('Rule 24: unattended runs never fold the project doc')
    folder = metadata(repo) / 'fold'
    sources = {name: ((repo / name).read_bytes().decode('utf-8') if (repo / name).is_file() else None)
               for name in orkest_project.SOURCES}
    archive = (repo / orkest_project.ARCHIVE).read_bytes().decode('utf-8') if (repo / orkest_project.ARCHIVE).is_file() else None
    hashes = {name: orkest_project.digest(text) if text is not None else None
              for name, text in list(sources.items()) + [(orkest_project.ARCHIVE, archive)]}
    if (repo / orkest_project.PATH).exists():
        raise ValueError(orkest_project.PATH + ' already exists: this project is folded; edit it by hand')
    if all(text is None for text in sources.values()):
        raise ValueError('Nothing to fold: neither docs/CONTEXT.md nor docs/ROADMAP.md exists; `roadmap --create` '
                         'writes a new ' + orkest_project.PATH)
    apply_command = helper_command(repo) + ' fold --apply'
    if not options.get('apply'):
        trackers = discover_all(repo)
        block = orkest_roadmap.render(trackers, roadmap_columns(repo), datetime.date.today(),
                                      orkest_roadmap.updated_dates(repo, trackers))
        result = orkest_project.fold(sources['docs/CONTEXT.md'], sources['docs/ROADMAP.md'], block,
                                     fallback=repo.name)
        archive_new = orkest_project.archive_text(archive, result['archive_rows'])
        summary = orkest_project.summary_text(result, {k: v for k, v in hashes.items() if k in sources}, apply_command)
        folder.mkdir(parents=True, exist_ok=True)
        record = dict(schema=1, sources=hashes, pointers=result['pointers'],
                      draft=orkest_project.digest(result['text']), archive=orkest_project.digest(archive_new),
                      archived=len(result['summary']['archived']))
        for name, text in (('PROJECT.md', result['text']), ('decisions.md', archive_new), ('summary.md', summary),
                           ('fold.json', json.dumps(record, indent=2) + '\n')):
            migration.atomic_write(folder / name, text.encode('utf-8'))
        return dict(action='fold', stage='draft', committed=False, draft=str(folder / 'PROJECT.md'),
                    archive=str(folder / 'decisions.md'), summary_path=str(folder / 'summary.md'), summary=summary,
                    next_command=apply_command,
                    note='Nothing in the tree changed. Read the draft and the summary; apply writes exactly them.')
    record = read_json(folder / 'fold.json', None)
    if not record or not all((folder / name).is_file() for name in FOLD_FILES):
        raise ValueError('No fold draft: run `fold` first, read the draft and the summary, then `fold --apply`')
    if record.get('sources') != hashes:
        raise ValueError('A source changed since the fold was drafted (' + ', '.join(
            name for name in hashes if (record.get('sources') or {}).get(name) != hashes[name]) +
            '); run `fold` again and read the new draft')
    draft = (folder / 'PROJECT.md').read_bytes().decode('utf-8')
    archive_new = (folder / 'decisions.md').read_bytes().decode('utf-8')
    if orkest_project.digest(draft) != record.get('draft') or orkest_project.digest(archive_new) != record.get('archive'):
        raise ValueError('The fold draft changed after it was made; run `fold` again')
    writes = {orkest_project.PATH: draft}
    writes.update(record.get('pointers') or {})
    if record.get('archived') or archive is not None:
        if archive_new != (archive or ''):
            writes[orkest_project.ARCHIVE] = archive_new
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', *sorted(writes))
    if dirty:
        raise ValueError('The fold would mix existing edits: ' + dirty)
    session = session_id(options)
    if not session:
        raise ValueError('The fold commit needs a session id (--session or the engine variable)')
    before = {name: (repo / name).read_bytes() if (repo / name).is_file() else None for name in writes}
    try:
        for name, text in writes.items():
            target = migration.checked_path(repo, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            migration.atomic_write(target, text.encode('utf-8'))
        commit = scoped_commit(repo, options, 'docs(orkest): fold ' + ' and '.join(
            sorted(n.split('/')[-1] for n in record.get('pointers') or {})) + ' into PROJECT.md (D-90)\n\n' +
            str(record.get('archived') or 0) + ' superseded decision rows moved to ' + orkest_project.ARCHIVE + '.',
            sorted(writes), session, ticket='')
    except (ValueError, OSError):
        for name, content in before.items():
            if content is None:
                (repo / name).unlink(missing_ok=True)
            else:
                migration.atomic_write(repo / name, content)
        raise
    for name in FOLD_FILES:
        (folder / name).unlink(missing_ok=True)
    return dict(action='fold', stage='applied', committed=True, commit=commit, paths=sorted(writes))


def promotion_roadmap(repo, promoted):
    """The refreshed project doc (or roadmap) for a promotion, or None: only an existing, clean one with balanced
    markers."""
    import orkest_roadmap
    path = orkest_roadmap.default_path(repo)
    if not (repo / path).is_file() or git(repo, 'status', '--porcelain', '--', path):
        return None
    result = orkest_roadmap.refresh(repo, discover_all(repo), roadmap_columns(repo, promoted), path)
    return result if result['changed'] else None


def staffing_for(repo, text, saved):
    """D-91: who does this task's phases and on which tier, from the tracker's text and the run's options."""
    import orkest_staffing
    path = repo / orkest_staffing.TABLE
    table, problem = orkest_staffing.load_table(migration.read_text(path) if path.is_file() else None)
    named = orkest_staffing.phase_tiers(text)
    tracker = parse_tracker(text, 'docs/orkest/x.imp.md')
    tiers = {n: named.get(n) for n in tracker['phases'] if not adopted_phase(tracker, n)}
    tool = saved.get('harness') or ('claude-code' if os.environ.get('CLAUDECODE') or
                                    os.environ.get('CLAUDE_CODE_SESSION_ID') else None)
    groups, alone = parallel_groups(text, tracker)
    for row in [row for row in groups if not all(n in tiers for n in row[0])]:  # `next` hands out no adopted phase
        groups.remove(row)
        alone += [n for n in row[0] if n in tiers]
    alone = [n for n in alone if n in tiers]
    staffing = orkest_staffing.staff(
        tiers, {n for group, _ in groups for n in group},
        orkest_staffing.mode_of(text, saved.get('staffing')), table, tool, saved.get('lane') == 'unattended',
        dict(os.environ, **({'ORKEST_SUBAGENTS': saved['subagents']} if saved.get('subagents') else {})), problem)
    if alone and staffing['mode'] != 'solo':
        staffing['fallbacks'].append('phase' + ('s ' if len(alone) > 1 else ' ') + ', '.join(alone) + ' marked parallel '
                                     'but not next to another such phase with a phase after them to join in, so in order')
    return staffing


def staffed_text(repo, text, saved, session):
    """(text with its Staffing line, staffing or None). Each fallback is logged; staffing never fails a plan."""
    import orkest_prep
    import orkest_staffing
    try:
        staffing = staffing_for(repo, text, saved)
        text = orkest_staffing.with_line(text, orkest_staffing.staffing_line(staffing))
    except Exception as error:
        staffing = dict(mode='solo', fallbacks=['staffing could not be decided (' + str(error) + '), so one worker'])
    for reason in staffing['fallbacks']:
        orkest_prep.append_metric(metadata(repo), dict(
            ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), event='staffing-fallback', session=session,
            harness=saved.get('harness'), reason=reason))
    return text, staffing


def next_staffing(repo, tracker, saved, result):
    """What `next` says about staffing: the phase's worker for a build step, the auditor at QA and the final audit."""
    try:
        staffing = staffing_for(repo, migration.read_text(repo / tracker['path']), saved)
    except Exception:
        return result
    view = dict(mode=staffing['mode'])
    if result.get('action') in ('qa-pass', 'audit'):
        view['auditor'] = staffing['auditor']
    elif result.get('parallel'):
        view['phases'] = {n: staffing['phases'][n] for n in result['parallel']['phases'] if n in staffing['phases']}
        if not any(row['by'] == 'builder' for row in view['phases'].values()):
            result = {key: value for key, value in result.items() if key != 'parallel'}  # one worker: no hand-out
    elif result.get('phase') in staffing['phases']:
        view['phase'] = staffing['phases'][result['phase']]
    else:
        return result
    if staffing['fallbacks']:
        view['fallbacks'] = staffing['fallbacks']
    return dict(result, staffing=view)


def plan_path(repo, name, tracker, saved):
    """Refuse a plan path that is not an exact source file of this run (shared by the phase and goal plans)."""
    migration.checked_path(repo, name)
    if saved['lane'] == 'unattended' and tracker_suffix(name):
        raise ValueError('Rule 24: unattended source scope cannot author peer trackers')
    if name == tracker['path'] or name.endswith('/') or '*' in name or (repo / name).is_dir():
        raise ValueError('Plan requires exact source files, excluding tracker bookkeeping')


def planned_phases(tracker):
    """The phases a run plans and proves: every phase not adopted whole."""
    return [n for n in tracker['phases'] if not adopted_phase(tracker, n)]


def with_visible(text, entries, numbers):
    """`plan --visible [N:]kind target` (GDE-32): a phase's `> visible:` line, written by the plan's own commit."""
    for entry in entries or []:
        match = re.fullmatch(r'(?:([0-9]+(?:\.[0-9]+)*):)?[ \t]*(.+)', entry)
        line = '> visible: ' + ' '.join(match.group(2).split()) if match else ''
        number = (match.group(1) if match else None) or numbers[-1]
        if not VISIBLE.fullmatch(line) or number not in numbers:
            raise ValueError('--visible takes `[phase:]screen|screenshot|transcript <target>` for a phase this plan '
                             'covers (' + ', '.join(numbers) + '), not ' + repr(entry))
        section = phase_section(text, number)
        if section is None or line in section.splitlines():
            continue
        new, count = re.subn(r'(?m)^(> verify:[^\n]*\n)', lambda found: found.group(1) + line + '\n', section, count=1)
        if not count or text.count(section) != 1:
            raise ValueError('Phase ' + number + ' must declare its actual verify tier')
        text = text.replace(section, new)
    return text


def missing_visible(repo, tracker, numbers):
    """For a ui or cli tracker, the phases with no `> visible:` line: QA would refuse them, so the plan says so."""
    text = migration.read_text(repo / tracker['path'])
    bare = [n for n in numbers if not VISIBLE.search(phase_section(text, n) or '')]
    if front_matter(text).get('surface') not in ('ui', 'cli') or not bare:
        return ''
    return ('. Phase ' + ', '.join(bare) + ' has no check a person would see, and QA asks for one: add `--visible '
            '"N:screen <e2e test>"`, `"N:screenshot <file>"` or `"N:transcript <file>"` to this plan')


def lean_plan(repo, options, state, state_file, tracker, active):
    """H-7 (GDE-26): one plan for a lean tracker's whole goal, recorded on every phase.

    `--paths` entries `N:path` belong to phase N and plain paths to every phase; the last phase owns them all (it is
    the goal boundary, where the one verify, QA and logbook run)."""
    saved, phases = state['options'], state.setdefault('phases', {})
    numbers = planned_phases(tracker)
    if not numbers:
        raise ValueError('Every phase is adopted; there is nothing to plan')
    if not options.get('paths') or not options.get('input_file'):
        raise ValueError('Plan requires exact owned source paths and a grounded plan draft')
    own = {number: set() for number in numbers}
    for entry in options['paths']:
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)*):(.+)', entry)
        if match and match.group(1) not in own:
            raise ValueError('Plan path ' + entry + ' names no phase this run plans (' + ', '.join(numbers) + ')')
        for number in ([match.group(1)] if match else numbers):
            own[number].add(match.group(2) if match else entry)
    union = sorted(set().union(*own.values()))
    own[numbers[-1]] = set(union)
    for name in union:
        plan_path(repo, name, tracker, saved)
    draft = draft_path(repo, options['input_file']).read_text(encoding='utf-8').strip()
    if len(draft) < 20 or '<TBD>' in draft:
        raise ValueError('Plan draft is incomplete')
    old = migration.read_text(repo / tracker['path'])
    tiers = {}
    for number in numbers:
        section = phase_section(old, number)
        tier = re.search(r'(?m)^> verify:\s*(docs|build|unit|integration|e2e)\s*$', section) if section is not None else None
        if not tier:
            raise ValueError('Phase ' + number + ' must declare its actual verify tier')
        tiers[number] = tier.group(1)
    batched = sorted(set(options.get('batched') or []))
    if not set(batched) <= set(options['projects']) or set(batched) == set(options['projects']):
        raise ValueError('Batched projects must be a strict subset of the declared projects')
    dirty = dirty_paths(repo)
    owned_before = set().union(*[set(r.get('paths') or []) for r in phases.values()]) if phases else set()
    kept = sorted(dirty.intersection(union).intersection(owned_before))
    if dirty.intersection(union) - set(kept) or (kept and not any(r.get('plan_commit') for r in phases.values())):
        raise ValueError('Commit a multi-file plan before editing its source paths')
    if tracker['path'] in dirty:
        raise ValueError('Plan would mix existing tracker edits; establish their ownership first')
    base = (phases.get(numbers[0]) or {}).get('base') or git(repo, 'rev-parse', 'HEAD')
    shown = with_visible(old, options.get('visible'), numbers)
    staffed, staffing = staffed_text(repo, shown, saved, state['session'])
    text = (staffed.rstrip() + '\n\n## Plan — all\n\n' + draft + '\n\nOne plan for the whole goal (lean tier). Exact owned '
            'files:\n\n' + ''.join('- Phase ' + number + (' (goal boundary)' if number == numbers[-1] else '') + ': ' +
                                   ', '.join('`' + name + '`' for name in sorted(own[number])) + '\n' for number in numbers))
    migration.atomic_write(repo / tracker['path'], text.encode('utf-8'))
    try:
        commit = None if saved.get('no_commit') else scoped_commit(repo, saved, 'docs(orkest): plan ' + active['key'] +
                                                                   ' (lean: one plan for phases ' + ', '.join(numbers) + ')',
                                                                   [tracker['path']], state['session'])
    except (ValueError, OSError):
        migration.atomic_write(repo / tracker['path'], old.encode('utf-8'))
        raise
    for number in numbers:
        previous = phases.get(number) or {}
        phases[number] = dict(paths=sorted(own[number]), projects=options['projects'], batched=batched, base=base,
                              plan_commit=commit, tier=tiers[number], tests=list(previous.get('tests') or []),
                              commits=dict(previous.get('commits') or {}), source_head=commit or base, lean=True)
        if kept and set(kept) & own[number]:
            phases[number]['replan_dirty'] = sorted(set(kept) & own[number])
    stamp_tracker(phases, text)
    save_json(state_file, state)
    return dict(action='tdd', committed=bool(commit), commit=commit, phases=numbers,
                preview=bool(saved.get('no_commit')), staffing=staffing)


def run_step(repo, options):
    repo = migration.repository(repo)
    active = read_session_json(repo, 'active', session_id(options))
    if not active.get('key'):
        if options['command'] == 'next' and lane(options) == 'unattended':
            pointer = goal_pointer(repo, options)
            if pointer:
                return pointer
        raise ValueError('Start a resolved target before running a step')
    state_file = state_path(repo, active['key'])
    state = read_json(state_file, {})
    tracker = next((t for t in discover(repo) if t['path'] == state.get('target')), None)
    if not tracker:
        raise ValueError('Active live tracker is missing')
    saved = state['options']
    if lane(options) != saved['lane']:
        raise ValueError('Execution lane changed; restart through preflight')
    preflight(repo, tracker, saved)
    check_closed(repo, tracker, saved)
    if options['command'] in ('plan', 'next') and options.get('subagents'):
        saved['subagents'] = options['subagents']  # `plan` saves it with its record; `next` only answers with it
    if options['command'] in ('verify', 'checkpoint', 'promote'):
        goal_guard(repo, tracker, state.get('goal'))
    if state['session'] == session_id(options) and not options.get('dry') and not lock_fields(repo, session_id(options)):
        if state.get('released_at'):
            # This session gave the lock up itself; a step must not take it back behind the person's back.
            lock_refused(repo, session_id(options), tracker['path'], 'released')
            raise ValueError('This session released its run lock at ' + state['released_at'] + '; run `start ' +
                             (tracker['id'] or tracker_stem(tracker['path'])) + '` again to resume (the phase '
                             'records are kept)')
        # The lock was cleared under this live session (recover-lock, an Update). Nothing else holds the
        # repository, so take it back and carry on instead of failing the run.
        retake_lock(repo, session_id(options), tracker['path'], state['branch'])
    if (lock_fields(repo, session_id(options)).get('target') != tracker['path'] or
            state['session'] != session_id(options)):
        held = target_holder(repo, tracker['path'])
        if held and held != session_id(options):
            lock_refused(repo, session_id(options), tracker['path'], 'held', held)
        raise ValueError('The current session does not own this target' +
                         ('; the run lock is held by session ' + held + '. Wait for it, or ask the operator to run '
                          'recover-lock --confirm-inactive' if held and held != session_id(options) else ''))
    branch = current_branch(repo)
    if branch != state['branch'] or (branch == DETACHED and not descends_from(repo, state['base'])):
        raise ValueError('Run branch changed')
    if options.get('dry'):
        return dict(action='stopped', reason='Dry step preview; no writes')
    touch_lock(repo, session_id(options))
    def with_budget(value):
        if state.get('budget_decision'):
            value['budget'] = state['budget_decision']
        return value
    if options['command'] in ('next', 'plan', 'qa-pass', 'logbook', 'commit-phase', 'commit-run', 'audit', 'promote'):
        import orkest_budget
        budget = orkest_budget.check(repo, dict(options, harness=saved.get('harness')), sys.modules[__name__], state)
        def merge_state(**fields):
            # H-11 (GDE-26): a parallel sibling may have saved the run state since this step read it.
            state.update(fields)
            with commit_lock(repo, session_id(options)):
                fresh = read_json(state_file, {}) or {}
                fresh.update(fields)
                save_json(state_file, fresh)
        if budget.get('snapshot'):
            decision = {key: value for key, value in budget.items() if key != 'snapshot'}
            decision['observed_at'] = budget['snapshot']['observed_at']
            merge_state(budget_decision=decision)
        if budget['action'] == 'stop':
            merge_state(budget_stop=dict(reason=budget['reason'],
                                         at=datetime.datetime.now(datetime.timezone.utc).isoformat()))
            release(repo, options)
            return dict(action='stopped', reason=budget['reason'], budget=budget)
    if options['command'] == 'next':
        result, final = next_step(repo, state, tracker, saved, only=options.get('phase'))
        result = next_staffing(repo, tracker, saved, result)
        if not final:  # an unplanned phase, or the final gates refused: answered as they are
            return dict(result, budget=budget) if result['action'] == 'plan' else with_budget(result)
        if saved.get('stop_at') == result['action']:
            result = dict(action='stopped', reason='Explicit stop before ' + result['action'])
        if result['action'] in ('stopped', 'done', 'ask'):
            release(repo, options)
        result['budget'] = budget
        return with_budget(result)
    if options['command'] == 'commit-run':
        with commit_lock(repo, session_id(options)):
            return with_budget(run_bookkeeping(repo, options, state, state_file, tracker))
    phase = options.get('phase')
    lean = run_tier(repo, tracker) == 'lean'
    # H-7 (GDE-26): a lean tracker has one plan for the whole goal, asked as `plan --phase all`.
    goal_plan = options['command'] == 'plan' and lean and (phase == 'all' or not state.get('phases'))
    if phase not in tracker['phases'] and not goal_plan:
        raise ValueError('`--phase all` plans a lean tracker\'s whole goal' if phase == 'all' else
                         'Name an existing tracker phase')
    if options['command'] == 'plan' and lean and not goal_plan:
        raise ValueError('A lean tracker has one plan for the whole goal: replan it with `plan --phase all`')
    action = {'checkpoint': 'commit-box'}.get(options['command'], options['command'])
    if saved.get('stop_at') == action:
        release(repo, options)
        return with_budget(dict(action='stopped', reason='Explicit step limit; no step writes'))
    phases = state.setdefault('phases', {})
    if goal_plan:
        return with_budget(lean_plan(repo, options, state, state_file, tracker, active))
    if options['command'] == 'plan':
        paths = sorted(set(options.get('paths') or []))
        if not paths or not options.get('input_file'):
            raise ValueError('Plan requires exact owned source paths and a grounded plan draft')
        for name in paths:
            migration.checked_path(repo, name)
            if saved['lane'] == 'unattended' and tracker_suffix(name):
                raise ValueError('Rule 24: unattended source scope cannot author peer trackers')
            if name == tracker['path'] or name.endswith('/') or '*' in name or (repo / name).is_dir():
                raise ValueError('Plan requires exact source files, excluding tracker bookkeeping')
        draft = draft_path(repo, options['input_file']).read_text(encoding='utf-8').strip()
        if len(draft) < 20 or '<TBD>' in draft:
            raise ValueError('Plan draft is incomplete')
        old = migration.read_text(repo / tracker['path'])
        section = phase_section(old, phase)
        tier = re.search(r'(?m)^> verify:\s*(docs|build|unit|integration|e2e)\s*$', section) if section is not None else None
        if not tier:
            raise ValueError('Phase must declare its actual verify tier')
        batched = sorted(set(options.get('batched') or []))
        if not set(batched) <= set(options['projects']) or set(batched) == set(options['projects']):
            raise ValueError('Batched projects must be a strict subset of the declared projects')
        source_dirty = set(git(repo, 'diff', '--name-only').splitlines()) | set(git(repo, 'diff', '--cached', '--name-only').splitlines())
        source_dirty |= set(git(repo, 'ls-files', '--others', '--exclude-standard').splitlines())
        previous = phases.get(phase) or {}
        # ROM-322 case 2: a replan of an already planned phase keeps open edits in the files that phase already
        # owned (recorded as `replan_dirty`); dirt in a newly added file is still an ownership question.
        kept = sorted(source_dirty.intersection(paths).intersection(previous.get('paths') or []))
        if source_dirty.intersection(paths) - set(kept) or (kept and not previous.get('plan_commit')):
            raise ValueError('Commit a multi-file plan before editing its source paths')
        if tracker['path'] in source_dirty:
            raise ValueError('Plan would mix existing tracker edits; establish their ownership first')
        base = phases.get(phase, {}).get('base', git(repo, 'rev-parse', 'HEAD'))
        shown = with_visible(old, options.get('visible'), [phase])
        staffed, staffing = staffed_text(repo, shown, saved, state['session'])
        text = staffed.rstrip() + '\n\n## Plan — ' + phase + '\n\n' + draft + '\n\nExact owned files: ' + ', '.join('`' + p + '`' for p in paths) + '.\n'
        migration.atomic_write(repo / tracker['path'], text.encode('utf-8'))
        commit = None if saved.get('no_commit') else scoped_commit(repo, saved,
            'docs(orkest): plan ' + active['key'] + '.' + phase, [tracker['path']], state['session'])
        phases[phase] = dict(paths=paths, projects=options['projects'], batched=batched, base=base, plan_commit=commit,
                             tier=tier.group(1), tests=list(previous.get('tests') or []),
                             commits=dict(previous.get('commits') or {}), source_head=commit or base)
        if kept:
            phases[phase]['replan_dirty'] = kept
        stamp_tracker(phases, text)
        save_json(state_file, state)
        return with_budget(dict(action='tdd', committed=bool(commit), commit=commit,
                                preview=bool(saved.get('no_commit')), staffing=staffing))
    record = phases.get(phase)
    if not record and options['command'] in ('audit', 'promote') and adopted_phase(tracker, phase):
        # Tracker-level steps: an adopted phase has no plan record by design; final_gates still decides.
        with commit_lock(repo, session_id(options)):
            return with_budget(final_step(repo, options, state, state_file, tracker))
    if not record or (not record.get('plan_commit') and not saved.get('no_commit')):
        raise ValueError('Establish and commit the phase plan/source inventory first')
    current = source_fingerprint(repo, record['paths'])
    if options['command'] in ('qa-pass', 'logbook', 'commit-phase', 'audit', 'promote'):
        with commit_lock(repo, session_id(options)):
            return with_budget(boundary_step(repo, options, state, state_file, tracker, record))
    if options['command'] == 'verify':
        project = options['project']
        if project not in record['projects']:
            raise ValueError('Verification project is outside the declared inventory')
        import orkest_gate
        import orkest_prep
        import orkest_reuse
        requires = orkest_prep.parse_requires(phase_section(migration.read_text(repo / tracker['path']), phase) or '')
        skip_budget = options.get('skip_budget')
        if skip_budget is None:
            skip_budget = orkest_prep.declared_skip_budget(requires)
        started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        began = time.time()
        gate_id, gate_note, reused = options.get('gate'), None, None
        if options.get('fresh') and not gate_id:
            answer = fresh_verify(repo, options, state, tracker, record)
            if answer['action'] != 'gate-verdict':
                return with_budget(answer)
            gate_id = answer['id']
        if gate_id:
            verdict, output = orkest_gate.ingest(repo, gate_id, sys.modules[__name__])
            command, code = verdict['argv'], verdict['exit_code']
            # A covering gate (`gate run --phase all`) lists its phases with one fingerprint each.
            covered = [str(p) for p in (verdict.get('phases') or [verdict.get('phase')])]
            fingerprint = ((verdict.get('phase_fingerprints') or {}).get(str(phase)) if verdict.get('phases')
                           else verdict.get('phase_fingerprint'))
            if str(verdict.get('project')) != str(project) or str(phase) not in covered:
                gate_note = 'gate was run for project %s / phase %s, not %s / %s' % (
                    verdict.get('project'), ','.join(covered), project, phase)
            elif options['expect'] == 'red' and verdict['outcome'] != 'fail':
                gate_note = 'a red needs a gate that failed on its own (outcome fail), not %s' % verdict['outcome']
            elif verdict['head_at_start'] != git(repo, 'rev-parse', 'HEAD') and (verdict.get('phases') or not descends_from(repo, verdict['head_at_start'])):
                # A moved HEAD on top of the gate's start is fine when the phase files are unchanged (checked next).
                gate_note = 'gate ran on different source (HEAD moved off its start); rerun it'
            elif not fingerprint:
                gate_note = 'gate was not started with --phase, so its source cannot be matched; rerun it with --phase'
            elif verdict.get('fresh') and dirty_paths(repo).intersection(record['paths']):
                gate_note = 'the gate tested a clone of the commit, without your open edits; commit %s and run it again' % ', '.join(
                    sorted(dirty_paths(repo).intersection(record['paths'])))
            elif fingerprint != current:
                gate_note = 'gate ran on different source than the current tree; rerun it'
            elif options['expect'] != 'red' and not verdict['qualifying']:
                gate_note = 'gate verdict is not qualifying: ' + ', '.join(verdict['reasons'] or [verdict['outcome']])
            elif verdict.get('phases') and uncovered_targets(record, command):
                gate_note = 'covering gate leaves out %s, which proved phase %s at its boundary; run that command in it ' \
                    'as: %s' % (', '.join(uncovered_targets(record, command)), phase, quoted(boundary_proof(record)))
        else:
            orkest_prep.refuse_unless_ready(repo, requires)
            command = json.loads(options.get('command_json') or 'null')
            if not isinstance(command, list) or not command or any(not isinstance(a, str) or not a for a in command):
                raise ValueError('Verification requires a nonempty JSON argument vector')
            headless = saved.get('lane') == 'unattended'
            limit = options['timeout'] if options['timeout'] is not None else unattended_wait() if headless else 600
            if limit < 1 or limit > 3600:
                raise ValueError('Verification timeout must be 1..3600 seconds')
            if headless and limit > LONGEST_VERIFY_S:
                raise ValueError('An unattended verify blocks at most ' + str(LONGEST_VERIFY_S) + ' seconds. ' +
                                 long_verify(repo, options, command))
            # GDE-33: an unchanged check that passed is evidence already. A red is always executed.
            want = orkest_reuse.describe(repo, command, project, sys.modules[__name__], owned=record['paths'], requires=requires)
            if options['expect'] == 'green' and not options.get('rerun'):
                reused, _ = orkest_reuse.find(repo, want, sys.modules[__name__])
            if reused:
                output, code = reused['output'], 0
            else:
                if options.get('box'):
                    refuse_whole(repo, options, record, command)
                run_id = str(uuid.uuid4())
                tracked = orkest_reuse.began(repo, want, run_id, 'verify', sys.modules[__name__])
                try:
                    with LockRefresher(repo, session_id(options)):
                        output, code = run_steps(repo, command, limit)
                except subprocess.TimeoutExpired as error:
                    output, code = str(error), 124
        counts = reused['counts'] if reused else chain_counts(command, output)
        red = options['expect'] == 'red'
        behavioral = record['tier'] in ('unit', 'integration', 'e2e') or any('test' in p.lower() for p in record['paths'])
        why = []
        if red:
            evidence = red_evidence(output)
            if not (code != 0 and counts['failed'] > 0 and counts['errors'] == 0 and
                    any(marker in evidence for marker in RED_MARKERS)):
                why.append('red needs a failing assertion, not an error or a crash (its output must hold one of: ' +
                           ', '.join(RED_MARKERS) + ')')
                if code == 124:
                    why.append('exit code 124: the command ran out of time; give it a longer --timeout or a smaller target')
                elif code != 0 and not counts['failed'] and not counts['errors'] and re.search(r'AssertionError|Assert\.', evidence):
                    why.append('an assertion failed, but this runner prints no count the helper reads; run the test with '
                               'one that does (unittest, pytest, vitest, jest, dotnet test)')
                elif code != 0:
                    why.append(RED_STEP)
            elif options.get('reason_pattern') and not re.search(options['reason_pattern'], output):
                why.append('red failed, but not for the declared reason (pattern %s did not match)' % options['reason_pattern'])
        else:
            if code != 0:
                why.append('exit code %s' % code)
            if behavioral and counts['passed'] <= 0:
                why.append('no passing tests')
            if counts['failed'] or counts['errors']:
                why.append('%d failed, %d errors' % (counts['failed'], counts['errors']))
            skipped = counts.get('native_skipped', counts['skipped'])
            if skipped > skip_budget:
                why.append('%d skipped exceeds the skip budget %d; name allowed skips with `skip_budget` in the phase '
                           'requires block or pass --skip-budget' % (skipped, skip_budget))
        if gate_note:
            why.append(gate_note)
        if code == 124 and not gate_id and saved.get('lane') == 'unattended':
            why.append('the check ran longer than %d seconds. ' % limit + long_verify(repo, options, command))
        if source_fingerprint(repo, record['paths']) != current:
            why.append('phase source changed during verification')
        accepted = not why
        receipt = dict(id=run_id if not gate_id and not reused else str(uuid.uuid4()), phase=phase, box=options.get('box'), project=project,
            command=command, expected=options['expect'], exit_code=code, accepted=accepted,
            fingerprint=current, commit=git(repo, 'rev-parse', 'HEAD'), skip_budget=skip_budget,
            started_at=started_at, duration_s=round(time.time() - began, 1), **counts)
        if gate_id:
            receipt['gate_id'] = verdict['id']
            if verdict.get('reused_from'):
                receipt['reused_from'] = verdict['reused_from']
        elif reused:
            receipt['reused_from'] = orkest_reuse.named(reused)
        if why:
            receipt['reject_reason'] = '; '.join(why)
        receipt['output_sha256'] = hashlib.sha256(output.encode('utf-8')).hexdigest()
        save_json(metadata(repo) / 'receipts' / (receipt['id'] + '.json'), dict(receipt, output=output))
        if not gate_id and not reused:
            if tracked:
                orkest_reuse.ended(repo, want, run_id, receipt, output, sys.modules[__name__], argv=command,
                                   why='' if accepted else 'it was not accepted')
            orkest_reuse.remember_duration(repo, command, receipt['duration_s'], sys.modules[__name__])
        with commit_lock(repo, session_id(options)):
            # H-11 (GDE-26): a parallel phase may have saved the run state meanwhile; add to what is there now.
            state = read_json(state_file, {})
            state['phases'][phase]['tests'].append(receipt)
            save_json(state_file, state)
        answer = dict(action='tdd' if red else 'commit-box', **receipt)
        note = (prove_together(repo, state['phases'][phase], tracker, phase, options['box'], current)
                if accepted and not red and options.get('box') else None)
        return with_budget(dict(answer, note=note) if note else answer)
    if options.get('proof_only'):
        return with_budget(proof_checkpoint(repo, options, state_file, tracker, saved, state['session'], current))
    box = next((b for b in tracker['boxes'] if b['id'] == options.get('box') and b['phase'] == phase), None)
    if not box:
        raise ValueError('Checkpoint requires an existing box in this phase')
    if box['checked']:
        if not box['done']:
            raise ValueError('Checked box is missing evidence; never infer its completion')
        unsaved = sorted(dirty_paths(repo).intersection(options.get('paths') or []))
        if unsaved:  # this call only records a commit, so it must not read as if it saved the edits (GDE-32)
            raise ValueError('Box ' + box['id'] + ' is ticked already, and ' + ', '.join(unsaved) + ' has uncommitted edits: '
                             'commit them with git first, then run this call again without --paths to record the commit')
        candidate = options.get('existing_commit') or record['commits'].get(box['id'])
        if not candidate:
            candidates = [sha for sha in git(repo, 'log', '--format=%H', '--fixed-strings', '--grep=' + box['id']).splitlines()
                          if re.search(r'(?<![A-Z0-9_.-])' + re.escape(box['id']) + r'(?![A-Z0-9_.-])',
                                       git(repo, 'show', '-s', '--format=%s', sha))]
            if len(candidates) != 1:
                raise ValueError('Existing box commit is ambiguous; supply its actual full --existing-commit SHA')
            candidate = candidates[0]
        if not valid_commit(repo, candidate) or not re.search(r'(?<![A-Z0-9_.-])' + re.escape(box['id']) + r'(?![A-Z0-9_.-])',
                                                          git(repo, 'show', '-s', '--format=%s', candidate)):
            raise ValueError('Existing commit must be an ancestor with this exact box ID in its subject')
        changed = set(git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', candidate).splitlines())
        if not changed.intersection(record['paths']):
            raise ValueError('Existing box commit does not change declared phase source files')
        candidate = git(repo, 'rev-parse', candidate)
        recorded = record['commits'].get(box['id'])
        followups = record.setdefault('followups', {}).setdefault(box['id'], [])
        if recorded and valid_commit(repo, recorded) and git(repo, 'rev-parse', recorded) != candidate:
            # A later import is a follow-up: the commit that earned the box stays its evidence.
            if candidate not in followups:
                followups.append(candidate)
        elif not recorded or not valid_commit(repo, recorded):
            record['commits'][box['id']] = candidate
        record['source_head'] = git(repo, 'rev-parse', 'HEAD')
        parent = git(repo, 'rev-parse', candidate + '^', optional=True)
        if parent and bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', parent, record['base']], capture_output=True).returncode == 0:
            record['base'] = parent
        with commit_lock(repo, session_id(options)):
            # H-11 (GDE-26): keep what parallel siblings saved meanwhile (their records, the tracker stamps).
            fresh = read_json(state_file, {})
            mine = fresh['phases'][phase]
            for key in ('commits', 'followups', 'source_head', 'base'):
                if key in record:
                    mine[key] = record[key]
            save_json(state_file, fresh)
        return with_budget(dict(action='continue', committed=False, imported=True, commit=record['commits'][box['id']],
                                followups=list(followups)))
    if box['human']:
        raise ValueError('Checkpoint requires an existing non-human box in this phase')
    recent = {r['project']: r for r in record['tests'] if r['fingerprint'] == current}
    green = [r for r in recent.values() if r['accepted'] and r['expected'] == 'green' and r['box'] == box['id']]
    # Batched (expensive) projects are proven once per phase by phase_proof, never skipped.
    required = set(record['projects']) - set(record.get('batched', []))
    if not required <= set(r['project'] for r in green):
        raise ValueError('Missing fresh green verification for every declared per-box project')
    if record['tier'] in ('unit', 'integration', 'e2e'):
        red = [r for r in record['tests'] if r['accepted'] and r['expected'] == 'red' and r['box'] == box['id']]
        if not red or not any(r['command'] == g['command'] and r['project'] == g['project'] and
                              record['tests'].index(r) < record['tests'].index(g) for r in red for g in green):
            raise ValueError('Behavior checkpoint needs an executed assertion red before green')
    paths = sorted(set(options.get('paths') or []))
    dirty = set(git(repo, 'diff', '--name-only').splitlines()) | set(git(repo, 'diff', '--cached', '--name-only').splitlines())
    dirty |= set(git(repo, 'ls-files', '--others', '--exclude-standard').splitlines())
    if not paths or not set(paths).issubset(record['paths']):
        raise ValueError('Checkpoint paths must be exact files from the phase ownership inventory')
    if dirty.intersection(record['paths']) - set(paths):
        raise ValueError('Verified phase source changes are missing from this checkpoint scope')
    if saved.get('no_commit'):
        release(repo, options)
        return with_budget(dict(action='stopped', committed=False, preview=True, reason='No-commit cannot earn a checked checkpoint'))
    with commit_lock(repo, session_id(options)):
        # H-11 (GDE-26): a parallel phase may have committed its box meanwhile; tick on the tracker and state as
        # they are now.
        state = read_json(state_file, {})
        record = state['phases'][phase]
        path = repo / tracker['path']
        old = migration.read_text(path)
        if hashlib.sha256(old.encode('utf-8')).hexdigest() != record['tracker_sha256']:
            raise ValueError('Tracker changed outside this checkpoint; review ownership before committing')
        proof = receipt_proof(green)
        text = ticked(old, box['id'], proof)
        text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + datetime.date.today().isoformat(), text)
        migration.atomic_write(path, text.encode('utf-8'))
        try:
            # H-1 (GDE-23): the subject says what the box built; the ceremony words go to the body.
            commit = scoped_commit(repo, saved, checkpoint_subject('docs' if record['tier'] == 'docs' else 'feat',
                                                                   tracker, box['id'], old) + '\n\n' +
                                   'verified checkpoint\n' + proof,
                                   paths + [tracker['path']], state['session'])
        except (ValueError, OSError):
            migration.atomic_write(path, old.encode('utf-8'))
            raise
        record['commits'][box['id']] = commit
        record['source_head'] = commit
        stamp_tracker(state.get('phases', {}), text)
        save_json(state_file, state)
        return with_budget(dict(action='continue', committed=True, commit=commit, box=box['id']))


def receipt_proof(receipts):
    return '; '.join(' '.join(r['command']) + ': ' + str(r['passed']) + '/' + str(r['total']) + ' passed, skipped=' +
                     str(r['skipped']) + ', output sha256=' + r['output_sha256'] +
                     (' (reused from ' + r['reused_from']['kind'] + ' ' + r['reused_from']['id'] + ')' if r.get('reused_from') else '')
                     for r in receipts)


def ticked(text, box_id, proof):
    """`text` with one unchecked box line ticked and its evidence written on it."""
    text, count = re.subn(r'(?m)^- \[ \] (' + re.escape(box_id) + r'(?![A-Za-z0-9_-]|\.[0-9])[^\n]*)',
                          lambda match: '- [x] ' + match.group(1) + ' — evidence: ' + proof, text)
    if count != 1:
        raise ValueError('Box identity is not an unambiguous unchecked line')
    return text


def box_greens(record, box_id, current):
    """The accepted green receipts that prove a box on the current source, one per project; [] when one is missing.

    Each box is judged by its own latest run, so proving another box afterwards does not undo it (GDE-32)."""
    latest = {r['project']: r for r in record['tests'] if r['box'] == box_id and r['fingerprint'] == current}
    green = {project: r for project, r in latest.items() if r['accepted'] and r['expected'] == 'green'}
    required = set(record['projects']) - set(record.get('batched', []))
    return list(green.values()) if green and required <= set(green) else []


def open_boxes(tracker, phase):
    return [b for b in tracker['boxes'] if b['phase'] == phase and not b['checked'] and not b['human']]


def names_box(repo, commit, box_id):
    """True when a checkpoint commit is this box's: its subject names it, or an `Orkest-Box:` line does."""
    message = git(repo, 'show', '-s', '--format=%B', commit)
    return (box_id in message.split('\n', 1)[0] or
            re.search(r'(?m)^Orkest-Box: ' + re.escape(box_id) + r'[ \t]*$', message) is not None)


def proof_checkpoint(repo, options, state_file, tracker, saved, session, current):
    """`checkpoint --proof-only` (ROM-322 case 4, GDE-32): one commit of the tracker that ticks every open box of the
    phase already proven on the committed source, each with its own evidence. `--box` names one that must be there."""
    phase, named = options['phase'], options.get('box')
    if options.get('paths'):
        raise ValueError('A proof-only checkpoint names no paths')
    with commit_lock(repo, session_id(options)):
        # H-11 (GDE-26): tick on the tracker and state as they are now, after any parallel phase's commit.
        state = read_json(state_file, {})
        record = state['phases'][phase]
        path = repo / tracker['path']
        old = migration.read_text(path)
        if hashlib.sha256(old.encode('utf-8')).hexdigest() != record['tracker_sha256']:
            raise ValueError('Tracker changed outside this checkpoint; review ownership before committing')
        live = parse_tracker(old, tracker['path'])
        box = next((b for b in live['boxes'] if b['id'] == named and b['phase'] == phase), None)
        if named and (not box or box['human']):
            raise ValueError('Checkpoint requires an existing non-human box in this phase')
        if box and box['checked']:
            commit = record['commits'].get(named)
            if not valid_commit(repo, commit):
                raise ValueError('Box ' + named + ' is ticked without a checkpoint commit of this run')
            return dict(action='continue', committed=False, already=True, commit=commit, box=named, boxes=[])
        dirty = dirty_paths(repo).intersection(record['paths'])
        if dirty:
            raise ValueError('A proof-only checkpoint needs the phase source committed first: ' +
                             ', '.join(sorted(dirty)))
        waiting = open_boxes(live, phase)
        proven = [(b['id'], green) for b in waiting for green in [box_greens(record, b['id'], current)] if green]
        if not proven or (named and named not in [ident for ident, _ in proven]):
            raise ValueError('Missing fresh green verification on the committed source for ' +
                             (named or 'every open box of phase ' + phase + ' (' + ', '.join(b['id'] for b in waiting) +
                              ')') + ': run `verify --phase ' + phase + ' --box <id>` first')
        if saved.get('no_commit'):
            release(repo, options)
            return dict(action='stopped', committed=False, preview=True,
                        reason='No-commit cannot earn a checked checkpoint')
        text = old
        for ident, green in proven:
            text = ticked(text, ident, receipt_proof(green))
        text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + datetime.date.today().isoformat(), text)
        boxes = [ident for ident, _ in proven]
        if len(boxes) == 1:
            subject = checkpoint_subject('docs', tracker, boxes[0], old)
            body = 'proof-only verified checkpoint\n' + receipt_proof(proven[0][1])
        else:
            subject = ('docs(' + (tracker.get('id') or tracker_stem(tracker['path'])).lower() + '): ' +
                       str(len(boxes)) + ' boxes of phase ' + phase + ' proven on committed source')
            body = ('proof-only verified checkpoint\n' +
                    ''.join(ident + ': ' + receipt_proof(green) + '\n' for ident, green in proven) +
                    '\n' + '\n'.join('Orkest-Box: ' + ident for ident in boxes))
        migration.atomic_write(path, text.encode('utf-8'))
        try:
            commit = scoped_commit(repo, saved, subject + '\n\n' + body, [tracker['path']], session)
        except (ValueError, OSError):
            migration.atomic_write(path, old.encode('utf-8'))
            raise
        for ident in boxes:
            record['commits'][ident] = commit
        record['source_head'] = commit
        stamp_tracker(state.get('phases', {}), text)
        save_json(state_file, state)
    return dict(action='continue', committed=True, commit=commit, box=named or boxes[0], boxes=boxes)


def prove_together(repo, record, tracker, phase, box_id, current):
    """After a green on source that is already committed: the other boxes worth proving before the one checkpoint."""
    waiting = [b['id'] for b in open_boxes(tracker, phase)]
    if box_id not in waiting or dirty_paths(repo).intersection(record['paths']):
        return None
    rest = [ident for ident in waiting if ident != box_id and not box_greens(record, ident, current)]
    return ('The source is already committed, so this box needs no commit of its own. ' +
            ('Verify the other boxes that are already built (open: ' + ', '.join(rest) + '), then run' if rest else 'Run') +
            ' one `checkpoint --phase ' + phase + ' --proof-only`: it ticks every proven box in one commit.')


SUBJECT_LIMIT = 72


def box_title(text, box_id):
    """The words after a box id on its tracker line: no markdown marks, no evidence suffix, one line."""
    match = re.search(r'(?m)^- \[[ xX]\]\s+(?:\*\*)?' + re.escape(box_id) + r'(?:\*\*)?(?![A-Za-z0-9_.-])([^\n]*)', text)
    if not match:
        return ''
    title = re.split(r'\s+[\u2014\u2013-]+\s+evidence\b|\s+[\u2014\u2013-]+\s+adopted\b', match.group(1), maxsplit=1)[0]
    title = re.sub(r'[`*]', '', title)
    # Another box's id in the title would make that box's commit lookups match this commit too.
    title = re.sub(r'(?<![\w.-])[A-Z][A-Z0-9_]*(?:-\d+)?(?:\.\d+)+[a-z]?(?![\w.-])', ' ', title)
    title = re.sub(r'^[\s\u2014\u2013:.-]+', '', title)
    return ' '.join(title.split())


def checkpoint_subject(kind, tracker, box_id, text):
    """`<kind>(<tracker key>): <box id> <box title>`, the title cut on a word boundary to fit SUBJECT_LIMIT."""
    scope = (tracker.get('id') or tracker_stem(tracker['path']) or 'orkest').lower()
    subject = kind + '(' + scope + '): ' + box_id
    for word in box_title(text, box_id).split():
        if len(subject) + 1 + len(word) > SUBJECT_LIMIT:
            break
        subject += ' ' + word
    return subject.rstrip(',;:')


def source_fingerprint(repo, paths):
    return {name: hashlib.sha256(migration.checked_path(repo, name).read_bytes()).hexdigest()
            if (repo / name).is_file() else None for name in paths}


def valid_commit(repo, commit):
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        return False
    result = bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', commit, 'HEAD'], capture_output=True)
    return result.returncode == 0


def is_doc_path(path):
    return path.startswith('docs/') or path.lower().endswith('.md')


def phase_proof(repo, record, head=None):
    """Receipts on the pinned commit, or across docs-only commits from it (a phase spec edit, an adopt).

    Exact pins compare every owned path; a docs-only drift compares the owned source paths only. A proof-only
    checkpoint is such a drift, and one box's receipt before it proves that box, never the phase (GDE-32)."""
    current = source_fingerprint(repo, record['paths'])
    target = head or record['source_head']
    source = lambda fingerprint: {k: v for k, v in fingerprint.items() if not is_doc_path(k)}
    by_project, exact = {}, set()
    for receipt in record['tests']:
        commit = receipt['commit']
        if commit == target and receipt['fingerprint'] == current:
            by_project[receipt['project']] = receipt
            exact.add(receipt['project'])
        elif (receipt['project'] not in exact and
              not (receipt.get('box') and record['tier'] in ('unit', 'integration', 'e2e')) and valid_commit(repo, commit) and valid_commit(repo, target) and
              source(receipt['fingerprint']) == source(current) and docs_only_between(repo, target, commit)):
            by_project[receipt['project']] = receipt
    if (set(by_project) != set(record['projects']) or
            any(not r['accepted'] or r['expected'] != 'green' for r in by_project.values())):
        raise ValueError('Require fresh committed-source verification for every touched project')
    return list(by_project.values())


def historical_phase_proof(repo, record, tracker, phase):
    """Completed phases keep their committed QA snapshot as later phases evolve files."""
    path = record.get('report_path') or 'docs/orkest/qa/' + (tracker['id'] or Path(tracker['path']).stem) + '-' + phase + '.json'
    report = json.loads(git(repo, 'show', record['bookkeeping'] + ':' + path))
    tests = report.get('tests', [])
    if (report.get('source_head') != record['source_head'] or
            set(r.get('project') for r in tests) != set(record['projects']) or
            any(not r.get('accepted') or r.get('expected') != 'green' or
                (r.get('commit') != record['source_head'] and not (valid_commit(repo, r.get('commit')) and
                 docs_only_between(repo, record['source_head'], r['commit']))) for r in tests)):
        raise ValueError('Committed historical phase report is incomplete')
    return tests


# A red must show a failing assertion: its output holds one of these (a non-test probe prints one itself).
RED_MARKERS = ('AssertionError', 'FAIL:', 'assert ', 'Assert.', 'expect(', 'Snapshot `')


def red_evidence(output):
    """`output` without the test's own text that the runner echoes (GDE-32): the titles and numbered source frames of
    vitest, jest and Playwright, the line under a Python traceback's `File`, and pytest's listing of the failing
    function. `expect(` or `assert ` there is not a failed assertion."""
    lines, under = [], False
    for line in ANSI.sub('', output).splitlines():
        echoed = (under or re.match(r'\s*>?\s*\d+\s*\|', line) or re.match(r'\s*(FAIL|[×✕✗✘●❯✓√])\s', line) or
                  re.search(r'\S:\d+:\d+ › ', line) or re.match(r'\s*(Failed|\[xUnit).* \[[^\]]*\]\s*$', line))
        under = re.match(r'\s*File "[^"]+", line \d+', line) is not None
        if not echoed:
            lines.append(line)
    if any(re.match(r'E\s{3,}\S', line) for line in lines):
        lines = [line for line in lines if re.match(r'E\s{3,}\S|FAILED |ERROR ', line)]
    return '\n'.join(lines)


# GDE-31: builders stopped at their first red, because the module they were about to write could not be imported.
RED_STEP = ('If the module or name under test does not exist yet, first add it in its planned file with the right names, '
            'returning a wrong value (it must not throw), so an assertion on the result fails (in pytest, a lone '
            '`pytest.raises` does not count); then run the same verify again, with a new gate run if you used --gate. '
            'A refused red is a step to repeat, not a reason to stop: if it is refused again with the stub in place, '
            'change the assertion or the runner, and report it only if that fails too.')
PYTHON_NAMES = ('python', 'python3', 'py')


def direct_argv(command):
    """The argument vector to launch without a command-shell shim (ROM-322 case 5).

    On Windows `python` is often a `.bat`/`.cmd` shim (pyenv), and cmd splits an argument holding `&`, `|` or `^`.
    When the first word is a Python name that resolves to such a shim, the helper's own interpreter runs instead."""
    if os.name != 'nt' or not command:
        return command
    import shutil
    first = Path(command[0]).name.casefold()
    found = shutil.which(command[0])
    if program(command[0]) in NODE_TOOLS + ('npx',):
        # CreateProcess finds no `npm`, only the `npm.cmd` shim; an argument cmd would split keeps the old refusal.
        return ([found] + list(command[1:]) if found and not any(re.search(r'[&|^<>%"]', arg) for arg in command[1:])
                else command)
    if first.rsplit('.', 1)[0] not in PYTHON_NAMES:
        return command
    if found and found.casefold().endswith(('.bat', '.cmd')):
        return [sys.executable] + list(command[1:])
    return command


def draft_path(repo, name):
    """Where an `--input-file` draft is read from (never written). A repository-relative path is checked like any
    tracked path; an absolute path (a scratchpad) or `.git/orkest/drafts/<file>` is accepted as a read-only source
    (ROM-322 case 1), so a draft need not sit in the working tree."""
    raw = str(name or '')
    candidate = Path(raw)
    if candidate.is_absolute():
        if not candidate.is_file():
            raise ValueError('Draft file not found: ' + raw)
        return candidate
    parts = Path(raw.replace(chr(92), '/')).parts
    if len(parts) >= 4 and parts[:3] == ('.git', 'orkest', 'drafts') and '..' not in parts:
        path = metadata(repo) / 'drafts' / Path(*parts[3:])
        if not path.is_file():
            raise ValueError('Draft file not found: ' + raw)
        return path
    return migration.checked_path(repo, raw)


def logbook_draft(repo, name):
    draft = read_json(draft_path(repo, name or ''), {})
    for key in ('accomplished', 'decisions', 'blockers', 'next'):
        entries = draft.get(key)
        if not isinstance(entries, list) or not entries or any(not isinstance(v, str) or not v.strip() or '<TBD>' in v for v in entries):
            raise ValueError('Logbook draft requires four grounded nonempty section lists')
    return draft






def simple(repo, options):
    """Genuinely simple work: no tracker, yet executed verification and an exact-path commit whose message carries
    the proof and the four lists (D-90: git, not a logbook, is the record)."""
    repo = migration.repository(repo)
    if lane(options) == 'unattended':
        raise ValueError('Rule 24: the simple route is a person-invoked interactive action')
    title = re.sub(r'\s+', ' ', options.get('title') or '').strip()
    if not 3 <= len(title) <= 120:
        raise ValueError('Simple work needs a one-line title of 3-120 characters')
    paths = sorted(set(options.get('paths') or []))
    if not paths or not options.get('input_file') or not options.get('command_json'):
        raise ValueError('Simple route requires exact paths, a logbook draft and a verification command')
    for name in paths:
        migration.checked_path(repo, name)
        if (name.endswith(('-IMPL.md', '-ORK.md')) or name.startswith('docs/orkest/') or name in ('docs/LOGBOOK.md', 'docs/CONTEXT.md')
                or name.endswith('/') or '*' in name or (repo / name).is_dir()):
            raise ValueError('Simple route takes exact source/document files; tracker or state work needs a tracker run')
    source = [p for p in paths if not p.startswith('docs/') and not p.endswith(('.md', '.txt'))]
    if len(source) > 2:
        raise ValueError('More than two source files is not simple work; bootstrap a tracker')
    tier = options.get('tier') or ('docs' if not source else 'unit')
    if tier == 'docs' and source:
        raise ValueError('Docs tier cannot cover source changes')
    behavioral = tier in ('unit', 'integration', 'e2e')
    if any('test' in p.lower() for p in paths) and not behavioral:
        raise ValueError('Test changes require executed behavioral verification')
    kind = 'docs' if tier == 'docs' else (options.get('type') or 'fix')
    draft = logbook_draft(repo, options.get('input_file'))
    command = json.loads(options['command_json'])
    if not isinstance(command, list) or not command or any(not isinstance(a, str) or not a for a in command):
        raise ValueError('Verification requires a nonempty JSON argument vector')
    timeout = options.get('timeout') or 600
    if timeout < 1 or timeout > 3600:
        raise ValueError('Verification timeout must be 1..3600 seconds')
    preflight(repo, None, options)
    import orkest_budget
    budget = orkest_budget.check(repo, options, sys.modules[__name__])
    if budget['action'] == 'stop':
        return dict(action='stopped', reason=budget['reason'], budget=budget)
    if options.get('dry'):
        return dict(action='stopped', reason='Dry run; no verification, writes or locks', paths=paths)
    session = acquire(repo, dict(path='<simple>'), options)
    options['session'] = session
    try:
        with LockRefresher(repo, session):
            output, code = run_steps(repo, command, timeout)
    except subprocess.TimeoutExpired as error:
        output, code = str(error), 124
    counts = chain_counts(command, output)
    accepted = code == 0 and counts['failed'] == 0 and counts['errors'] == 0 and (not behavioral or counts['passed'] > 0)
    receipt = dict(id=str(uuid.uuid4()), route='simple', title=title, paths=paths, tier=tier, command=command,
        expected='green', exit_code=code, accepted=accepted, fingerprint=source_fingerprint(repo, paths),
        commit=git(repo, 'rev-parse', 'HEAD'), **counts)
    receipt['output_sha256'] = hashlib.sha256(output.encode('utf-8')).hexdigest()
    save_json(metadata(repo) / 'receipts' / (receipt['id'] + '.json'), dict(receipt, output=output))
    if not accepted:
        raise ValueError('Verification did not pass (exit ' + str(code) + '); nothing committed, receipt ' + receipt['id'])
    proof = (' '.join(command) + ': ' + str(counts['passed']) + '/' + str(counts['total']) + ' passed, skipped=' +
             str(counts['skipped']) + ', exit 0, output sha256=' + receipt['output_sha256'])
    if options.get('no_commit'):
        release(repo, options)
        return dict(action='stopped', committed=False, preview=True, receipt=receipt,
                    reason='No-commit preview; verification executed, nothing written')
    # D-90 (v0.1-475): git is the record of simple work. The commit message carries the proof and the four lists;
    # no logbook file is written.
    body = proof + '\n' + tracker_note('simple', draft).split('\n', 2)[2].rstrip()
    commit = scoped_commit(repo, options, kind + '(orkest): simple — ' + title + '\n\n' + body, paths, session,
                           ticket='')
    release(repo, options)
    return dict(action='done', committed=True, commit=commit, receipt=receipt, budget=budget)


def adopted_phase(tracker, phase):
    boxes = [b for b in tracker['boxes'] if b['phase'] == phase]
    return bool(boxes) and all(b['adopted'] for b in boxes)


def adopt_evidence(repo, ref):
    """One evidence reference: a commit that is an ancestor of HEAD, or a tracked file (optionally #anchor)."""
    ref = ref.strip()
    if not ref or ';' in ref or '\n' in ref:
        raise ValueError('Evidence must be a git sha or a repository path, one per --evidence')
    if re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
        full = git(repo, 'rev-parse', '--verify', '--quiet', ref + '^{commit}', optional=True)
        if full:
            if bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', full, 'HEAD'],
                              capture_output=True).returncode:
                raise ValueError('Evidence commit is not an ancestor of HEAD: ' + ref)
            return full
    name = ref.split('#', 1)[0]
    path = migration.checked_path(repo, name)
    if not path.is_file() or not git(repo, 'ls-files', '--', name):
        raise ValueError('Evidence is neither an ancestor commit nor a tracked file: ' + ref)
    return ref


def adopt_green(repo, receipt_id):
    """A saved verify receipt that is an accepted green on the current source of the files it fingerprinted."""
    if not re.fullmatch(r'[0-9a-f-]{8,36}', receipt_id or ''):
        raise ValueError('--green needs a verify receipt id')
    folder = metadata(repo) / 'receipts'
    found = sorted(folder.glob(receipt_id + '*.json')) if folder.is_dir() else []
    if len(found) != 1:
        raise ValueError('No single verify receipt matches --green ' + receipt_id)
    receipt = json.loads(found[0].read_text(encoding='utf-8'))
    if not receipt.get('accepted') or receipt.get('expected') != 'green' or not receipt.get('box'):
        raise ValueError('--green ' + receipt_id + ' is not an accepted per-box green verification')
    fingerprint = receipt.get('fingerprint') or {}
    if not fingerprint or source_fingerprint(repo, list(fingerprint)) != fingerprint:
        raise ValueError('--green ' + receipt_id + ' ran on different source than the current tree; rerun verify')
    return receipt


def adopt(repo, options):
    """Accept boxes that shipped before the helper existed: a person's act, never new work. A ticked box needs
    evidence; an unticked one also needs a fresh accepted green verify receipt for that exact box (--green)."""
    if lane(options) == 'unattended':
        raise ValueError('Rule 24: adopt is a person-invoked interactive action; the unattended lane never adopts')
    repo = migration.repository(repo)
    query = ' '.join(options.get('query') or []).strip()
    who = (options.get('accepted_by') or '').strip()
    if not query:
        raise ValueError('adopt needs the tracker path or id')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', who):
        raise ValueError('adopt needs --accepted-by <operator handle>: the person who accepts this work')
    refs = options.get('evidence') or []
    if not refs:
        raise ValueError('adopt needs --evidence <git sha | tracked receipt/audit path> (repeatable)')
    if sum([bool(options.get('box')), bool(options.get('phase')), bool(options.get('all'))]) != 1:
        raise ValueError('adopt needs exactly one of --box <ID>, --phase <N>, --all')
    reason = (options.get('reason') or '').strip()
    if ';' in reason or '\n' in reason:
        raise ValueError('--reason must be one line without semicolons')
    evidence = ', '.join(dict.fromkeys(adopt_evidence(repo, r) for r in refs))
    query = query.replace('\\', '/')
    tracker = next((t for t in discover(repo) if query in (t['path'], t['id']) or Path(t['path']).name == query
                    or t['path'].endswith('/' + query)), None)
    if not tracker or tracker['lifecycle'] != 'live':
        raise ValueError('adopt target is not a live tracker: ' + query)
    if tracker['errors']:
        raise ValueError('Invalid tracker: ' + '; '.join(tracker['errors']))
    greens = {}
    for receipt_id in options.get('green') or []:
        receipt = adopt_green(repo, receipt_id)
        if receipt['box'] in greens:
            raise ValueError('Two --green receipts for one box: ' + receipt['box'])
        greens[receipt['box']] = receipt
    by_id = {b['id']: b for b in tracker['boxes']}
    for box_id in greens:
        if box_id not in by_id:
            raise ValueError('--green receipt is for a box this tracker does not have: ' + box_id)
        if by_id[box_id]['checked'] or by_id[box_id]['human']:
            raise ValueError('--green is only for an unticked non-human box: ' + box_id)
    if options.get('box'):
        box = by_id.get(options['box'])
        if not box:
            raise ValueError('No such box: ' + options['box'])
        if not box['checked'] and box['id'] not in greens:
            raise ValueError('Refusing to adopt an unticked box without a fresh green: ' + box['id'] +
                             ' (run `verify --box ' + box['id'] + ' --expect green`, then pass --green <receipt id>)')
        if box['done']:
            raise ValueError('Box already carries ' + ('adoption' if box['adopted'] else 'helper evidence') + ': ' + box['id'])
        chosen = [box]
    else:
        scope = [b for b in tracker['boxes'] if options.get('all') or b['phase'] == options['phase']]
        if not scope:
            raise ValueError('No boxes in the selected phase')
        chosen = [b for b in scope if (b['checked'] or b['id'] in greens) and not b['done']]
        if not chosen:
            raise ValueError('No ticked box without evidence in the selection')
    if set(greens) - set(b['id'] for b in chosen):
        raise ValueError('--green receipt outside the selection: ' + ', '.join(sorted(set(greens) - set(b['id'] for b in chosen))))
    preflight(repo, tracker, options)
    date = datetime.date.today().isoformat()
    def suffix_for(box_id):
        green = greens.get(box_id)
        extra = (', green receipt %s (%s/%s passed)' % (green['id'][:8], green.get('passed'), green.get('total'))
                 if green else '')
        return (' — adopted ' + date + ' by ' + who + ': shipped before the helper; evidence ' + evidence + extra +
                ('; reason: ' + reason if reason else ''))
    suffix = suffix_for(None)
    ids = [b['id'] for b in chosen]
    if options.get('dry'):
        return dict(action='stopped', reason='Dry run; adopt writes nothing', would_adopt=ids, suffix=suffix,
                    would_tick=sorted(greens))
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', tracker['path'])
    if dirty:
        raise ValueError('Adopt would mix existing edits: ' + dirty)
    path = migration.checked_path(repo, tracker['path'])
    old = migration.read_text(path)
    text = old
    for box_id in ids:
        mark = r'[ ]' if box_id in greens else r'[xX]'
        text, count = re.subn(r'(?m)^- \[' + mark + r'\] (' + re.escape(box_id) + r'\b[^\n]*?)[ \t]*$',
                              lambda m: '- [x] ' + m.group(1) + suffix_for(box_id), text)
        if count != 1:
            raise ValueError('Box identity is not an unambiguous ' + ('unticked' if box_id in greens else 'ticked') +
                             ' line: ' + box_id)
    text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + date, text)
    reparsed = parse_tracker(text, tracker['path'])
    if reparsed['errors'] or any(not b['adopted'] for b in reparsed['boxes'] if b['id'] in ids):
        raise ValueError('Adopted suffix did not round-trip through the tracker parser')
    # D-90 (v0.1-475): the adoption note goes into the tracker itself, not a logbook.
    text = follow_newlines(text, text.rstrip() + '\n' + tracker_note('Adopt ' + str(len(ids)) + ' boxes', dict(
        accomplished=['Adopted ' + str(len(ids)) + ' boxes that shipped before the helper: ' + ', '.join(ids) +
                      ('; ticked on a fresh green: ' + ', '.join(sorted(greens)) if greens else '') + '.'],
        decisions=[who + ' accepted them; evidence ' + evidence + ('; reason: ' + reason if reason else '') +
                   '. Adopt never applies to new work.']), date))
    created = len(CREATED_LOCKS)
    session = acquire(repo, tracker, options)
    options['session'] = session
    created = len(CREATED_LOCKS) > created  # an adopt inside the caller's own run leaves that run its lock
    try:
        migration.atomic_write(path, text.encode('utf-8'))
        commit = scoped_commit(repo, options, 'docs(orkest): adopt ' + str(len(ids)) + ' boxes in ' +
                               (tracker['id'] or tracker['title']) + '\n\nAccepted by ' + who + '; evidence ' + evidence +
                               '\nBoxes: ' + ', '.join(ids), [tracker['path']], session)
    except (ValueError, OSError):
        migration.atomic_write(path, old.encode('utf-8'))
        if created:
            release(repo, options, sticky=False)
        raise
    if created:
        release(repo, options, sticky=False)
    return dict(action='done', committed=True, commit=commit, adopted=ids, evidence=evidence)


PARALLEL = re.compile(r'(?m)^>\s*parallel:\s*yes\s*$')


def parallel_groups(text, tracker):
    """([(phases, join)], phases marked `> parallel: yes` that form no group): a group is two or more marked phases
    in a row with a phase after them to join in."""
    order = list(tracker['phases'])
    groups, alone, run = [], [], []
    for number in order + [None]:
        if number and PARALLEL.search(phase_section(text, number) or ''):
            run.append(number)
            continue
        if len(run) > 1 and number:
            groups.append((run, number))
        else:
            alone += run
        run = []
    return groups, alone


def parallel_group(repo, tracker, state, phase):
    """H-11 (GDE-26): {phases, join} for the run of consecutive phases marked `> parallel: yes` holding `phase`, or None.

    A group needs two or more planned phases whose owned paths do not overlap, and a phase after it (the join, where
    the coordinator integrates). Each phase of the group can then run as its own subagent, committing its own boxes;
    the shared tracker and run state are written only under the commit lock."""
    try:
        text = migration.read_text(migration.checked_path(repo, tracker['path']))
    except (OSError, ValueError):
        return None
    group, join = next(((g, j) for g, j in parallel_groups(text, tracker)[0] if phase in g), (None, None))
    if not group:
        return None
    records, seen = state.get('phases') or {}, set()
    for number in group:
        paths = set((records.get(number) or {}).get('paths') or [])
        if not paths or paths & seen:
            return None
        seen |= paths
    return dict(phases=group, join=join)


def next_step(repo, state, tracker, saved, only=None):
    """What `next` answers for this run, derived from Git and receipts only: no lock, no budget, no writes.

    Returns (result, final): final is False for an unplanned phase and for refused final gates; `next` hands those
    back as they are, without a stop-at check or a release. `only` (`next --phase N`, H-11) answers for one phase of
    a parallel group: its siblings are skipped, and once its boxes are all committed it answers `parallel-done`."""
    group = None
    if only:
        group = parallel_group(repo, tracker, state, only)
        if not group:
            raise ValueError('`next --phase ' + str(only) + '` is for a phase marked `> parallel: yes` in a group of '
                             'planned phases whose owned paths do not overlap, followed by a join phase')
        pending = [b for b in tracker['boxes'] if b['phase'] == only and not b['done']]
        if not pending:
            return dict(action='parallel-done', phase=only, join=group['join'], reason=(
                'Every box of phase ' + only + ' is committed; the coordinator joins the group at phase ' +
                group['join'])), False
    facts = dict(lock_owned=True, branch_ok=True, worktree_ok=True, layout=layout(repo),
                 compatibility_verified=compatibility_verified(repo), source_counts={}, plans={},
                 commits={}, verification={}, phase_heads={}, verify_tiers={}, test_changes={})
    if group:
        facts['parallel_skip'] = [n for n in group['phases'] if n != only]
    planned = planned_phases(tracker)
    records = state.get('phases', {})
    if (run_tier(repo, tracker) == 'lean' and planned and
            all((records.get(n) or {}).get('lean') for n in planned if records.get(n))):
        # A phase planned under the full tier keeps the full ceremony: `tier:` changed by hand defers nothing.
        # H-7 (GDE-26): earlier phases of a lean tracker are proven at the goal boundary, the last phase.
        facts['boundary_deferred'] = planned[:-1]
    for number in tracker['phases']:
        record = state.get('phases', {}).get(number)
        if adopted_phase(tracker, number):
            continue
        if not record and facts.get('boundary_deferred') is not None:
            return dict(action='plan', phase='all', reason=(
                'Lean tier: write one plan for the whole goal (`--paths N:file` gives phase N its files)' + missing_visible(repo, tracker, planned))), False
        if not record:
            return dict(action='plan', phase=number, reason='Establish exact phase scope and existing commit evidence' +
                        missing_visible(repo, tracker, [number])), False
        facts['source_counts'][number] = len([p for p in record['paths'] if not p.startswith('docs/') and not p.endswith(('.md', '.txt'))])
        facts['verify_tiers'][number] = record['tier']
        facts['test_changes'][number] = any('test' in p.lower() for p in record['paths'])
        facts['phase_heads'][number] = record['source_head']
        if valid_commit(repo, record.get('plan_commit')):
            facts['plans'][number] = record['plan_commit']
        for box_id, commit in record['commits'].items():
            if valid_commit(repo, commit) and names_box(repo, commit, box_id):
                facts['commits'][box_id] = commit
        if number in (facts.get('boundary_deferred') or ()):
            continue
        current = source_fingerprint(repo, record['paths'])
        try:
            proof = historical_phase_proof(repo, record, tracker, number) if valid_commit(repo, record.get('bookkeeping')) else phase_proof(repo, record)
            by_project = {r['project']: r for r in proof}
        except ValueError:
            by_project = {}
        if by_project:
            facts['verification'][number] = dict(commit=record['source_head'], tier=record['tier'], exit_code=0,
                **{key: sum(r[key] for r in by_project.values()) for key in ('passed', 'total', 'skipped')})
        for key in ('qa', 'logbook', 'bookkeeping'):
            if valid_commit(repo, record.get(key)):
                facts.setdefault(key, {})[number] = record[key]
    all_bookkept = all(state.get('phases', {}).get(n, {}).get('bookkeeping') for n in tracker['phases']
                       if not adopted_phase(tracker, n))
    if all_bookkept and saved.get('lane') == 'interactive' and unwritten_drafts(repo, state, tracker):
        # GDE-23.7.2: phases an unattended run closed and a person finishes: their deferred entry is written first.
        return dict(action='commit-run', phases=unwritten_drafts(repo, state, tracker), reason=(
            'Write the closing note the unattended run deferred into the tracker, before the final audit')), True
    if (all_bookkept and saved.get('lane') == 'interactive' and
            not any(saved.get(k) for k in ('no_commit', 'no_promote', 'stop_at'))):
        try:
            gates = final_gates(repo, state, tracker)
        except ValueError as error:
            return dict(action='blocked', reason=str(error)), False
        facts.update(reference_exists=True, bugs_clear=True, all_gates_green=True)
        audit = state.get('final_audit', {})
        if audit.get('head') == gates['head'] and audit.get('fingerprint') == source_fingerprint(repo, gates['owned']):
            facts['final_audit'] = audit['head']
    result = next_action(tracker, facts, saved)
    if result['action'] == 'audit':
        result['audit_report'] = audit_template(repo, state, tracker)
    if only and result.get('phase') not in (None, only):
        return dict(action='parallel-done', phase=only, join=group['join'], reason=(
            'Phase ' + only + ' has nothing left for its own run; the coordinator joins at phase ' + group['join'])), False
    if not only and result['action'] in ('tdd', 'commit-box', 'verify') and result.get('phase'):
        sibling = parallel_group(repo, tracker, state, result['phase'])
        open_phases = [n for n in (sibling or {}).get('phases', ())
                       if any(b['phase'] == n and not b['done'] for b in tracker['boxes'])]
        if len(open_phases) >= 2:
            flag = ' --lane unattended' if saved.get('lane') == 'unattended' else ''
            result['parallel'] = dict(phases=open_phases, join=sibling['join'], commands=[
                helper_command(repo) + ' next --phase ' + n + flag for n in open_phases])
    if result['action'] == 'verify' and result.get('phase') and not result.get('box') and saved.get('lane') == 'unattended':
        number = result['phase']
        suite = boundary_proof(records.get(number) or {})
        result['next_command'] = (helper_command(repo) + ' verify --phase ' + number + (' --fresh' if number == planned[-1] else '') +
                                  ' --command-json ' + (quoted([json.dumps(suite)]) if suite else
                                                        "'<the whole test suite, as a JSON list of words>'") + ' --lane unattended')
        if number == planned[-1]:
            result['reason'] += ('. Run the whole suite once, in a fresh clone: this run is also the QA evidence and the close-out '
                                 'gate. The setup and the builds are added for you')
    if result['action'] == 'qa-pass':
        record = state['phases'][result['phase']]
        if record.get('pending_qa'):
            result['action'] = 'commit-phase' if record.get('pending_logbook') else 'logbook'
    if saved.get('lane') == 'unattended' and result['action'] == 'stopped' and result['reason'].startswith(UNATTENDED_END):
        # H-3 (GDE-23): an unattended run is done only once a fresh clone of its HEAD passed the phases' tests.
        covered, missing = fresh_gates_for(repo, state, tracker)
        if missing:
            return dict(action='fresh-gate', missing=missing,
                        targets=sorted({name for row in missing for name in row['targets']}), reason=(
                'An unattended run reports done only after passing `gate run --fresh` runs on HEAD that, between '
                'them, run every phase\'s boundary proof; still missing: ' + missing_text(repo, state, missing)),
                next_command=fresh_command(repo, [records[row['phase']] for row in missing])), True
        gate = latest_fresh_gate(covered)
        result.update(fresh_gate=gate['id'], fresh_gates=sorted({verdict['id'] for verdict in covered.values()}))
        if unwritten_drafts(repo, state, tracker):
            return dict(action='commit-run', fresh_gate=gate['id'], audit_report=audit_template(repo, state, tracker), reason=(
                'Sure the work is done, and the audit report is filled: `close --as agent` writes the run\'s closing note and closes the tracker in '
                'one commit. If it answers `ask`, write the note alone with `commit-run`')), True
    return result, True


def run_note(repo, state, tracker, numbers):
    """(the tracker text with the run's one closing note for the phases `numbers`, its headline fresh gate or None)."""
    saved = state['options']
    covered = fresh_gates_for(repo, state, tracker)[0] if saved.get('lane') == 'unattended' else {}
    gate = latest_fresh_gate(covered)
    key = tracker['id'] or Path(tracker['path']).stem
    records = state.get('phases') or {}
    titles = [key + '.' + n for n in numbers]
    if len(numbers) == 1 and records[numbers[0]].get('lean'):
        titles = [key + ' phases ' + ', '.join(n for n in planned_phases(tracker) if (records.get(n) or {}).get('lean'))]
    head = git(repo, 'rev-parse', 'HEAD')
    date = datetime.date.today().isoformat()
    sections = dict(accomplished=[t + ': ' + item for n, t in zip(numbers, titles)
                                  for item in records[n]['deferred_logbook']['accomplished']])
    sections['accomplished'].extend('Fresh-clone gate ' + verdict['id'] + ' passed on ' + verdict['head_at_end'][:12] + '.'
                                    for verdict in sorted({v['id']: v for v in covered.values()}.values(),
                                                          key=lambda v: v.get('finished') or ''))
    for name in ('decisions', 'blockers', 'next'):
        sections[name] = list(dict.fromkeys(item for n in numbers for item in records[n]['deferred_logbook'][name]))
    # D-90 (v0.1-475): the run's closing note goes into the tracker, not a logbook or CONTEXT/TODO.
    sections['accomplished'].append('Shipped ' + ', '.join(titles) + ' (unattended run); source ' + head[:12] +
                                    ', executed tests, QA' + (' and fresh gate ' + gate['id'] if gate else '') +
                                    ' recorded; waiting for a person to review and promote.')
    old = migration.read_text(repo / tracker['path'])
    return with_closing_note(old, tracker_note('Unattended run, phases ' + ', '.join(numbers), sections, date)), gate


def run_bookkeeping(repo, options, state, state_file, tracker):
    """`commit-run` (H-5, GDE-23): an unattended run's one closing note in the tracker, for every phase."""
    saved, session = state['options'], state['session']
    numbers = unwritten_drafts(repo, state, tracker)
    if not numbers:
        if any(record.get('deferred_logbook') for record in (state.get('phases') or {}).values()):
            raise ValueError('This run\'s bookkeeping is already committed')
        raise ValueError('commit-run writes the bookkeeping an unattended run deferred; this run deferred none')
    step, _ = next_step(repo, state, tracker, saved)
    if step['action'] != 'commit-run':
        raise ValueError('commit-run comes after every phase\'s bookkeeping (and, unattended, a passing fresh gate); '
                         'next answers ' + step['action'] + ': ' + step.get('reason', ''))
    text, gate = run_note(repo, state, tracker, numbers)
    key = tracker['id'] or Path(tracker['path']).stem
    records = state.get('phases') or {}
    writes = {tracker['path']: text}
    commit_existing_shared(repo, saved, session, writes, 'run bookkeeping')
    dirty = dirty_paths(repo)
    if dirty.intersection(writes):
        raise ValueError('Run bookkeeping would mix existing edits: ' + ', '.join(sorted(dirty.intersection(writes))))
    before = {name: (repo / name).read_bytes() if (repo / name).is_file() else None for name in writes}
    try:
        for name, content in writes.items():
            migration.atomic_write(migration.checked_path(repo, name), content.encode('utf-8'))
        commit = scoped_commit(repo, saved, 'docs(orkest): ' + key + ' run bookkeeping for phases ' + ', '.join(numbers),
                               list(writes), session)
    except (ValueError, OSError):
        for name, content in before.items():
            if content is None:
                (repo / name).unlink(missing_ok=True)
            else:
                migration.atomic_write(repo / name, content)
        raise
    state['run_bookkeeping'] = commit
    stamp_tracker(records, writes[tracker['path']])
    for number in numbers:  # on the phase records, which a restarted run keeps
        records[number]['run_logbook'] = commit
    save_json(state_file, state)
    return dict(action='continue', committed=True, commit=commit, phases=numbers, fresh_gate=gate and gate['id'])


UNATTENDED_END = 'Rule 24: checkpoint only'


def unwritten_drafts(repo, state, tracker):
    """Phases whose logbook entry an unattended run deferred and no `commit-run` has written yet, in tracker order."""
    records = state.get('phases') or {}
    return [n for n in tracker['phases'] if (records.get(n) or {}).get('deferred_logbook') and
            not valid_commit(repo, records[n].get('run_logbook'))]


def latest_fresh_gate(covered):
    """The most recent of the fresh gates that cover the phases (the run's headline gate), or None."""
    return max(covered.values(), key=lambda verdict: verdict.get('finished') or '', default=None)


def fresh_gates_for(repo, state, tracker):
    """H-3 (GDE-23): ({phase: verdict}, missing) for the planned, not adopted phases.

    A phase is covered by the latest passing, qualifying `gate run --fresh` verdict on HEAD (or on a commit that only
    documentation commits followed) whose command runs that phase's boundary proof; phases proven by different
    commands take different gates. `missing` names each uncovered phase with the targets, or the whole command, a
    gate still has to run, and why the run's latest fresh gate did not count for it."""
    folder = metadata(repo) / 'gates'
    records = {number: record for number, record in (state.get('phases') or {}).items()
               if not adopted_phase(tracker, number)}
    verdicts, latest, bad = [], None, []
    if folder.is_dir():
        head = git(repo, 'rev-parse', 'HEAD')
        for path in folder.glob('*/verdict.json'):
            try:
                verdict = json.loads(migration.read_text(path))
            except (OSError, ValueError):
                continue
            if not verdict.get('fresh'):
                continue
            if not latest or (verdict.get('finished') or '') > (latest.get('finished') or ''):
                latest = verdict
            if (verdict.get('outcome') == 'pass' and verdict.get('qualifying') and
                    verdict.get('head_at_end') and verdict.get('fresh_head') == verdict.get('head_at_start') and
                    docs_only_since(repo, verdict['head_at_end'], head)):
                verdicts.append(verdict)
            elif verdict.get('head_at_start') and docs_only_since(repo, verdict['head_at_start'], head):
                bad.append(verdict)  # GDE-33: a newer run of the same proof that did not pass takes an older pass back
    verdicts.sort(key=lambda verdict: verdict.get('finished') or '', reverse=True)
    covered, missing = {}, []
    for number in [n for n in tracker['phases'] if n in records]:
        tested = boundary_receipt(records[number]).get('passed')
        gate = next((verdict for verdict in verdicts if not gate_gaps(repo, records[number], verdict.get('argv')) and
                     (not tested or (verdict.get('counts') or {}).get('passed'))), None)
        if gate and any((one.get('finished') or '') > (gate.get('finished') or '') and
                        not uncovered_targets(records[number], one.get('argv'), repo) for one in bad):
            gate = None
        if gate:
            covered[number] = gate
            continue
        row = dict(phase=number, targets=gate_gaps(repo, records[number], []))
        if latest:
            row['last_gate'] = latest['id'] + (
                ' ended ' + str(latest.get('outcome')) if latest.get('outcome') != 'pass' else
                ' passed, but did not run this phase\'s proof or build' if latest in verdicts else
                ' passed on a source that has changed since, or did not qualify')
        missing.append(row)
    return covered, missing


def missing_text(repo, state, missing):
    """Which phases still need a fresh gate, why the last one did not count, and the command that will."""
    text = ', '.join('phase ' + row['phase'] for row in missing)
    last = next((row['last_gate'] for row in missing if row.get('last_gate')), None)
    call = fresh_command(repo, [state['phases'][row['phase']] for row in missing])
    return text + ('. The last fresh gate, ' + last if last else '') + ('. Run: ' + call if call else '')


def progress(repo, tracker, state):
    """H-4 (GDE-23): where a run stands, for runners and boards; read-only (`status --json`, `progress.json`)."""
    step = None
    if state and state.get('target') == tracker['path'] and state.get('options'):
        try:
            result, _ = next_step(repo, state, tracker, state['options'])
        except (ValueError, OSError, KeyError) as error:
            result = dict(action='blocked', reason=str(error))
        step = {key: result[key] for key in ('action', 'reason', 'phase', 'box') if result.get(key) is not None}
    open_phases = [b['phase'] for b in tracker['boxes'] if not b['checked']]
    phase = (step or {}).get('phase') or (open_phases[0] if open_phases else (tracker['phases'] or [None])[-1])
    receipts = [r for record in ((state or {}).get('phases') or {}).values() for r in record.get('tests') or []]
    last = max(receipts, key=lambda r: r.get('started_at') or '') if receipts else None
    if last:
        last = dict({key: last.get(key) for key in ('id', 'phase', 'box', 'project', 'expected', 'accepted', 'exit_code',
                                                    'passed', 'total', 'skipped', 'failed', 'started_at', 'duration_s',
                                                    'reject_reason', 'gate_id') if last.get(key) is not None},
                    command=' '.join(map(str, last.get('command') or [])))
    ticked = sum(1 for b in tracker['boxes'] if b['checked'])
    return dict(schema=1, tracker=dict(id=tracker['id'], path=tracker['path'], title=tracker.get('title')),
                phase=phase, boxes=dict(ticked=ticked, total=len(tracker['boxes'])), step=step, last_receipt=last,
                lane=((state or {}).get('options') or {}).get('lane'), branch=current_branch(repo),
                head=git(repo, 'rev-parse', 'HEAD'),
                at=datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat())


def progress_text(value):
    key = value['tracker']['id'] or Path(value['tracker']['path']).stem
    step = value.get('step') or {}
    return '%s phase %s: %d of %d boxes%s' % (
        key, value.get('phase'), value['boxes']['ticked'], value['boxes']['total'],
        '; next ' + step['action'] + (' ' + step['box'] if step.get('box') else '') if step else '; no run recorded')


def status_command(repo, query, options):
    """`status [<tracker>] [--json]`: progress of the named tracker, or of this session's active run. No lock, no writes."""
    repo = migration.repository(repo)
    trackers = discover(repo)
    active = read_session_json(repo, 'active', session_id(options))
    if query:
        resolution = resolve_target(query, trackers, active.get('target'), project_key(repo))
        if resolution['action'] != 'run':
            raise ValueError('No single live tracker matches ' + repr(query) + ': ' + resolution['reason'])
        tracker = next(t for t in trackers if t['path'] == resolution['target']['path'])
    else:
        tracker = next((t for t in trackers if t['path'] == active.get('target')), None)
        if not tracker:
            raise ValueError('No active run in this session; name the tracker: status <id> --json')
    state = read_json(state_path(repo, run_key(tracker)), {}) or {}
    value = progress(repo, tracker, state)
    return value if options.get('json') else dict(action='status', text=progress_text(value), **value)


PROGRESS_COMMANDS = ('checkpoint', 'commit-phase', 'commit-run')


def write_progress(repo, options, result):
    """After a committed checkpoint, phase or run bookkeeping: `<git-dir>/orkest/progress.json` (best effort)."""
    if options.get('command') not in PROGRESS_COMMANDS or not isinstance(result, dict) or not result.get('committed'):
        return None
    try:
        repo = migration.repository(repo)
        active = read_session_json(repo, 'active', session_id(options))
        state = read_json(state_path(repo, active['key']), {}) if active.get('key') else {}
        tracker = next((t for t in discover(repo) if t['path'] == state.get('target')), None)
        if not tracker:
            return None
        value = progress(repo, tracker, state)
        save_json(metadata(repo) / 'progress.json', value)
        return value
    except Exception:  # best effort: the step it reports on is already committed and must still answer
        return None


def boundary_step(repo, options, state, state_file, tracker, record):
    command, phase = options['command'], options['phase']
    saved, session = state['options'], state['session']
    if command in ('audit', 'promote'):
        return final_step(repo, options, state, state_file, tracker)
    scope = [phase]
    if record.get('lean') and run_tier(repo, tracker) == 'lean':
        # H-7 (GDE-26): one QA pass, logbook entry and bookkeeping commit for the whole goal, at its last phase.
        scope = [n for n in planned_phases(tracker) if (state['phases'].get(n) or {}).get('lean')]
        if phase != scope[-1]:
            raise ValueError('A lean tracker runs QA, the logbook and phase bookkeeping once, at its last phase (' +
                             scope[-1] + '), for the whole goal')
    records = {number: state['phases'][number] for number in scope}
    boxes = [b for b in tracker['boxes'] if b['phase'] in scope]
    if any(not b['done'] or not (b['adopted'] or valid_commit(repo, records[b['phase']]['commits'].get(b['id'])))
           for b in boxes):
        raise ValueError('Phase boundary requires evidenced boxes and actual source commits')
    proof = phase_proof(repo, record)
    if command == 'qa-pass':
        helper = bounded([sys.executable, '-X', 'utf8', str(BIN / 'workflow-git.py'), 'audit-diff',
            '--repo', str(repo), '--base', record['base'], '--paths', *record['paths'], tracker['path']],
            capture_output=True, text=True, encoding='utf-8', errors='replace')
        if helper.returncode:
            raise ValueError(helper.stdout + helper.stderr)
        diff = json.loads(helper.stdout)
        findings = []
        if not any('test' in path.lower() for path in record['paths']) and record['tier'] in ('unit', 'integration', 'e2e'):
            findings.append('No test file appears in the declared source inventory; review regression coverage.')
        # H-10 (GDE-26): each phase's acceptance has at least one check a person would see.
        visible = visible_checks(repo, tracker, scope, records)
        surface = front_matter(migration.read_text(repo / tracker['path'])).get('surface')
        for number in scope:
            if any(check['satisfied'] for check in visible[number]):
                continue
            why = '; '.join(check['why'] for check in visible[number]) or 'no `> visible:` line'
            if surface in ('ui', 'cli'):
                raise ValueError('H-10: phase ' + number + ' has no satisfied person-visible check (' + why + '). This '
                                 'tracker\'s surface is ' + surface + ': add `> visible: screen <e2e test>`, `> visible: '
                                 'screenshot <file>` or `> visible: transcript <file>` to the phase and make the check '
                                 'in it, then run QA again')
            if not surface and detect_surface(repo) != 'none':
                findings.append('H-10: phase ' + number + ' has no person-visible check (' + why + '); unit tests '
                                'alone do not show what a person sees.')
        report = dict(schema=1, phase=phase, base=record['base'], source_head=record['source_head'],
            audited_head=git(repo, 'rev-parse', 'HEAD'), source_fingerprint=source_fingerprint(repo, record['paths']),
            diff_sha256=hashlib.sha256(helper.stdout.encode('utf-8')).hexdigest(),
            owned_paths=record['paths'], tests=proof, findings=findings,
            working_diff_present=bool(diff['working_diff']), untracked=diff['untracked'])
        if len(scope) > 1:
            report['phases'] = scope  # H-7: the lean goal's one QA covers these phases
        if any(visible.values()):
            report['visible'] = visible
        if diff['working_diff'] or diff['untracked']:
            raise ValueError('Phase-owned source or tracker edits remain before QA')
        record['pending_qa'] = report
        save_json(state_file, state)
        answer = dict(action='logbook', findings=findings, committed=False)
        if set(audit_diffs(state, tracker)) >= {n for n in planned_phases(tracker) if n not in scope[:-1]}:
            answer['audit_report'] = audit_template(repo, state, tracker)
            answer['full_run'] = sorted({(r.get('reused_from') or {}).get('id') or r.get('gate_id') or r['id'] for r in proof})
            answer['audit'] = ('Have a fresh auditor ' + AUDIT_HOW.format(path=answer['audit_report']) + '. The whole suite already '
                               'passed on this content (full_run): the auditor reads its log and runs checks of its own, and asks for '
                               'the suite only through `gate run`, which takes that pass. It also checks that the command was the '
                               'whole suite: the helper cannot know that. ' + FIX_AFTER_QA)
        return answer
    report = record.get('pending_qa')
    if (not report or report['source_head'] != record['source_head'] or
            report['source_fingerprint'] != source_fingerprint(repo, record['paths'])):
        raise ValueError('Run QA on the current committed phase source first')
    if command == 'logbook':
        draft = logbook_draft(repo, options.get('input_file'))
        record['pending_logbook'] = draft
        save_json(state_file, state)
        return dict(action='commit-phase', committed=False)
    if command != 'commit-phase':
        raise ValueError('Final audit and promotion require the final-gate procedure')
    draft = record.get('pending_logbook')
    if not draft:
        raise ValueError('Append-only phase logbook draft is missing')
    date = datetime.date.today().isoformat()
    title = (tracker['id'] or Path(tracker['path']).stem) + '.' + phase
    if len(scope) > 1:
        title = (tracker['id'] or Path(tracker['path']).stem) + ' phases ' + ', '.join(scope)
    state_label = 'Executed, unverified preview' if saved.get('no_commit') else 'Shipped'
    writes = {}
    # H-5 (GDE-23): an unattended run commits the tracker status and QA report per phase; its run note is written
    # once by `commit-run` at the end of the run. D-90 (v0.1-475): the phase's log lives in the tracker, under its
    # QA heading; nothing writes CONTEXT, TODO or a logbook.
    deferred = saved.get('lane') == 'unattended'
    target = tracker['path']
    old = migration.read_text(repo / target)
    text = old
    for number in scope:
        text = re.sub(r'(?m)^(\|\s*[^|\n]+\.' + re.escape(number) + r'\s*\|)[^|\n]*',
                      lambda match: match.group(1) + ' ' + state_label + ' ', text)
    text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + date, text)
    heading = ('Goal QA (lean: phases ' + ', '.join(scope) + ')') if len(scope) > 1 else 'Phase ' + phase + ' QA'
    writes[target] = text.rstrip() + '\n\n### ' + heading + ' — ' + date + '\n\n' + (
        'Advisory findings: ' + '; '.join(report['findings']) if report['findings'] else 'No mechanical QA findings.') + '\n'
    if not deferred:
        writes[target] += tracker_note(title + ' ' + state_label.lower(), draft, date)
    report_path = record.get('report_path') or 'docs/orkest/qa/' + (tracker['id'] or Path(target).stem) + '-' + phase + '.json'
    writes[report_path] = json.dumps(report, indent=2, ensure_ascii=False) + '\n'
    commit_existing_shared(repo, saved, session, writes, 'phase ' + phase + ' bookkeeping')
    dirty = dirty_paths(repo)
    if dirty.intersection(writes):
        raise ValueError('Phase bookkeeping would mix existing edits: ' + ', '.join(sorted(dirty.intersection(writes))))
    before = {name: (repo / name).read_bytes() if (repo / name).is_file() else None for name in writes}
    try:
        for name, content in writes.items():
            migration.atomic_write(migration.checked_path(repo, name), content.encode('utf-8'))
        commit = None if saved.get('no_commit') else scoped_commit(repo, saved,
            'docs(orkest): ' + title + (' QA and phase status (run note at the end of the run)' if deferred
                                        else ' QA and phase bookkeeping'), list(writes), session)
    except (ValueError, OSError):
        for name, content in before.items():
            if content is None:
                (repo / name).unlink(missing_ok=True)
            else:
                migration.atomic_write(repo / name, content)
        raise
    if commit:
        for number in scope:
            records[number].update(qa=commit, logbook=commit, bookkeeping=commit, report_path=report_path)
        if deferred:
            record['deferred_logbook'] = draft
        stamp_tracker(state.get('phases', {}), writes[target])
    save_json(state_file, state)
    return dict(action='continue' if commit else 'stopped', committed=bool(commit), commit=commit)


def docs_only_since(repo, commit, head):
    """True when `commit` is an ancestor of `head` and every file changed since is documentation."""
    if commit == head:
        return True
    if not valid_commit(repo, commit):
        return False
    changed = [p for p in git(repo, 'diff', '--name-only', commit, head).splitlines() if p]
    return all(is_doc_path(p) for p in changed)


def docs_only_between(repo, first, second):
    """Either order: one commit descends from the other and only documentation differs."""
    older, newer = (first, second) if bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', first, second],
                                                     capture_output=True).returncode == 0 else (second, first)
    return bounded(['git', '-C', str(repo), 'merge-base', '--is-ancestor', older, newer],
                          capture_output=True).returncode == 0 and docs_only_since(repo, older, newer)


def tier_gate_payload(repo, tracker, head):
    """Verify payload for a tracker with no earned proofs (every box adopted): the latest qualifying
    `gate run --tier T` verdict for a tier the tracker claims, on HEAD or on a commit that only docs
    commits followed. None when there is none; the counts are the gate's own, never invented."""
    text = migration.read_text(repo / tracker['path'])
    tiers = set(re.findall(r'verify:\s*(unit|integration|e2e)\b', text))
    folder = metadata(repo) / 'gates'
    if not tiers or not folder.is_dir():
        return None
    best = None
    for path in folder.glob('*/verdict.json'):
        try:
            verdict = json.loads(migration.read_text(path))
        except (OSError, ValueError):
            continue
        counts = verdict.get('counts') or {}
        if (verdict.get('outcome') != 'pass' or not verdict.get('qualifying') or verdict.get('tier') not in tiers
                or verdict.get('head_at_start') != verdict.get('head_at_end') or not counts.get('passed')):
            continue
        if not docs_only_since(repo, verdict['head_at_end'], head):
            continue
        if best is None or (verdict.get('finished') or '') > (best.get('finished') or ''):
            best = verdict
    if not best:
        return None
    counts = best['counts']
    return dict(commit=head, passed=counts['passed'], total=counts['total'], skipped=counts.get('skipped', 0),
                gate=best['id'], tier=best['tier'], gate_head=best['head_at_end'])


def final_gates(repo, state, tracker):
    if state.get('migration_pending') or layout(repo)['needs_migration']:
        raise ValueError('Complete the pending layout migration before promotion')
    if any(not box['done'] for box in tracker['boxes']):
        raise ValueError('Promotion requires every box evidenced and complete')
    head = git(repo, 'rev-parse', 'HEAD')
    proofs, owned, earned_phases = [], {tracker['path']}, []
    lean = run_tier(repo, tracker) == 'lean'
    goal_boundary = (planned_phases(tracker) or [None])[-1]
    for phase in tracker['phases']:
        if adopted_phase(tracker, phase):
            continue  # every box accepted by a person; no phase record exists to demand
        earned_phases.append(phase)
        record = state.get('phases', {}).get(phase, {})
        if not record or any(not valid_commit(repo, record.get(key)) for key in ('qa', 'logbook', 'bookkeeping')):
            raise ValueError('Every phase needs committed QA/logbook/bookkeeping')
        if record.get('deferred_logbook') and not valid_commit(repo, record.get('run_logbook')):
            raise ValueError('Phase ' + phase + '\'s logbook entry was deferred by an unattended run: run commit-run')
        for box in (b for b in tracker['boxes'] if b['phase'] == phase and not b['adopted']):
            commit = record['commits'].get(box['id'])
            if not valid_commit(repo, commit) or not names_box(repo, commit, box['id']):
                raise ValueError('Missing actual checkpoint commit for ' + box['id'])
        if lean and record.get('lean') and phase != goal_boundary:
            owned.update(record['paths'])
            continue  # H-7: proven by the goal boundary's proof, which owns these paths too
        proofs.extend(phase_proof(repo, record, head=head))
        owned.update(record['paths'])
    spec = importlib.util.spec_from_file_location('orkest_promotion_runtime', BIN / 'promote-check.py')
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    payload = (dict(commit=head, **{key: sum(r[key] for r in proofs) for key in ('passed', 'total', 'skipped')})
               if proofs else tier_gate_payload(repo, tracker, head))
    # With no earned proofs and no qualifying tier gate, promote-check falls back to the project's rail.
    feature = tracker_stem(tracker['path'])
    rows = checker.promote_check(repo, tracker['id'] or feature, verify_payload=payload)
    if payload and payload.get('gate'):
        rows.append(('note', 'verify from %s gate %s @ %s%s' % (payload['tier'], payload['gate'], payload['gate_head'][:8],
                     '' if payload['gate_head'] == head else ' (only docs commits since)')))
    blocks = [text for level, text in rows if level == 'block']
    if blocks:
        if not proofs and not payload:
            blocks.append('an all-adopted tracker proves its tier with `orkest.py gate run --tier <unit|integration|e2e> '
                          '--name <name> -- <full tier command>` on this HEAD')
        raise ValueError('; '.join(blocks))
    reference = 'docs/reference/' + feature.lower() + '.md'
    owned.update([reference] + (['docs/CAPABILITIES.md'] if (repo / 'docs/CAPABILITIES.md').is_file() else []))
    owned.update(state['phases'][phase].get('report_path') or 'docs/orkest/qa/' + (tracker['id'] or Path(tracker['path']).stem) + '-' + phase + '.json'
                 for phase in earned_phases)
    # The shared docs are committed as they are by the audit and promotion steps themselves.
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', *sorted(owned - set(SHARED_DOCS)))
    if dirty:
        raise ValueError('Commit feature-owned implementation/reference/bookkeeping before final audit: ' + dirty)
    adopted = sum(1 for b in tracker['boxes'] if b['adopted'])
    return dict(head=head, owned=sorted(owned), reference=reference, rows=rows, proofs=proofs,
                adopted=adopted, earned=len(tracker['boxes']) - adopted)


AUDIT_VERDICTS = ('pass', 'fail', 'unsure')


def audit_lines(repo, state, tracker):
    """The Done-when lines an audit answers: the goal's or ticket's own list, else the tracker's boxes."""
    items = (state.get('goal') or {}).get('items')
    if items:
        return done_when_lines(items)
    text = migration.read_text(repo / tracker['path'])
    lines = []
    for box in (b for b in tracker['boxes'] if not b['human']):
        found = re.search(r'(?m)^- \[[ xX]\] (' + re.escape(box['id']) + r'(?![\w.-]).*)$', text)
        body = re.split(r' \u2014 evidence(?: \([^)]*\))?: | \u2014 adopted \d{4}-\d{2}-\d{2} by ', found.group(1))[0] if found else box['id']
        lines.append(' '.join(body.split()))
    return lines


def audit_diffs(state, tracker):
    """{phase: diff hash} as `qa-pass` recorded them; a lean tracker has one, at its last phase."""
    records = state.get('phases') or {}
    return {n: records[n]['pending_qa']['diff_sha256'] for n in planned_phases(tracker)
            if (records.get(n) or {}).get('pending_qa')}


def audit_template(repo, state, tracker):
    """The report for an auditor to fill, in the Git dir: one file per diff, never overwritten."""
    blank = dict(diffs=audit_diffs(state, tracker),
                 done_when=[dict(line=line, verdict='', evidence='') for line in audit_lines(repo, state, tracker)],
                 commands=[], findings=[])
    name = hashlib.sha256(json.dumps([blank['diffs'], blank['done_when']]).encode('utf-8')).hexdigest()[:8]
    path = metadata(repo) / 'drafts' / ('audit-' + (tracker['id'] or tracker_stem(tracker['path'])).lower() + '-' + name + '.json')
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        migration.atomic_write(path, (json.dumps(blank, indent=1, ensure_ascii=False) + '\n').encode('utf-8'))
    return path.as_posix()


FIX_AFTER_QA = ('To take a fix after QA: run the tests it affects, commit it with git, run `checkpoint --phase <N> --box <a ticked box of it>` to record '
                'the commit, then `verify` without `--box` (an unattended run adds `--fresh`, so it is the new fresh gate too), '
                '`qa-pass`, `logbook` and `commit-phase` again; then have the new diff audited')
AUDIT_HOW = ('fill the audit report {path}: each done_when line gets a verdict (pass, fail or unsure) and evidence; '
             'commands lists {{"command", "result"}} for what the auditor ran itself; findings lists {{"finding", '
             '"resolution"}}, or stays empty')


def audit_report(repo, state, tracker, name, command):
    """(report, the lines that did not pass) from the filled file `name`; refuses a missing, stale or incomplete one and
    says the `command` that is accepted once it is filled."""
    path = audit_template(repo, state, tracker)
    wrong, report = [], None
    records = state.get('phases') or {}
    seen = {}
    for number in planned_phases(tracker):
        for file, value in (((records.get(number) or {}).get('pending_qa') or {}).get('source_fingerprint') or {}).items():
            seen.setdefault(file, set()).add(value)
    # The tracker and the QA report change by design; a doc written after QA (the feature reference) is new, not stale.
    now = source_fingerprint(repo, [file for file in seen if file != tracker['path'] and not file.startswith('docs/orkest/qa/')
                                    and not (is_doc_path(file) and seen[file] == {None})])
    changed = sorted(file for file, value in now.items() if value not in seen[file])
    if changed:
        raise ValueError('The source changed after its QA (' + ', '.join(changed) + '). ' + FIX_AFTER_QA)
    if not name:
        wrong.append('there is none')
    else:
        try:
            report = json.loads(draft_path(repo, name).read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            wrong.append('it is not a JSON file: ' + str(error))
        if report is not None and not isinstance(report, dict):
            report, _ = None, wrong.append('it is not a JSON object')
    said = lambda row, *keys: isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip() for k in keys)
    if report is not None:
        if report.get('diffs') != audit_diffs(state, tracker):
            wrong.append('diffs is not the diff QA recorded')
        rows, lines = report.get('done_when'), audit_lines(repo, state, tracker)
        if not isinstance(rows, list) or [isinstance(r, dict) and r.get('line') for r in rows] != lines:
            wrong.append('done_when must hold the ' + str(len(lines)) + ' lines as given, in order')
        else:
            bare = [str(at) for at, row in enumerate(rows, 1) if not said(row, 'evidence') or row.get('verdict') not in AUDIT_VERDICTS]
            if bare:
                wrong.append('done_when ' + ', '.join(bare) + ' needs a verdict (' + ', '.join(AUDIT_VERDICTS) + ') and evidence')
        ran = report.get('commands')
        if not isinstance(ran, list) or not ran or not all(said(row, 'command', 'result') for row in ran):
            wrong.append('commands must name at least one command the auditor ran, each with its result')
        found = report.get('findings')
        if not isinstance(found, list) or not all(said(row, 'finding', 'resolution') for row in found):
            wrong.append('findings must be a list, each with its resolution (what fixed it, or why it stays)')
    if wrong:
        raise ValueError('An audit report is required and ' + '; '.join(wrong) + '. Have a fresh auditor ' +
                         AUDIT_HOW.format(path=path) + '. Then run: ' + helper_command(repo) + ' ' + command +
                         ' --input-file ' + quoted([path]) +
                         (' --lane unattended' if state['options'].get('lane') == 'unattended' else ''))
    return report, [row for row in report['done_when'] if row['verdict'] != 'pass']


def audit_text(report):
    """An audit report as the Markdown a person reads."""
    flat = lambda value: ' '.join(str(value).split())
    return ('Diff QA recorded: ' + (', '.join('phase ' + n + ' `' + str(sha)[:12] + '`' for n, sha in report['diffs'].items()) or
                                    'none (every phase was adopted)') + '\n\n' +
            ''.join('%d. **%s**: %s (%s)\n' % (at, row['verdict'], flat(re.sub(r'^\s*(?:[-*+]|\d+[.)])\s+', '', row['line'])), flat(row['evidence']))
                    for at, row in enumerate(report['done_when'], 1)) +
            '\nCommands the auditor ran:\n\n' + ''.join('- `' + flat(row['command']) + '`: ' + flat(row['result']) + '\n'
                                                       for row in report['commands']) +
            '\nFindings:\n\n' + (''.join('- ' + flat(row['finding']) + ': ' + flat(row['resolution']) + '\n'
                                          for row in report['findings']) or '- None.\n'))


def final_step(repo, options, state, state_file, tracker):
    saved = state['options']
    if (saved.get('lane') == 'unattended' or saved.get('no_commit') or saved.get('no_promote') or
            not saved.get('person_invoked') or not saved.get('default_run')):
        release(repo, options)
        return dict(action='stopped', committed=False, reason='Invocation/lane withholds promotion')
    commit_existing_shared(repo, saved, session_id(options), SHARED_DOCS,
                           'final audit' if options['command'] == 'audit' else 'promotion')
    gates = final_gates(repo, state, tracker)
    if options['command'] == 'audit':
        report, failed = audit_report(repo, state, tracker, options.get('input_file'), 'audit --phase ' + options['phase'])
        if failed:
            raise ValueError('The audit does not pass: ' + '; '.join(row['line'] + ': ' + row['verdict'] + ', ' +
                             row['evidence'] for row in failed) + '. Fix it, or ask the person')
        ident = tracker['id'] or tracker_stem(tracker['path'])
        state['final_audit'] = dict(head=gates['head'], report='# Audit of ' + ident + '\n\n' + audit_text(report).rstrip(),
            fingerprint=source_fingerprint(repo, gates['owned']))
        save_json(state_file, state)
        return dict(action='promote', committed=False, gates=gates['rows'], adopted=gates['adopted'], earned=gates['earned'])
    audit = state.get('final_audit', {})
    if audit.get('head') != gates['head'] or audit.get('fingerprint') != source_fingerprint(repo, gates['owned']):
        raise ValueError('Final audit is missing or stale; audit the final committed state')
    source = tracker['path']
    destination = 'docs/orkest/done/' + Path(source).name
    if migration.checked_path(repo, destination).exists():
        raise ValueError('Archived tracker destination already exists')
    mapping = {source: destination}
    writes = {}
    for name in git(repo, 'ls-files').splitlines():
        if name.endswith('.md'):
            text = migration.read_text(migration.checked_path(repo, name))
            new_name = mapping.get(name, name)
            rewritten = migration.rewrite_links(text, name, new_name, mapping)
            if rewritten != text or new_name != name:
                writes[new_name] = rewritten
    name = tracker['title'] if tracker['id'] else tracker_stem(source)
    link = '[' + (tracker['id'] or name) + ': ' + name + '](orkest/done/' + Path(source).name + ')'
    # D-90 (v0.1-475): no CONTEXT, TODO, docs index or logbook write. An existing CAPABILITIES.md still lists the
    # verified capability; the tracker's closing note records the promotion; the project doc's block shows it.
    capabilities = 'docs/CAPABILITIES.md'
    if (repo / capabilities).is_file():
        marker = '[' + (tracker['id'] or name) + ':'
        old = writes.get(capabilities, read_doc(migration.checked_path(repo, capabilities), '# CAPABILITIES\n'))
        writes[capabilities] = upsert_section(old, 'Verified capability', marker,
                                              '- ' + link + ' — implemented, tested and promoted.')
    writes[destination] = with_closing_note(writes.get(destination, migration.read_text(repo / source)),
        tracker_note('Promoted', dict(
            accomplished=['Archived the evidenced tracker after fresh tests and final audit.',
                          'Boxes: ' + str(gates['earned']) + ' earned by the helper, ' + str(gates['adopted']) +
                          ' adopted (shipped before the helper, accepted by a person).'],
            decisions=['The person-invoked default run authorized this promotion.'])))
    roadmap = promotion_roadmap(repo, source)
    if roadmap:
        writes[roadmap['path']] = roadmap['text']  # the promotion commits the refreshed board with it
    audit_path = 'docs/orkest/audits/' + (tracker['id'] or name) + '.md'
    writes[audit_path] = audit['report'] + '\n'
    scope = sorted(set(gates['owned']) | set(writes) | {source, destination})
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', *scope)
    if dirty:
        raise ValueError('Promotion would mix existing edits: ' + dirty)
    before = {path: (repo / path).read_bytes() if (repo / path).is_file() else None for path in writes}
    original_source = (repo / source).read_bytes()
    (repo / destination).parent.mkdir(parents=True, exist_ok=True)
    git(repo, 'mv', '--', source, destination)
    try:
        for path, text in writes.items():
            migration.atomic_write(migration.checked_path(repo, path), text.encode('utf-8'))
        commit = scoped_commit(repo, saved, 'docs(orkest): promote ' + (tracker['id'] or name) + ': ' + name +
                               '\n\nBoxes: ' + str(gates['earned']) + ' earned, ' + str(gates['adopted']) + ' adopted',
                               sorted(set(writes) | {source, destination}), state['session'],
                               ticket=tracker['id'] or source)
    except (ValueError, OSError):
        # workflow-git restores the incoming index; undo only our own move/writes.
        git(repo, 'mv', '--', destination, source)
        migration.atomic_write(repo / source, original_source)
        for path, content in before.items():
            if path == destination:
                continue
            if content is None:
                (repo / path).unlink(missing_ok=True)
            else:
                migration.atomic_write(repo / path, content)
        raise
    required = [destination, gates['reference'], audit_path] + (
        [capabilities] if capabilities in writes else [])
    result = bounded([sys.executable, '-X', 'utf8', str(BIN / 'workflow-git.py'), 'check-complete',
        '--repo', str(repo), '--commit', commit, '--paths', *scope, '--required', *required,
        '--ticket', tracker['id'] or source, '--tracker', destination],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    if result.returncode:
        raise ValueError('Promotion commit exists but completeness failed: ' + result.stdout + result.stderr)
    try:
        advisories = json.loads(result.stdout).get('advisories', [])
    except ValueError:
        advisories = []
    state['promotion_commit'] = commit
    save_json(state_file, state)
    release(repo, options)
    # A promoted run's worktree is finished: mark its owner stamp so doctor git and startup can say so. The
    # promotion is already committed; a failure here is reported and never undoes it.
    stamp, stamp_error = None, None
    try:
        import orkest_forks
        stamp = orkest_forks.mark_finished(repo, tracker['id'] or source)
    except (OSError, ValueError) as error:
        stamp_error = str(error)
    import orkest_prep
    dirty = orkest_prep.dirty_report(status_raw(repo), state.get('baseline_status', ''), owned_paths(state, tracker['path']))
    result = dict(action='done', committed=True, commit=commit, complete=True, earned=gates['earned'],
                  adopted=gates['adopted'], dirty_files=dirty['counts'], advisories=advisories,
                  dirty_note=dirty['note'] if dirty['total'] else None, finished_stamp=stamp)
    if stamp_error:
        result['finished_stamp_error'] = stamp_error
    return result


ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def file_first_counts(output):
    """vitest and jest count their files first and their tests on a `Tests` line: the tests are what counts, summed over
    the packages of one command. A file that could not load ran no test: an error, not a failure (GDE-32)."""
    plain = ANSI.sub('', output)
    lines = re.findall(r'(?m)^[ \t]*Tests:?[ \t]+(.*)$', plain)
    if not lines or not re.search(r'(?m)^[ \t]*Test (?:Files[ \t]|Suites:)', plain):
        return None
    result = dict(total=0, passed=0, skipped=0, failed=0, errors=0)
    for line in lines:
        for number, word in re.findall(r'(\d+) (passed|failed|skipped|todo)\b', line):
            result['skipped' if word == 'todo' else word] += int(number)
    result['errors'] = (sum(map(int, re.findall(r'Failed Suites (\d+)', plain))) +
                        len(re.findall(r'(?m)^[ \t]*(?:\u25cf[ \t]*)?Test suite failed to run', plain)) +
                        sum(map(int, re.findall(r'(?m)^[ \t]*Errors[ \t]+(\d+) error', plain))))
    result['native_skipped'] = result['skipped']
    result['total'] = sum(result[key] for key in ('passed', 'failed', 'skipped', 'errors'))
    return result


def add_counts(parts):
    parts = [dict(dict(native_skipped=part['skipped']), **part) for part in parts]  # dotnet names no native count
    return {key: sum(part.get(key, 0) for part in parts) for key in dict.fromkeys(key for part in parts for key in part)}


def chain_counts(argv, output):
    """`test_counts` of a gate's log, added up over the commands a `&&` joined: each one's skips and failures count."""
    if CHAIN not in (argv or []):
        return test_counts(output)
    return add_counts([test_counts(part) for part in re.split(r'(?m)^orkest gate runs: .*$', output)])


def test_counts(output):
    """Read actual runner summaries; an unrecognized success is never test proof."""
    files = file_first_counts(output)
    if files:
        if re.search(r'Ran \d+ tests? in ', output):  # one script ran unittest too
            return add_counts([files, test_counts(re.sub(r'(?m)^.*\bTest (?:Files|Suites).*$', '', output))])
        return files
    result = dict(total=0, passed=0, skipped=0, failed=0, errors=0)
    unit = re.search(r'Ran (\d+) tests? in ', output)
    if unit:
        result['total'] = int(unit.group(1))
        labels = {label.strip(): int(number) for label, number in re.findall(r'([a-z][a-z ]*)=(\d+)', output)}
        result['native_skipped'] = labels.get('skipped', 0)
        result['expected_failed'] = labels.get('expected failures', 0)
        result['unexpected_successes'] = labels.get('unexpected successes', 0)
        result['failed'] = labels.get('failures', 0) + result['unexpected_successes']
        result['errors'] = labels.get('errors', 0)
        # Verification exclusions include expected failures; retain native categories too.
        result['skipped'] = result['native_skipped'] + result['expected_failed']
        result['passed'] = max(0, result['total'] - sum(result[k] for k in ('failed', 'errors', 'skipped')))
        # Python 3.12.1+ leaves skipped tests out of "Ran N", so the subtraction above undercounts passes.
        # Per-test marks mean the same on every version: the progress line (. s F E x u) or verbose "... ok".
        head = output[:unit.start()]
        marks = ''.join(re.findall(r'(?m)^([.sFExu]+)\s*$', head))
        verbose_ok = len(re.findall(r'(?m) \.\.\. ok\s*$', head))
        if marks and marks.count('s') == result['native_skipped']:
            result['passed'] = marks.count('.')
            result['total'] = max(result['total'], len(marks))
        elif verbose_ok:
            result['passed'] = verbose_ok
            result['total'] = max(result['total'], sum(result[k] for k in ('passed', 'failed', 'errors', 'skipped')))
    else:
        for source, target in [('passed', 'passed'), ('failed', 'failed'), ('skipped', 'skipped'), ('errors?', 'errors')]:
            match = re.search(r'(\d+) ' + source + r'\b', output)
            result[target] = int(match.group(1)) if match else 0
        result['native_skipped'] = result['skipped']
        for source, target in [('xfailed', 'expected_failed'), ('xpassed', 'unexpected_passed')]:
            match = re.search(r'(\d+) ' + source + r'\b', output)
            result[target] = int(match.group(1)) if match else 0
        result['skipped'] += result['expected_failed']
        result['passed'] += result['unexpected_passed']
        result['total'] = sum(result[k] for k in ('passed', 'failed', 'skipped', 'errors'))
        dotnet = re.search(r'Failed:\s*(\d+),\s*Passed:\s*(\d+),\s*Skipped:\s*(\d+),\s*Total:\s*(\d+)', output)
        if dotnet:
            result = dict(zip(('failed', 'passed', 'skipped', 'total'), map(int, dotnet.groups())), errors=0)
    return result


CONTINUE = ('plan', 'bootstrap', 'tdd', 'commit-box', 'verify', 'qa-pass', 'logbook', 'commit-phase', 'fresh-gate',
            'commit-run', 'audit', 'promote')


# GDE-32: under `claude -p` and its like, the end of a turn ends the process and every job it started.
WAITING = ('Wait in the foreground: ending your turn, or a background command, ends an unattended run and kills the job. '
           'Run a check that may take over 100 seconds with `gate run --phase <N> --name <slug> -- <command>`, repeat '
           '`gate wait <id>` until it answers `gate-verdict`, then run the `verify` you meant, with its own `--phase`, `--box` and `--expect`, and '
           '`--gate <id>` in place of the command.')
LONGEST_VERIFY_S = 540  # the longest one tool call can block in the shipped harnesses, less a margin


def unattended_wait():
    """Seconds one call of an unattended run blocks unless told otherwise: under the usual two-minute tool limit."""
    try:
        return max(1.0, float(os.environ.get('ORKEST_UNATTENDED_WAIT_S') or 100))
    except ValueError:
        return 100.0


def long_verify(repo, options, command):
    """The two calls that take a check too long for one `verify` in an unattended run."""
    same = ((' --box ' + options['box'] if options.get('box') else '') +
            (' --expect red' if options['expect'] == 'red' else '') +
            (' --reason-pattern ' + quoted([options['reason_pattern']]) if options.get('reason_pattern') else '') +
            (' --skip-budget ' + str(options['skip_budget']) if options.get('skip_budget') is not None else ''))
    name = re.sub(r'[^a-z0-9-]+', '-', ('long-' + options['phase']).lower())[:40]  # parallel phases never share a gate
    project = ' --project ' + quoted([options['project']]) if options.get('project') not in (None, '.') else ''
    return ('Run it as a gate: ' + helper_command(repo) + ' gate run --phase ' + options['phase'] + project +
            ' --name ' + name + ' -- ' + quoted(command) + ' ; then repeat `gate wait <id>` until it answers `gate-verdict`, and '
            'take its result with `verify --phase ' + options['phase'] + project + same + ' --gate <id> --lane unattended`. '
            'Never wait in the background: the end of your turn kills the job')


def guide(repo, command, result, unattended=False):
    """Say the exact next helper call, so an agent cannot mistake `start` for the whole run."""
    action = result.get('action')
    if unattended and command in ('next', 'plan') and action in ('tdd', 'commit-box', 'verify', 'fresh-gate'):
        result = dict(result, waiting=WAITING)
    if command not in ('start', 'next') or action not in CONTINUE:
        return result
    if result.get('next_command'):  # an answer that already names its call (the goal pointer)
        return result
    base = helper_command(repo) + session_flag({}, result.get('session'))  # before the subcommand: any call
    if action == 'bootstrap' and str(result.get('goal') or '').startswith(TICKET_GOAL):
        call = base + ' bootstrap' + draft_flags(result)  # the ticket's description names and fills the tracker
    elif action == 'bootstrap' and result.get('goal'):
        call = base + ' bootstrap --lane unattended --goal ' + result['goal'] + ' --name <NAME> --input-file <draft.md>'
    elif action == 'bootstrap':
        call = base + ' bootstrap --name <NAME> --input-file <draft.md>'
    elif action == 'plan' and result.get('phase'):
        call = base + ' plan --phase ' + str(result['phase'])
    elif action == 'fresh-gate':
        call = base + ' gate run --fresh --phase all --name fresh -- <command running: ' + ', '.join(
            result.get('targets') or ['each missing phase\'s proof']) + '>'
    elif action == 'commit-run':
        call = base + (' close --as agent --input-file ' + quoted([result['audit_report']])
                       if unattended and result.get('audit_report') else ' commit-run')
    elif action == 'audit' and result.get('audit_report') and result.get('phase'):
        call = base + ' audit --phase ' + str(result['phase']) + ' --input-file ' + quoted([result['audit_report']])
    else:
        call = base + ' next'
    if unattended and action != 'fresh-gate' and ' --lane ' not in call:
        call += ' --lane unattended'
    note = ('Run next_command. Edits, plain git commits and ticked boxes outside the plan, checkpoint, verify '
            'and commit-phase steps leave this run with no evidence.')
    return dict(result, next_command=call, note=note)


def record_metric(args, started, code, result):
    """Best-effort NDJSON line for this helper call; never raises and never writes the working tree."""
    if args.command in ('metrics', 'status') or args.dry:  # status is polled by boards: it reads, never appends
        return
    try:
        import orkest_prep
        repo = migration.repository(args.repo)
        if not metadata(repo).is_dir():
            return  # a refused or read-only call on a repo with no run state writes nothing at all
        orkest_prep.append_metric(metadata(repo), dict(
            ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), command=args.command,
            duration_s=round(time.time() - started, 2), exit=code, phase=args.phase, box=args.box,
            session=session_id(vars(args)), harness=args.harness,
            accepted=result.get('accepted') if isinstance(result, dict) else None))
    except Exception:
        pass


def owned_paths(state, tracker_path):
    owned = {tracker_path} if tracker_path else set()
    for record in (state.get('phases') or {}).values():
        owned.update(record.get('paths', []))
    return owned


def active_state(repo, session=None):
    """The run state of `session` (default: this process's session from the environment)."""
    active = read_session_json(repo, 'active', session or session_id({}))
    return read_json(state_path(repo, active['key']), {}) if active.get('key') else {}


def dirty_command(repo):
    import orkest_prep
    repo = migration.repository(repo)
    state = active_state(repo)
    report = orkest_prep.dirty_report(status_raw(repo), state.get('baseline_status', ''), owned_paths(state, state.get('target')))
    return dict(action='dirty-report', run_recorded=bool(state), **report)


def prerequisites(repo, options):
    import orkest_prep
    repo = migration.repository(repo)
    state = active_state(repo)
    path = options.get('input_file') or state.get('target')
    if not path:
        raise ValueError('Name the tracker with --input-file or start a run first')
    text = migration.read_text(migration.checked_path(repo, path))
    section = phase_section(text, options['phase']) if options.get('phase') else text
    requires = orkest_prep.parse_requires(section or text)
    if not requires:
        return dict(action='preflight', ok=True, missing=[], checked=0, note='No requires block declared')
    return dict(orkest_prep.check(repo, requires), action='preflight')


def report_command(repo):
    """The verdict-first skeleton for the final report; every line derives from a recorded fact."""
    import orkest_gate
    repo = migration.repository(repo)
    runtime = sys.modules[__name__]
    gates = orkest_gate.listing(repo, runtime)
    last = gates[-1] if gates else None
    if last is None:
        head = 'VERDICT: NONE (no gate recorded; say which commands were executed and their counts)'
    elif last['state'] == 'running':
        head = 'VERDICT: PENDING gate %s; run: %s' % (last['id'], last['next_command'])
    else:
        counts = last.get('counts') or {}
        head = 'VERDICT: %s gate %s qualifying=%s passed %s / failed %s / errors %s / skipped %s reasons: %s' % (
            last['outcome'].upper(), last['id'], 'yes' if last['qualifying'] else 'no', counts.get('passed'),
            counts.get('failed'), counts.get('errors'), counts.get('skipped'), ', '.join(last.get('reasons') or []) or 'none')
    dirty = dirty_command(repo)
    lines = [head, 'dirty_files: %d owned-uncommitted, %d pre-existing, %d appeared during the run' % (
        dirty['counts']['owned_uncommitted'], dirty['counts']['preexisting'], dirty['counts']['foreign_new']),
        'unresolved: <failing gates, human boxes, pending inputs>', '---', 'PROGRESS (not evidence): <free text>',
        'NEXT: <one exact command>']
    return dict(action='report', skeleton='\n'.join(lines), gates=gates, dirty=dirty['counts'])


def attach_gates(repo, command, result):
    """Live gates and unacknowledged verdicts ride along on startup and `next`, so a resumed session sees them."""
    if command not in ('inspect', 'start', 'next') or not isinstance(result, dict):
        return result
    try:
        import orkest_gate
        live = orkest_gate.live_summary(migration.repository(repo), sys.modules[__name__])
    except (ValueError, OSError):
        return result
    if not live:
        return result
    result = dict(result, gates=live)
    if command == 'next' and result.get('action') in ('verify', 'tdd', 'commit-box', 'qa-pass'):
        for gate in live:
            if gate.get('state') == 'running' and gate.get('phase') == result.get('phase'):
                return dict(result, action='wait-gate', gate=gate['id'], next_command=gate['next_command'],
                            reason='A gate for this phase is running; wait for its verdict instead of starting another run')
    if command == 'next' and result.get('action') == 'fresh-gate':
        for gate in live:
            if gate.get('state') in ('running', 'queued') and gate.get('fresh'):
                return dict(result, action='wait-gate', gate=gate['id'], next_command=gate['next_command'],
                            reason='A fresh gate is running; wait for its verdict instead of starting another run')
    return result


def summary(result):
    """Short view of an inspect/start result; the full document stays the default."""
    target = (result.get('resolution') or {}).get('target') or {}
    resolution = result.get('resolution') or {}
    keep = {key: result[key] for key in ('action', 'reason', 'session', 'branch', 'dirty', 'next_command', 'note',
                                                     'board', 'parallel_runs', 'overlap_warning')
            if key in result}
    keep['resolution'] = dict(action=resolution.get('action'), reason=resolution.get('reason'),
                              target={key: target.get(key) for key in ('id', 'path', 'status') if key in target})
    layout_info = result.get('layout') or {}
    keep['layout'] = {key: layout_info[key] for key in ('supported', 'needs_migration') if key in layout_info}
    if 'writer_locks' in result:
        keep['writer_locks'] = result['writer_locks']  # /ork status names the holder from the short view
    return keep


def project_create_command(args):
    """Plan or apply the signed-in Dashboard project-create flow."""
    import urllib.error
    import urllib.parse
    import urllib.request

    if len(args.query) != 2 or args.query[0] != 'create':
        print(json.dumps({'action': 'blocked', 'reason': 'usage: orkest project create <absolute-path> --tenant <id> --session-cookie-file <file>'}))
        return 2
    if not args.tenant or not args.session_cookie_file:
        print(json.dumps({'action': 'blocked', 'reason': 'project create needs --tenant and --session-cookie-file'}))
        return 2
    if args.apply and (not args.plan_hash or not re.fullmatch(r'[0-9a-f]{8}', args.plan_hash)):
        print(json.dumps({'action': 'blocked', 'reason': '--apply requires the eight-character --hash from the reviewed plan'}))
        return 2
    if not args.apply and args.plan_hash:
        print(json.dumps({'action': 'blocked', 'reason': '--hash is only used with --apply'}))
        return 2

    path = args.query[1].strip()
    if not Path(path).is_absolute():
        print(json.dumps({'action': 'blocked', 'reason': 'project path must be absolute'}))
        return 2
    name = args.name or path.replace('\\', '/').rstrip('/').split('/')[-1]
    base = (args.dashboard or os.environ.get('ORKEST_DASHBOARD_BASE') or 'http://127.0.0.1:3002').rstrip('/')
    parsed = urllib.parse.urlsplit(base)
    local_http = parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')
    if (parsed.scheme != 'https' and not local_http) or parsed.query or parsed.fragment:
        print(json.dumps({'action': 'blocked', 'reason': 'dashboard must use HTTPS, or HTTP on localhost'}))
        return 2
    try:
        cookie = Path(args.session_cookie_file).read_text(encoding='utf-8').strip()
    except OSError:
        print(json.dumps({'action': 'blocked', 'reason': 'could not read the session cookie file'}))
        return 2
    if cookie.lower().startswith('cookie:'):
        cookie = cookie[7:].strip()
    if not cookie or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in cookie):
        print(json.dumps({'action': 'blocked', 'reason': 'session cookie file must contain one Cookie header value'}))
        return 2

    body = {'action': 'apply' if args.apply else 'plan', 'path': path, 'name': name, 'harness': not args.no_harness}
    if args.apply:
        body['hash'] = args.plan_hash
    url = f'{base}/proxy/orkest/projects/create?{urllib.parse.urlencode({"tenantId": args.tenant})}'
    request = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'), method='POST',
                                     headers={'accept': 'application/json', 'content-type': 'application/json',
                                              'cookie': cookie, 'origin': base})

    class RefuseRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    raw = b''
    try:
        opener = urllib.request.build_opener(RefuseRedirect)
        with opener.open(request, timeout=330) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        status = error.code
    except (urllib.error.URLError, OSError, TimeoutError):
        print(json.dumps({'action': 'blocked', 'reason': 'Dashboard project-create endpoint did not answer'}))
        return 2
    try:
        payload = json.loads(raw or b'null')
    except (TypeError, ValueError):
        payload = None
    if status != 200:
        detail = payload.get('data') if isinstance(payload, dict) and isinstance(payload.get('data'), dict) else payload
        code = detail.get('error') if isinstance(detail, dict) else None
        if code is None and isinstance(payload, dict):
            code = payload.get('statusMessage')
        code = code or f'http_{status}'
        if not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', code):
            code = f'http_{status}'
        print(json.dumps({'action': 'blocked', 'reason': code, 'status': status}))
        return 2
    if not isinstance(payload, dict):
        print(json.dumps({'action': 'blocked', 'reason': 'invalid_dashboard_response', 'status': status}))
        return 2
    print(json.dumps({'action': 'project-create', 'stage': 'apply' if args.apply else 'plan', 'result': payload},
                     ensure_ascii=False))
    return 0


def build_parser():
    """The helper's argument parser (the lane card test checks its calls against it)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inspect', 'start', 'release', 'bootstrap', 'plan', 'verify', 'checkpoint', 'next',
                                          'qa-pass', 'logbook', 'commit-phase', 'commit-run', 'audit', 'promote', 'doctor', 'budget', 'simple', 'recover-lock',
                                          'gate', 'preflight', 'dirty-report', 'report', 'tiers', 'pinscan', 'metrics', 'adopt', 'project',
                                          'family', 'roadmap', 'fold', 'requests', 'status', 'close'])
    parser.add_argument('query', nargs='*')
    parser.add_argument('--repo', default='.')
    parser.add_argument('--summary', action='store_true', help='short inspect/start output (default is the full document)')
    parser.add_argument('--json', action='store_true', help='status: print only the progress object (as in progress.json)')
    parser.add_argument('--dry', action='store_true')
    parser.add_argument('--no-commit', action='store_true')
    parser.add_argument('--no-promote', action='store_true')
    parser.add_argument('--stop-at', choices=['bootstrap', 'plan', 'tdd', 'commit-box', 'verify',
                        'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote'])
    parser.add_argument('--lane', choices=['interactive', 'unattended'], default='interactive')
    parser.add_argument('--own-branch')
    parser.add_argument('--goal', help='start/bootstrap, unattended lane: the committed goal file the tracker comes from '
                        '(scripted use; a run started from a ticket takes its description: ORKEST_TICKET, '
                        'ORKEST_TICKET_FILE)')
    parser.add_argument('--session')
    parser.add_argument('--name')
    parser.add_argument('--tenant', help='project create: Orkest tenant id')
    parser.add_argument('--dashboard', help='project create: Dashboard base URL (default: ORKEST_DASHBOARD_BASE or localhost:3002)')
    parser.add_argument('--session-cookie-file', help='project create: file containing the signed-in Dashboard Cookie header value')
    parser.add_argument('--apply', action='store_true', help='project create: apply a previously reviewed plan')
    parser.add_argument('--hash', dest='plan_hash', help='project create: eight-character plan hash shown by the plan step')
    parser.add_argument('--no-harness', action='store_true', help='project create: skip installing the Orkest harness')
    parser.add_argument('--input-file')
    parser.add_argument('--phase')
    parser.add_argument('--all', action='store_true', help='adopt: every ticked box without evidence')
    parser.add_argument('--evidence', action='append', help='adopt: ancestor git sha or tracked receipt/audit path (repeatable)')
    parser.add_argument('--accepted-by', help='adopt: the operator handle accepting this work')
    parser.add_argument('--reason', help='adopt: one-line reason recorded with the adoption; close: why it closes')
    parser.add_argument('--as', dest='close_as', choices=['agent', 'override'],
                        help='close: `agent` (the run closes its own task when sure) or `override` (a person closes it)')
    parser.add_argument('--by', help='close --as override: the person who closes it')
    parser.add_argument('--green', action='append', help='adopt: accepted fresh green verify receipt id for an unticked box '
                        '(repeatable; from `verify --box ID --expect green`)')
    parser.add_argument('--box')
    parser.add_argument('--existing-commit')
    parser.add_argument('--paths', nargs='+')
    parser.add_argument('--projects', nargs='+', default=['.'])
    parser.add_argument('--batched', nargs='*', default=[])
    parser.add_argument('--project', default='.')
    parser.add_argument('--expect', choices=['red', 'green'], default='green')
    parser.add_argument('--command-json')
    parser.add_argument('--timeout', type=int, default=None,
                        help='verify: seconds (default 600; 100 in the unattended lane, where longer checks go through gate run)')
    parser.add_argument('--reason-pattern', help='verify --expect red: the failure output must match this regex')
    parser.add_argument('--gate-json', help='tiers: the ordered tiers and projects file')
    parser.add_argument('--jobs', type=int, default=1, help='tiers: projects run in parallel inside a tier')
    parser.add_argument('--only-failed', action='store_true', help='tiers: rerun only what failed last time')
    parser.add_argument('--reuse', action='store_true', help='tiers: carry forward projects whose watched paths are unchanged')
    parser.add_argument('--change-kind', choices=['route', 'file', 'tool', 'migration', 'enum', 'dependency',
                                                  'response-shape', 'rename'], help='pinscan: what the box changes')
    parser.add_argument('--symbols', help='pinscan: comma-separated identifiers the box adds or removes')
    parser.add_argument('--list-guards', action='store_true', help='pinscan: enumerate guard-class tests')
    parser.add_argument('--gate', help='verify: ingest this finished gate verdict instead of running a command')
    parser.add_argument('--skip-budget', type=int, default=None,
                        help='verify/gate: skipped tests allowed (default 0, or the phase requires block)')
    parser.add_argument('--strict', action='store_true', help='gate: passed>0 and skips within budget')
    parser.add_argument('--live', action='store_true', help='gate list: only running or unacknowledged')
    parser.add_argument('--closing-reports', help='family: closing reports, an object keyed by session or a list')
    parser.add_argument('--roadmap-path', help='roadmap: the project doc (default docs/PROJECT.md, else an existing '
                        'docs/ROADMAP.md)')
    parser.add_argument('--create', action='store_true', help='roadmap: create the file when it is missing')
    parser.add_argument('--parent-session', help='start/bootstrap: the session that started this one (family tree)')
    parser.add_argument('--root', help='family: report only this session and its descendants')
    parser.add_argument('--close-plan', action='store_true', help='family: the archive order (nothing is archived)')
    parser.add_argument('--approved', nargs='+', help='family --close-plan: only these approved sessions')
    parser.add_argument('--visible', action='append', metavar='[N:]KIND TARGET',
                        help='plan: the check a person would see for phase N (screen, screenshot or transcript); repeatable')
    parser.add_argument('--proof-only', action='store_true',
                        help='checkpoint: tick every open box of the phase already proven on the committed source, in '
                        'one commit of the tracker')
    parser.add_argument('--replace', action='store_true', help='gate run: cancel a live run of the same name')
    parser.add_argument('--fresh', action='store_true', help='gate run: run the command in a temporary clone of HEAD '
                        'outside the checkout (git clone, never a worktree), then remove it; verify --phase N: run the '
                        'whole suite once in such a clone, with the setup and the builds, as the phase\'s proof and its gate')
    parser.add_argument('--rerun', action='store_true', help='verify, gate run: run the command even when the same check already passed on this content')
    parser.add_argument('--whole', action='store_true', help='verify, gate run: check a box with a slow command that names no test')
    parser.add_argument('--no-queue', action='store_true', help='gate run: start at once instead of waiting for a machine-wide gate slot')
    parser.add_argument('--deadline-s', type=int, default=None)
    parser.add_argument('--idle-s', type=int, default=None)
    parser.add_argument('--max-s', type=float, default=None, help='gate wait: longest block in seconds (default 240; 100 in an unattended run)')
    parser.add_argument('--max-wait', type=float, default=None,
                        help='gate run: foreground wait before returning running (default 240; 100 in an unattended run)')
    parser.add_argument('--title')
    parser.add_argument('--type', choices=['feat', 'polish', 'fix', 'refactor', 'docs', 'test'])
    parser.add_argument('--tier', choices=['docs', 'build', 'unit', 'integration', 'e2e'])
    parser.add_argument('--tier-name', help='tiers: run up to and including this tier (default: all tiers without "when")')
    parser.add_argument('--fix', action='store_true')
    parser.add_argument('--confirm-inactive', action='store_true')
    parser.add_argument('--template')
    parser.add_argument('--subagents', choices=['on', 'off'],
                        help='start, plan, next: `off` when you have no tool to start a subagent; the run then has one worker')
    parser.add_argument('--staffing', choices=['auto', 'solo', 'team'],
                        help='start: who does the work (D-91); same as a last word after a ticket: start MM-215 solo')
    parser.add_argument('--harness', choices=['claude-code', 'codex', 'grok'])
    parser.add_argument('--session-report')
    parser.add_argument('--native-doctor-report')
    parser.add_argument('--grace-hours', type=float, help='doctor git: how long a finished lane is left alone (default 24)')
    parser.add_argument('--sibling', action='append', help='doctor git: another repository to include')
    parser.add_argument('--skip-link', action='append', metavar='FILE',
                        help='doctor --fix: leave every link proposal in FILE alone (repeatable)')
    parser.add_argument('--accept-link', action='append', metavar='FILE=DESTINATION',
                        help='doctor --fix: also apply the reported (not automatic) proposal for FILE (repeatable)')
    parser.add_argument('--trunk', help='doctor git: the integration branch lanes are measured against')
    parser.add_argument('--verify', action='store_true', help='doctor git: also prove each worktree clean (slow on large trees)')
    parser.add_argument('--restore', metavar='BRANCH', help='doctor git: recreate a branch --fix removed, from the removal log')
    return parser


def main(argv=None):
    # Tracker text is UTF-8 (arrows, accents); a redirected Windows stdout defaults to CP1252 and cannot print it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    gate_command = []
    if 'gate' in argv and '--' in argv and argv.index('gate') < argv.index('--'):  # after -- is the gated command
        split = argv.index('--')
        argv, gate_command = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv)
    args.gate_command = gate_command
    if args.command in ('start', 'inspect'):
        # `/ork MM-215 solo`: a staffing word right after one ticket or tracker id, never the end of a description.
        words = ' '.join(args.query).split()
        if len(words) == 2 and re.fullmatch(r'[A-Za-z][A-Za-z0-9]*-\d+', words[0]) and words[1].lower() in ('auto', 'solo', 'team'):
            args.query, args.staffing = words[:1], words[1].lower()
    if args.command == 'project':
        return project_create_command(args)
    started_clock = time.time()
    if not args.dry:
        try:  # every call by the lock's owner shows it is alive, read-only ones included
            touch_lock(migration.repository(args.repo), session_id(vars(args)))
        except Exception:
            pass
    if args.parent_session:
        os.environ['ORKEST_PARENT_SESSION'] = args.parent_session
    if args.session_report and args.command not in ('doctor', 'family'):
        parser.error('--session-report is a doctor and family option')
    if (args.fix or args.template or args.native_doctor_report) and args.command != 'doctor':
        parser.error('--fix, --template and diagnostic report options are doctor options')
    if (args.closing_reports or args.root or args.close_plan or args.approved) and args.command != 'family':
        parser.error('--closing-reports, --root, --close-plan and --approved are family options')
    git_scope = args.command == 'doctor' and args.query == ['git']
    if args.command == 'doctor' and args.query and not git_scope:
        parser.error('doctor does not accept a feature description (only the scope: doctor git)')
    if (args.grace_hours is not None or args.sibling or args.trunk or args.verify) and not git_scope:
        parser.error('--grace-hours, --sibling, --trunk and --verify are doctor git options')
    if args.restore and not git_scope:
        parser.error('--restore is a doctor git option')
    if args.restore and args.fix:
        parser.error('--restore and --fix are separate runs: restore first, then --fix when it is wanted')
    if args.fresh and not (args.command == 'verify' or (args.command == 'gate' and args.query[:1] == ['run'])):
        parser.error('--fresh is an option of gate run and of verify --phase')
    if args.json and args.command != 'status':
        parser.error('--json is a status option')
    if args.summary and args.command not in ('inspect', 'start', 'doctor'):
        parser.error('--summary applies to inspect, start and doctor')
    if (args.skip_link or args.accept_link) and (args.command != 'doctor' or git_scope):
        parser.error('--skip-link and --accept-link are doctor options')
    if (args.title or args.type) and args.command != 'simple':
        parser.error('--title and --type are simple-route options')
    if args.tier and args.command not in ('simple', 'gate'):
        parser.error('--tier applies to simple and gate run (the tier a gate verdict proves)')
    try:
        if git_scope:
            import orkest_forks
            if args.restore:
                result = orkest_forks.restore(migration.repository(args.repo), args.restore)
            else:
                result = orkest_forks.fix(migration.repository(args.repo), vars(args))
                result['table'] = orkest_forks.table(result)
        elif args.command == 'doctor':
            import orkest_doctor
            result = orkest_doctor.run(args.repo, vars(args), sys.modules[__name__])
        elif args.command == 'budget':
            import orkest_budget
            result = orkest_budget.check(migration.repository(args.repo), vars(args), sys.modules[__name__])
        elif args.command == 'family':
            result = family_report(migration.repository(args.repo), vars(args))
        elif args.command == 'roadmap':
            result = roadmap_command(migration.repository(args.repo), vars(args))
        elif args.command == 'fold':
            result = fold_command(migration.repository(args.repo), vars(args))
        elif args.command == 'requests':
            import orkest_board
            result = orkest_board.process(sys.modules[__name__], migration.repository(args.repo), vars(args))
        elif args.command == 'release':
            result = release(args.repo, vars(args))
        elif args.command == 'recover-lock':
            result = recover_locks(args.repo, vars(args))
        elif args.command == 'gate':
            import orkest_gate
            result = orkest_gate.command(migration.repository(args.repo), vars(args), sys.modules[__name__])
        elif args.command == 'preflight':
            result = prerequisites(args.repo, vars(args))
        elif args.command == 'tiers':
            import orkest_tiers
            sub = args.query[0] if args.query else 'run'
            if not args.gate_json:
                raise ValueError('tiers needs --gate-json <file>')
            repo = migration.repository(args.repo)
            plan = orkest_tiers.load_plan(migration.checked_path(repo, args.gate_json))
            if sub == 'plan':
                result = dict(action='tiers-plan', tiers=[dict(name=t['name'], projects=t['projects'], budget_s=t.get('budget_s'),
                                                                 when=t.get('when')) for t in plan['tiers']],
                              selected=[t['name'] for t in orkest_tiers.select_tiers(plan, args.tier_name)])
            elif sub == 'run':
                return orkest_tiers.run(repo, plan, dict(tier=args.tier_name, jobs=args.jobs, only_failed=args.only_failed,
                                                        reuse=args.reuse), sys.modules[__name__])
            else:
                raise ValueError('tiers subcommands: plan, run')
        elif args.command == 'pinscan':
            import orkest_pinscan
            repo = migration.repository(args.repo)
            if args.list_guards:
                result = dict(action='pinscan-guards', **orkest_pinscan.list_guards(repo))
            else:
                if not args.change_kind:
                    raise ValueError('pinscan needs --change-kind')
                result = dict(action='pinscan', **orkest_pinscan.scan(
                    repo, args.change_kind, paths=args.paths, symbols=[s for s in (args.symbols or '').split(',') if s],
                    summary=args.summary))
        elif args.command == 'metrics':
            import orkest_prep
            result = dict(action='metrics', **orkest_prep.summarize_metrics(metadata(migration.repository(args.repo)), args.harness))
        elif args.command == 'status':
            result = status_command(args.repo, ' '.join(args.query), vars(args))
        elif args.command == 'dirty-report':
            result = dirty_command(args.repo)
        elif args.command == 'report':
            result = report_command(args.repo)
        elif args.command == 'bootstrap':
            with commit_lock(migration.repository(args.repo), session_id(vars(args))):
                result = bootstrap(args.repo, vars(args))
        elif args.command == 'simple':
            result = simple(args.repo, vars(args))
        elif args.command == 'close':
            result = close_command(args.repo, ' '.join(args.query), vars(args))
        elif args.command == 'adopt':
            result = adopt(args.repo, vars(args))
        elif args.command == 'logbook' and args.query and args.query[0] == 'tail':
            import orkest_logbook
            result = orkest_logbook.tail_command(args.repo, vars(args), sys.modules[__name__])
        elif args.command == 'logbook' and args.query and args.query[0] == 'rotate':
            import orkest_logbook
            result = orkest_logbook.rotate_command(args.repo, vars(args), sys.modules[__name__])
        elif args.command in ('plan', 'verify', 'checkpoint', 'next', 'qa-pass', 'logbook', 'commit-phase', 'commit-run', 'audit',
                              'promote'):
            result = run_step(args.repo, vars(args))
        else:
            operation = start if args.command == 'start' else inspect
            result = operation(args.repo, ' '.join(args.query), vars(args))
        if not (args.command == 'logbook' and args.query):
            publish_after(args.repo, args.command, vars(args), result)
        write_progress(args.repo, vars(args), result)
        result = guide(args.repo, args.command, result, lane(vars(args)) == 'unattended')
        if args.command in ('plan', 'next') and result.get('action') == 'tdd':
            result = dict(result, red_step=RED_STEP)
        result = attach_gates(args.repo, args.command, result)
        if args.summary and args.command in ('inspect', 'start'):
            result = summary(result)
        elif args.summary and args.command == 'doctor' and not git_scope:
            import orkest_doctor
            result = orkest_doctor.summarize(result)
        record_metric(args, started_clock, 0, result)
        print(json.dumps(result, ensure_ascii=False))
        if args.command == 'pinscan' and result.get('stale'):
            return 2
        return 2 if args.command == 'preflight' and not result.get('ok') else 0
    except (ValueError, OSError) as error:
        # A failed call gives back only a lock it created itself (start, simple). A failed step keeps the run's
        # lock: releasing it let another session's start take the run in the middle (GHO-207, 2026-11-26).
        if CREATED_LOCKS and not args.dry and args.command in ('start', 'simple', 'bootstrap'):
            try:
                release(args.repo, vars(args), sticky=False)
            except (ValueError, OSError):
                pass  # A failed preflight never releases somebody else's writer lock.
        record_metric(args, started_clock, 2, None)
        print(json.dumps(dict(action='blocked', reason=str(error))))
        return 2


PUBLISH_COMMANDS = ('start', 'bootstrap', 'plan', 'next', 'checkpoint', 'qa-pass', 'logbook', 'commit-phase', 'commit-run',
                    'audit', 'promote', 'release', 'adopt', 'close')


def board_dir(repo, create=True):
    """Where board events, requests and holds live: the common Git directory (shared by every worktree), or the
    origin's when this checkout is a clone of a repository on this machine, so a board reads one place (v0.1-468).
    Readers pass create=False: reading the board never creates run metadata."""
    url = git(repo, 'config', '--get', 'remote.origin.url', optional=True)
    common = None
    if url and '://' not in url and Path(url).is_dir():
        common = git(Path(url), 'rev-parse', '--path-format=absolute', '--git-common-dir', optional=True)
    if not common:
        common = str((repo / git(repo, 'rev-parse', '--git-common-dir')).resolve())
    folder = Path(common).resolve() / 'orkest'
    if folder.is_symlink():
        raise ValueError('Symlink board metadata is not supported')
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def holds(repo):
    """{tracker id or path: {actor, reason, request_id}}: trackers a person moved to blocked on the board."""
    try:
        return read_json(board_dir(repo, create=False) / 'holds.json', {}) or {}
    except (ValueError, OSError):
        return {}


def set_hold(repo, ident, hold):
    path = board_dir(repo) / 'holds.json'
    current = read_json(path, {}) or {}
    if hold:
        current[ident] = hold
    else:
        current.pop(ident, None)
    save_json(path, current)


def move_tracker(repo, tracker, destination, session, verb, request):
    """Park or unpark a tracker for a board request: git move, rebase links, one scoped commit, publish."""
    source = tracker['path']
    if migration.checked_path(repo, destination).exists():
        raise ValueError(destination + ' already exists')
    mapping = {source: destination}
    writes = {}
    for name in git(repo, 'ls-files').splitlines():
        if name.endswith('.md') and name != source:
            text = migration.read_text(migration.checked_path(repo, name))
            rewritten = migration.rewrite_links(text, name, name, mapping)
            if rewritten != text:
                writes[name] = rewritten
    moved_text = migration.rewrite_links(migration.read_text(repo / source), source, destination, mapping)
    dirty = git(repo, 'status', '--porcelain', '--', *sorted(set(writes) | {source}))
    if dirty:
        raise ValueError('The move would mix existing edits: ' + dirty)
    before = {name: (repo / name).read_bytes() for name in writes}
    original = (repo / source).read_bytes()
    (repo / destination).parent.mkdir(parents=True, exist_ok=True)
    git(repo, 'mv', '--', source, destination)
    try:
        migration.atomic_write(migration.checked_path(repo, destination), moved_text.encode('utf-8'))
        for name, text in writes.items():
            migration.atomic_write(migration.checked_path(repo, name), text.encode('utf-8'))
        ident = tracker.get('id') or tracker_stem(source)
        scoped_commit(repo, {}, 'docs(orkest): %s %s (board request %s by %s)' % (
            verb, ident, request.get('request_id'), request.get('actor') or 'unknown'),
            sorted(set(writes) | {source, destination}), session, ticket=tracker.get('id') or '')
    except (ValueError, OSError):
        git(repo, 'mv', '--', destination, source)
        migration.atomic_write(repo / source, original)
        for name, content in before.items():
            migration.atomic_write(repo / name, content)
        raise
    moved = next((t for t in discover_all(repo) if t['path'] == destination), None)
    if moved is None:
        moved = dict(tracker, path=destination, lifecycle='parked' if verb == 'park' else 'live')
    column, stage = tracker_board(repo, moved)
    publish_tracker_state(repo, moved, column, 'board-' + verb, session, stage)
    return moved


BOARD_COLUMNS = ('backlog', 'queued', 'running', 'blocked', 'done', 'cancelled')  # board_schema 2 (v0.1-468)


def tracker_board(repo, tracker, state=None):
    """(column, stage): the board column a tracker's own state puts its ticket in, and the finer stage shown as a badge.

    Columns are stable ids; boards localize the labels. backlog: planned/ or parked/ (agents never take it). queued:
    ready, or paused with boxes done and no run (anyone may resume it). running: a run holds its lock. blocked: waiting
    on a person (a stopped run, only human boxes open, or every box checked and awaiting promotion). done: promoted.
    cancelled: in a cancelled/ folder (boards hide it behind a filter)."""
    parts = Path(tracker['path']).parts
    if 'cancelled' in parts[2:-1]:
        return 'cancelled', 'cancelled'
    if tracker.get('lifecycle') in ('planned', 'parked'):
        return 'backlog', tracker['lifecycle']
    if tracker.get('lifecycle') == 'done':
        return 'done', 'promoted'
    if state is None:
        try:
            state = read_json(state_path(repo, run_key(tracker)), {}) or {}
        except (ValueError, OSError):
            state = {}
    if state.get('promotion_commit'):
        return 'done', 'promoted'
    closed = tracker_closed(repo, tracker)
    if closed in ('agent', 'override'):
        return 'done', 'done_' + closed  # D-87: its own kind of Done, never a promotion
    if (tracker.get('id') or tracker['path']) in holds(repo):
        return 'blocked', 'person_hold'  # a person moved it to blocked on the board; agents do not start it
    boxes = tracker.get('boxes') or []
    open_boxes = [box for box in boxes if not box.get('checked')]
    held = target_holder(repo, tracker['path'])
    if (state.get('budget_stop') or state.get('blocked')) and not held:
        return 'blocked', 'budget_stop' if state.get('budget_stop') else 'stopped'  # nobody resumed it yet
    if boxes and not open_boxes:
        return 'blocked', 'awaiting_promotion'
    if open_boxes and all(box.get('human') for box in open_boxes):
        return 'blocked', 'human_boxes'
    if held:
        return 'running', 'agent_run'
    if len(open_boxes) < len(boxes):
        return 'queued', 'paused'
    return 'queued', 'ready'


def tracker_column(repo, tracker, state=None):
    """The board column id alone (see tracker_board)."""
    return tracker_board(repo, tracker, state)[0]


def publish_tracker_state(repo, tracker, column, step, session, stage=None, receipt=None, extra=None):
    """Append a `tracker-state` event to `<git-dir>/orkest/publish.ndjson` when the tracker's column or stage changed,
    and deliver it on the run's own channel (H-9, GDE-26: orkest_publish, the board's `tracker.state`).

    `board_schema` 2 (v0.1-468) uses the five columns of tracker_board plus `stage`; schema-1 events (v0.1-467) carried
    the seven D-68 columns and no stage. A state the run's channel did not take is delivered again on the next step.

    A board publisher reads these events and moves the bound ticket; the harness never calls a board itself."""
    import orkest_publish
    ident = tracker.get('id') or tracker['path']
    seen_file = board_dir(repo) / 'publish-state.json'
    seen = read_json(seen_file, {}) or {}
    last = seen.get(ident) or {}
    if (dict(column=last.get('column'), stage=last.get('stage'), path=last.get('path')) ==
            dict(column=column, stage=stage, path=tracker['path']) and last.get('delivered') is not False):
        return None
    try:
        ticket = front_matter(migration.read_text(migration.checked_path(repo, tracker['path']))).get('ticket')
    except (OSError, ValueError):
        ticket = None
    if column == 'done' and stage in ('promoted', 'done_agent') and not receipt:
        receipt = git(repo, 'log', '-1', '--format=%H', '--', tracker['path'], optional=True) or None
    if column == 'done' and stage in ('done_agent', 'done_override'):
        try:
            fields = front_matter(migration.read_text(migration.checked_path(repo, tracker['path'])))
        except (OSError, ValueError):
            fields = {}
        extra = dict(extra or {}, by=fields.get('closed-by'), at=fields.get('closed-at'),
                     reason=fields.get('closed-reason'))
    event = dict(ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), event='tracker-state', id=tracker.get('id'),
                 path=tracker['path'], title=tracker.get('title'), column=column, stage=stage, board_schema=2,
                 step=step, session=session, head=git(repo, 'rev-parse', 'HEAD', optional=True))
    if ticket:
        event['ticket'] = ticket
    if receipt:
        event['receipt'] = receipt
    if last.get('column') != column or last.get('stage') != stage or last.get('path') != tracker['path']:
        with (board_dir(repo) / 'publish.ndjson').open('ab') as handle:
            handle.write((json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
    delivery = orkest_publish.deliver(repo, orkest_publish.payload(tracker, column, stage, ticket, receipt, extra))
    seen[ident] = dict(column=column, stage=stage, path=tracker['path'])
    if delivery:
        seen[ident]['delivered'] = delivery['delivered']
        event['delivery'] = delivery
    save_json(seen_file, seen)
    return event


def publish_after(repo, command, options, result):
    """After a state-changing step, publish the column of the tracker it touched (best effort, never fails a step)."""
    if command not in PUBLISH_COMMANDS or options.get('dry') or result.get('action') == 'blocked':
        return None
    try:
        repo = migration.repository(repo)
        session = session_id(options) or result.get('session')
        trackers = discover(repo)
        if command == 'close' and result.get('tracker'):
            tracker = next((t for t in trackers if t['path'] == result['tracker']), None)
            state = None
            if tracker and result.get('action') == 'ask':
                # D-87: an unsure agent's request for a manual check, with its work commits, for the review card.
                # Recorded like any state, so the next step republishes the tracker's real one.
                event = publish_tracker_state(repo, tracker, 'blocked', command, session, 'manual_check',
                                              extra=dict(reason=result['reason'], commits=result['commits']))
                if event:
                    result['board'] = dict(column='blocked', stage='manual_check', published=True)
                    if event.get('delivery'):
                        result['board'].update(delivered=event['delivery']['delivered'],
                                               channel=event['delivery']['channel'])
                return event
        elif command == 'adopt':
            query = ' '.join(options.get('query') or []).strip().casefold()
            tracker = next((t for t in trackers if query in ((t['id'] or '').casefold(), t['path'].casefold(),
                                                              tracker_key(t['path']))), None)
            state = None
        else:
            active = read_session_json(repo, 'active', session)
            if not active.get('key'):
                return None
            state = read_json(state_path(repo, active['key']), {}) or {}
            tracker = next((t for t in trackers if t['path'] == state.get('target')), None)
            if tracker is None and state.get('promotion_commit') and state.get('target'):
                # Promoted: the tracker moved to done/ in the promotion commit.
                tracker = dict(id=active['key'] if re.fullmatch(r'[A-Z]+-\d+', active['key']) else None,
                               path='docs/orkest/done/' + Path(state['target']).name, lifecycle='done',
                               title=Path(state['target']).stem, boxes=[])
        if not tracker:
            return None
        column, stage = tracker_board(repo, tracker, state)
        event = publish_tracker_state(repo, tracker, column, command, session, stage)
        if event:
            result['board'] = dict(column=event['column'], stage=event['stage'], published=True)
            if event.get('delivery'):
                result['board'].update(delivered=event['delivery']['delivered'], channel=event['delivery']['channel'])
                if event['delivery'].get('error'):
                    result['board']['delivery_error'] = event['delivery']['error']
        return event
    except (ValueError, OSError, KeyError, subprocess.SubprocessError, ImportError):
        return None


def dump_stacks(target):
    """Append every Python thread's stack to `target` (a path, or None for stderr)."""
    import traceback
    lines = ['orkest stack dump at %s, pid %d' % (datetime.datetime.now(datetime.timezone.utc).isoformat(), os.getpid())]
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    for ident, frame in sys._current_frames().items():
        lines.append('Thread %s %s (most recent call last):' % (ident, names.get(ident, '?')))
        lines.extend(line.rstrip('\n') for line in traceback.format_stack(frame))
    text = '\n'.join(lines) + '\n'
    if target:
        with open(target, 'a', encoding='utf-8') as handle:
            handle.write(text)
    else:
        sys.stderr.write(text)
        sys.stderr.flush()


def arm_stack_dump():
    """Opt-in hang diagnosis: with ORKEST_STACK_DUMP_S=N, every thread's stack is written after N seconds (and
    every N seconds after) to ORKEST_STACK_DUMP_FILE, else stderr. A test fixture reads it when it stops a hung call.

    A daemon thread formats the stacks under the GIL; faulthandler's watchdog reads other threads' frames without it
    and crashed the helper (0xC0000005) while the lock refresher ran."""
    try:
        seconds = float(os.environ.get('ORKEST_STACK_DUMP_S') or 0)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    target = os.environ.get('ORKEST_STACK_DUMP_FILE')
    stop = threading.Event()

    def watch():
        while not stop.wait(seconds):
            try:
                dump_stacks(target)
            except Exception:
                pass

    threading.Thread(target=watch, name='orkest-stack-dump', daemon=True).start()
    return stop


if __name__ == '__main__':
    _DUMP = arm_stack_dump()
    raise SystemExit(main())

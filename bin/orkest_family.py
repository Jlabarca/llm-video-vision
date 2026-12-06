"""Session families: the one reader of the agent-written session snapshot, the parent/child tree, closure verdicts
and the close plan (v0.1-468).

The snapshot is the agent's own session-list export, written to a file and passed with `--session-report`:
`{schema: 1, source: 'ccd-list-sessions', sessions: [...]}` with optional `scannedAt` and `complete` (false when
the list was truncated). A row needs `sessionId`; every other field is optional: `cwd`, `branch`, `isArchived`,
`isRunning`, `lastActivityAt`, `self`, `startedBy`, `name`, `title`, `pinned`, `parentSessionId`, `cliSessionId`.
A missing field reads as unknown (None), never as false: `isRunning` absent is not "stopped", and a missing
session list or a truncated export never makes a session finished.

Verdicts (first match wins), from a child's closing report checked against Git, run locks and gates:
  KEEP           running, pinned, holds a live gate, or a descendant is not resolved
  ASK            no report, unknown facts, or Git contradicts the report
  FINISH         its own paths uncommitted, docs not updated, or a writer lock still held
  HANDOFF        open work and no handoff
  DONE-NOT-LIVE  committed, with a declared pending release, deploy, restart or push
  ARCHIVE        all of the above ruled out and every descendant resolved

Standard library only. Nothing here archives, messages or deletes: the skill does that with two approvals.
"""
import json
import subprocess
from pathlib import Path

SNAPSHOT_LIMIT = 4 * 1024 * 1024
REPORT_LIMIT = 1024 * 1024
VERDICTS = ('KEEP', 'ASK', 'FINISH', 'HANDOFF', 'DONE-NOT-LIVE', 'ARCHIVE')
PENDING = ('release', 'deploy', 'restart', 'push')
OPTIONAL = dict(cwd='cwd', branch='branch', isArchived='archived', isRunning='running', lastActivityAt='last',
                self='self', startedBy='started_by', name='name', title='title', pinned='pinned',
                parentSessionId='parent', cliSessionId='cli_session')


def norm(path):
    return str(path).replace('\\', '/').rstrip('/').lower()


def ids(value):
    """Every spelling of one session: the app id, the same id without `local_`, and the CLI id when known."""
    if isinstance(value, dict):
        found = set()
        for key in ('session', 'cli_session'):
            found |= ids(value.get(key))
        return found
    if not isinstance(value, str) or not value:
        return set()
    return {value, value[len('local_'):]} if value.startswith('local_') else {value}


def read_snapshot(path):
    """{rows, complete, scanned_at} from the export at `path`; None when no path is given.

    Raises ValueError for a file that is not a schema-1 session list. Rows keep unknown fields as None."""
    if not path:
        return None
    path = Path(path)
    if path.stat().st_size > SNAPSHOT_LIMIT:
        raise ValueError('Session snapshot is too large')
    data = json.loads(path.read_bytes().decode('utf-8-sig'))
    if (not isinstance(data, dict) or data.get('schema') != 1 or data.get('source') != 'ccd-list-sessions'
            or not isinstance(data.get('sessions'), list)):
        raise ValueError('Session snapshot needs schema 1, source ccd-list-sessions and a sessions list')
    rows, seen, duplicates = [], set(), []
    for raw in data['sessions']:
        if not isinstance(raw, dict) or not isinstance(raw.get('sessionId'), str) or not raw['sessionId']:
            continue
        if raw['sessionId'] in seen:
            duplicates.append(raw['sessionId'])  # the first row wins; the duplicate is reported
            continue
        seen.add(raw['sessionId'])
        row = dict(session=raw['sessionId'])
        for source, key in OPTIONAL.items():
            value = raw.get(source)
            if key in ('archived', 'running', 'self', 'pinned'):
                row[key] = value if isinstance(value, bool) else None
            elif key == 'cwd':
                row[key] = norm(value) if isinstance(value, str) and value else None
            else:
                row[key] = value if isinstance(value, (str, int, float)) and value != '' else None
        rows.append(row)
    return dict(rows=rows, complete=data.get('complete') is not False, scanned_at=data.get('scannedAt'),
                duplicates=duplicates)


def tree(rows):
    """Parent/child structure: {roots, children, depth, problems}. A missing parent makes a root (noted); a cycle is
    broken at the row that closes it (noted)."""
    by_id = {}
    for row in rows:
        for key in ids(row):
            by_id.setdefault(key, row)
    children, roots, problems = {}, [], []
    for row in rows:
        parent = by_id.get(row.get('parent')) if row.get('parent') else None
        if row.get('parent') and parent is None:
            problems.append(dict(session=row['session'], problem='missing-parent', parent=row['parent']))
        if parent is None or parent is row:
            roots.append(row['session'])
            continue
        # Walk up; a walk that returns to this row is a cycle.
        seen, cursor = {row['session']}, parent
        cycle = False
        while cursor is not None:
            if cursor['session'] in seen:
                cycle = True
                break
            seen.add(cursor['session'])
            cursor = by_id.get(cursor.get('parent')) if cursor.get('parent') else None
        if cycle:
            problems.append(dict(session=row['session'], problem='cycle', parent=row['parent']))
            roots.append(row['session'])
            continue
        children.setdefault(parent['session'], []).append(row['session'])
    depth = {}

    def walk(session, level):
        depth[session] = level
        for child in children.get(session, []):
            if child not in depth:
                walk(child, level + 1)
    for root in roots:
        walk(root, 0)
    for parent, kids in children.items():
        owner = by_id.get(parent)
        live = [k for k in kids if by_id[k].get('running') is True]
        if owner is not None and owner.get('archived') is True and live:
            problems.append(dict(session=parent, problem='archived-parent-live-child', children=live))
    return dict(roots=roots, children=children, depth=depth, problems=problems)


def descendants(structure, session):
    found, stack = [], list(structure['children'].get(session, []))
    while stack:
        current = stack.pop()
        if current in found:
            continue
        found.append(current)
        stack.extend(structure['children'].get(current, []))
    return found


def state_of(row, snapshot_complete=True):
    if row.get('running') is True:
        return 'running'
    if row.get('archived') is True:
        return 'archived'
    if row.get('running') is False and snapshot_complete:
        return 'idle'  # idle is not finished: background work may still be live
    return 'unknown'


def run_git(repo, *args):
    try:
        result = subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.decode('utf-8', errors='replace').strip() if result.returncode == 0 else None


def read_reports(path):
    """Closing reports: a JSON object `{session-id: report}` or a list of reports each naming `session`."""
    if not path:
        return {}
    path = Path(path)
    if path.stat().st_size > REPORT_LIMIT:
        raise ValueError('Closing reports are too large')
    data = json.loads(path.read_bytes().decode('utf-8-sig'))
    if isinstance(data, list):
        data = {item.get('session'): item for item in data if isinstance(item, dict) and item.get('session')}
    if not isinstance(data, dict):
        raise ValueError('Closing reports need an object keyed by session or a list of reports')
    reports = {}
    for key, report in data.items():
        if isinstance(report, dict):
            for spelling in ids(key):
                reports[spelling] = report
    return reports


def check_report(report, repo_default=None):
    """(contradictions, unpushed) for a closing report, from Git. A claimed commit that does not exist, or a path
    claimed committed that is still dirty, contradicts it."""
    repo = report.get('repository') or repo_default
    if not repo or not Path(repo).is_dir():
        return ['repository %s not found' % repo], []
    contradictions, unpushed = [], []
    for commit in report.get('commits') or []:
        if run_git(repo, 'cat-file', '-e', str(commit) + '^{commit}') is None:
            contradictions.append('commit %s does not exist' % commit)
        elif run_git(repo, 'branch', '-r', '--contains', str(commit)) == '':
            unpushed.append(str(commit))
    status = run_git(repo, 'status', '--porcelain', '--untracked-files=all')
    if status is None:
        contradictions.append('git status failed in %s' % repo)
    else:
        dirty = {line[3:].strip().strip('"') for line in status.splitlines() if len(line) > 3}
        claimed = set(report.get('uncommitted') or [])
        for path in sorted((set(report.get('committed_paths') or [])) & dirty):
            contradictions.append('%s is claimed committed but is dirty' % path)
        report['_dirty_own'] = sorted(claimed & dirty) if claimed else []
    return contradictions, unpushed


def verdict_of(row, report, held_lock, live_gate, snapshot_complete, repo_default=None):
    """(verdict, reasons, unpushed) for one session; precedence is the table in the module docstring."""
    state = state_of(row, snapshot_complete)
    if state == 'running':
        return 'KEEP', ['running'], []
    if row.get('pinned') is True:
        return 'KEEP', ['pinned'], []
    if live_gate:
        return 'KEEP', ['holds live gate ' + live_gate], []
    if report is None:
        return 'ASK', ['no closing report'], []
    if state == 'unknown':
        return 'ASK', ['session state unknown (missing or truncated session list)'], []
    contradictions, unpushed = check_report(report, repo_default)
    if contradictions:
        return 'ASK', contradictions, unpushed
    reasons = []
    if report.get('uncommitted'):
        reasons.append('own paths uncommitted: ' + ', '.join(report['uncommitted'][:5]))
    if report.get('docs_updated') is False:
        reasons.append('docs not updated')
    if held_lock:
        reasons.append('writer lock still held: ' + held_lock)
    if reasons:
        return 'FINISH', reasons, unpushed
    open_boxes = report.get('open_boxes') or []
    handoff = report.get('handoff')
    if open_boxes and not (handoff and Path(handoff).is_file()):
        return 'HANDOFF', ['open work and no handoff: ' + ', '.join(map(str, open_boxes[:5]))], unpushed
    pending = [item for item in (report.get('pending') or []) if item in PENDING]
    if pending:
        return 'DONE-NOT-LIVE', ['pending ' + ', '.join(pending)], unpushed
    return 'ARCHIVE', [], unpushed


def family(snapshot, reports=None, locks=None, gates=None, repo_default=None, root=None):
    """The family report: tree rows with state, verdict and reasons, plus one `needs_you` queue.

    `locks` maps a session spelling to the tracker it holds a run lock for; `gates` maps a session spelling to a live
    gate id. `root` limits the report to one session and its descendants."""
    if snapshot is None:
        return dict(action='family', status='unknown', reason='No session snapshot: every session reads as unknown, '
                    'never finished', rows=[], needs_you=[])
    rows = snapshot['rows']
    structure = tree(rows)
    by_session = {row['session']: row for row in rows}
    scope = [row['session'] for row in rows]
    if root:
        start = next((row['session'] for row in rows if root in ids(row)), None)
        if start is None:
            raise ValueError('Session %s is not in the snapshot' % root)
        scope = [start] + descendants(structure, start)
    reports, locks, gates = reports or {}, locks or {}, gates or {}
    verdicts = {}
    # Deepest first, so a parent sees its descendants' verdicts.
    for session in sorted(scope, key=lambda s: -structure['depth'].get(s, 0)):
        row = by_session[session]
        spellings = ids(row)
        report = next((reports[s] for s in spellings if s in reports), None)
        held = next((locks[s] for s in spellings if s in locks), None)
        gate = next((gates[s] for s in spellings if s in gates), None)
        verdict, reasons, unpushed = verdict_of(row, report, held, gate, snapshot['complete'], repo_default)
        unresolved = [d for d in descendants(structure, session) if verdicts.get(d, ('ASK',))[0] != 'ARCHIVE'
                      and by_session.get(d, {}).get('archived') is not True]
        if verdict == 'ARCHIVE' and unresolved:
            verdict, reasons = 'KEEP', ['descendant not resolved: ' + ', '.join(unresolved[:5])]
        verdicts[session] = (verdict, reasons, unpushed)
    out, needs_you = [], []
    for session in scope:
        row = by_session[session]
        verdict, reasons, unpushed = verdicts[session]
        entry = dict(session=session, cli_session=row.get('cli_session'), parent=row.get('parent'),
                     depth=structure['depth'].get(session, 0), state=state_of(row, snapshot['complete']),
                     title=row.get('title') or row.get('name'), cwd=row.get('cwd'), branch=row.get('branch'),
                     lock=next((locks[s] for s in ids(row) if s in locks), None), verdict=verdict, reasons=reasons)
        if unpushed:
            entry['unpushed'] = unpushed  # reported; blocks only when the report lists the push as pending
        out.append(entry)
        if verdict in ('ASK', 'FINISH', 'HANDOFF', 'DONE-NOT-LIVE'):
            needs_you.append(dict(session=session, title=entry['title'], verdict=verdict, reasons=reasons))
    return dict(action='family', status='complete' if snapshot['complete'] else 'truncated',
                scanned_at=snapshot.get('scanned_at'), rows=out, needs_you=needs_you,
                problems=structure['problems'] + [dict(session=s, problem='duplicate-id')
                                                  for s in snapshot.get('duplicates', [])])


def close_plan(report, approved=None):
    """The archive order for ARCHIVE sessions: deepest children first. A parent is eligible only when every
    descendant is already archived or is itself in the plan (archiving a parent cascades to its children); a
    descendant to keep blocks its parent. `approved` (session ids) narrows the plan to what a person approved."""
    rows = {row['session']: row for row in report['rows']}
    children = {}
    for row in report['rows']:
        if row.get('parent') in rows:
            children.setdefault(row['parent'], []).append(row['session'])

    def below(session):
        found, stack = [], list(children.get(session, []))
        while stack:
            current = stack.pop()
            found.append(current)
            stack.extend(children.get(current, []))
        return found
    wanted = {s for s, row in rows.items() if row['verdict'] == 'ARCHIVE' and row['state'] != 'archived'}
    if approved is not None:
        wanted &= {s for item in approved for s in ids(item)} | set(approved)
    plan, blocked = [], []
    for session in sorted(wanted, key=lambda s: (-rows[s]['depth'], s)):
        blockers = [d for d in below(session) if d not in wanted and rows[d]['state'] != 'archived']
        if blockers:
            blocked.append(dict(session=session, blocked_by=blockers,
                                reason='a descendant to keep blocks its parent; only its starter can detach it'))
        else:
            plan.append(dict(session=session, title=rows[session]['title'], depth=rows[session]['depth']))
    blocked_ids = {item['session'] for item in blocked}
    # A parent of a blocked child is blocked too (it would cascade into the kept child).
    kept = []
    for item in plan:
        held = sorted(set(below(item['session'])) & blocked_ids)
        if held:
            blocked.append(dict(session=item['session'], blocked_by=held,
                                reason='a blocked descendant blocks its parent'))
        else:
            kept.append(item)
    plan = kept
    return dict(action='close-plan', archive=plan, blocked=blocked,
                note='Nothing is archived here. List these exactly to the person, get a second yes, and re-read the '
                     'session list before each archive.')

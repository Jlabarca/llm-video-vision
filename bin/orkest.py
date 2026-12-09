"""Deterministic helpers for the single /orkest agent workflow."""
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
import subprocess
import sys
import threading
import time
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I drops the script directory

from orkest_core import (BRANCH_FILE, ID, KEY_FILE, WRITE_CAPABILITY, allocate_id, branch_allowed, detect_layout,
                         id_number, next_action, parse_branch_policy, parse_tracker, phase_section, read_key, resolve_target, tracker_filename, tracker_key,
                         tracker_layout, tracker_stem, tracker_suffix, upsert_section, drop_section_line,
                         merge_repeated_sections)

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
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else default


def read_doc(path, default):
    """A living document's exact text (bytes decoded, so CRLF stays CRLF), or `default` when absent."""
    return path.read_bytes().decode('utf-8') if path.is_file() else default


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


def branch_policy(repo):
    path = migration.checked_path(repo, BRANCH_FILE)
    return parse_branch_policy(path.read_text(encoding='utf-8') if path.is_file() else None)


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
            trackers.append(parse_tracker(path.read_text(encoding='utf-8'), name))
    return trackers


def discover_all(repo):
    """Every tracker the board shows: live ones plus done/, planned/ and parked/ (discover reads live ones only)."""
    trackers = discover(repo)
    for folder in ('done', 'planned', 'parked'):
        for path in sorted(repo.glob('docs/orkest/%s/*.md' % folder)):
            name = path.relative_to(repo).as_posix()
            if tracker_layout(name) and migration.checked_path(repo, name).is_file():
                trackers.append(parse_tracker(path.read_text(encoding='utf-8'), name))
    return trackers


def layout(repo):
    paths = git(repo, 'ls-files', '--cached', '--others', '--exclude-standard', '-z').split('\0')
    marker = migration.checked_path(repo, 'docs/orkest/.layout')
    version = None
    if marker.exists():
        raw = marker.read_text(encoding='utf-8').strip()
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
        if not tracker:
            raise ValueError('Rule 24: unattended runs require their explicit existing target')
        if branch == DETACHED:
            # The AFK worker and the runner sandbox use `git worktree add --detach`: that worktree is the run's own.
            if options.get('own_branch') or not linked_worktree(repo):
                raise ValueError('Rule 24: a detached HEAD is a run\'s own only in a linked worktree with no '
                                 '--own-branch; otherwise check out the run\'s own branch')
        elif branch != options.get('own_branch') or branch == integration_branch(repo):
            raise ValueError('Rule 24: unattended run must remain on its own branch')
        if any(box['human'] and not box['checked'] for box in tracker['boxes']):
            raise ValueError('Rule 24: unchecked human box blocks the whole tracker')
        text = (repo / tracker['path']).read_text(encoding='utf-8')
        if re.search(r'(?im)^>\s*agent-blocked\b', text):
            raise ValueError('Rule 24: repo-scope agent-blocked tracker')
    elif branch == DETACHED:
        raise ValueError('Wrong branch: HEAD is detached; check out the live integration branch %s' %
                         integration_branch(repo))
    elif not branch_allowed(branch, integration_branch(repo), branch_policy(repo)):
        raise ValueError('Wrong branch: use the live integration branch %s, or declare this branch in %s' % (
            integration_branch(repo), BRANCH_FILE))
    if tracker:
        text = (repo / tracker['path']).read_text(encoding='utf-8')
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
        return dict(re.findall(r'(?m)^([a-z_]+):\s*([^\n]*)$', path.read_text(encoding='utf-8')))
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
    path = options.get('roadmap_path') or orkest_roadmap.DEFAULT_PATH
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
        out['commit'] = scoped_commit(repo, options, 'docs(orkest): refresh the roadmap from the trackers', [path],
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
            info = migration.lock_info(path, path.read_text(encoding='utf-8'))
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
        current = dict(re.findall(r'(?m)^([a-z_]+):\s*([^\n]*)$', path.read_text(encoding='utf-8')))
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
    return read_key(path.read_text(encoding='utf-8')) if path.exists() else None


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


def inspect(repo, query='', options=None):
    options = options or {}
    repo = migration.repository(repo)
    trackers = discover(repo)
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


def start(repo, query='', options=None):
    options = options or {}
    repo = migration.repository(repo)
    result = inspect(repo, query, options)
    if options.get('dry'):
        result.update(action='stopped', reason='Dry run; no writes, locks or migration')
        return result
    resolution = result['resolution']
    if resolution['action'] == 'ask':
        return dict(result, action='ask', reason=resolution['reason'])
    target = resolution['target']
    hold = holds(repo).get((target.get('id') or target['path'])) if target else None
    if hold:
        # A person moved it to blocked on the board (v0.1-468): no run starts until a person moves it back.
        return dict(result, action='stopped', reason='On hold by %s on the board: %s. Move it out of Blocked to '
                    'release it' % (hold.get('actor') or 'a person', hold.get('reason') or 'no reason given'))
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
        result = inspect(repo, resolved_query, options)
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
                result = inspect(repo, query, options)
                target = result['resolution']['target']
                pending = False
            except (ValueError, OSError, RuntimeError) as error:
                # Fall through to the original deferral; nothing was changed. Say why, so the stop is fixable.
                result = dict(result, aside_error=str(error))
        if result['layout']['needs_migration'] and (result['dirty'] or options.get('no_commit') or
                                                    not result['consumer_readiness']['ready']):
            if not target or target['id'] is not None:
                reason = ('Pending migration only permits existing legacy work. The migration needs a clean '
                          'tree: commit or move aside local changes, or run `python bin/orkest-migrate.py '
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
            result = inspect(repo, resolved_query, options)
            target = result['resolution']['target']
            relabel_lock(repo, session, target['path'] if target else '<bootstrap>')
        except Exception:
            release(repo, dict(options, session=session))
            raise
    saved_options = {key: options.get(key) for key in
                     ('no_commit', 'no_promote', 'stop_at', 'own_branch')}
    saved_options.update(lane=lane(options), person_invoked=lane(options) == 'interactive', default_run=True)
    state = dict(schema=1, session=session, target=target['path'] if target else None,
                 query=query, branch=result['branch'], base=git(repo, 'rev-parse', 'HEAD'),
                 options=saved_options, facts={'compatibility_verified': result['compatibility_verified']},
                 migration_pending=pending, baseline_status=status_raw(repo),
                 staged_diff_hash=hashlib.sha256(git(repo, 'diff', '--cached').encode('utf-8')).hexdigest(),
                 unstaged_diff_hash=hashlib.sha256(git(repo, 'diff').encode('utf-8')).hexdigest())
    if budget.get('snapshot'):
        state['budget_snapshot'] = budget['snapshot']
    saved_options['harness'] = options.get('harness') or ('codex' if os.environ.get('CODEX_SESSION_ID') else None)
    if target:
        key = run_key(target)
        previous = read_json(state_path(repo, key), {})
        if (previous.get('target') == target['path'] and previous.get('branch') == state['branch'] and
                (state['branch'] != DETACHED or descends_from(repo, previous.get('base', state['base'])))):
            state['phases'] = previous.get('phases', {})
            state['base'] = previous.get('base', state['base'])
        state['facts'].update(previous.get('facts', {}))
        state['facts']['compatibility_verified'] = result['compatibility_verified']
        save_json(state_path(repo, key), state)
        save_session_json(repo, 'active', session, dict(target=target['path'], key=key))
    else:
        save_session_json(repo, 'pending', session, state)
    initial = 'plan' if target else 'bootstrap'
    if options.get('stop_at') == initial:
        release(repo, dict(options, session=session))
        return dict(result, action='stopped', session=session, reason='Explicit stop before ' + initial)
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
    if lane(options) == 'unattended' or saved.get('lane') == 'unattended':
        raise ValueError('Rule 24: unattended bootstrap is forbidden')
    preflight(repo, None, saved)
    if git(repo, 'rev-parse', 'HEAD') != pending.get('base'):
        raise ValueError('Repository advanced since bootstrap preflight; restart discovery')
    name = options.get('name') or ''
    if not re.fullmatch(r'[A-Z][A-Z0-9_]*(?:-[A-Z0-9_]+)*', name):
        raise ValueError('Name must be an uppercase description token')
    if not options.get('input_file'):
        raise ValueError('A repository-grounded draft is required')
    draft = draft_path(repo, options['input_file']).read_text(encoding='utf-8')
    sections = ('AI Continuation Prompt', 'Open Questions', 'Architecture', 'Current State',
                'Known Bugs', 'What Needs Testing', 'Implementation Status', 'Checklist',
                'Key Files Reference', 'Architecture Notes')
    if any('## ' + section not in draft.splitlines() for section in sections):
        raise ValueError('Draft is missing a required protocol section')
    if re.search(r'<TBD>|___|Replace with|YYYY-MM-DD|^- \[[xX]\]', draft, re.M):
        raise ValueError('Draft contains placeholders or unearned checked boxes')
    if re.search(r'(?m)^\s*\*\*Resolution:\*\*\s*$', draft):
        raise ValueError('Draft has unresolved Open Questions')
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
        body = migration.checked_path(repo, relative).read_text(encoding='utf-8')
        # Lifecycle directories do not change the identity contract.
        parsed = parse_tracker(body, 'docs/orkest/' + path.name)
        # Allocation needs only a valid identity; box/phase shape drift in older trackers is doctor's finding.
        if parsed['id'] is None:
            raise ValueError('Invalid existing tracker: ' + relative)
        identities.append(parsed['id'])
        if tracker_key(path.name) == name.casefold():
            raise ValueError('Description collides with an existing or archived tracker')
    counter_path = migration.checked_path(repo, 'docs/orkest/.next-id')
    raw = counter_path.read_text(encoding='utf-8').strip() if counter_path.exists() else '1'
    if not raw.isdigit():
        raise ValueError('Invalid next-id counter')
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
    parsed = parse_tracker(body, target)
    if parsed['errors'] or not parsed['boxes'] or not 1 <= len(parsed['phases']) <= 6:
        raise ValueError('Invalid draft phases/boxes: ' + '; '.join(parsed['errors']))
    if any(not box['id'].startswith(identity + '.') for box in parsed['boxes']):
        raise ValueError('New tracker boxes must use ORK-PENDING identity')
    preview = bool(saved.get('no_commit'))
    link = '[' + identity + ': ' + name + '](orkest/' + tracker_filename(name) + ')'
    writes = {}
    for filename, heading in [('docs/CONTEXT.md', 'Active implementation'),
                              ('docs/TODO.md', 'Implementation queue'),
                              ('docs/README.md', 'Implementation trackers')]:
        path = migration.checked_path(repo, filename)
        old = read_doc(path, '# ' + Path(filename).stem + '\n')
        # One line per tracker inside one section per heading; never a new heading per bootstrap.
        writes[filename] = upsert_section(old, heading, '[' + identity + ':',
                                          '- ' + link + ' — plan-only' + (' preview' if preview else '') + '.')
    log = 'docs/orkest/LOGBOOK.md'
    old_log = migration.checked_path(repo, log)
    prefix = read_doc(old_log, '# Logbook\n')
    writes[log] = prefix.rstrip() + ('\n\n## ' + date + ' — ' + identity + ': ' + name + '\n\n'
        '### Accomplished\n\n- Created a grounded plan-only tracker.\n\n'
        '### Decisions\n\n- Allocate identity locally; implementation evidence remains unclaimed.\n\n'
        '### Blockers\n\n- See tracker questions and dependencies; implementation is still unverified.\n\n'
        '### Next\n\n- Execute the first runnable phase under the Orkest workflow.\n')
    writes[log] = follow_newlines(prefix, writes[log])
    writes.update(rotated_logbook(repo, log, writes[log]))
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
    save_json(state_path(repo, identity), pending)
    save_session_json(repo, 'active', session, dict(target=target, key=identity))
    relabel_lock(repo, session, target)
    drop_session_json(repo, 'pending', session)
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


def uncovered_targets(record, argv):
    """Targets of the latest accepted phase-boundary proof that `argv` does not run. A module covers the classes
    and tests inside it. A proof that names no test target (a doctor run, a build) is covered only by a gate whose
    command holds every non-option argument of the proof after its interpreter; otherwise the whole proof is."""
    proof = next((r for r in reversed(record.get('tests') or []) if r.get('accepted') and r.get('expected') == 'green'
                  and not r.get('box')), None)
    if not proof:
        return []
    wanted = test_targets(proof.get('command'))
    if not wanted:
        rest = [arg for arg in (proof.get('command') or [])[1:] if not str(arg).startswith('-')]
        return [] if all(arg in (argv or []) for arg in rest) else [' '.join(map(str, proof.get('command') or []))]
    ran = test_targets(argv)
    return [target for target in wanted if not any(target == name or target.startswith(name + '.') for name in ran)]


# Every tracker writes these, so another session's open edit to one is routine, not an ownership question.
SHARED_DOCS = ('docs/CONTEXT.md', 'docs/TODO.md', 'docs/README.md', 'docs/CAPABILITIES.md',
               'docs/orkest/LOGBOOK.md', 'docs/LOGBOOK.md')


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


def rotated_logbook(repo, log, text):
    """An oversized logbook rotates inside the same harness commit: {path: text}, or {} under the limits."""
    import orkest_logbook
    return orkest_logbook.rotate_writes(repo, log, text)


COMMIT_LOCK_DEPTH = [0]
COMMIT_LOCK_STALE_S = 600


class commit_lock:
    """The checkout's short commit mutex (`<git-dir>/orkest/commit.lock`), re-entrant within one process.

    Parallel runs in one checkout share one index and the shared docs (CONTEXT, TODO, LOGBOOK): each harness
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
        deadline = time.monotonic() + wait
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                with self.path.open('x', encoding='utf-8', newline='\n') as handle:
                    handle.write('session: ' + self.session + '\npid: ' + str(os.getpid()) + '\nstarted: ' +
                                 datetime.datetime.now(datetime.timezone.utc).isoformat() + '\n')
                break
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
            self.path.unlink(missing_ok=True)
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


def promotion_roadmap(repo, promoted):
    """The refreshed roadmap for a promotion, or None: only an existing, clean roadmap with balanced markers."""
    import orkest_roadmap
    path = orkest_roadmap.DEFAULT_PATH
    if not (repo / path).is_file() or git(repo, 'status', '--porcelain', '--', path):
        return None
    result = orkest_roadmap.refresh(repo, discover_all(repo), roadmap_columns(repo, promoted), path)
    return result if result['changed'] else None


def run_step(repo, options):
    repo = migration.repository(repo)
    active = read_session_json(repo, 'active', session_id(options))
    if not active.get('key'):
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
    if options['command'] in ('next', 'plan', 'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote'):
        import orkest_budget
        budget = orkest_budget.check(repo, dict(options, harness=saved.get('harness')), sys.modules[__name__], state)
        if budget.get('snapshot'):
            state['budget_decision'] = {key: value for key, value in budget.items() if key != 'snapshot'}
            state['budget_decision']['observed_at'] = budget['snapshot']['observed_at']
            save_json(state_file, state)
        if budget['action'] == 'stop':
            state['budget_stop'] = dict(reason=budget['reason'], at=datetime.datetime.now(datetime.timezone.utc).isoformat())
            save_json(state_file, state)
            release(repo, options)
            return dict(action='stopped', reason=budget['reason'], budget=budget)
    if options['command'] == 'next':
        facts = dict(lock_owned=True, branch_ok=True, worktree_ok=True, layout=layout(repo),
                     compatibility_verified=compatibility_verified(repo), source_counts={}, plans={},
                     commits={}, verification={}, phase_heads={}, verify_tiers={}, test_changes={})
        for number in tracker['phases']:
            record = state.get('phases', {}).get(number)
            if adopted_phase(tracker, number):
                continue
            if not record:
                return dict(action='plan', phase=number, reason='Establish exact phase scope and existing commit evidence', budget=budget)
            facts['source_counts'][number] = len([p for p in record['paths'] if not p.startswith('docs/') and not p.endswith(('.md', '.txt'))])
            facts['verify_tiers'][number] = record['tier']
            facts['test_changes'][number] = any('test' in p.lower() for p in record['paths'])
            facts['phase_heads'][number] = record['source_head']
            if valid_commit(repo, record.get('plan_commit')):
                facts['plans'][number] = record['plan_commit']
            for box_id, commit in record['commits'].items():
                if valid_commit(repo, commit) and box_id in git(repo, 'show', '-s', '--format=%s', commit):
                    facts['commits'][box_id] = commit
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
        if (all(state.get('phases', {}).get(n, {}).get('bookkeeping') for n in tracker['phases'] if not adopted_phase(tracker, n)) and
                saved.get('lane') == 'interactive' and not any(saved.get(k) for k in ('no_commit', 'no_promote', 'stop_at'))):
            try:
                gates = final_gates(repo, state, tracker)
            except ValueError as error:
                return with_budget(dict(action='blocked', reason=str(error)))
            facts.update(reference_exists=True, bugs_clear=True, all_gates_green=True)
            audit = state.get('final_audit', {})
            if audit.get('head') == gates['head'] and audit.get('fingerprint') == source_fingerprint(repo, gates['owned']):
                facts['final_audit'] = audit['head']
        result = next_action(tracker, facts, saved)
        if result['action'] == 'qa-pass':
            record = state['phases'][result['phase']]
            if record.get('pending_qa'):
                result['action'] = 'commit-phase' if record.get('pending_logbook') else 'logbook'
        if saved.get('stop_at') == result['action']:
            result = dict(action='stopped', reason='Explicit stop before ' + result['action'])
        if result['action'] in ('stopped', 'done', 'ask'):
            release(repo, options)
        result['budget'] = budget
        return with_budget(result)
    phase = options.get('phase')
    if phase not in tracker['phases']:
        raise ValueError('Name an existing tracker phase')
    action = {'checkpoint': 'commit-box'}.get(options['command'], options['command'])
    if saved.get('stop_at') == action:
        release(repo, options)
        return with_budget(dict(action='stopped', reason='Explicit step limit; no step writes'))
    phases = state.setdefault('phases', {})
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
        old = (repo / tracker['path']).read_text(encoding='utf-8')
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
        text = old.rstrip() + '\n\n## Plan — ' + phase + '\n\n' + draft + '\n\nExact owned files: ' + ', '.join('`' + p + '`' for p in paths) + '.\n'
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
        return with_budget(dict(action='tdd', committed=bool(commit), commit=commit, preview=bool(saved.get('no_commit'))))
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
        requires = orkest_prep.parse_requires(phase_section((repo / tracker['path']).read_text(encoding='utf-8'), phase) or '')
        skip_budget = options.get('skip_budget')
        if skip_budget is None:
            skip_budget = orkest_prep.declared_skip_budget(requires)
        started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        began = time.time()
        gate_id, gate_note = options.get('gate'), None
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
            elif fingerprint != current:
                gate_note = 'gate ran on different source than the current tree; rerun it'
            elif options['expect'] != 'red' and not verdict['qualifying']:
                gate_note = 'gate verdict is not qualifying: ' + ', '.join(verdict['reasons'] or [verdict['outcome']])
            elif verdict.get('phases') and uncovered_targets(record, command):
                gate_note = 'covering gate leaves out %s, which proved phase %s at its boundary' % (
                    ', '.join(uncovered_targets(record, command)), phase)
        else:
            orkest_prep.refuse_unless_ready(repo, requires)
            command = json.loads(options.get('command_json') or 'null')
            if not isinstance(command, list) or not command or any(not isinstance(a, str) or not a for a in command):
                raise ValueError('Verification requires a nonempty JSON argument vector')
            if options['timeout'] < 1 or options['timeout'] > 3600:
                raise ValueError('Verification timeout must be 1..3600 seconds')
            try:
                with LockRefresher(repo, session_id(options)):
                    result = subprocess.run(direct_argv(command), cwd=str(repo), capture_output=True, text=True,
                        encoding='utf-8', errors='replace', timeout=options['timeout'], shell=False)
                output, code = result.stdout + result.stderr, result.returncode
            except subprocess.TimeoutExpired as error:
                output, code = str(error), 124
        counts = test_counts(output)
        red = options['expect'] == 'red'
        behavioral = record['tier'] in ('unit', 'integration', 'e2e') or any('test' in p.lower() for p in record['paths'])
        why = []
        if red:
            if not (code != 0 and counts['failed'] > 0 and counts['errors'] == 0 and
                    any(marker in output for marker in RED_MARKERS)):
                why.append('red needs a failing assertion, not an error or a crash (its output must hold one of: ' +
                           ', '.join(RED_MARKERS) + ')')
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
        if source_fingerprint(repo, record['paths']) != current:
            why.append('phase source changed during verification')
        accepted = not why
        receipt = dict(id=str(uuid.uuid4()), phase=phase, box=options.get('box'), project=project,
            command=command, expected=options['expect'], exit_code=code, accepted=accepted,
            fingerprint=current, commit=git(repo, 'rev-parse', 'HEAD'), skip_budget=skip_budget,
            started_at=started_at, duration_s=round(time.time() - began, 1), **counts)
        if gate_id:
            receipt['gate_id'] = verdict['id']
        if why:
            receipt['reject_reason'] = '; '.join(why)
        receipt['output_sha256'] = hashlib.sha256(output.encode('utf-8')).hexdigest()
        save_json(metadata(repo) / 'receipts' / (receipt['id'] + '.json'), dict(receipt, output=output))
        record['tests'].append(receipt)
        save_json(state_file, state)
        return with_budget(dict(action='tdd' if red else 'commit-box', **receipt))
    box = next((b for b in tracker['boxes'] if b['id'] == options.get('box') and b['phase'] == phase), None)
    if not box:
        raise ValueError('Checkpoint requires an existing box in this phase')
    if box['checked']:
        if not box['done']:
            raise ValueError('Checked box is missing evidence; never infer its completion')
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
        save_json(state_file, state)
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
    proof_only = bool(options.get('proof_only'))
    if record['tier'] in ('unit', 'integration', 'e2e') and not proof_only:
        red = [r for r in record['tests'] if r['accepted'] and r['expected'] == 'red' and r['box'] == box['id']]
        if not red or not any(r['command'] == g['command'] and r['project'] == g['project'] and
                              record['tests'].index(r) < record['tests'].index(g) for r in red for g in green):
            raise ValueError('Behavior checkpoint needs an executed assertion red before green')
    paths = sorted(set(options.get('paths') or []))
    dirty = set(git(repo, 'diff', '--name-only').splitlines()) | set(git(repo, 'diff', '--cached', '--name-only').splitlines())
    dirty |= set(git(repo, 'ls-files', '--others', '--exclude-standard').splitlines())
    if proof_only:
        # ROM-322 case 4: a box proven on the current source (an on-screen e2e, a probe) changes no file. Its
        # commit holds the tracker tick and names the receipt; open phase edits must be checkpointed first.
        if paths:
            raise ValueError('A proof-only checkpoint names no paths')
        if dirty.intersection(record['paths']):
            raise ValueError('A proof-only checkpoint needs the phase source committed first: ' +
                             ', '.join(sorted(dirty.intersection(record['paths']))))
    elif not paths or not set(paths).issubset(record['paths']):
        raise ValueError('Checkpoint paths must be exact files from the phase ownership inventory')
    if not proof_only and (dirty.intersection(record['paths']) - set(paths)):
        raise ValueError('Verified phase source changes are missing from this checkpoint scope')
    if saved.get('no_commit'):
        release(repo, options)
        return with_budget(dict(action='stopped', committed=False, preview=True, reason='No-commit cannot earn a checked checkpoint'))
    path = repo / tracker['path']
    old = path.read_text(encoding='utf-8')
    if hashlib.sha256(old.encode('utf-8')).hexdigest() != record['tracker_sha256']:
        raise ValueError('Tracker changed outside this checkpoint; review ownership before committing')
    proof = '; '.join(' '.join(r['command']) + ': ' + str(r['passed']) + '/' + str(r['total']) +
                      ' passed, skipped=' + str(r['skipped']) + ', output sha256=' + r['output_sha256'] for r in green)
    text, count = re.subn(r'(?m)^- \[ \] (' + re.escape(box['id']) + r'\b[^\n]*)',
        lambda match: '- [x] ' + match.group(1) + ' — evidence: ' + proof, old)
    if count != 1:
        raise ValueError('Box identity is not an unambiguous unchecked line')
    text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + datetime.date.today().isoformat(), text)
    migration.atomic_write(path, text.encode('utf-8'))
    try:
        commit = scoped_commit(repo, saved, ('docs' if record['tier'] == 'docs' or proof_only else 'feat') + '(orkest): ' +
                               box['id'] + (' proof-only' if proof_only else '') + ' verified checkpoint\n\n' + proof,
                               paths + [tracker['path']], state['session'])
    except (ValueError, OSError):
        migration.atomic_write(path, old.encode('utf-8'))
        raise
    record['commits'][box['id']] = commit
    record['source_head'] = commit
    stamp_tracker(state.get('phases', {}), text)
    save_json(state_file, state)
    return with_budget(dict(action='continue', committed=True, commit=commit, box=box['id']))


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

    Exact pins compare every owned path; a docs-only drift compares the owned source paths only."""
    current = source_fingerprint(repo, record['paths'])
    target = head or record['source_head']
    source = lambda fingerprint: {k: v for k, v in fingerprint.items() if not is_doc_path(k)}
    by_project, exact = {}, set()
    for receipt in record['tests']:
        commit = receipt['commit']
        if commit == target and receipt['fingerprint'] == current:
            by_project[receipt['project']] = receipt
            exact.add(receipt['project'])
        elif (receipt['project'] not in exact and valid_commit(repo, commit) and valid_commit(repo, target) and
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
RED_MARKERS = ('AssertionError', 'FAIL:', 'assert ', 'Assert.', 'expect(')
PYTHON_NAMES = ('python', 'python3', 'py')


def direct_argv(command):
    """The argument vector to launch without a command-shell shim (ROM-322 case 5).

    On Windows `python` is often a `.bat`/`.cmd` shim (pyenv), and cmd splits an argument holding `&`, `|` or `^`.
    When the first word is a Python name that resolves to such a shim, the helper's own interpreter runs instead."""
    if os.name != 'nt' or not command:
        return command
    import shutil
    first = Path(command[0]).name.casefold()
    if first.rsplit('.', 1)[0] not in PYTHON_NAMES:
        return command
    found = shutil.which(command[0])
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


def logbook_path(repo):
    """Legacy logbook stays in use until the layout move commits (Rule 1)."""
    facts = layout(repo)
    if facts['layout'] == 'mixed' and tracked_logbook(repo):
        return 'docs/orkest/LOGBOOK.md'  # the real history is already there; a stray legacy file must not grow
    return 'docs/LOGBOOK.md' if facts['layout'] in ('old', 'mixed') else 'docs/orkest/LOGBOOK.md'


def tracked_logbook(repo):
    return bool(git(repo, 'ls-files', '--', 'docs/orkest/LOGBOOK.md').strip())


def simple(repo, options):
    """Genuinely simple work: no tracker, yet executed verification, exact-path commit and logbook."""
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
    log = logbook_path(repo)
    dirty = set(git(repo, 'diff', '--name-only').splitlines()) | set(git(repo, 'diff', '--cached', '--name-only').splitlines())
    dirty |= set(git(repo, 'ls-files', '--others', '--exclude-standard').splitlines())
    if log in dirty:
        raise ValueError('Existing logbook edits need ownership first: ' + log)
    session = acquire(repo, dict(path='<simple>'), options)
    options['session'] = session
    try:
        with LockRefresher(repo, session):
            result = subprocess.run(direct_argv(command), cwd=str(repo), capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=timeout, shell=False)
        output, code = result.stdout + result.stderr, result.returncode
    except subprocess.TimeoutExpired as error:
        output, code = str(error), 124
    counts = test_counts(output)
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
    date = datetime.date.today().isoformat()
    path = migration.checked_path(repo, log)
    before = path.read_bytes() if path.is_file() else None
    text = (before.decode('utf-8') if before is not None else '# Logbook\n').rstrip() + '\n\n## ' + date + ' — simple: ' + title + '\n'
    sections = dict(draft)
    sections['accomplished'] = list(draft['accomplished']) + ['Verified: ' + proof]
    for key in ('accomplished', 'decisions', 'blockers', 'next'):
        text += '\n### ' + key.capitalize() + '\n\n' + ''.join('- ' + item + '\n' for item in sections[key])
    try:
        migration.atomic_write(path, text.encode('utf-8'))
        commit = scoped_commit(repo, options, kind + '(orkest): simple — ' + title + '\n\n' + proof, paths + [log], session, ticket='')
    except (ValueError, OSError):
        if before is None:
            path.unlink(missing_ok=True)
        else:
            migration.atomic_write(path, before)
        raise
    release(repo, options)
    return dict(action='done', committed=True, commit=commit, receipt=receipt, logbook=log, budget=budget)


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
    log = logbook_path(repo)
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', tracker['path'], log)
    if dirty:
        raise ValueError('Adopt would mix existing edits: ' + dirty)
    path = migration.checked_path(repo, tracker['path'])
    old = path.read_text(encoding='utf-8')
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
    logpath = migration.checked_path(repo, log)
    before = logpath.read_bytes() if logpath.is_file() else None
    entry = ('\n\n## ' + date + ' — Adopt ' + (tracker['id'] or tracker['title']) + ' (' + str(len(ids)) + ' boxes)\n\n'
             '### Accomplished\n\n- Adopted ' + str(len(ids)) + ' boxes that shipped before the helper: ' +
             ', '.join(ids) + ('; ticked on a fresh green: ' + ', '.join(sorted(greens)) if greens else '') + '.\n\n'
             '### Decisions\n\n- ' + who + ' accepted them; evidence ' + evidence + ('; reason: ' + reason if reason else '') +
             '. Adopt never applies to new work.\n\n'
             '### Blockers\n\n- None.\n\n### Next\n\n- Promote only after the remaining boxes are earned and audited.\n')
    created = len(CREATED_LOCKS)
    session = acquire(repo, tracker, options)
    options['session'] = session
    created = len(CREATED_LOCKS) > created  # an adopt inside the caller's own run leaves that run its lock
    try:
        migration.atomic_write(path, text.encode('utf-8'))
        migration.atomic_write(logpath, ((before.decode('utf-8') if before is not None else '# Logbook\n').rstrip() + entry).encode('utf-8'))
        commit = scoped_commit(repo, options, 'docs(orkest): adopt ' + str(len(ids)) + ' boxes in ' +
                               (tracker['id'] or tracker['title']) + '\n\nAccepted by ' + who + '; evidence ' + evidence +
                               '\nBoxes: ' + ', '.join(ids), [tracker['path'], log], session)
    except (ValueError, OSError):
        migration.atomic_write(path, old.encode('utf-8'))
        if before is None:
            logpath.unlink(missing_ok=True)
        else:
            migration.atomic_write(logpath, before)
        if created:
            release(repo, options, sticky=False)
        raise
    if created:
        release(repo, options, sticky=False)
    return dict(action='done', committed=True, commit=commit, adopted=ids, evidence=evidence, logbook=log)


def boundary_step(repo, options, state, state_file, tracker, record):
    command, phase = options['command'], options['phase']
    saved, session = state['options'], state['session']
    if command in ('audit', 'promote'):
        return final_step(repo, options, state, state_file, tracker)
    boxes = [b for b in tracker['boxes'] if b['phase'] == phase]
    if any(not b['done'] or not (b['adopted'] or valid_commit(repo, record['commits'].get(b['id']))) for b in boxes):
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
        report = dict(schema=1, phase=phase, base=record['base'], source_head=record['source_head'],
            audited_head=git(repo, 'rev-parse', 'HEAD'), source_fingerprint=source_fingerprint(repo, record['paths']),
            diff_sha256=hashlib.sha256(helper.stdout.encode('utf-8')).hexdigest(),
            owned_paths=record['paths'], tests=proof, findings=findings,
            working_diff_present=bool(diff['working_diff']), untracked=diff['untracked'])
        if diff['working_diff'] or diff['untracked']:
            raise ValueError('Phase-owned source or tracker edits remain before QA')
        record['pending_qa'] = report
        save_json(state_file, state)
        return dict(action='logbook', findings=findings, committed=False)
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
    state_label = 'Executed, unverified preview' if saved.get('no_commit') else 'Shipped'
    writes = {}
    key = tracker['id'] or Path(tracker['path']).stem
    link = '[' + key + ': ' + (tracker.get('title') or key) + '](' + posixpath.relpath(tracker['path'], 'docs') + ')'
    for name, heading, text in [
            ('docs/CONTEXT.md', 'Active implementation', state_label + ' ' + title + '; source ' + record['source_head'] + ', executed tests and QA recorded.'),
            ('docs/TODO.md', 'Implementation queue', title + ' ' + state_label + '; continue the next runnable phase.')]:
        path = migration.checked_path(repo, name)
        old = read_doc(path, '# ' + Path(name).stem + '\n')
        # The tracker's single line moves forward; the file does not grow per phase.
        writes[name] = upsert_section(old, heading, '[' + key + ':', '- ' + link + ' — ' + text)
    target = tracker['path']
    old = (repo / target).read_text(encoding='utf-8')
    text = re.sub(r'(?m)^(\|\s*[^|\n]+\.' + re.escape(phase) + r'\s*\|)[^|\n]*',
                  lambda match: match.group(1) + ' ' + state_label + ' ', old)
    text = re.sub(r'(?m)^> Updated:.*$', '> Updated: ' + date, text)
    writes[target] = text.rstrip() + '\n\n### Phase ' + phase + ' QA — ' + date + '\n\n' + (
        'Advisory findings: ' + '; '.join(report['findings']) if report['findings'] else 'No mechanical QA findings.') + '\n'
    log = 'docs/LOGBOOK.md' if state.get('migration_pending') and not tracked_logbook(repo) else 'docs/orkest/LOGBOOK.md'
    path = migration.checked_path(repo, log)
    prefix = read_doc(path, '# Logbook\n')
    writes[log] = prefix.rstrip() + '\n\n## ' + date + ' — ' + title + '\n'
    for key in ('accomplished', 'decisions', 'blockers', 'next'):
        writes[log] += '\n### ' + key.capitalize() + '\n\n' + ''.join('- ' + item + '\n' for item in draft[key])
    writes[log] = follow_newlines(prefix, writes[log])
    writes.update(rotated_logbook(repo, log, writes[log]))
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
            'docs(orkest): ' + title + ' QA and phase bookkeeping', list(writes), session)
    except (ValueError, OSError):
        for name, content in before.items():
            if content is None:
                (repo / name).unlink(missing_ok=True)
            else:
                migration.atomic_write(repo / name, content)
        raise
    if commit:
        record.update(qa=commit, logbook=commit, bookkeeping=commit, report_path=report_path)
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
    text = (repo / tracker['path']).read_text(encoding='utf-8')
    tiers = set(re.findall(r'verify:\s*(unit|integration|e2e)\b', text))
    folder = metadata(repo) / 'gates'
    if not tiers or not folder.is_dir():
        return None
    best = None
    for path in folder.glob('*/verdict.json'):
        try:
            verdict = json.loads(path.read_text(encoding='utf-8'))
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
    for phase in tracker['phases']:
        if adopted_phase(tracker, phase):
            continue  # every box accepted by a person; no phase record exists to demand
        earned_phases.append(phase)
        record = state.get('phases', {}).get(phase, {})
        if not record or any(not valid_commit(repo, record.get(key)) for key in ('qa', 'logbook', 'bookkeeping')):
            raise ValueError('Every phase needs committed QA/logbook/bookkeeping')
        for box in (b for b in tracker['boxes'] if b['phase'] == phase and not b['adopted']):
            commit = record['commits'].get(box['id'])
            if not valid_commit(repo, commit) or box['id'] not in git(repo, 'show', '-s', '--format=%s', commit):
                raise ValueError('Missing actual checkpoint commit for ' + box['id'])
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
    owned.update(['docs/CONTEXT.md', 'docs/TODO.md', 'docs/README.md', 'docs/CAPABILITIES.md',
                  'docs/orkest/LOGBOOK.md', reference])
    owned.update(state['phases'][phase].get('report_path') or 'docs/orkest/qa/' + (tracker['id'] or Path(tracker['path']).stem) + '-' + phase + '.json'
                 for phase in earned_phases)
    # The shared docs are committed as they are by the audit and promotion steps themselves.
    dirty = git(repo, 'status', '--porcelain', '--untracked-files=all', '--', *sorted(owned - set(SHARED_DOCS)))
    if dirty:
        raise ValueError('Commit feature-owned implementation/reference/bookkeeping before final audit: ' + dirty)
    adopted = sum(1 for b in tracker['boxes'] if b['adopted'])
    return dict(head=head, owned=sorted(owned), reference=reference, rows=rows, proofs=proofs,
                adopted=adopted, earned=len(tracker['boxes']) - adopted)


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
        draft = draft_path(repo, options.get('input_file') or '').read_text(encoding='utf-8').strip()
        if len(draft) < 80 or '<TBD>' in draft or '___' in draft:
            raise ValueError('Final audit requires a grounded source/reference review, delegated when available')
        state['final_audit'] = dict(head=gates['head'], report=draft,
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
            text = migration.checked_path(repo, name).read_text(encoding='utf-8')
            new_name = mapping.get(name, name)
            rewritten = migration.rewrite_links(text, name, new_name, mapping)
            if rewritten != text or new_name != name:
                writes[new_name] = rewritten
    name = tracker['title'] if tracker['id'] else tracker_stem(source)
    link = '[' + (tracker['id'] or name) + ': ' + name + '](orkest/done/' + Path(source).name + ')'
    for path, heading in [('docs/CONTEXT.md', 'Completed implementation'), ('docs/TODO.md', 'Completed'),
                          ('docs/README.md', 'Completed trackers'), ('docs/CAPABILITIES.md', 'Verified capability')]:
        target = migration.checked_path(repo, path)
        old = writes.get(path, read_doc(target, '# ' + Path(path).stem + '\n'))
        marker = '[' + (tracker['id'] or name) + ':'
        for active in ('Active implementation', 'Implementation queue', 'Implementation trackers'):
            old = drop_section_line(old, active, marker)
        writes[path] = upsert_section(old, heading, marker, '- ' + link + ' — implemented, tested and promoted.')
    log = 'docs/orkest/LOGBOOK.md'
    old = writes.get(log, read_doc(repo / log, '# Logbook\n'))
    writes[log] = old.rstrip() + '\n\n## ' + datetime.date.today().isoformat() + ' — Promote ' + name + '\n\n' + (
        '### Accomplished\n\n- Archived the evidenced tracker after fresh tests and final audit.\n'
        '- Boxes: ' + str(gates['earned']) + ' earned by the helper, ' + str(gates['adopted']) +
        ' adopted (shipped before the helper, accepted by a person).\n\n'
        '### Decisions\n\n- The person-invoked default run authorized this promotion.\n\n'
        '### Blockers\n\n- No remaining promotion gate.\n\n'
        '### Next\n\n- Review the promotion commit and reference when needed.\n')
    writes[log] = follow_newlines(old, writes[log])
    writes.update(rotated_logbook(repo, log, writes[log]))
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
    required = [destination, gates['reference'], 'docs/CONTEXT.md', 'docs/TODO.md',
                'docs/README.md', 'docs/CAPABILITIES.md', log, audit_path]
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


def test_counts(output):
    """Read actual runner summaries; an unrecognized success is never test proof."""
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


CONTINUE = ('plan', 'bootstrap', 'tdd', 'commit-box', 'verify', 'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote')


def guide(repo, command, result):
    """Say the exact next helper call, so an agent cannot mistake `start` for the whole run."""
    action = result.get('action')
    if command not in ('start', 'next') or action not in CONTINUE:
        return result
    base = 'python -X utf8 ' + str(Path(__file__).resolve()) + ' --repo ' + str(migration.repository(repo))
    if action == 'bootstrap':
        call = base + ' bootstrap --input-file <draft.json>'
    elif action == 'plan' and result.get('phase'):
        call = base + ' plan --phase ' + str(result['phase'])
    else:
        call = base + ' next'
    note = ('Run next_command. Edits, plain git commits and ticked boxes outside the plan, checkpoint, verify '
            'and commit-phase steps leave this run with no evidence.')
    return dict(result, next_command=call, note=note)


def record_metric(args, started, code, result):
    """Best-effort NDJSON line for this helper call; never raises and never writes the working tree."""
    if args.command == 'metrics' or args.dry:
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
    owned = {tracker_path, 'docs/orkest/LOGBOOK.md', 'docs/CONTEXT.md', 'docs/TODO.md'} if tracker_path else set()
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
    text = migration.checked_path(repo, path).read_text(encoding='utf-8')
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


def main(argv=None):
    # Tracker text is UTF-8 (arrows, accents); a redirected Windows stdout defaults to CP1252 and cannot print it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inspect', 'start', 'release', 'bootstrap', 'plan', 'verify', 'checkpoint', 'next',
                                          'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote', 'doctor', 'budget', 'simple', 'recover-lock',
                                          'gate', 'preflight', 'dirty-report', 'report', 'tiers', 'pinscan', 'metrics', 'adopt', 'project',
                                          'family', 'roadmap', 'requests'])
    parser.add_argument('query', nargs='*')
    parser.add_argument('--repo', default='.')
    parser.add_argument('--summary', action='store_true', help='short inspect/start output (default is the full document)')
    parser.add_argument('--dry', action='store_true')
    parser.add_argument('--no-commit', action='store_true')
    parser.add_argument('--no-promote', action='store_true')
    parser.add_argument('--stop-at', choices=['bootstrap', 'plan', 'tdd', 'commit-box', 'verify',
                        'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote'])
    parser.add_argument('--lane', choices=['interactive', 'unattended'], default='interactive')
    parser.add_argument('--own-branch')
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
    parser.add_argument('--reason', help='adopt: one-line reason recorded with the adoption')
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
    parser.add_argument('--timeout', type=int, default=600)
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
    parser.add_argument('--roadmap-path', help='roadmap: the roadmap file (default docs/ROADMAP.md)')
    parser.add_argument('--create', action='store_true', help='roadmap: create the file when it is missing')
    parser.add_argument('--parent-session', help='start/bootstrap: the session that started this one (family tree)')
    parser.add_argument('--root', help='family: report only this session and its descendants')
    parser.add_argument('--close-plan', action='store_true', help='family: the archive order (nothing is archived)')
    parser.add_argument('--approved', nargs='+', help='family --close-plan: only these approved sessions')
    parser.add_argument('--proof-only', action='store_true',
                        help='checkpoint: a box proven on the committed source; commits the tracker tick only')
    parser.add_argument('--replace', action='store_true', help='gate run: cancel a live run of the same name')
    parser.add_argument('--no-queue', action='store_true', help='gate run: start at once instead of waiting for a machine-wide gate slot')
    parser.add_argument('--deadline-s', type=int, default=None)
    parser.add_argument('--idle-s', type=int, default=None)
    parser.add_argument('--max-s', type=float, default=None, help='gate wait: longest block in seconds (default 240)')
    parser.add_argument('--max-wait', type=float, default=240, help='gate run: foreground wait before returning running')
    parser.add_argument('--title')
    parser.add_argument('--type', choices=['feat', 'polish', 'fix', 'refactor', 'docs', 'test'])
    parser.add_argument('--tier', choices=['docs', 'build', 'unit', 'integration', 'e2e'])
    parser.add_argument('--tier-name', help='tiers: run up to and including this tier (default: all tiers without "when")')
    parser.add_argument('--fix', action='store_true')
    parser.add_argument('--confirm-inactive', action='store_true')
    parser.add_argument('--template')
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
    argv = list(sys.argv[1:] if argv is None else argv)
    gate_command = []
    if 'gate' in argv and '--' in argv and argv.index('gate') < argv.index('--'):  # after -- is the gated command
        split = argv.index('--')
        argv, gate_command = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv)
    args.gate_command = gate_command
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
        elif args.command == 'dirty-report':
            result = dirty_command(args.repo)
        elif args.command == 'report':
            result = report_command(args.repo)
        elif args.command == 'bootstrap':
            with commit_lock(migration.repository(args.repo), session_id(vars(args))):
                result = bootstrap(args.repo, vars(args))
        elif args.command == 'simple':
            result = simple(args.repo, vars(args))
        elif args.command == 'adopt':
            result = adopt(args.repo, vars(args))
        elif args.command == 'logbook' and args.query and args.query[0] == 'tail':
            import orkest_logbook
            result = orkest_logbook.tail_command(args.repo, vars(args), sys.modules[__name__])
        elif args.command == 'logbook' and args.query and args.query[0] == 'rotate':
            import orkest_logbook
            result = orkest_logbook.rotate_command(args.repo, vars(args), sys.modules[__name__])
        elif args.command in ('plan', 'verify', 'checkpoint', 'next', 'qa-pass', 'logbook', 'commit-phase', 'audit', 'promote'):
            result = run_step(args.repo, vars(args))
        else:
            operation = start if args.command == 'start' else inspect
            result = operation(args.repo, ' '.join(args.query), vars(args))
        if not (args.command == 'logbook' and args.query):
            publish_after(args.repo, args.command, vars(args), result)
        result = guide(args.repo, args.command, result)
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


PUBLISH_COMMANDS = ('start', 'bootstrap', 'plan', 'next', 'checkpoint', 'qa-pass', 'logbook', 'commit-phase', 'audit',
                    'promote', 'release', 'adopt')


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
            text = migration.checked_path(repo, name).read_text(encoding='utf-8')
            rewritten = migration.rewrite_links(text, name, name, mapping)
            if rewritten != text:
                writes[name] = rewritten
    moved_text = migration.rewrite_links((repo / source).read_text(encoding='utf-8'), source, destination, mapping)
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


def publish_tracker_state(repo, tracker, column, step, session, stage=None):
    """Append a `tracker-state` event to `<git-dir>/orkest/publish.ndjson` when the tracker's column or stage changed.

    `board_schema` 2 (v0.1-468) uses the five columns of tracker_board plus `stage`; schema-1 events (v0.1-467) carried
    the seven D-68 columns and no stage.

    A board publisher reads these events and moves the bound ticket; the harness never calls a board itself."""
    ident = tracker.get('id') or tracker['path']
    seen_file = board_dir(repo) / 'publish-state.json'
    seen = read_json(seen_file, {}) or {}
    if seen.get(ident) == dict(column=column, stage=stage, path=tracker['path']):
        return None
    event = dict(ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), event='tracker-state', id=tracker.get('id'),
                 path=tracker['path'], title=tracker.get('title'), column=column, stage=stage, board_schema=2,
                 step=step, session=session, head=git(repo, 'rev-parse', 'HEAD', optional=True))
    with (board_dir(repo) / 'publish.ndjson').open('ab') as handle:
        handle.write((json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
    seen[ident] = dict(column=column, stage=stage, path=tracker['path'])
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
        if command == 'adopt':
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
        return event
    except (ValueError, OSError, KeyError, subprocess.SubprocessError):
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

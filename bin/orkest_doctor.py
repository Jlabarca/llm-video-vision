"""Read-only harness diagnosis and separately authorized safe repairs."""
import json
import datetime
import copy
import importlib.util
import hashlib
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import uuid
from urllib.parse import unquote, urlsplit


def finding(code, path, detail, severity='warn', fix=None):
    return dict(code=code, path=path, detail=detail, severity=severity, fix=fix)


def collapse(findings):
    """Identical findings (same code, path, detail, severity and fix) report once with a count."""
    seen = {}
    for item in findings:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key in seen:
            seen[key]['count'] += 1
        else:
            seen[key] = dict(item, count=1)
    return [{key: value for key, value in item.items() if key != 'count' or value > 1} for item in seen.values()]


def readonly_env():
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', PYTHONDONTWRITEBYTECODE='1')
    count = int(env.get('GIT_CONFIG_COUNT', '0'))
    env['GIT_CONFIG_KEY_' + str(count)] = 'core.fsmonitor'
    env['GIT_CONFIG_VALUE_' + str(count)] = 'false'
    env['GIT_CONFIG_COUNT'] = str(count + 1)
    return env


def git_read(repo, *args):
    env = readonly_env()
    result = subprocess.run(['git', '-C', str(repo), '--no-optional-locks', '-c', 'core.fsmonitor=false',
                             '--literal-pathspecs', *args], capture_output=True, text=True,
                            encoding='utf-8', errors='replace', env=env)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'Git inspection failed')
    return result.stdout.rstrip('\r\n')


def visible_lines(text):
    from orkest_core import fence_step
    fence = None
    for line in text.splitlines(keepends=True):
        delimiter, fence_after = fence_step(line, fence)
        inside = fence is not None or delimiter
        fence = fence_after
        if not inside:
            yield line


def documents(repo, runtime, findings):
    """Validate each directory before enumerating it; never traverse a junction out."""
    result, pending = {}, ['docs']
    # Ignored local files (handoffs, caches) are neither trackers nor layout evidence.
    try:
        ignored = set(git_read(repo, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--', 'docs').split('\0'))
    except ValueError:
        ignored = set()
    while pending:
        name = pending.pop()
        if name in ignored:
            continue
        try:
            path = runtime.migration.checked_path(repo, name)
            if not path.exists():
                continue
            if path.is_dir():
                pending.extend(child.relative_to(repo).as_posix() for child in sorted(path.iterdir(), reverse=True)
                               if child.name not in ('.git', 'node_modules', 'bin', 'obj'))
            elif path.suffix.lower() == '.md':
                result[name] = path.read_text(encoding='utf-8')
        except (ValueError, OSError, UnicodeError):
            findings.append(finding('unsafe-document', name, 'Document path/content cannot be safely inspected', 'error'))
    return result


def tracker_facts(repo, docs, runtime, findings):
    claims, trackers = {}, []
    subjects = None  # One history read for every box, not one full-history grep per box.
    for name, text in docs.items():
        if not runtime.tracker_suffix(name):
            continue
        tracker = runtime.parse_tracker(text, name)
        trackers.append(tracker)
        if tracker['errors']:
            # Finished history (done/planned/parked) drifts in format; only live trackers block work.
            findings.append(finding('tracker-invalid', name, '; '.join(tracker['errors']),
                                    'error' if tracker['lifecycle'] == 'live' else 'info'))
        identities = set()
        try:
            front = runtime.migration.identity(text.lstrip('\ufeff'))
            if front:
                identities.add(front)
        except ValueError:
            pass  # The invalid-tracker finding already retains the disagreement.
        for line in visible_lines(text):
            match = re.match(r'^# (' + runtime.ID + r'):', line)
            if match:
                identities.add(match.group(1))
        for value in identities:
            claims.setdefault(value, set()).add(name)
        if tracker['errors'] and any('outside' in error for error in tracker['errors']):
            findings.append(finding('orphan-tracker', name, 'Tracker is outside supported lifecycle directories'))
        # Done, planned and parked trackers are history; their claims are reported, not errors.
        severity = 'error' if tracker['lifecycle'] == 'live' else 'info'
        for box in tracker['boxes']:
            if box['checked'] and not box['done']:
                findings.append(finding('checked-without-evidence', name, box['id'] + ' is checked without evidence', severity))
            elif box['checked']:
                if subjects is None:
                    subjects = git_read(repo, 'log', '--format=%s').splitlines()
                exact = re.compile(r'(?<![\w.-])' + re.escape(box['id']) + r'(?![\w.-])')
                if not any(box['id'] in line and exact.search(line) for line in subjects):
                    findings.append(finding('evidence-commit-missing', name, box['id'] + ' has no local Git commit reference'))
    # ORK-000082 and ROM-82 are one number: a legacy id and its keyed alias collide too.
    numbers = {}
    for identity, paths in claims.items():
        entry = numbers.setdefault(runtime.id_number(identity), (set(), set()))
        entry[0].add(identity)
        entry[1].update(paths)
    for _, (identities, paths) in sorted(numbers.items()):
        if len(paths) > 1:
            findings.append(finding('id-collision', ', '.join(sorted(paths)), ' / '.join(sorted(identities)) +
                                    ' is claimed by multiple trackers', 'error'))
    return trackers, claims


def layout_facts(repo, docs, claims, runtime, findings):
    marker = runtime.migration.checked_path(repo, 'docs/orkest/.layout')
    version = None
    if marker.exists():
        try:
            raw = marker.read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            raw = ''
        if re.fullmatch(r'[1-9][0-9]*', raw):
            version = int(raw)
        else:
            findings.append(finding('layout-version-invalid', 'docs/orkest/.layout', 'Layout marker is not a positive integer', 'error'))
    layout = runtime.detect_layout(docs, version)
    if not layout['supported']:
        findings.append(finding('layout-version-unsupported', 'docs/orkest/.layout', 'A newer layout requires a compatible release', 'error'))
    if layout['layout'] == 'mixed':
        findings.append(finding('layout-mixed', 'docs', 'Legacy harness documents remain alongside the new layout', 'error'))
        if 'docs/LOGBOOK.md' in docs and 'docs/orkest/LOGBOOK.md' in docs:
            findings.append(finding('logbook-split', 'docs/LOGBOOK.md',
                'Two logbooks: entries in docs/LOGBOOK.md belong in docs/orkest/LOGBOOK.md; the next migration folds them in '
                'without losing a byte (or append them by hand and git rm the legacy file)', 'warn'))
    elif layout['needs_migration']:
        findings.append(finding('layout-migration-pending', 'docs', 'Validated migration is required before layout completion'))
    if version == 1 and 'docs/LOGBOOK.md' in docs:
        # The layout retired docs/LOGBOOK.md; a session that still writes there splits the history. Name who added it.
        try:
            added = git_read(repo, 'log', '--diff-filter=A', '-1', '--format=%h %s', '--', 'docs/LOGBOOK.md')
        except (OSError, ValueError):
            added = ''
        findings.append(finding('logbook-recreated', 'docs/LOGBOOK.md',
            'docs/LOGBOOK.md exists again after the layout moved the logbook to docs/orkest/LOGBOOK.md (' +
            ('added in ' + added if added else 'not committed') + '); new entries belong in docs/orkest/LOGBOOK.md',
            'warn'))
    key = None
    try:
        key = runtime.project_key(repo)
    except (OSError, UnicodeError, ValueError) as error:
        findings.append(finding('key-invalid', runtime.KEY_FILE, str(error), 'error'))
    if key:
        foreign = sorted(i for i in claims if not i.startswith(('ORK-', key + '-')))
        if foreign:
            findings.append(finding('id-key-mismatch', runtime.KEY_FILE, 'Trackers use another project key: ' +
                                    ', '.join(foreign)))
    counter = runtime.migration.checked_path(repo, 'docs/orkest/.next-id')
    if version or any(runtime.tracker_layout(name) == 'new' for name in docs):
        try:
            raw = counter.read_text(encoding='utf-8').strip() if counter.is_file() else ''
        except (OSError, UnicodeError):
            raw = ''
        # Keyed numbers grow without padding; only the legacy six-digit space can run out.
        if not re.fullmatch(r'[1-9][0-9]*', raw) or not key and int(raw) > 1000000:
            findings.append(finding('counter-invalid', 'docs/orkest/.next-id', 'Next-id counter is missing, invalid or exhausted', 'error'))
        elif not key and int(raw) == 1000000:
            findings.append(finding('id-space-exhausted', 'docs/orkest/.next-id', 'Local identity space is exhausted; declare a project key', 'error'))
        elif claims and int(raw) <= max(runtime.id_number(identity) for identity in claims):
            findings.append(finding('counter-drift', 'docs/orkest/.next-id', 'Counter does not advance beyond known identity claims'))
    return layout


def link_facts(repo, docs, runtime, findings):
    # Committed files only: an untracked scratch copy with the same basename must never become a fix.
    known = {}
    for name in git_read(repo, 'ls-files', '--cached', '-z').split('\0'):
        if name:
            known.setdefault(posixpath.basename(name), []).append(name)
    for name, text in docs.items():
        base = 'docs' if name.startswith(('docs/impl/planned/', 'docs/impl/parked/')) else posixpath.dirname(name)
        for line in visible_lines(text):
            mask = re.sub(r'(`+).*?\1', lambda match: ' ' * len(match.group()), line)
            links = re.findall(r'\]\((<[^>]+>|[^\s)]+)', mask)
            links += re.findall(r'^\[[^]\n]+\]:\s*(<[^>]+>|\S+)', mask)
            for value in links:
                try:
                    parsed = urlsplit(value.strip('<>'))
                except ValueError:
                    findings.append(finding('malformed-link', name, 'Link URI cannot be parsed safely'))
                    continue
                if parsed.scheme or parsed.netloc or not parsed.path:
                    continue
                target = posixpath.normpath(unquote(parsed.path).lstrip('/') if parsed.path.startswith('/') else
                                             posixpath.join(base, unquote(parsed.path)))
                if target == '..' or target.startswith('../'):
                    continue  # Explicit cross-repository references are outside this report's ownership.
                try:
                    path = runtime.migration.checked_path(repo, target)
                except ValueError:
                    findings.append(finding('unsafe-link', name, 'Local link escapes or crosses a symlink', 'error'))
                    continue
                if path.exists():
                    continue
                candidates = []
                for candidate in known.get(posixpath.basename(target), ()):
                    if candidate.split('/', 1)[0] in METADATA_ROOTS:
                        continue  # harness metadata and skill projections are never what a document meant
                    try:
                        if runtime.migration.checked_path(repo, candidate).is_file():
                            candidates.append(candidate)
                    except ValueError:
                        continue
                item = finding('broken-link', name, 'Missing local target: ' + target)
                if len(candidates) == 1:
                    proposal = link_proposal(target, candidates[0])
                    if proposal['confidence'] == 'path':
                        item['fix'] = dict(kind='link', source=target, destination=candidates[0], confidence='path')
                    else:
                        item['proposal'] = proposal  # reported for a person; applied only with --accept-link
                elif len(candidates) > 1:
                    item['proposal'] = dict(kind='link', source=target, destination=None, confidence='ambiguous',
                                            candidates=sorted(candidates)[:10],
                                            reason='%d files share this name' % len(candidates))
                findings.append(item)


METADATA_ROOTS = ('.orkest', '.git', '.ghostdev', '.claude', '.codex', '.agents', '.grok', '.runs')


def link_proposal(target, candidate):
    """How much more than the file name a broken link and its single candidate share.

    `path`: the candidate keeps the link's last two or more path segments (a doubled or re-rooted prefix, the same
    subtree under another parent, a move into legacy/ or done/), or sits in an ancestor or descendant folder of the
    link's folder inside the same top-level directory. `basename`:
    only the file name matches, so it may be an unrelated file; a person decides."""
    left, right = target.split('/'), candidate.split('/')
    shared = 0
    while shared < min(len(left), len(right)) and left[-1 - shared] == right[-1 - shared]:
        shared += 1
    same_root = len(left) > 1 and len(right) > 1 and left[0] == right[0]
    folders = ('legacy', 'done', 'archive', 'parked', 'planned')
    t_dir, c_dir = posixpath.dirname(target), posixpath.dirname(candidate)
    moved = ((posixpath.dirname(c_dir) == t_dir and posixpath.basename(c_dir) in folders) or
             (posixpath.dirname(t_dir) == c_dir and posixpath.basename(t_dir) in folders))
    # A link written as if from a subfolder (docs/impl/X.md for docs/X.md): the real file sits in an ancestor folder.
    ancestor = same_root and (t_dir + '/').startswith(c_dir + '/') and t_dir != c_dir
    # The reverse: a file moved deeper into a subfolder of the folder the link expected (docs/X.md -> docs/reference/X.md).
    descendant = same_root and (c_dir + '/').startswith(t_dir + '/') and t_dir != c_dir
    if shared >= 2 or moved or ancestor or descendant:
        return dict(kind='link', source=target, destination=candidate, confidence='path')
    reason =('only the file name matches, across top-level directories (%s vs %s)' % (left[0], right[0])
              if not same_root else 'only the file name matches')
    return dict(kind='link', source=target, destination=candidate, confidence='basename', reason=reason)


def registry_facts(repo, template, runtime, findings):
    try:
        path = runtime.migration.checked_path(repo, 'harness-registry.json')
        source = path if path.is_file() else runtime.migration.checked_path(template, 'harness-registry.json')
        registry = json.loads(source.read_text(encoding='utf-8'))
        if (not isinstance(registry, dict) or not isinstance(registry.get('authoring'), str) or
                not isinstance(registry.get('harnesses'), list) or not registry['harnesses']):
            raise ValueError('Invalid registry schema')
        for item in registry['harnesses']:
            if (not isinstance(item, dict) or not isinstance(item.get('name'), str) or
                    not isinstance(item.get('roots'), list) or not item['roots'] or
                    any(not isinstance(root, str) or not root for root in item['roots'])):
                raise ValueError('Invalid registry roots')
        authoring = runtime.migration.checked_path(template, registry['authoring'])
        roots = list(dict.fromkeys(root for item in registry['harnesses'] for root in item['roots']))
        if not authoring.is_dir():
            raise ValueError('Canonical catalog is unavailable')
        canonical, pending = {}, [authoring]
        while pending:
            item = pending.pop()
            item = runtime.migration.checked_path(template, item.relative_to(template).as_posix())
            if item.is_dir():
                pending.extend(item.iterdir())
            else:
                canonical[item.relative_to(authoring).as_posix()] = hashlib.sha256(item.read_bytes()).hexdigest()
        if not canonical:
            raise ValueError('Canonical catalog is empty')
        for root in roots:
            runtime.migration.checked_path(repo, root)
            for name, expected in canonical.items():
                target = runtime.migration.checked_path(repo, root + '/' + name)
                if not target.is_file():
                    findings.append(finding('skill-missing', root + '/' + name, 'Canonical suite file is absent'))
                elif hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                    findings.append(finding('skill-drift', root + '/' + name, 'Local skill bytes differ; preserve and review customization'))
        return roots
    except (ValueError, OSError, KeyError, TypeError):
        findings.append(finding('registry-invalid', 'harness-registry.json', 'Registry or canonical skill source cannot be safely inspected', 'error'))
        return []


def hook_facts(repo, template, runtime, findings):
    for name in ('.claude/settings.json', '.codex/hooks.json', '.ghostdev/hooks.json'):
        runtime.migration.checked_path(repo, name)
    for name in ('.claude/settings.example.json', '.codex/hooks.example.json'):
        runtime.migration.checked_path(template, name)
    command = runtime.migration.checked_path(template, 'bin/ghostdev-hooks.py')
    if not command.is_file():
        findings.append(finding('hook-check-unavailable', 'bin', 'Configured adapter check is unavailable', 'info'))
        return {}
    result = subprocess.run([sys.executable, '-B', str(command), 'check', '--target', str(repo),
                             '--template', str(template), '--json'], capture_output=True, text=True,
                            encoding='utf-8', errors='replace', env=readonly_env(), timeout=60)
    try:
        engines = json.loads(result.stdout)['engines']
    except (ValueError, KeyError, TypeError):
        findings.append(finding('hook-check-unavailable', 'bin', 'Adapter did not return a readable check result', 'warn'))
        return {}
    summary = {}
    for engine, data in engines.items():
        summary[engine] = dict(status=data['status'], disabled=sum(item['state'] == 'disabled' for item in data['items']))
        if data['status'] not in ('ok', 'partial', 'off', 'disabled', 'customized'):
            fix = dict(kind='hooks') if not data['missing_scripts'] else None
            findings.append(finding('hook-drift', data['file'], 'Owned ' + engine + ' wiring needs reconciliation', fix=fix))
    return summary


def promotion_facts(repo, template, trackers, runtime, findings):
    checker = runtime.migration.checked_path(template, 'bin/promote-check.py')
    if not checker.is_file():
        findings.append(finding('promotion-check-unavailable', 'bin', 'Promotion checker is unavailable', 'info'))
        return []
    candidates = []
    for tracker in trackers:
        if (tracker['errors'] or tracker['lifecycle'] != 'live' or not tracker['boxes'] or
                any(not box['done'] for box in tracker['boxes'])):
            continue
        feature = tracker['id'] or runtime.tracker_stem(tracker['path'])
        result = subprocess.run([sys.executable, '-B', str(checker), '--repo', str(repo), '--suite', feature, '--json'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', env=readonly_env(), timeout=60)
        try:
            data = json.loads(result.stdout)
            rows = [[item['level'], item['text']] for item in data['rows']]
            candidates.append(dict(target=tracker['path'], status='blocked' if data['exit'] == 2 else
                                   'warnings' if data['exit'] == 1 else 'ready', rows=rows, diagnostic_only=True))
        except (ValueError, KeyError, TypeError):
            findings.append(finding('promotion-check-unavailable', tracker['path'], 'Checker output is unavailable', 'info'))
    return candidates


def policy_facts(repo, runtime, findings):
    """A malformed or unknown branch layout is reported here, before Update or a run refuses on it."""
    try:
        runtime.integration_branch(repo)
    except ValueError as error:
        if runtime.BRANCH_FILE in str(error):
            findings.append(finding('branch-policy-invalid', runtime.BRANCH_FILE, str(error)))
            return
        # Without a declared layout, an unknown inferred default is not a policy problem.


def lock_facts(repo, runtime, findings):
    """Report writer locks held by other sessions: live ones to wait for, stale ones the next write recovers."""
    try:
        held = runtime.migration.writer_locks(repo, os.environ.get('CODEX_SESSION_ID') or os.environ.get('CLAUDE_CODE_SESSION_ID'))
    except (ValueError, OSError):
        return
    for lock, info in held:
        fields = info['fields']
        title = runtime.migration.session_title(fields.get('session', ''))
        text = ('session ' + fields.get('session', '?') + (' "' + title + '"' if title else '') + ', idle ' +
                str(int(info['idle'] / 60)) + ' min' + ('; abandoned, the next write recovers it' if info['stale']
                                                       else '; wait for it, or recover-lock --confirm-inactive once it is gone'))
        findings.append(finding('writer-lock-stale' if info['stale'] else 'writer-lock-held', lock.name, text))


def branch_facts(repo, template, runtime, findings):
    names = git_read(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads').splitlines()
    configured = os.environ.get('ORKEST_AGENT_BRANCH_PREFIX') or os.environ.get('GHOSTDEV_AGENT_BRANCH_PREFIX')
    prefixes = [configured] if configured else ['ghostdev/', 'codex/', 'orkest/']
    prefixes = [prefix for prefix in prefixes if any(name.startswith(prefix) for name in names)]
    if not prefixes:
        return []
    pwsh = shutil.which('pwsh')
    if pwsh:
        runner = [pwsh, '-NoProfile', '-File', str(runtime.migration.checked_path(template, 'bin/branch-reaper.ps1'))]
    else:
        bash = os.environ.get('ORKEST_BASH') or os.environ.get('GHOSTDEV_BASH')
        if not bash and os.name != 'nt':
            bash = shutil.which('bash')
        if not bash:
            findings.append(finding('branch-check-unavailable', 'refs/heads', 'Verified report shell is unavailable', 'info'))
            return []
        runner = [bash, str(runtime.migration.checked_path(template, 'bin/branch-reaper.sh'))]
    rows = []
    for prefix in prefixes:
        args = ['-Repo', str(repo), '-Prefix', prefix] if pwsh else ['--repo', str(repo), '--prefix', prefix]
        result = subprocess.run(runner + args, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                env=readonly_env(), timeout=60)
        if result.returncode:
            findings.append(finding('branch-check-unavailable', 'refs/heads', 'Branch report could not complete', 'info'))
            continue
        for line in result.stdout.splitlines():
            match = re.match(r'^\s+(A(?:-young)?|C|U|W)\s+(\d+)\s+(-?\d+)d\s+(\S+)\s*$', line)
            if match:
                status, ahead, age, name = match.groups()
                rows.append(dict(branch=name, **{'class': status}, ahead=int(ahead), age_days=int(age), prefix=prefix))
    return sorted(rows, key=lambda row: row['branch'])


def session_facts(repo, options, runtime, findings):
    """Consume an existing scoped export; current harvesters have write side effects."""
    unavailable = dict(status='unavailable', diagnostic_only=True,
        reason='No existing current-project session report; live harvesters write state and are not called')
    name = options.get('session_report')
    if not name:
        return unavailable
    try:
        path = runtime.migration.checked_path(repo, name)
        if path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('Report is too large')
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('source') == 'ccd-list-sessions':
            # The agent's own list_sessions export: cross-repo by nature, so no repo-scope check.
            if (data.get('schema') != 1 or not isinstance(data.get('scannedAt'), str) or not data['scannedAt']
                    or not isinstance(data.get('sessions'), list)):
                raise ValueError('Invalid report scope/schema')
            validate_timestamp(data['scannedAt'])
            import orkest_family
            raw = {row['sessionId']: row for row in data['sessions'] if isinstance(row, dict)
                   and isinstance(row.get('sessionId'), str) and row['sessionId']}
            rows = []
            for row in orkest_family.read_snapshot(path)['rows']:
                entry = dict(id=row['session'], cwd=raw[row['session']].get('cwd') or '', branch=row['branch'] or '',
                             isArchived=row['archived'] is True, isRunning=row['running'] is True,
                             lastActivityAt=row['last'])
                entry.update({key: row[field] for key, field in (('parentSessionId', 'parent'),
                              ('cliSessionId', 'cli_session')) if row[field]})
                rows.append(entry)
            return dict(status='supplied-snapshot', diagnostic_only=True, claimed_source=data['source'],
                        scannedAt=data['scannedAt'], rows=rows, historical=True, provenance_verified=False)
        if (type(data.get('schema')) is not int or data['schema'] != 1 or
                data.get('source') not in ('methrep-cache', 'digest-cache') or
                Path(data.get('repo', '')).resolve() != repo or
                not isinstance(data.get('scannedAt'), str) or not data['scannedAt'] or
                not isinstance(data.get('sessions'), list)):
            raise ValueError('Invalid report scope/schema')
        validate_timestamp(data['scannedAt'])
        rows = []
        for row in data['sessions']:
            if not isinstance(row, dict) or any(not isinstance(row.get(key), str)
                                                for key in ('id', 'state', 'stateEvidence')):
                raise ValueError('Invalid session row')
            rows.append({key: row[key] for key in ('id', 'state', 'stateEvidence')})
        return dict(status='supplied-snapshot', diagnostic_only=True, claimed_source=data['source'],
                    scannedAt=data['scannedAt'], rows=rows, historical=True, provenance_verified=False)
    except (ValueError, OSError, TypeError, AttributeError):
        findings.append(finding('session-report-invalid', name, 'Existing session report has invalid scope or schema'))
        return unavailable


def validate_timestamp(value):
    stamp = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('Diagnostic timestamp needs a timezone')


def native_facts(repo, options, runtime, findings):
    unavailable = dict(status='unavailable', diagnostic_only=True,
        reason='Native /doctor must be invoked by the active Claude harness when that capability exists')
    name = options.get('native_doctor_report')
    if options.get('harness') != 'claude-code' or not name:
        return unavailable
    try:
        path = runtime.migration.checked_path(repo, name)
        if path.stat().st_size > 256 * 1024:
            raise ValueError('Report is too large')
        data = json.loads(path.read_text(encoding='utf-8'))
        if (data.get('harness') != 'claude-code' or Path(data.get('repo', '')).resolve() != repo or
                not isinstance(data.get('output'), str) or not data['output'] or
                not isinstance(data.get('observedAt'), str) or not data['observedAt']):
            raise ValueError('Invalid native observation')
        validate_timestamp(data['observedAt'])
        return dict(status='supplied-snapshot', diagnostic_only=True, quoted_output=data['output'],
                    observedAt=data['observedAt'], historical=True, provenance_verified=False)
    except (ValueError, OSError, TypeError, AttributeError):
        findings.append(finding('native-doctor-report-invalid', name, 'Native observation cannot be safely read'))
        return unavailable


def repair_plan(repo, template, docs, claims, report, runtime, options=None):
    """(writes, branches, skipped, details). `details` itemizes every change for the preview and the record."""
    options = options or {}
    writes, skipped, details = {}, [], []
    vetoed = set(options.get('skip_link') or [])
    accepted = {}
    for spec in options.get('accept_link') or []:
        name, _, destination = spec.partition('=')
        if not name or not destination:
            raise ValueError('--accept-link takes FILE=DESTINATION (the proposal shown for that file)')
        accepted.setdefault(name, set()).add(destination)
    dirty = set(git_read(repo, 'diff', '--name-only', 'HEAD', '-z').split('\0'))
    tracked = set(git_read(repo, 'ls-files', '-z').split('\0'))

    def offer(name, text):
        path = runtime.migration.checked_path(repo, name)
        if name in dirty or (path.exists() and name not in tracked):
            skipped.append(dict(path=name, reason='Existing edits or untracked local content; kept'))
        elif not path.exists() or path.read_bytes() != text.encode('utf-8'):
            writes[name] = text.encode('utf-8')

    mappings = {}
    for item in report['findings']:
        fix = item.get('fix')
        proposal = item.get('proposal')
        if not (fix and fix['kind'] == 'link'):
            if not (proposal and proposal.get('destination') and proposal['destination'] in accepted.get(item['path'], ())):
                continue
            fix = proposal  # a person accepted this one by name
        if item['path'] in vetoed:
            skipped.append(dict(path=item['path'], reason='Vetoed with --skip-link', link=fix['source']))
            continue
        mappings.setdefault(item['path'], {})[fix['source']] = fix['destination']
        details.append(dict(kind='link', file=item['path'], old=fix['source'], new=fix['destination'],
                            confidence=fix.get('confidence', 'path')))
    for name, mapping in mappings.items():
        # Only visible Markdown outside inline code. Never alter fenced examples.
        original = docs[name]
        lines, fence = [], None
        from orkest_core import fence_step
        for line in original.splitlines(keepends=True):
            delimiter, fence_after = fence_step(line, fence)
            inside = fence is not None or delimiter
            fence = fence_after
            if not inside:
                parts = re.split(r'(`+.*?`+)', line)
                line = ''.join(part if index % 2 else runtime.migration.rewrite_links(part, name, name, mapping)
                               for index, part in enumerate(parts))
            lines.append(line)
        offer(name, ''.join(lines))
    for name, text in docs.items():
        if runtime.tracker_suffix(name) not in ('-ORK.md', '.imp.md'):
            continue
        try:
            identity = runtime.migration.identity(text)
        except ValueError:
            continue
        # The H1 carries the uppercase description; a .imp.md filename is its lowercase.
        stem = runtime.tracker_stem(name)
        stem = stem.upper() if runtime.tracker_suffix(name) == '.imp.md' else stem
        if not identity or claims.get(identity) != {name} or not re.fullmatch(r'[A-Z][A-Z0-9_-]*', stem):
            continue
        headings = [line.rstrip('\r\n') for line in visible_lines(text) if line.startswith('# ')]
        if headings != ['# ' + stem]:
            continue  # Conflicting IDs/titles, duplicate headings and guesses are manual.
        replacement = text.replace('# ' + stem + '\n', '# ' + identity + ': ' + stem + '\n', 1)
        if not runtime.parse_tracker(replacement, name)['errors']:
            offer(name, replacement)
            if name in writes:
                details.append(dict(kind='heading', file=name, old='# ' + stem, new='# ' + identity + ': ' + stem))
    # Repeated harness sections (append-per-phase bookkeeping of older releases) merge into one each.
    for item in report['findings']:
        if item['code'] != 'living-doc-repeated-heading':
            continue
        name = item['path']
        text = runtime.migration.checked_path(repo, name).read_bytes().decode('utf-8')
        headings = sorted(repeated_harness_headings(text))
        offer(name, runtime.merge_repeated_sections(text, headings))
        if name in writes:
            details.append(dict(kind='sections', file=name, headings=headings))
    # Reuse the adapter's pure planner; do not call its write/backup lifecycle.
    if any(item.get('fix', {}).get('kind') == 'hooks' for item in report['findings'] if item.get('fix')):
        adapter_path = runtime.migration.checked_path(template, 'bin/ghostdev-hooks.py')
        spec = importlib.util.spec_from_file_location('orkest_doctor_hook_plan', adapter_path)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        runtime.migration.checked_path(repo, '.ghostdev/hooks.json')
        disables = adapter.load_disables(str(repo))
        for engine, info in adapter.ENGINES.items():
            live = runtime.migration.checked_path(repo, info['live'])
            runtime.migration.checked_path(template, info['example'])
            if live.is_file():
                config = json.loads(live.read_text(encoding='utf-8'))
                hooks = config.get('hooks', {})
                if not isinstance(hooks, dict) or any(not isinstance(groups, list) for groups in hooks.values()):
                    skipped.append(dict(path=info['live'], reason='Malformed local hook groups; kept'))
                    continue
            result, new = adapter.plan_engine(str(repo), str(template), engine, disables)
            if new is not None:
                offer(info['live'], json.dumps(new, indent=2, ensure_ascii=False) + '\n')
                if info['live'] in writes:
                    details.append(dict(kind='hooks', file=info['live'], engine=engine))
    # A link in a file that was skipped (dirty, untracked) or did not change is not part of the write set.
    details = [item for item in details if item['kind'] != 'link' or item['file'] in writes]
    branches = [row for row in report['branches'] if row['class'] == 'A' and row['ahead'] == 0 and row['age_days'] >= 7]
    for row in branches:
        details.append(dict(kind='branch-delete', branch=row['branch'], ahead=row['ahead'], age_days=row['age_days']))
    return writes, branches, skipped, details


def apply_repairs(repo, template, options, report, runtime):
    # No writeful preflight, migration, lock or cache in these preview lanes.
    if options.get('dry') or options.get('no_commit') or runtime.lane(options) == 'unattended':
        # The exact write set a real --fix would apply now (read-only planning, same rules and vetoes).
        try:
            docs = documents(repo, runtime, [])
            _, claims = tracker_facts(repo, docs, runtime, [])
            writes, branches, skipped, details = repair_plan(repo, template, docs, claims, report, runtime, options)
            preview = dict(files=sorted(writes), changes=details, skipped=skipped,
                           bookkeeping=(['docs/CONTEXT.md', 'docs/orkest/LOGBOOK.md', 'docs/orkest/reports/doctor-<id>.json']
                                        if writes or branches else []),
                           migration_first=bool(report['layout'].get('needs_migration')),
                           not_applied=sum(1 for item in report['findings'] if item.get('proposal')))
        except (ValueError, OSError, UnicodeError) as error:
            preview = dict(error=str(error))
        report.update(committed=False, repair_status='preview', reason='Dry/no-commit/unattended doctor never mutates',
                      repair_preview=preview)
        return report
    if not report['layout']['supported']:
        report.update(committed=False, repair_status='deferred', reason='Unsupported layout; use a compatible release')
        return report
    if report['layout']['layout'] == 'empty':
        report.update(committed=False, repair_status='deferred', reason='Initialize the harness layout before doctor repairs')
        return report
    runtime.preflight(repo, None, options)
    session = runtime.session_id(options)
    if not session:
        raise ValueError('Doctor repair requires the actual harness session identity')
    runtime.migration.check_writer_locks(repo, session)
    if runtime.lock_fields(repo):
        raise ValueError('An active run owns the writer lock; finish or release that run before doctor fixes')
    # Scheduler arming is repo-scoped for repairs, rather than matching an empty target.
    for name in ('scheduler.json', '.orkest/scheduler.json'):
        config = runtime.read_json(runtime.migration.checked_path(repo, name), {})
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if any(shift.get('enabled') is True and shift.get('targetImpls') and
               shift.get('enabledUntil', '') > now for shift in config.get('shifts', [])):
            raise ValueError('Doctor repair refuses a repository with armed scheduler targets')
    runtime.acquire(repo, None, options)
    try:
        migrations = []
        if report['layout']['needs_migration']:
            if not runtime.compatibility_verified(repo) or not runtime.consumer_readiness(repo)['ready']:
                report.update(committed=False, repair_status='deferred', reason='Layout migration compatibility/readiness is unavailable')
                return report
            # The migrator independently enforces clean-tree/transaction recovery.
            migrations.append(runtime.migration.apply_plan(repo, session=session))
            refreshed = dict(options, fix=False)
            report = run(repo, refreshed, runtime)
        docs = documents(repo, runtime, [])
        _, claims = tracker_facts(repo, docs, runtime, [])
        writes, branches, skipped, details = repair_plan(repo, template, docs, claims, report, runtime, options)
        report.update(repair_status='no-safe-changes', committed=False, skipped_repairs=skipped, migrations=migrations)
        if not writes and not branches:
            return report
        # Bookkeeping participates in exactly the same clean-file ownership gate.
        context, log = 'docs/CONTEXT.md', 'docs/orkest/LOGBOOK.md'
        for name in (context, log):
            path = runtime.migration.checked_path(repo, name)
            if git_read(repo, 'status', '--porcelain', '--untracked-files=all', '--', name):
                report.update(repair_status='deferred', reason='Bookkeeping has local edits: ' + name)
                return report
        report_name = 'docs/orkest/reports/doctor-' + str(uuid.uuid4()) + '.json'
        date = datetime.date.today().isoformat()
        repairs = sorted(writes)
        summary = 'Safe doctor repairs: ' + ', '.join(repairs + [row['branch'] for row in branches])
        # A planned repair of CONTEXT itself (a section merge) is the base, never the stale disk copy.
        old_context = (writes[context].decode('utf-8') if context in writes else
                       (repo / context).read_text(encoding='utf-8') if (repo / context).is_file() else '# Context\n')
        old_log = (repo / log).read_text(encoding='utf-8') if (repo / log).is_file() else '# Logbook\n'
        writes[context] = (old_context + '\nDoctor ' + date + ': ' + summary + '.\n').encode('utf-8')
        writes[log] = (old_log + '\n## ' + date + ' — Orkest doctor\n\n### Accomplished\n\n- ' + summary +
            '\n\n### Decisions\n\n- Preserved local/custom content and disabled handlers.\n\n### Blockers\n\n- Remaining findings stay diagnostic; no disputed repair inferred.\n\n### Next\n\n- Review remaining findings.\n').encode('utf-8')
        persisted = copy.deepcopy(report)
        for key in ('sessions', 'native_doctor'):
            diagnostic = persisted.pop(key, {})
            persisted[key] = dict(status=diagnostic.get('status'), diagnostic_only=True,
                provenance_verified=False, content_omitted=True)
        writes[report_name] = (json.dumps(dict(schema=1, repairs=repairs, branches=branches, changes=details,
            skipped=skipped, before=persisted), indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        before = {name: (runtime.migration.checked_path(repo, name).read_bytes() if (repo / name).is_file() else None)
                  for name in writes}
        deleted, applied, created_dirs = {}, [], []
        try:
            for name in [context] + sorted(name for name in writes if name != context):
                path = runtime.migration.checked_path(repo, name)
                if (path.read_bytes() if path.is_file() else None) != before[name]:
                    raise ValueError('Concurrent edit detected: ' + name)
                parent = path.parent
                while not parent.exists():
                    created_dirs.append(parent)
                    parent = parent.parent
                runtime.migration.atomic_write(path, writes[name])
                applied.append(name)
            for row in branches:
                name = row['branch']
                # Fresh proof at the point of deletion; class C never reaches here.
                if (git_read(repo, 'rev-list', '--count', runtime.integration_branch(repo) + '..' + name) != '0' or
                        'branch refs/heads/' + name in git_read(repo, 'worktree', 'list', '--porcelain').splitlines()):
                    raise ValueError('Branch proof changed: ' + name)
                head = git_read(repo, 'rev-parse', 'refs/heads/' + name)
                stamp = int(git_read(repo, 'log', '-1', '--format=%ct', head))
                now = datetime.datetime.now(datetime.timezone.utc).timestamp()
                if now - stamp < 7 * 86400:
                    raise ValueError('Branch became too young to delete: ' + name)
                runtime.git(repo, 'branch', '-d', '--', name)
                deleted[name] = head
            commit = runtime.scoped_commit(repo, options, 'fix(orkest): repair verified doctor findings', sorted(writes), session, ticket='')
        except (ValueError, OSError):
            for name in reversed(applied):
                path = runtime.migration.checked_path(repo, name)
                if path.is_file() and path.read_bytes() == writes[name]:
                    if before[name] is None:
                        path.unlink()
                    else:
                        runtime.migration.atomic_write(path, before[name])
            for name, head in deleted.items():
                runtime.git(repo, 'update-ref', 'refs/heads/' + name, head, '0' * len(head))
            for path in sorted(set(created_dirs), key=lambda value: len(value.parts), reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            raise
        after = run(repo, dict(options, fix=False), runtime)
        after.update(read_only=False, committed=True, commit=commit, repaired=repairs, changes=details,
                     deleted_branches=sorted(deleted), repair_status='committed', skipped_repairs=skipped, migrations=migrations)
        return after
    finally:
        runtime.release(repo, options)


def summarize(report, top=5):
    """A compact view of a doctor report: counts by code and severity, the top files per code, every
    non-finding section, and the repair preview counted by kind. The full report stays available without it."""
    codes = {}
    for item in report.get('findings', []):
        entry = codes.setdefault(item['code'], dict(total=0, severity={}, files={}, fixable=0, proposals=0))
        count = item.get('count', 1)
        entry['total'] += count
        entry['severity'][item['severity']] = entry['severity'].get(item['severity'], 0) + count
        for path in (item.get('paths') or [item.get('path')]):
            if path:
                entry['files'][path] = entry['files'].get(path, 0) + 1
        entry['fixable'] += bool(item.get('fix'))
        entry['proposals'] += bool(item.get('proposal'))
    for entry in codes.values():
        entry['top_files'] = sorted(entry.pop('files').items(), key=lambda pair: (-pair[1], pair[0]))[:top]
    keep = {key: value for key, value in report.items() if key not in ('findings', 'repair_preview')}
    keep['codes'] = dict(sorted(codes.items(), key=lambda pair: (-pair[1]['total'], pair[0])))
    preview = report.get('repair_preview')
    if preview is not None:
        kinds = {}
        for change in preview.get('changes', []):
            kinds[change['kind']] = kinds.get(change['kind'], 0) + 1
        keep['repair_preview'] = dict(files=len(preview.get('files', [])), changes_by_kind=kinds,
                                      skipped=len(preview.get('skipped', [])), not_applied=preview.get('not_applied', 0),
                                      migration_first=preview.get('migration_first'), error=preview.get('error'))
    keep['summarized'] = True
    return keep


TICKET_SUBJECT = re.compile(r'^(feat|fix|polish|refactor|docs|test)\(orkest\): ')


DOC_LIMITS = dict(logbook_lines=5000, logbook_bytes=1000000, context_lines=300, todo_lines=500,
                  keep_lines=2000, entry_bullets=8)


DOC_CONFIG = '.orkest/docs.json'
# Headings the harness bookkeeping writes; repeats are the signature of append-per-phase growth.
HARNESS_HEADINGS = ('Active implementation', 'Implementation queue', 'Implementation trackers',
                    'Completed implementation', 'Completed', 'Completed trackers', 'Verified capability')


def committed_doc_config(repo):
    """(text at HEAD or None, in_git): rotation commits, so its limits come from HEAD, never the working tree."""
    try:
        git_read(repo, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}')
    except (OSError, ValueError):
        return None, False
    try:
        return git_read(repo, 'show', 'HEAD:' + DOC_CONFIG), True
    except (OSError, ValueError):
        return None, True


def doc_limits(repo, findings):
    """Defaults merged with .orkest/docs.json as committed at HEAD; an invalid file keeps the defaults.

    A working-tree file that is absent from HEAD or differs from it is not applied: info doc-config-uncommitted.
    Outside a Git checkout with a HEAD the working file applies."""
    limits = dict(DOC_LIMITS)
    path = Path(repo) / DOC_CONFIG
    try:
        working = path.read_bytes().decode('utf-8') if path.is_file() else None
    except (OSError, UnicodeError):
        working = None
    committed, in_git = committed_doc_config(repo)
    if in_git:
        normal = lambda text: text.replace('\r\n', '\n').rstrip('\n')
        if working is not None and (committed is None or normal(working) != normal(committed)):
            findings.append(finding('doc-config-uncommitted', DOC_CONFIG, 'Working-tree limits are not applied until '
                                    'committed; ' + ('the committed file applies' if committed is not None
                                                     else 'the defaults apply'), 'info'))
        raw = committed
    else:
        raw = working
    if raw is None:
        return limits
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get('schema')) is not int or data['schema'] != 1:
            raise ValueError('schema must be 1')
        extra = sorted(set(data) - set(DOC_LIMITS) - {'schema'})
        if extra:
            raise ValueError('unknown key ' + ', '.join(extra))
        for key, value in data.items():
            if key != 'schema' and (type(value) is not int or value <= 0):
                raise ValueError(key + ' must be a positive integer')
    except (OSError, UnicodeError, ValueError) as error:
        findings.append(finding('doc-config-invalid', DOC_CONFIG, 'Living-document limits ignored: ' + str(error), 'error'))
        return limits
    limits.update((key, value) for key, value in data.items() if key != 'schema')
    return limits


def repeated_harness_headings(text):
    """{heading: count} for harness headings that appear more than once outside fences."""
    counts = {}
    for line in visible_lines(text):
        match = re.match(r'## (.+?)\s*$', line)
        if match and match.group(1) in HARNESS_HEADINGS:
            counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    return {heading: count for heading, count in counts.items() if count > 1}


def logbook_entries(text):
    """(heading, lines) per `## ` entry outside fences; the preamble is not an entry."""
    entries = []
    for line in visible_lines(text):
        if line.startswith('## '):
            entries.append((line[3:].strip(), []))
        elif entries:
            entries[-1][1].append(line)
    return entries


def living_doc_facts(repo, findings):
    """Read-only: growth of the documents every session reads or appends to."""
    repo = Path(repo)
    limits = doc_limits(repo, findings)
    log = 'docs/orkest/LOGBOOK.md' if (repo / 'docs/orkest/LOGBOOK.md').is_file() else 'docs/LOGBOOK.md'
    rotate = 'run `orkest.py logbook rotate` to move older entries into docs/orkest/logbook/'
    if log == 'docs/LOGBOOK.md':
        # Rotation only reads docs/orkest/LOGBOOK.md; a legacy logbook has to move there first.
        rotate = 'migrate the layout first (`python bin/orkest-migrate.py --repo . --apply`), then ' + rotate
    checks = [(log, 'logbook_lines', rotate),
              ('docs/CONTEXT.md', 'context_lines', 'keep current state only; move settled history to the logbook'),
              ('docs/TODO.md', 'todo_lines', 'keep the current sprint; move done and deferred items out'),
              ('docs/README.md', None, '')]
    for name, key, remedy in checks:
        path = repo / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        text = raw.decode('utf-8', errors='replace')
        lines = len(text.splitlines())
        over = key and lines > limits[key]
        if name == log and len(raw) > limits['logbook_bytes']:
            over = True
        if over:
            findings.append(finding('living-doc-oversized', name, '%d lines, %d bytes (limit %d lines%s); %s' % (
                lines, len(raw), limits[key], ', %d bytes' % limits['logbook_bytes'] if name == log else '', remedy)))
        if name == log:
            entries = logbook_entries(text)
            previous = None
            for heading, _ in entries:
                match = re.match(r'(\d{4}-\d{2}-\d{2})\b', heading)
                if not match:
                    continue
                if previous and match.group(1) < previous:
                    findings.append(finding('logbook-order', name, 'Entry dated %s follows %s: entries must be '
                                            'appended at the end, oldest first' % (match.group(1), previous)))
                    break
                previous = match.group(1)
            large = []
            for heading, body in entries:
                counts, current = [], None
                for line in body:
                    if line.startswith('### '):
                        current = 0
                        counts.append(current)
                    elif current is not None and line.startswith('- '):
                        counts[-1] += 1
                if counts and max(counts) > limits['entry_bullets']:
                    large.append(heading)
            if large:
                findings.append(finding('logbook-entry-large', name, '%d entr%s with a section over %d bullets, first: %s; '
                                        'put detail in a report and link it' % (len(large), 'y' if len(large) == 1 else 'ies',
                                        limits['entry_bullets'], large[0]), 'info'))
        else:
            repeated = repeated_harness_headings(text)
            if repeated:
                findings.append(finding('living-doc-repeated-heading', name, 'Harness headings repeated: ' + ', '.join(
                    '%s ×%d' % item for item in sorted(repeated.items())) + '; `orkest.py doctor --fix` merges them'))


def ticket_facts(repo, trackers, findings):
    """Advisory, never failing: harness commits that touched a tracker without an Orkest-Ticket trailer.

    History before the trailer has none, so these are info findings. One history read for every tracker;
    a tracker matches by file name so lifecycle moves (live -> done) keep their history."""
    names = {}
    for tracker in trackers:
        names.setdefault(Path(tracker['path']).name, []).append(tracker)
    if not names:
        return
    raw = git_read(repo, 'log', '--no-renames', '--format=%x1e%B%x1f', '--name-only',
                   '-E', r'--grep=^(feat|fix|polish|refactor|docs|test)\(orkest\): ')
    missing = {}
    for record in filter(None, raw.split('\x1e')):
        message, _, files = record.partition('\x1f')
        if not TICKET_SUBJECT.match(message) or re.search(r'(?mi)^Orkest-Ticket:', message):
            continue
        for name in {Path(line.strip()).name for line in files.splitlines() if line.strip()}:
            for tracker in names.get(name, []):
                missing[tracker['path']] = missing.get(tracker['path'], 0) + 1
    for path, count in sorted(missing.items()):
        findings.append(finding('ticket-trailer-missing', path, str(count) + ' harness commit(s) lack an '
                                'Orkest-Ticket trailer; expected for history made before the trailer', 'info'))


def run(repo, options, runtime):
    repo = runtime.migration.repository(repo)
    findings = []
    docs = documents(repo, runtime, findings)
    trackers, claims = tracker_facts(repo, docs, runtime, findings)
    def collect(code, callback, default):
        try:
            return callback()
        except (ValueError, OSError, UnicodeError, subprocess.TimeoutExpired):
            findings.append(finding(code, '', 'Inspection unavailable; preserve state and review this component', 'error'))
            return default
    layout = collect('layout-check-unavailable', lambda: layout_facts(repo, docs, claims, runtime, findings),
                     dict(layout='unknown', supported=False, needs_migration=True))
    collect('link-check-unavailable', lambda: link_facts(repo, docs, runtime, findings), None)
    collect('ticket-check-unavailable', lambda: ticket_facts(repo, trackers, findings), None)
    collect('living-doc-check-unavailable', lambda: living_doc_facts(repo, findings), None)
    template = Path(options.get('template') or runtime.BIN.parent).resolve()
    roots = collect('registry-check-unavailable', lambda: registry_facts(repo, template, runtime, findings), [])
    hooks = collect('hook-check-unavailable', lambda: hook_facts(repo, template, runtime, findings), {})
    promotions = collect('promotion-check-unavailable', lambda: promotion_facts(repo, template, trackers, runtime, findings), [])
    branches = collect('branch-check-unavailable', lambda: branch_facts(repo, template, runtime, findings), [])
    policy_facts(repo, runtime, findings)
    lock_facts(repo, runtime, findings)
    consumers = collect('consumer-registration-invalid', lambda: runtime.consumer_readiness(repo),
                        dict(ready=False, reason='Consumer registration cannot be read'))
    sessions = session_facts(repo, options, runtime, findings)
    native = native_facts(repo, options, runtime, findings)
    findings.sort(key=lambda item: (item['code'], item['path']))
    summary = {level: sum(item['severity'] == level for item in findings) for level in ('error', 'warn', 'info')}
    findings = collapse(findings)
    report = dict(action='doctor', read_only=True, findings=findings, summary=summary,
                trackers=len(trackers), identity_count=len(claims), layout=layout, skill_roots=roots, hooks=hooks,
                consumer_readiness=consumers, promotion_candidates=promotions, branches=branches,
                sessions=sessions, native_doctor=native)
    return apply_repairs(repo, template, options, report, runtime) if options.get('fix') else report

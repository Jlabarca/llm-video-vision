"""Git fork hygiene: which lanes (branches and worktrees) are finished, abandoned or still alive.

`orkest.py doctor git` runs this and nothing else (no docs scan). It reads every local branch of the repository,
of its submodules' real repositories and of configured siblings in a handful of batched git calls, joins them with
owner liveness and classifies each branch. The scan is read-only. Only `doctor git --fix` deletes, and only REAP
lanes, each proven again by `remove_lane` right before removal; PARK/ASK stay proposals.

Classes
  REAP  merged into trunk, clean, owner gone (or no worktree), past the grace period
  PARK  unmerged and the owner is gone: tag parked/<branch>, then the branch can go (per-branch confirm)
  ASK   unmerged, owner idle for 1-7 days
  KEEP  owner live, worktree dirty or locked, inside the grace period, or checked out in the main checkout
"""
import concurrent.futures
import datetime
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

GRACE_HOURS = 24
IDLE_DAYS = 7
PROTECTED = ('main', 'master', 'develop', 'trunk')
STAMP = 'orkest-owner.json'
SCRATCHPAD = re.compile(r'[/\\]Temp[/\\]claude[/\\][0-9a-f]+[/\\]([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[/\\]scratchpad(?:[/\\]|$)', re.I)


def run_git(repo, *args, timeout=60):
    result = subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, timeout=timeout,
                            env=dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0'))
    return result.returncode, result.stdout.decode('utf-8', errors='replace')


def git_version():
    code, out = run_git('.', '--version')
    match = re.search(r'(\d+)\.(\d+)', out)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def norm(path):
    return str(path).replace('\\', '/').rstrip('/').lower()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_bytes().decode('utf-8-sig'))
    except (OSError, ValueError):
        return default


def trunk_of(repo, hint=None):
    """(local trunk name, comparison ref) for a repository. A hint (--trunk, .orkest/forks.json, the
    submodule's declared branch) wins over .orkest/branches.json, then origin/HEAD, then develop/main/master."""
    policy = read_json(Path(repo) / '.orkest/branches.json', {}) or {}
    names = [hint] if hint else []
    if isinstance(policy.get('integration'), str):
        names.append(policy['integration'])
    code, out = run_git(repo, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD')
    if code == 0 and out.strip().startswith('origin/'):
        names.append(out.strip()[len('origin/'):])
    names += ['develop', 'main', 'master']
    for name in names:
        for ref in ('refs/remotes/origin/' + name, 'refs/heads/' + name):
            if run_git(repo, 'rev-parse', '--verify', '-q', ref)[0] == 0:
                return name, (('origin/' + name) if ref.startswith('refs/remotes') else name)
    return None, None


def protected(name, trunk):
    return name == trunk or name in PROTECTED or name.startswith('release/')


def lane_trunk_ref(repo, trunk, fallback):
    if trunk and run_git(repo, 'rev-parse', '--verify', '-q', 'refs/heads/' + trunk)[0] == 0:
        return 'refs/heads/' + trunk
    return fallback


def reflog_times(common, name):
    """(created, last) epoch seconds from the branch's reflog file, without a subprocess."""
    path = Path(common) / 'logs/refs/heads' / name
    try:
        lines = path.read_bytes().decode('utf-8', errors='replace').splitlines()
    except OSError:
        return None, None
    found = [int(m.group(1)) for m in (re.search(r'> (\d{9,11}) [+-]\d{4}', line) for line in lines) if m]
    return (found[0], found[-1]) if found else (None, None)


def read_refs(repo, trunk_ref, modern):
    fields = ['%(refname:short)', '%(objectname)', '%(committerdate:unix)', '%(worktreepath)', '%(upstream:short)']
    if modern:
        fields.append('%(ahead-behind:' + trunk_ref + ')')
    code, out = run_git(repo, 'for-each-ref', '--format=' + '\t'.join(fields), 'refs/heads')
    rows = {}
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) < len(fields):
            continue
        row = dict(branch=parts[0], sha=parts[1], tip_time=int(parts[2] or 0), worktree=parts[3] or None,
                   upstream=parts[4] or None, ahead=None)
        if modern and parts[5].strip():
            ahead = parts[5].split()
            row['ahead'], row['behind'] = int(ahead[0]), int(ahead[1])
        rows[parts[0]] = row
    if not modern:
        code, merged = run_git(repo, 'for-each-ref', '--merged', trunk_ref, '--format=%(refname:short)', 'refs/heads')
        merged = set(merged.split())
        for name, row in rows.items():
            row['ahead'] = 0 if name in merged else 1  # exact count is not needed; only merged or not
    return rows


def local_only_counts(repo, tips):
    """{branch: commits reachable from its tip and from no remote-tracking ref}, from one rev-list.

    None when the repository has no remote: nothing there can have been pushed, so the count says nothing."""
    code, remotes = run_git(repo, 'remote')
    if code:
        raise RuntimeError('cannot list Git remotes')
    if not remotes.strip():
        return None
    code, out = run_git(repo, 'rev-list', '--parents', '--branches', '--not', '--remotes', timeout=120)
    if code:
        raise RuntimeError('cannot verify commits against remote-tracking refs')
    parents = {parts[0]: parts[1:] for parts in (line.split() for line in out.splitlines()) if parts}
    counts = {}
    for name, tip in tips.items():
        seen, stack = set(), [tip]
        while stack:
            sha = stack.pop()
            if sha in parents and sha not in seen:
                seen.add(sha)
                stack.extend(parents[sha])
        counts[name] = len(seen)
    return counts


def copies_in_trunk(repo, trunk_ref, branch):
    """True when every commit of `branch` that `trunk_ref` lacks is already in it as a copy (`git cherry` marks
    each `-`, the same patch-id). False when any commit is new (`+`), when there is none, or on a git error."""
    code, out = run_git(repo, 'cherry', trunk_ref, branch, timeout=120)
    marks = [line[:1] for line in out.splitlines() if line.strip()] if code == 0 else []
    return bool(marks) and all(mark == '-' for mark in marks)


REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: junctions, symlinks and other Windows links


def link_kind(path):
    """'symlink', 'junction' or None for `path` itself, never following it."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    if os.path.islink(str(path)):
        return 'symlink'
    if getattr(info, 'st_file_attributes', 0) & REPARSE_POINT:
        return 'junction'
    return None


def link_target(path):
    """Where the link at `path` points, absolute. Relative targets are read against the link's own folder; a
    Windows `\\\\?\\UNC\\server\\share` target keeps its `\\\\server` prefix."""
    target = os.readlink(path)
    if target.startswith('\\\\?\\UNC\\'):
        target = '\\\\' + target[len('\\\\?\\UNC\\'):]
    elif target.startswith('\\\\?\\'):
        target = target[len('\\\\?\\'):]
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(os.path.dirname(str(path)), target))
    return target


def nested_checkouts(worktree, trees, keep):
    """Registered worktrees, and the main or this run's checkout, that lie inside `worktree`: removing it deletes them."""
    outer = norm(worktree) + '/'
    paths = {norm(tree['path']) for tree in trees} | set(keep)
    return sorted(path for path in paths if path and path.startswith(outer))


def find_links(root, allow=()):
    """Every link under `root` at any depth, as {path, kind, target}. A link is listed and never descended into,
    so a link back to `root` or out to another checkout is seen once and its contents are never walked.

    Anything it cannot prove stops it with RuntimeError instead of being skipped: a folder it cannot list (a path
    too long, access denied) may hold a link, and a reparse point `os.readlink` cannot read (a cloud placeholder,
    a dedup file) is not a link to remove. A root that is itself a link is a ValueError.

    A `.git` entry below the root is a nested repository or worktree (an agent worktree under `.claude/worktrees/`,
    an ignored clone), which removal would delete: RuntimeError. `allow` names the proven submodule checkouts, whose
    own `.git` is expected; they are still walked, since a junction inside one is as dangerous as anywhere."""
    if link_kind(root):
        raise ValueError('the worktree path is itself a link: %s' % root)
    expected = {norm(root)} | {norm(path) for path in allow}
    found, stack = [], [str(root)]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError as error:
            raise RuntimeError('cannot list %s, so its links are unknown: %s' % (folder, error)) from None
        for entry in entries:
            if entry.name.lower() == '.git':
                if norm(folder) not in expected:
                    raise RuntimeError('a nested git repository or worktree at %s would be deleted with it' % folder)
                continue  # the checkout's own git file or folder: never walked
            kind = link_kind(entry.path)
            if kind:
                try:
                    target = link_target(entry.path)
                except OSError as error:
                    raise RuntimeError('%s is a reparse point that is not a readable link: %s' % (entry.path, error)) from None
                found.append(dict(path=entry.path, kind=kind, target=target))
            elif entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
    return sorted(found, key=lambda link: link['path'])


def entries_of(target, ignore=None):
    """The names directly inside `target`, without the link being removed when it lives there; None if unreadable."""
    try:
        names = os.listdir(target)
    except OSError:
        return None
    if ignore and os.path.normcase(os.path.dirname(os.path.abspath(ignore))) == os.path.normcase(os.path.abspath(target)):
        names = [name for name in names if name != os.path.basename(ignore)]
    return sorted(names)


def remove_links(links):
    """Remove each link itself, never what it points to. Every path is checked to be a link before any is removed
    (ValueError otherwise, nothing removed); each target's entries are compared around its own removal and a
    change, or a link still there, stops with RuntimeError naming it."""
    for link in links:
        if not link_kind(link['path']):
            raise ValueError('not a link, refusing to remove: ' + link['path'])
    removed = []
    for link in links:
        path, target = link['path'], link.get('target') or ''
        before = entries_of(target, ignore=path) if target else None
        try:
            if os.name == 'nt':
                try:
                    os.rmdir(path)  # a directory junction or directory symlink: removes the link entry only
                except OSError:
                    os.unlink(path)  # a file symlink
            else:
                os.unlink(path)
        except OSError as error:
            raise PartialRemoval('could not remove the link %s: %s' % (path, error), removed) from None
        if os.path.lexists(path):
            raise PartialRemoval('link is still there after removal: ' + path, removed)
        after = entries_of(target, ignore=path) if target else None
        entry = dict(link, entries=len(before) if before is not None else None)
        if before != after:
            raise PartialRemoval('target of %s changed while its link was removed: %s' % (path, target), removed + [entry])
        removed.append(entry)
    return removed


class PartialRemoval(RuntimeError):
    """Removing links stopped part-way; `removed` lists the links that are already gone."""

    def __init__(self, message, removed):
        super().__init__(message)
        self.removed = list(removed)


def tracked_links(worktree, links):
    """The links among `links` that git tracks as symlinks (index mode 120000), as worktree-relative paths."""
    if not links:
        return []
    result = subprocess.run(['git', '-C', str(worktree), 'ls-files', '-s', '-z'], capture_output=True, timeout=120)
    if result.returncode:
        return ['(git ls-files failed, so tracked links are unknown)']
    modes = {}
    for record in result.stdout.split(b'\0'):
        head, _, path = record.partition(b'\t')
        if path:
            modes[os.path.normcase(os.path.normpath(path.decode('utf-8', errors='replace')))] = head.split(b' ')[0]
    tracked = []
    for link in links:
        relative = os.path.normcase(os.path.normpath(os.path.relpath(link['path'], str(worktree))))
        if modes.get(relative) == b'120000':
            tracked.append(relative)
    return tracked


def run_change(repo, *args, timeout=300):
    """A git command that changes something: (exit code, its stderr and stdout), so a refusal names git's reason."""
    result = subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, timeout=timeout,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
    text = (result.stderr + result.stdout).decode('utf-8', errors='replace').strip()
    return result.returncode, text


def submodule_checkouts(worktree):
    """Paths of the initialized submodule checkouts inside a worktree (git refuses to remove those unforced)."""
    code, out = run_git(worktree, 'submodule', 'foreach', '--quiet', '--recursive', 'echo $displaypath', timeout=120)
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else None  # None: unknown


def submodule_problem(worktree, path):
    """Why the submodule checkout at `path` inside `worktree` would lose something if removed, or None.

    Removing the worktree deletes the checkout's own git directory, so everything in it must exist elsewhere:
    the checkout is clean, its HEAD is on a remote-tracking ref, no ref of any kind (branch, tag, detached or other
    ref) reaches a commit on no remote, no stash. Work kept only by the reflog is not seen."""
    sub = Path(worktree) / path
    state = dirty_state(sub)
    if state != 'clean':
        return '%s is %s' % (path, state)
    code, out = run_git(sub, 'branch', '-r', '--contains', 'HEAD')
    if code or not out.strip():
        return '%s HEAD is on no remote-tracking ref' % path
    code, out = run_git(sub, 'rev-list', '--count', '--all', '--not', '--remotes')
    if code or out.strip() != '0':
        return '%s has %s commit(s) on no remote (branches, tags or other refs)' % (path, out.strip() or 'unknown')
    code, out = run_git(sub, 'stash', 'list')
    if code or out.strip():
        return '%s has a stash' % path
    return None


def remove_lane(repo, branch, options):
    """Remove one finished lane: its worktree (links first, as links) and its branch.

    The scan's REAP verdict is re-derived here with --verify facts, and the worktree is checked again right
    before anything is removed: not the main checkout or the one this run started from, clean, not locked, owner
    not live, no local-only commits, no link git tracks, every folder readable. Anything else returns
    {action: 'refused', reason} and changes nothing. `git worktree remove` runs without --force (except for proven
    submodule checkouts), so git keeps its own refusal. The branch goes with `git update-ref -d <ref> <tip>` after
    `merge-base --is-ancestor` (or `git cherry`, for copies) proves it again, so a branch that moved is kept."""
    repo = Path(repo)
    result = run(repo, dict(options, verify=True))
    report = next((r for r in result['repos'] if norm(r['repo']) == norm(str(repo))), None)
    row = next((r for r in (report or {}).get('rows', []) if r['branch'] == branch), None)

    def refuse(reason):
        return dict(action='refused', branch=branch, reason=reason)

    if row is None:
        return refuse('no lane named %s in %s' % (branch, repo))
    if row['class'] != 'REAP':
        return refuse('%s, not REAP: %s' % (row['class'], row['reason']))
    worktree, modules, found = row.get('worktree'), [], []
    trees = read_worktrees(repo)
    tree = next((t for t in trees if worktree and norm(t['path']) == norm(worktree)), None)
    if worktree:
        main, here = checkouts_to_keep(repo, trees)
        if norm(worktree) == main:
            return refuse('%s is the main checkout, never a lane to remove' % worktree)
        if norm(worktree) == here:
            return refuse('%s is the worktree this run started from' % worktree)
        if tree is None:
            return refuse('the worktree %s is no longer registered' % worktree)
        if tree['locked']:
            return refuse('the worktree is locked')
        inside = nested_checkouts(worktree, [t for t in trees if norm(t['path']) != norm(worktree)], {main, here} - {None})
        if inside:
            return refuse('nested checkouts inside it would be deleted with it: ' + ', '.join(inside))
        state = dirty_state(worktree)
        if state != 'clean':
            return refuse('the worktree is %s now' % state)
        modules = submodule_checkouts(worktree)
        if modules is None:
            return refuse('the submodule checkouts could not be listed, so what removal would lose is unknown')
        for path in modules:
            problem = submodule_problem(worktree, path)
            if problem:
                return refuse('submodule checkout ' + problem)
    code, tip = run_git(repo, 'rev-parse', '--verify', '-q', 'refs/heads/' + branch)
    if code:
        return refuse('the branch is gone')
    trunk, trunk_ref = trunk_of(repo, (report or {}).get('trunk'))
    trunk_ref = lane_trunk_ref(repo, trunk, trunk_ref)
    copies = bool(row.get('merged_as_copies'))
    if not trunk_ref:
        return refuse('integration branch could not be resolved')
    if copies and not copies_in_trunk(repo, trunk_ref, branch):
        return refuse('its commits are no longer all in trunk as copies')
    if not copies and run_git(repo, 'merge-base', '--is-ancestor', tip.strip(), trunk_ref or str(trunk))[0]:
        return refuse('its tip is no longer an ancestor of %s' % (trunk_ref or trunk))
    if worktree:
        allowed_checkouts = [Path(worktree) / path for path in modules]
        try:
            # Before anything changes: an unreadable folder or a nested repository refuses the lane.
            found = find_links(worktree, allow=allowed_checkouts)
        except (RuntimeError, ValueError) as error:
            return refuse(str(error))
        tracked = tracked_links(worktree, found)
        if tracked:
            # Removing a link git tracks dirties the tree, and git would then refuse with the links already gone.
            return refuse('links tracked by git, so removing them would change the tree: ' + ', '.join(tracked))
    # The record goes first: if it cannot be written, nothing is removed, so every deletion can be undone.
    try:
        log_removal(repo, dict(at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
                               branch=branch, tip=tip.strip(), worktree=worktree, reason=row['reason'],
                               merged_as_copies=copies))
    except OSError as error:
        return refuse('the removal log could not be written, so nothing was removed: %s' % error)
    commands, links = [], []
    state = dict(touched=False)

    def stopped(reason, removed=None):
        """After the log was written: `partial` when something is already gone, else a refusal. The branch stays."""
        removed = links if removed is None else removed
        if removed or state['touched']:
            remains = []
            if worktree:
                remains.append('the worktree %s' % ('is still there, possibly incomplete' if os.path.lexists(worktree)
                                                   else 'was removed'))
            remains.append('the branch and its log record remain')
            return dict(action='partial', branch=branch, worktree=worktree, links=removed, commands=commands,
                        worktree_touched=state['touched'],
                        reason='%s; %d link(s) were already removed; %s' % (reason, len(removed), ', '.join(remains)))
        return dict(refuse(reason), links=[], commands=commands, worktree=worktree)

    try:
        if worktree:
            try:
                links = remove_links(found)
            except PartialRemoval as error:
                return stopped(str(error), error.removed)
            # git refuses a worktree with submodule checkouts unless forced; each one was proven above to hold
            # nothing that exists nowhere else, and the links are gone, so --force is used for that case only.
            # --force also turns off git's own dirty check, so the tree and each submodule checkout are proven
            # clean once more right before git deletes them.
            for place, label in [(worktree, 'the worktree')] + [(str(Path(worktree) / m), m) for m in modules]:
                now = dirty_state(place)
                if now != 'clean':
                    return stopped('%s became dirty (%s) while it was being removed, so it was kept' % (label, now))
            # Git status skips ignored paths, which can acquire an independent checkout or a link.
            try:
                remaining = find_links(worktree, allow=allowed_checkouts)
            except (OSError, RuntimeError, ValueError) as error:
                return stopped('final worktree scan failed: %s' % error)
            if remaining:
                return stopped('final worktree scan found a link at ' + remaining[0]['path'])
            command = ['git', 'worktree', 'remove'] + (['--force'] if modules else []) + [worktree]
            commands.append(command)
            state['touched'] = True  # git deletes file by file and can stop part-way (a file held open)
            code, out = run_change(repo, *command[1:])
            if code:
                return stopped('git worktree remove failed: ' + out)
        # Compare-and-swap on the tip that was proven: a branch that moved meanwhile holds new work and is kept.
        # This also frees the delete from `git branch -d`'s check against whatever HEAD this run sits on.
        command = ['git', 'update-ref', '-d', 'refs/heads/' + branch, tip.strip()]
        commands.append(command)
        code, out = run_change(repo, *command[1:])
        if code:
            now_code, now_tip = run_git(repo, 'rev-parse', '--verify', '-q', 'refs/heads/' + branch)
            if now_code == 0 and now_tip.strip() != tip.strip():
                return stopped('the branch moved to %s after it was proven finished; it is kept' % now_tip.strip()[:12])
            return stopped('git update-ref refused: ' + out)
    except (subprocess.SubprocessError, OSError) as error:
        return stopped('stopped by %s: %s' % (type(error).__name__, error))
    return dict(action='removed', branch=branch, tip=tip.strip(), worktree=worktree, merged_as_copies=copies,
                links=links, commands=commands, reason=row['reason'])

def removal_log(repo):
    """`<git common dir>/orkest/removed.ndjson`: one log for every worktree of the repository, never committed."""
    code, out = run_git(repo, 'rev-parse', '--git-common-dir')
    if code:
        raise ValueError('Not a git repository: %s' % repo)
    common = Path(out.strip())
    return (common if common.is_absolute() else Path(repo) / common) / 'orkest' / 'removed.ndjson'


def log_removal(repo, record):
    path = removal_log(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'ab') as handle:
        handle.write((json.dumps(record, sort_keys=True) + '\n').encode('utf-8'))


def restore(repo, branch):
    """Recreate a removed branch at the tip its newest removal record names. The worktree is not recreated."""
    def refuse(reason):
        return dict(action='refused', branch=branch, reason=reason)

    path = removal_log(repo)
    records = []
    if path.is_file():
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get('branch') == branch and item.get('tip'):
                records.append(item)
    if not records:
        return refuse('no removal record names %s in %s' % (branch, path))
    record = records[-1]
    if run_git(repo, 'rev-parse', '--verify', '-q', 'refs/heads/' + branch)[0] == 0:
        return refuse('the branch %s exists already' % branch)
    if run_git(repo, 'cat-file', '-e', record['tip'] + '^{commit}')[0]:
        return refuse('its tip %s is no longer in the object store' % record['tip'])
    code, out = run_change(repo, 'branch', branch, record['tip'])
    if code:
        return refuse('git branch refused: ' + out)
    result = dict(action='restored', branch=branch, tip=record['tip'], removed_at=record.get('at'),
                  worktree=record.get('worktree'))
    if record.get('worktree'):
        result['next'] = 'git worktree add %s %s' % (record['worktree'], branch)
    return result


def fix(repo, options):
    """`doctor git [--fix]`: the report, plus what it would remove (dry) or what it removed and refused.

    Without `fix` nothing changes and REAP rows are listed under `would_remove`. With `fix`, each REAP row goes
    through `remove_lane` in its own repository, which proves the verdict again; a refusal is recorded and the
    run goes on."""
    applying = bool(options.get('fix'))
    result = run(repo, dict(options, verify=True) if applying else options)
    reap = [(report['repo'], row) for report in result['repos'] for row in report['rows'] if row['class'] == 'REAP']
    if not applying:
        result['would_remove'] = [dict(repo=path, branch=row['branch'], worktree=row.get('worktree'))
                                  for path, row in reap]
        return result
    removed, refused = [], []
    for path, row in reap:
        try:
            outcome = remove_lane(Path(path), row['branch'], options)
        except subprocess.TimeoutExpired as error:
            outcome = dict(action='refused', branch=row['branch'], reason='git timed out (%s): %s' % (
                ' '.join(map(str, error.cmd or [])), error))
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            outcome = dict(action='refused', branch=row['branch'], reason=str(error))
        outcome = dict(outcome, repo=path, partial=outcome.get('action') == 'partial')
        (removed if outcome.get('action') == 'removed' else refused).append(outcome)
    result.update(read_only=False, removed=removed, refused=refused)
    return result


def checkouts_to_keep(repo, trees=None):
    """(main checkout, this checkout) as normalized paths. The main checkout is the first `git worktree list`
    entry, never `--show-toplevel`: run from a linked worktree, that names the linked one. A bare first entry
    has no checkout to keep (None)."""
    trees = read_worktrees(repo) if trees is None else trees
    main = norm(trees[0]['path']) if trees and not trees[0]['bare'] else None
    code, top = run_git(repo, 'rev-parse', '--show-toplevel')
    here = norm(top.strip()) if code == 0 and top.strip() else None
    return main, here


def read_worktrees(repo):
    code, out = run_git(repo, 'worktree', 'list', '--porcelain')
    trees, current = [], None
    for line in out.splitlines() + ['']:
        if not line:
            if current:
                trees.append(current)
            current = None
            continue
        key, _, value = line.partition(' ')
        if key == 'worktree':
            current = dict(path=value, branch=None, locked=False, prunable=False, bare=False)
        elif current is not None:
            if key == 'branch':
                current['branch'] = value[len('refs/heads/'):] if value.startswith('refs/heads/') else value
            elif key == 'locked':
                current['locked'] = True
            elif key == 'prunable':
                current['prunable'] = True
            elif key == 'bare':
                current['bare'] = True
    return trees


def admin_dir(worktree_path):
    """The worktree's admin directory (inside the common git dir), read from its .git file."""
    marker = Path(worktree_path) / '.git'
    try:
        if marker.is_file():
            text = marker.read_bytes().decode('utf-8', errors='replace').strip()
            if text.startswith('gitdir:'):
                admin = Path(text[len('gitdir:'):].strip())
                # worktree.useRelativePaths writes the admin path relative to the worktree, not to the process.
                return admin if admin.is_absolute() else Path(os.path.normpath(str(Path(worktree_path) / admin)))
    except OSError:
        pass
    return None


def read_stamp(worktree_path):
    admin = admin_dir(worktree_path)
    return read_json(admin / STAMP) if admin else None


def stamp_owner(worktree_path, session, harness, branch=None, tracker=None):
    """Record who made a worktree, inside git's own admin dir (git worktree remove deletes it too)."""
    admin = admin_dir(worktree_path)
    if admin is None or not admin.is_dir():
        raise ValueError('Not a linked worktree: ' + str(worktree_path))
    if not session:
        raise ValueError('An owner stamp needs a session id')
    data = dict(schema=1, session_id=session, harness=harness or '', branch=branch or '', tracker=tracker or '',
                created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    (admin / STAMP).write_bytes((json.dumps(data, indent=2, sort_keys=True) + '\n').encode('utf-8'))
    return data


def mark_finished(worktree_path, tracker):
    """Add `finished: {at, tracker}` to an existing owner stamp. Not a linked worktree, or no stamp: None."""
    admin = admin_dir(worktree_path)
    data = read_json(admin / STAMP) if admin else None
    if not isinstance(data, dict):
        return None
    data['finished'] = dict(at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
                            tracker=tracker or '')
    (admin / STAMP).write_bytes((json.dumps(data, indent=2, sort_keys=True) + '\n').encode('utf-8'))
    return data


def finished_waiting(repo):
    """Finished worktrees still on disk, from the stamps alone (no git command per worktree)."""
    code, out = run_git(repo, 'rev-parse', '--git-common-dir')
    if code:
        return 0
    common = Path(out.strip())
    common = common if common.is_absolute() else Path(repo) / common
    count = 0
    try:
        admins = list((common / 'worktrees').iterdir())
    except OSError:
        return 0
    for admin in admins:
        stamp = read_json(admin / STAMP)
        if not isinstance(stamp, dict) or not stamp.get('finished'):
            continue
        try:
            gitfile = (admin / 'gitdir').read_text(encoding='utf-8').strip()
        except OSError:
            continue
        gitfile = Path(gitfile) if Path(gitfile).is_absolute() else admin / gitfile
        if gitfile.parent.is_dir():
            count += 1
    return count


def load_snapshot(path):
    """The agent-written list_sessions snapshot, read by the one family reader (orkest_family.read_snapshot).

    Rows keep this module's shape; `running`/`archived` are true only when the export says so, and `ids` holds
    every spelling of the session (app id with and without `local_`, CLI id) so liveness matches any of them."""
    import orkest_family
    snapshot = orkest_family.read_snapshot(path)
    if snapshot is None:
        return None
    return [dict(session=row['session'], ids=orkest_family.ids(row), cwd=row['cwd'] or '', branch=row['branch'] or '',
                 archived=row['archived'] is True, running=row['running'] is True, last=parse_time(row['last']))
            for row in snapshot['rows']]


def parse_time(value):
    if isinstance(value, (int, float)):
        return float(value) / (1000.0 if value > 1e11 else 1.0)
    if isinstance(value, str) and value:
        try:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def transcript_time(session, claude_home):
    projects = Path(claude_home) / 'projects'
    try:
        for folder in projects.iterdir():
            candidate = folder / (session + '.jsonl')
            if candidate.is_file():
                return candidate.stat().st_mtime
    except OSError:
        pass
    return None


def liveness(branch, worktree, snapshot, claude_home, now, roots=()):
    """Evidence about the owner of one branch/worktree, strongest source first.

    `roots` are this repository's checkouts; a session elsewhere on a same-named branch is not this lane's owner."""
    evidence, last, gone, live = [], [], False, False
    stamp = read_stamp(worktree) if worktree else None
    sessions = set()
    admin = admin_dir(worktree) if worktree else None
    if admin is not None:
        # Any harness touching the worktree (Codex, a terminal, an IDE) refreshes its index; the scan itself
        # runs with GIT_OPTIONAL_LOCKS=0, so it never does.
        try:
            last.append((admin / 'index').stat().st_mtime)
            evidence.append('worktree-index')
        except OSError:
            pass
    if stamp and stamp.get('session_id'):
        sessions.add(stamp['session_id'])
        evidence.append('stamp:' + stamp['session_id'][:8])
    if worktree:
        match = SCRATCHPAD.search(worktree)
        if match:
            sessions.add(match.group(1))
            scratch = Path(worktree)
            parent = scratch
            while parent.name and parent.name != 'scratchpad':
                parent = parent.parent
            if not parent.parent.exists():
                gone = True
                evidence.append('scratchpad-gone')
    for row in snapshot or []:
        in_repo = not row['cwd'] or not roots or any(row['cwd'] == r or row['cwd'].startswith(r + '/') for r in roots)
        here = branch and row['branch'] == branch and in_repo
        cwd =worktree and row['cwd'] and (norm(worktree) == row['cwd'] or row['cwd'].startswith(norm(worktree) + '/'))
        if here or cwd or row['session'] in sessions or set(row.get('ids') or ()) & set(sessions):
            if row['running']:
                live = True
                evidence.append('running:' + row['session'][:8])
            elif row['archived']:
                gone = True
                evidence.append('archived:' + row['session'][:8])
            if row['last']:
                last.append(row['last'])
    for session in sessions:
        stamp_time = transcript_time(session, claude_home)
        if stamp_time:
            last.append(stamp_time)
            evidence.append('transcript:' + session[:8])
    if live:
        gone = False
    return dict(live=live, gone=gone, last_activity=max(last) if last else None, evidence=evidence)


def dirty_state(path):
    """('clean'|'dirty'|'unknown') for a worktree; a timeout or error is never read as clean."""
    try:
        code, out = run_git(path, 'status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=none',
                            timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return 'unknown'
    return 'unknown' if code else ('dirty' if out.strip() else 'clean')


def classify(row, owner, wt, now, grace_s, idle_s, checked_out_here):
    """Returns (class, reason). Pure: all facts are in the arguments."""
    ahead = row['ahead']
    copies = bool(row.get('merged_as_copies'))
    merged = ahead == 0 or copies
    last = max(filter(None, [row.get('tip_time'), row.get('reflog_last'), owner['last_activity']])) if (
        row.get('tip_time') or row.get('reflog_last') or owner['last_activity']) else None
    age = (now - last) if last else None
    if checked_out_here:
        return 'KEEP', 'checked out in the main checkout'
    if row.get('remote_proof_error'):
        return 'KEEP', row['remote_proof_error']
    if owner['live']:
        return 'KEEP', 'owner is live (' + ', '.join(owner['evidence']) + ')'
    if wt and wt['locked']:
        return 'KEEP', 'worktree is locked'
    if wt and row.get('dirty') not in ('clean', 'unchecked'):
        return 'KEEP', 'worktree is ' + str(row.get('dirty', 'unknown')) + ': nothing is removed'
    created = row.get('reflog_created')
    if (created and now - created < grace_s) or (age is not None and age < grace_s):
        return 'KEEP', 'inside the %dh grace period' % (grace_s // 3600)
    if copies and row.get('local_only'):
        return 'KEEP', 'merged as copies, but trunk has %d commit(s) on no remote: push them first' % row['local_only']
    if merged and row.get('local_only'):
        return 'KEEP', 'merged, but %d commit(s) are on no remote: push or pin them first' % row['local_only']
    if merged:
        if wt and not owner['gone'] and owner['last_activity'] and now - owner['last_activity'] < idle_s:
            return 'KEEP', 'merged but its owner was active within %d days' % (idle_s // 86400)
        return 'REAP', 'merged into trunk' + (' as copies' if copies else '') + (', owner gone' if owner['gone'] else '') + (
            (', worktree clean' if row.get('dirty') == 'clean' else '') if wt else ', no worktree')
    if owner['gone']:
        return 'PARK', 'unmerged (+%d) and the owner is gone' % ahead
    if age is not None and age >= idle_s:
        return 'PARK', 'unmerged (+%d) and idle for %d days' % (ahead, int(age // 86400))
    return 'ASK', 'unmerged (+%d), owner idle %.1f days' % (ahead, (age or 0) / 86400.0)


def submodule_paths(repo):
    code, out = run_git(repo, 'config', '--file', '.gitmodules', '--get-regexp', r'^submodule\..*\.(path|branch)$')
    paths, branches = {}, {}
    for line in out.splitlines():
        key, _, value = line.partition(' ')
        name, _, field = key[len('submodule.'):].rpartition('.')
        (paths if field == 'path' else branches)[name] = value
    return [dict(path=paths[name], branch=branches.get(name)) for name in paths]


PIN_PROBLEMS = {
    'PIN_OFF_TRUNK': 'the pinned commit is not on %(trunk)s',
    'PIN_UNREACHABLE': 'the pinned commit is missing from the submodule',
    'CHECKOUT_DRIFT': 'the checkout is not the pinned commit (%(ahead)s ahead, %(behind)s behind)',
    'TRUNK_AHEAD': 'the pin is %(trunk_ahead)s commit(s) behind %(trunk)s',
}
OFF_TRUNK = ('PIN_OFF_TRUNK', 'PIN_UNREACHABLE', 'CHECKOUT_DRIFT')


def pin_check(repo, module):
    """One `doctor git` pin row from the cross-repo edge state, or None when the pin needs nothing."""
    import orkest_links
    sub = Path(repo) / module['path']
    if not (sub / '.git').exists():
        return None
    trunk = module.get('branch') or trunk_of(sub)[0]
    edge = dict(path=module['path'], kind='submodule', trunk=trunk)
    facts = orkest_links.state(repo, edge)
    problems = [name for name in facts['states'] if name in PIN_PROBLEMS]
    if not facts['pin'] or not problems:
        return None
    drift = facts['drift'] or {}
    values = dict(trunk=facts['trunk_ref'] or 'the trunk', ahead=drift.get('ahead', '?'), behind=drift.get('behind', '?'),
                  trunk_ahead=facts['trunk_ahead'])
    behind = facts['trunk_ahead'] if 'TRUNK_AHEAD' in problems else 0
    return dict(path=module['path'], pin=facts['pin'][:12], pin_full=facts['pin'], trunk=facts['trunk_ref'],
                states=facts['states'] + (['PIN_BEHIND'] if behind else []), behind=behind,
                off_trunk=any(name in OFF_TRUNK for name in problems), detail='; '.join(PIN_PROBLEMS[name] % values for name in problems))


def lane_merges(repo, trunk, count=200):
    code, out = run_git(repo, 'log', '--all', '--merges', '-n', str(count), '--format=%h%x09%s')
    found = []
    for line in out.splitlines():
        sha, _, subject = line.partition('\t')
        match = re.match(r"Merge (?:remote-tracking )?branch '([^']+)' into (\S+)", subject)
        if match and not protected(match.group(2), trunk) and not protected(re.sub(r'^origin/', '', match.group(1)), trunk):
            found.append(dict(commit=sha, merged=match.group(1), into=match.group(2)))
    return found


def scan_repo(repo, hint, snapshot, options, now, modern, claude_home):
    started = time.time()
    repo = Path(repo)
    result = dict(repo=str(repo), trunk=hint, rows=[], stale_worktrees=[], pins=[], lane_merges=[],
                  upstream_mismatch=[], unpushed=[], stashes=0, seconds=0.0, note=None)
    code, stash = run_git(repo, 'stash', 'list', '--format=%H')
    result['stashes'] = len(stash.split()) if code == 0 else 0
    code, listing = run_git(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads')
    if len(listing.split()) <= 1 and len(read_worktrees(repo)) <= 1:
        result['note'] = 'one branch, no linked worktrees: nothing to classify'
        result['seconds'] = round(time.time() - started, 2)
        return result
    trunk, trunk_ref = trunk_of(repo, hint)
    result['trunk'] = trunk
    if not trunk:
        result['note'] = 'no trunk branch found; nothing classified'
        return result
    code, common = run_git(repo, 'rev-parse', '--git-common-dir')
    common = (repo / common.strip()).resolve() if code == 0 else repo / '.git'
    trees = read_worktrees(repo)
    main_checkout, here = checkouts_to_keep(repo, trees)
    keep = {main_checkout, here} - {None}
    integration = lane_trunk_ref(repo, trunk, trunk_ref)
    refs = read_refs(repo, integration, modern)
    proof_error = None
    try:
        local = local_only_counts(repo, {name: row['sha'] for name, row in refs.items()})
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as error:
        local, proof_error = None, 'remote reachability unknown: ' + str(error)
    for name, row in refs.items():
        row['remote_proof_error'] = proof_error
        row['local_only'] = None if local is None else local.get(name, 0)
        if row['local_only'] and protected(name, trunk):
            result['unpushed'].append(dict(branch=name, commits=row['local_only']))
    result['unpushed'].sort(key=lambda item: item['branch'])
    # Copies are judged against the local trunk when there is one: a copy made here but not pushed yet is still a
    # copy, and the trunk's own unpushed count is what keeps the lane (its commits are redundant by patch-id).
    for name, row in refs.items():
        row['merged_as_copies'] = bool(not protected(name, trunk) and (row['ahead'] or 0) > 0
                                       and copies_in_trunk(repo, integration, name))
        if row['merged_as_copies']:
            row['local_only'] = None if local is None else local.get(trunk, 0)
    by_branch = {tree['branch']: tree for tree in trees if tree['branch'] and not tree['bare']}
    roots = {norm(tree['path']) for tree in trees} | keep
    for tree in trees:
        if tree['prunable']:
            result['stale_worktrees'].append(dict(path=tree['path'], branch=tree['branch'],
                                                  detail='the worktree folder is gone (git worktree prune)'))
    candidates = []
    for name, row in refs.items():
        if protected(name, trunk):
            continue
        tree = by_branch.get(name)
        row['reflog_created'], row['reflog_last'] = reflog_times(common, name)
        if tree is None and row['worktree']:
            tree = dict(path=row['worktree'], locked=False, prunable=False)
        row['_tree'] = tree
        if tree and not tree['prunable'] and norm(tree['path']) not in keep and Path(tree['path']).is_dir():
            candidates.append(name)
    # `git status` on a large worktree costs ~0.6 s, so the default pass skips it; --verify runs it in parallel
    # and --fix (a later release) always re-proves cleanliness right before it acts.
    for name in candidates:
        refs[name]['dirty'] = 'unchecked'
    if options.get('verify'):
        workers = int(options.get('jobs') or 8)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for name, state in zip(candidates, pool.map(lambda n: dirty_state(refs[n]['_tree']['path']), candidates)):
                refs[name]['dirty'] = state
    for name, row in sorted(refs.items()):
        if protected(name, trunk):
            continue
        tree = row['_tree']
        owner_path = tree['path'] if tree else None  # a vanished worktree still tells who owned it
        if tree and tree['prunable']:
            tree = None
        owner = liveness(name, owner_path, snapshot, claude_home, now, roots)
        if tree and 'dirty' not in row:
            row['dirty'] = 'clean'  # the main checkout or a missing folder has nothing to remove
        in_main = bool(tree) and norm(tree['path']) in keep  # the main checkout, or the one this scan runs in
        if row['ahead'] is None:
            row['ahead'] = 1  # unknown is never read as merged
        klass, reason = classify(row, owner, tree, now, options['grace_s'], options['idle_s'], in_main)
        if klass in ('REAP', 'PARK') and row.get('dirty') == 'unchecked':
            reason += '; worktree not yet checked clean (--verify)'
        result['rows'].append(dict(branch=name, **{'class': klass}, reason=reason, ahead=row['ahead'],
                                   local_only=row['local_only'], merged_as_copies=row['merged_as_copies'],
                                   worktree=tree['path'] if tree else None, dirty=row.get('dirty'),
                                   evidence=owner['evidence'], archived=owner['gone'] and any(e.startswith('archived') for e in owner['evidence']),
                                   last_activity=int(max(filter(None, [row['tip_time'], row.get('reflog_last'), owner['last_activity']]), default=0))))
        if row['upstream'] and row['upstream'] == trunk_ref:
            result['upstream_mismatch'].append(dict(branch=name, upstream=row['upstream'],
                                                    detail='a lane tracks the trunk: pushes and pulls hit it by accident'))
    result['lane_merges'] = lane_merges(repo, trunk)
    result['rows'].sort(key=lambda r: ({'REAP': 0, 'PARK': 1, 'ASK': 2, 'KEEP': 3}[r['class']], not r['archived'], r['branch']))
    result['seconds'] = round(time.time() - started, 2)
    return result


def repo_set(repo, options):
    """[(path, trunk hint)] for the repo, every submodule's real repo and the configured siblings."""
    config = read_json(Path(repo) / '.orkest/forks.json', {}) or {}
    repos = [(Path(repo), options.get('trunk') or config.get('trunk'))]
    for module in submodule_paths(repo):
        sub = Path(repo) / module['path']
        if (sub / '.git').exists():
            repos.append((sub, module['branch']))
    for name in list(config.get('siblings', [])) + list(options.get('sibling') or []):
        path = Path(name)
        path = path if path.is_absolute() else (Path(repo) / path).resolve()
        if (path / '.git').exists() or path.name.endswith('.git'):
            repos.append((path, None))
    seen, unique = set(), []
    for path, hint in repos:
        key = norm(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append((path, hint))
    return unique


def run(repo, options):
    started = time.time()
    now = float(options.get('now') or time.time())
    options = dict(options)
    options['grace_s'] = int(float(options.get('grace_hours') if options.get('grace_hours') is not None else GRACE_HOURS) * 3600)
    options['idle_s'] = IDLE_DAYS * 86400
    claude_home = options.get('claude_home') or os.environ.get('ORKEST_CLAUDE_HOME') or str(Path.home() / '.claude')
    snapshot = load_snapshot(options.get('session_report'))
    modern = git_version() >= (2, 41) and not options.get('no_ahead_behind')
    repos = repo_set(repo, options)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(repos))) as pool:
        reports = list(pool.map(lambda item: scan_repo(item[0], item[1], snapshot, options, now, modern, claude_home), repos))
    for report, (path, hint) in zip(reports, repos):
        if path != Path(repo):
            continue
        for module in submodule_paths(path):
            problem = pin_check(path, module)
            if problem:
                report['pins'].append(problem)
    counts = {name: sum(1 for report in reports for row in report['rows'] if row['class'] == name)
              for name in ('REAP', 'PARK', 'ASK', 'KEEP')}
    stale = sum(len(report['stale_worktrees']) for report in reports)
    return dict(action='doctor-git', read_only=True, repos=reports, summary=dict(counts, stale_worktrees=stale,
                pins=sum(1 for r in reports for pin in r['pins'] if pin['off_trunk']),
                pins_behind=sum(1 for r in reports for pin in r['pins'] if pin['behind']),
                stashes=sum(r['stashes'] for r in reports), lane_merges=sum(len(r['lane_merges']) for r in reports),
                upstream_mismatch=sum(len(r['upstream_mismatch']) for r in reports),
                unpushed=sum(len(r['unpushed']) for r in reports)),
                liveness_source='ccd-list-sessions' if snapshot is not None else 'stamps, scratchpads and reflog only',
                grace_hours=options['grace_s'] // 3600, git_ahead_behind=modern, verified_clean=bool(options.get('verify')), seconds=round(time.time() - started, 2))


def table(result):
    lines = []
    for report in result['repos']:
        lines.append('%s  trunk=%s  %.2fs%s' % (report['repo'], report['trunk'], report['seconds'],
                                                '  (' + report['note'] + ')' if report['note'] else ''))
        for row in report['rows']:
            unpushed = row.get('local_only')
            if row['class'] != 'KEEP':
                lines.append('  %-4s %-48s %s%s' % (row['class'], row['branch'], row['reason'],
                                                    ' [%d on no remote]' % unpushed if unpushed else ''))
            elif unpushed and 'on no remote' in row['reason']:
                lines.append('  %-4s %-48s %s' % (row['class'], row['branch'], row['reason']))
        for item in report.get('unpushed', []):
            lines.append('  LOCAL %s: %d commit(s) on no remote' % (item['branch'], item['commits']))
        for item in report['stale_worktrees']:
            lines.append('  STALE %s' % item['path'])
        if report.get('stashes'):
            lines.append('  STASH %d stash(es): `git stash list` shows them' % report['stashes'])
        for item in report['pins']:
            lines.append('  PIN  %s %s: %s' % (item['path'], item['pin'], item['detail']))
    for label, key in (('WOULD REMOVE', 'would_remove'), ('REMOVED', 'removed'), ('REFUSED', 'refused')):
        for item in result.get(key, []):
            lines.append('  %s %s%s%s' % ('PARTIAL' if item.get('partial') else label, item['branch'],
                                         ' (' + item['worktree'] + ')' if item.get('worktree') else '',
                                         ': ' + item['reason'] if key == 'refused' else ''))
    if result.get('would_remove'):
        lines.append('  run `doctor git --fix` to remove them; each is proven again first')
    summary = result['summary']
    lines.append('git: %d REAP, %d PARK, %d ASK, %d KEEP, %d stale worktrees, %d pins off trunk, %d pins behind trunk, '
                 '%d stashes, %d protected branches with commits on no remote' % (
        summary['REAP'], summary['PARK'], summary['ASK'], summary['KEEP'], summary['stale_worktrees'], summary['pins'],
        summary['pins_behind'], summary['stashes'], summary['unpushed']))
    return lines


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Owner stamp for hand-made worktrees')
    sub = parser.add_subparsers(dest='command', required=True)
    stamp = sub.add_parser('stamp')
    stamp.add_argument('worktree')
    stamp.add_argument('--session', required=True)
    stamp.add_argument('--harness', default='')
    stamp.add_argument('--branch', default='')
    stamp.add_argument('--tracker', default='')
    args = parser.parse_args(argv)
    print(json.dumps(stamp_owner(args.worktree, args.session, args.harness, args.branch, args.tracker)))
    return 0


if __name__ == '__main__':
    sys.exit(main())

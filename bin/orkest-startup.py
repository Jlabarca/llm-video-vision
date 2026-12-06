"""Native SessionStart observer and explicit local lifecycle upgrade entry."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I drops the script directory
orkest = orkest_upgrade = None


def load_runtime(root):
    """Import the harness modules; a file that does not parse becomes a stop that names it."""
    global orkest, orkest_upgrade
    try:
        import orkest
        import orkest_upgrade
    except SyntaxError as error:
        raise ValueError(parse_diagnosis(root, error)) from None


def parse_diagnosis(root, error):
    path = Path(error.filename or '')
    try:
        rel = path.resolve().relative_to(Path(root).resolve()).as_posix() if root else path.name
    except ValueError:
        rel = path.as_posix()
    where = '%s:%s: %s' % (rel, error.lineno, error.msg)
    try:
        stat = subprocess.run(['git', '-C', str(root), 'diff', '--numstat', 'HEAD', '--', rel], capture_output=True,
                              text=True, encoding='utf-8', errors='replace').stdout.split()
        diff = ('differs from HEAD by +%s/-%s lines' % (stat[0], stat[1])) if len(stat) >= 2 else 'matches HEAD'
    except OSError:
        diff = 'not compared with HEAD'
    return (where + '; ' + diff + '; the harness cannot load until it parses: inspect it, then '
            'git checkout -- ' + rel + " is the operator's choice")


def finished_line(root):
    """In the main checkout only: how many promoted worktrees are waiting for `doctor git --fix`."""
    try:
        import orkest_forks
        out = subprocess.run(['git', '-C', str(root), 'rev-parse', '--absolute-git-dir', '--git-common-dir'],
                             capture_output=True, text=True, encoding='utf-8', errors='replace').stdout.split('\n')
        git_dir, common = Path(out[0].strip()), Path(out[1].strip())
        common = common if common.is_absolute() else Path(root) / common
        if os.path.normcase(str(git_dir.resolve())) != os.path.normcase(str(common.resolve())):
            return None  # a linked worktree: cleanup is run from the main checkout
        count = orkest_forks.finished_waiting(root)
    except (OSError, ValueError, IndexError, ImportError):
        return None
    if not count:
        return None
    return '%d finished worktree(s) waiting: python bin/orkest.py doctor git --fix' % count


LIFECYCLE = ('status', 'plan', 'apply')


def lifecycle(argv):
    """The install/update machine contract: `status`, `plan` and `apply --plan-hash`, one JSON object on stdout.

    status and plan only read. apply recomputes the plan and writes only when its hash equals the one the
    person confirmed. Exit 0 when the command did what was asked, 2 when it was refused or blocked.
    """
    parser = argparse.ArgumentParser(prog='orkest-startup.py', description=lifecycle.__doc__)
    parser.add_argument('command', choices=LIFECYCLE)
    parser.add_argument('--repo', default=os.getcwd())
    parser.add_argument('--template')
    parser.add_argument('--json', action='store_true', help='accepted for clarity; output is always JSON')
    parser.add_argument('--overwrite', action='store_true', help='plan/apply: replace locally edited harness files')
    parser.add_argument('--plan-hash', help='apply: the plan_hash from the plan the person confirmed')
    parser.add_argument('--session')
    args = parser.parse_args(argv)
    template = args.template or Path(__file__).resolve().parent.parent
    try:
        root = subprocess.check_output(['git', '-C', args.repo, 'rev-parse', '--show-toplevel'],
                                       text=True, encoding='utf-8', stderr=subprocess.PIPE).strip()
        load_runtime(root)
        if args.command == 'status':
            result = orkest_upgrade.lifecycle_status(root, template, orkest)
        elif args.command == 'plan':
            result = orkest_upgrade.lifecycle_plan(root, template, orkest, overwrite=args.overwrite)
        else:
            if not args.plan_hash:
                raise ValueError('apply needs --plan-hash from the plan the person confirmed')
            session = args.session or orkest.session_id({}) or 'update-' + str(uuid.uuid4())
            result = orkest_upgrade.lifecycle_apply(root, template, args.plan_hash, orkest,
                                                    dict(session=session), overwrite=args.overwrite)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, 'stderr', None)
        result = dict(action=args.command, status='blocked', changed=False,
                      reason=(detail or str(error)).strip() if isinstance(detail, str) else str(error))
    print(json.dumps(result))
    refused = result.get('status') in ('blocked', 'plan-changed', 'conflict', 'consumer-readiness-required',
                                       'writer-active', 'git-operation')
    return 2 if refused else 0


def main(argv=None):
    # Native hook payloads are UTF-8 even when Windows' redirected Python default is CP1252.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] in LIFECYCLE:
        return lifecycle(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo')
    parser.add_argument('--template')
    parser.add_argument('--harness', choices=['claude-code', 'codex', 'grok'])
    parser.add_argument('--update', action='store_true')
    parser.add_argument('--initialize', action='store_true')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--dry', action='store_true')
    parser.add_argument('--session')
    args = parser.parse_args(argv)
    native = not (args.update or args.initialize)
    root = None
    try:
        payload = {}
        if native and not sys.stdin.isatty():
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
        cwd = args.repo or payload.get('workspaceRoot') or payload.get('cwd') or os.getcwd()
        root = subprocess.check_output(['git', '-C', cwd, 'rev-parse', '--show-toplevel'],
            text=True, encoding='utf-8', stderr=subprocess.PIPE).strip()
        load_runtime(root)
        session = (args.session or payload.get('session_id') or payload.get('sessionId') or
                   orkest.session_id({}))
        if not native and not session:
            # This is a real lifecycle transaction ID, never a claimed native agent session.
            session = 'update-' + str(uuid.uuid4())
        options = dict(session=session, execute=(native or args.execute) and not args.dry,
                       dry=args.dry, update=args.update or args.initialize, initialize=args.initialize, lane='interactive')
        result = orkest_upgrade.reconcile(root, args.template or Path(__file__).resolve().parent.parent,
                                          options, orkest)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        result = dict(action='upgrade', status='blocked', changed=False, reason=str(error))
    if not native:
        print(json.dumps(result))
        return 0 if result['status'] in ('complete', 'preview') else 2
    harness = args.harness or os.environ.get('ORKEST_ENGINE') or os.environ.get('GHOSTDEV_ENGINE')
    if harness == 'claude':
        harness = 'claude-code'
    context = 'Orkest startup: ' + result['status']
    if result.get('reason'):
        context += ' — ' + result['reason']
    if result.get('conflicts'):
        context += '; preserved local conflicts: ' + ', '.join(row['path'] for row in result['conflicts'])
    if root and orkest is not None:
        pointers = []
        for name in ('docs/orkest/handoffs', 'docs/handoffs'):
            try:
                directory = orkest.migration.checked_path(Path(root), name)
                if directory.is_dir():
                    for item in directory.iterdir():
                        relative = item.relative_to(Path(root)).as_posix()
                        checked = orkest.migration.checked_path(Path(root), relative)
                        if checked.is_file() and checked.suffix == '.md' and checked.name not in ('README.md', 'precompact-backstop.md'):
                            pointers.append((checked.stat().st_mtime, relative))
            except (ValueError, OSError):
                continue
        if pointers:
            context += '; Freshest handoff: ' + max(pointers)[1] + ' (pointer only; verify against Git when resuming)'
        waiting = finished_line(root)
        if waiting:
            context += '; ' + waiting
    if result['status'] == 'complete' and harness != 'claude-code':
        context += '; use the native refresh or next session if the current skill cache has not refreshed'
    if harness == 'grok':
        output = dict(systemMessage=context)
    else:
        specific = dict(hookEventName='SessionStart', additionalContext=context)
        if harness == 'claude-code':
            specific['reloadSkills'] = True
        output = dict(hookSpecificOutput=specific)
    print(json.dumps(output))
    return 0  # SessionStart is an observer, never a permission or feature-run gate.


if __name__ == '__main__':
    raise SystemExit(main())

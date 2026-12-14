"""Do not run a check again when nothing it covers has changed (GDE-33).

Every `verify` and `gate run` leaves two rows, at its start and at its end, in a ledger under `.git/orkest/reuse`. The
ledger file is named after the run's key: the content of the project, where it ran and the `--project` it stands for. A later
check asks for a pass of the same command under the same key and takes that run as its evidence.

Only a clean pass is ever taken: exit 0, at least one test passed, none failed, in error, skipped or retried, and the source
the same at its end as at its start. The latest run on a key decides, so a later failure cancels a pass. What the key cannot
describe (a remote address in the command, a service on a port, hidden edits, a file link out of the project) is not reused.

Markdown in `docs/` or beside the project's README is left out, which is what lets a tracker or notes commit keep the pass. It is
content like any other file when the plan owns it, a project file names it, or the project reads documents in a way that names
none (a `*.md` pattern, the `docs` folder, a listing): then every document counts. Read-only apart from the ledger; standard library only.
"""
import datetime
import hashlib
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SCHEMA = 1
MAX_AGE_H = 24  # a check may depend on the date or on something outside the project: yesterday's pass is run again
SLOW_S = 60
# Variables that name a session or a window and not how a test behaves. Anything else that differs runs the check again.
VOLATILE = re.compile(r'(ORKEST_|GHOSTDEV_|CLAUDE_CODE_|CLAUDE_(PROJECT|PLUGIN|SESSION|ENV|AGENT|EFFORT|PID)|'
                      r'(CODEX|GROK)_(?!.*(KEY|MODEL|URL))|AI_AGENT|WT_|VSCODE_|TERM_|XDG_SESSION_|=).*|CLAUDECODE|TERM|SESSIONNAME|'
                      r'STARSHIP_SESSION_KEY|DBUS_SESSION_BUS_ADDRESS|TRACEPARENT|TRACESTATE|_|PWD|OLDPWD|SHLVL|'
                      r'COLUMNS|LINES|PROMPT|PS1|WINDOWID|SSH_(CLIENT|CONNECTION|TTY|AUTH_SOCK)', re.I)
TESTISH = re.compile(r'(^|[/._-])(__tests__|tests?|specs?|e2e|conftest)([/._-]|$)', re.I)
MODULES = ('node_modules/.package-lock.json', 'node_modules/.modules.yaml', 'node_modules/.yarn-integrity',
           'node_modules/.yarn-state.yml')
# Ignored folders no test reads as its input: packages (their lockfile marks count), caches, reports, the harness's own runs.
OUTPUTS = {'node_modules', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.cache', '.vite', '.turbo', '.runs', '.ghostdev',
           'coverage', 'test-results', 'playwright-report', 'TestResults', '.nyc_output'}
MANY = 5000  # more ignored files than this are not looked at one by one: the check runs
digest = lambda value: hashlib.sha256(value if isinstance(value, bytes) else json.dumps(
    value, sort_keys=True, ensure_ascii=True).encode('ascii')).hexdigest()


class Unknown(ValueError):
    """Something the key cannot describe: the check runs again."""


def git(repo, *args, env=None, codes=(0,)):
    done = subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, env=env, timeout=120)
    if done.returncode not in codes:
        raise Unknown('git could not read the project')
    return done.stdout.decode('utf-8', 'surrogateescape')


def files(repo, head=None):
    """{path: 'mode blob'} of the working tree, new files included, or of the commit `head`. The index, the object store and
    the files are left as they are: the work happens in a temporary index and object folder."""
    if head:
        rows = git(repo, 'ls-tree', '-r', '-z', head).split('\0')
        return {name: meta.split()[0] + ' ' + meta.split()[2] for meta, name in (row.split('\t', 1) for row in rows if row)}
    if any(row[:1].islower() or row[:1] == 'S' for row in git(repo, 'ls-files', '-v', '-z').split('\0') if row):
        raise Unknown('edits of some files are hidden from Git')
    scratch = tempfile.mkdtemp(prefix='orkest-key-')
    try:
        where = lambda name: (Path(repo) / git(repo, 'rev-parse', '--git-path', name).strip()).resolve()
        index, objects = where('index'), where('objects')
        if index.is_file():
            shutil.copy2(str(index), os.path.join(scratch, 'index'))
        os.mkdir(os.path.join(scratch, 'objects'))
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(scratch, 'index'),
                   GIT_OBJECT_DIRECTORY=os.path.join(scratch, 'objects'), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects))
        git(repo, '-c', 'core.looseCompression=0', '-c', 'core.safecrlf=false', 'add', '-A', '--', ':/', env=env)
        found = {}
        for row in git(repo, 'ls-files', '-s', '-z', env=env).split('\0'):
            if row:
                meta, name = row.split('\t', 1)
                mode, blob, stage = meta.split()
                if stage != '0':
                    raise Unknown('a merge is not finished')
                found[name] = mode + ' ' + blob
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    root = Path(repo).resolve()
    for name, meta in found.items():
        if meta.startswith('120000') and (root / name).is_symlink():
            target = (root / name).resolve()
            if target != root and root not in target.parents:
                raise Unknown('a link leads out of the project: ' + name)
        if meta.startswith('160000') and (root / name / '.git').exists() and git(root / name, 'status', '--porcelain').strip():
            raise Unknown('the submodule ' + name + ' has uncommitted edits')
    return found


def shipped(repo):
    """The files the harness installed: what they say about documents is not the project's."""
    try:
        names = set(json.loads((Path(repo) / 'orkest-upgrade.json').read_text(encoding='utf-8'))['managed'])
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    return names | {'orkest-upgrade.json', 'orkest-native-acceptance.json'}


def may_leave_out(path):
    """Markdown in `docs/` or at the top, and the helper's own files. Markdown elsewhere is product content: a page, a prompt."""
    return bookkeeping(path) or path.lower().endswith('.md') and ('/' not in path or path.startswith('docs/'))


def bookkeeping(path):
    """The files this helper writes itself. A scan of every document does not bring them in, only their name or folder does."""
    return (path.startswith('docs/orkest/') and (path.endswith('.md') or path.startswith('docs/orkest/qa/'))) or path in ('docs/CONTEXT.md', 'docs/TODO.md', 'docs/ROADMAP.md', 'docs/PROJECT.md')


def scripts_run(repo, argv, found, head=None):
    """The words of `argv` and the text of each package script it can reach."""
    scripts = {}
    for name in found:
        if posixpath.basename(name) == 'package.json' and (head or (Path(repo) / name).is_file()):
            try:
                text = git(repo, 'show', head + ':' + name) if head else (Path(repo) / name).read_text(encoding='utf-8')
                for key, body in (json.loads(text).get('scripts') or {}).items():
                    scripts.setdefault(key, []).append(str(body))
            except (OSError, ValueError, AttributeError):
                raise Unknown('a package.json cannot be read')
    text, seen = ' '.join(map(str, argv)), set()
    while True:
        more = {key for key in scripts if key not in seen and re.search(r'(?<![\w:-])' + re.escape(re.sub(r'^(pre|post)(?=.)', '', key)) +
                                                                       r'(?![\w:-])', text)}
        if not more:
            return text
        seen |= more
        text += ' ' + ' '.join(body for key in more for body in scripts[key])


def named_documents(repo, documents, runtime, head=None, argv=(), found=()):
    """The documents a check may read: those a project file names, or every one when a file reads them without a name (the
    helper's own bookkeeping still only by name)."""
    every = False
    if re.search(r'\.md\b|\bdocs\b|prettier|markdownlint|remark|mkdocs|docusaurus|vitepress', scripts_run(repo, argv, found, head), re.I):
        every = True
    pattern = r'[[:alnum:]_.*/%{}$-]*\.md([^[:alnum:]_]|$)|docs/[[:alnum:]_.*/%{}$-]*|[\'"`](\./|\.\./)*docs[\'"`]|ls-files|ls-tree'
    rows = git(repo, 'grep', *([] if head else ['--untracked']), '-I', '-n', '-o', '-z', '-i', '-E', '-e', pattern, *([head] if head else []),
               '--', ':/', ':(exclude,icase)*.md', codes=(0, 1))
    ours, lines = shipped(repo), {}
    for row in rows.splitlines():
        parts = row.split('\0')
        if len(parts) < 3:
            continue
        path = parts[0][len(head) + 1:] if head and parts[0].startswith(head + ':') else parts[0]
        if path not in ours and not path.startswith('docs/orkest/') and not re.fullmatch(r'\.\w+ignore|\.gitattributes|CODEOWNERS', posixpath.basename(path)):
            lines.setdefault((path, parts[1]), []).append(re.sub(r'(?i)(\.md)[^\w]$', r'\1', parts[2]).strip('\'"`').casefold())
    names, folders = set(), set()
    for words in lines.values():
        exact = {posixpath.basename(word) for word in words if re.fullmatch(r'[\w./-]*[\w-]\.md', word)}
        names |= exact
        for word in words:
            if re.fullmatch(r'[\w./-]*[\w-]\.md', word):
                continue
            folder = re.match(r'docs/((?:[\w.-]+/)*[\w-]+)/?(?:\*+(?:/\*)?(?:\.md)?)?$', word)
            if folder:
                folders.add('docs/' + folder.group(1))
            elif re.fullmatch(r'docs/[\w./-]+\.\w+', word.rstrip('.')):
                names.add(posixpath.basename(word.rstrip('.')))
                folders.add(word.rstrip('.'))  # or a folder with a dot in its name
            elif not (exact and word.strip('./') == 'docs'):
                every = True
    return {path for path in documents if every and not bookkeeping(path) or path.casefold().endswith(tuple(names)) or
            any(path.casefold().startswith(folder + '/') or path.casefold() == folder for folder in folders)}


def program_mark(repo, word, found):
    """Which program `word` starts: its path, size and date; '' for a file Git keeps in the project (its content says it)."""
    program = shutil.which(word) or (str(Path(repo) / word) if (Path(repo) / word).is_file() else None)
    if not program:
        return 'missing'
    path, root = Path(program), Path(repo).resolve()
    if root in path.resolve().parents and path.resolve().relative_to(root).as_posix() in found:
        return ''
    info = path.resolve().stat()
    mark = [str(path.resolve()), info.st_size, info.st_mtime_ns]
    if re.match(r'(python|py|pytest)', path.name, re.I):  # what `pip install` changed
        for folder in [path.parent / 'Lib/site-packages', path.parent.parent / 'Lib/site-packages', *path.parent.parent.glob('lib/python*/site-packages'),
                       *path.resolve().parent.glob('Lib/site-packages'), *path.resolve().parent.parent.glob('lib/python*/*-packages')]:
            if folder.is_dir():
                mark.append([str(folder), folder.stat().st_mtime_ns])
    return mark


def surroundings(repo, argv, runtime, found=()):
    """The machine, the variables and the programs a check runs with. Values are only ever kept as a digest."""
    programs = {words[0] for part in runtime.split_chain(argv) if part for words in [part]}
    programs |= {words[0] for _, words in runtime.command_steps(argv) if words}
    if any(runtime.program(word) in runtime.NODE_TOOLS + ('npx',) for word in programs):
        programs.add('node')
    return digest([platform.platform(), platform.machine(), platform.node(),
                   sorted((name, value.encode('utf-8', 'surrogateescape').hex()) for name, value in os.environ.items()
                          if not VOLATILE.fullmatch(name)),
                   {word: program_mark(repo, word, found) for word in sorted(programs) if word != 'cd'}])


def installed(repo, found):
    """`left_by_hand`, or '?' when there is too much of it to compare: then only a pass in a fresh clone stands for a check here."""
    try:
        return left_by_hand(repo, found)
    except OverflowError:
        return '?'


def left_by_hand(repo, found):
    """What the working folder has that a clone of it does not: installed packages, ignored files, line endings on disk."""
    root, marks = Path(repo), {}
    for folder in sorted({posixpath.dirname(name) for name in found if posixpath.basename(name) == 'package.json'}):
        for name in MODULES:
            path = root / folder / name
            if path.is_file():
                marks[posixpath.join(folder, name)] = digest(path.read_bytes())

    def mark(path):
        info = path.stat()
        marks[path.relative_to(root).as_posix()] = [info.st_size, info.st_mtime_ns]
        if len(marks) > MANY:
            raise OverflowError
    for name in git(repo, 'ls-files', '-o', '-i', '--exclude-standard', '--directory', '-z').split('\0'):
        path = root / name
        if not name or OUTPUTS.intersection(name.split('/')) or name.endswith('.pyc'):
            continue
        if path.is_file():
            mark(path)
        for base, inner, names in os.walk(str(path)) if path.is_dir() else ():
            if 'pyvenv.cfg' in names:  # a virtual environment: what pip changed
                mark(Path(base) / 'pyvenv.cfg')
                for packages in [Path(base) / 'Lib/site-packages', *Path(base).glob('lib/python*/site-packages')]:
                    if packages.is_dir():
                        marks[packages.relative_to(root).as_posix()] = [packages.stat().st_mtime_ns]
                inner[:] = []
                continue
            inner[:] = [one for one in inner if one not in OUTPUTS]
            for one in names:
                if (Path(base) / one).is_file() and not one.endswith('.pyc'):
                    mark(Path(base) / one)
    endings = [row for row in git(repo, 'ls-files', '--eol', '-z').split('\0') if re.search(r'\sw/(crlf|mixed)\s', row) and
               row.split('\t', 1)[1] in found]
    return digest([marks, endings])


def steps_of(repo, argv, runtime):
    """A command as comparable steps: one program name per tool, paths into the checkout relative, quiet flags dropped. A
    variable set inside the command (`CI=1 npm test`) is part of each step."""
    sets = [word for part in runtime.split_chain(argv) for word in re.findall(r'(?:^|[\s;&|(])([A-Za-z_]\w*=[^\s;&|)]*)', ' '.join(part))]
    return [json.dumps([folder, runtime.program(words[0])] + [word for word in words[1:] if word not in runtime.QUIET_FLAGS] +
                       ([sets] if sets else []), ensure_ascii=False)
            for folder, words in runtime.command_steps(runtime.inside(repo, argv))]


def outside(repo, argv, runtime):
    """A word of the command that is a file or folder outside the project, programs apart, or None."""
    root = Path(repo).resolve()
    out = lambda path: path != root and root not in path.parents and path.exists()
    for folder, words in runtime.command_steps(argv):  # each `cd` is followed
        base = (root / folder).resolve()
        if folder.startswith('~') or out(base):
            return folder
        for word in [piece for word in words[1:] for piece in [word] + re.split(r'[\s=;&|"\'()]+', word)]:
            if re.match(r'([A-Za-z]:)?[\\/]|\.\.([\\/]|$)', word) and out((base / word).resolve()):
                return word
    return None


def describe(repo, argv, project, runtime, fresh=False, owned=(), requires=None):
    """What a run of `argv` is, or {'why': ...} when it cannot be said for sure. Never raises: then the check just runs."""
    try:
        if any(re.search(r'\w+://(?!localhost\b|127\.0\.0\.1\b|\[::1\])', str(word)) for word in argv):
            raise Unknown('the command names an address outside the project')
        if (requires or {}).get('ports'):
            raise Unknown('the phase needs a service on a port')
        head = git(repo, 'rev-parse', 'HEAD').strip() if fresh else None
        found = files(repo, head)
        if outside(repo, argv, runtime):
            raise Unknown('the command names a path outside the project')
        documents = {name for name in found if may_leave_out(name)}
        kept = (documents & set(owned)) | named_documents(repo, documents, runtime, head, argv, found)
        found = {name: found[name] for name in found if name not in documents or name in kept}
        content = digest(sorted(found.items()))
        return dict(key=digest([SCHEMA, str(project or '.'), content, surroundings(repo, argv, runtime, found)])[:40],
                    steps=steps_of(repo, argv, runtime), project=str(project or '.'), fresh=bool(fresh), owned=sorted(owned),
                    place=None if fresh else installed(repo, found))
    except Unknown as error:
        return dict(why=str(error), steps=[], fresh=bool(fresh))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dict(why='the project could not be described (' + type(error).__name__ + ')', steps=[], fresh=bool(fresh))


def ledger(repo, key, runtime):
    return runtime.metadata(repo) / 'reuse' / (key + '.ndjson')


def append(repo, want, row, runtime):
    path = ledger(repo, want['key'], runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), 'ab') as handle:
        handle.write((json.dumps(row, ensure_ascii=True) + '\n').encode('ascii'))


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def began(repo, want, ident, kind, runtime):
    """Say that a run started. One that never says it ended is not a pass, and hides the passes before it. Returns False when
    that could not be written: such a run must not be recorded as a pass either."""
    if not want.get('key'):
        return False
    try:
        append(repo, want, dict(event='start', id=ident, kind=kind, at=utcnow().isoformat(), steps=want['steps'], fresh=want['fresh'],
                                place=want['place']), runtime)
        return True
    except OSError:
        return False


def clean(result, output):
    """Why a finished run is not a pass that another check may take, or ''."""
    count = lambda key: result.get(key) or 0
    if result.get('exit_code') != 0:
        return 'exit code %s' % result.get('exit_code')
    if count('failed') or count('errors'):
        return 'it had failures'
    if count('skipped') or count('native_skipped'):
        return 'it skipped tests'
    if count('passed') <= 0:
        return 'it passed no test'
    output = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', output)
    if 'TIERS PARTIAL' in output or re.search(r'(?mi)\b[1-9]\d* (flaky|reruns?|retried|retries)\b|\(retry x\d+\)|\(retry #\d+\)', output):
        return 'it was partial or retried'
    return ''


def joined(argv, runtime):
    return [part for part in runtime.split_chain(argv) if not (part[:1] == ['cd'] and len(part) == 2)]


def parts(argv, output, runtime):
    """[(step index, output)] of the commands a `&&` joined, or [] when output and steps cannot be paired for sure."""
    if runtime.CHAIN not in argv:
        return []
    ran = joined(argv, runtime)
    pieces = re.split(r'(?m)^orkest gate runs: .*\r?\n', output)[1:]
    if len(pieces) != len(ran) or any(runtime.script_parts(part) for part in ran) or len(runtime.command_steps(argv)) != len(ran):
        return []
    return list(enumerate(pieces))


def ended(repo, want, ident, result, output, runtime, argv=None, project=None, why=''):
    """Record how a run ended. `result` is its exit code and counts; `why` a reason it does not count."""
    if not want.get('key'):
        return
    try:
        why = why or clean(result, output)
        if not why and argv and runtime.CHAIN in argv and len(re.findall(r'(?m)^orkest gate runs: ', output)) != len(joined(argv, runtime)):
            why = 'its log does not show every command of the chain'
        if not why and not want['fresh']:
            after = describe(repo, argv or [], want['project'], runtime, owned=want['owned']) if argv else want
            if after.get('key') != want['key'] or after.get('place') != want['place']:
                why = 'the project changed while it ran'
        row = dict(event='end', id=ident, at=utcnow().isoformat(), why=why)
        if not why and argv:
            row['parts'] = {str(at): runtime.test_counts(text) for at, text in parts(argv, output, runtime)}
        append(repo, want, row, runtime)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # no end row: the next check runs


def origin(repo, row, runtime):
    """(record, output) of the run a row stands for, read again from where that run wrote it, or None."""
    folder = runtime.metadata(repo)
    try:
        if row['kind'] == 'gate':
            place = folder / 'gates' / row['id']
            record = json.loads(runtime.migration.read_text(place / 'verdict.json'))
            output = (place / 'output.log').read_bytes()
            if (record.get('outcome') != 'pass' or not record.get('qualifying') or record.get('reused_from') or
                    hashlib.sha256(output).hexdigest() != record.get('log_sha256') or bool(record.get('fresh')) != row['fresh']):
                return None
            return record, output.decode('utf-8', errors='replace')
        record = json.loads(runtime.migration.read_text(folder / 'receipts' / (row['id'] + '.json')))
        if not record.get('accepted') or record.get('expected') != 'green' or record.get('reused_from') or row['fresh']:
            return None
        return record, record.pop('output')
    except (OSError, ValueError, KeyError):
        return None


def find(repo, want, runtime):
    """(the pass that stands for `want`, why there is none). The pass: id, kind, at, commit, fresh, output, counts."""
    if not want.get('key'):
        return None, want.get('why') or 'the check cannot be described'
    try:
        rows = [json.loads(line) for line in ledger(repo, want['key'], runtime).read_text(encoding='ascii').splitlines() if line]
    except FileNotFoundError:
        return None, 'it has not run on this content'
    except (OSError, ValueError):
        return None, 'the record of earlier runs cannot be read'
    ends = {row['id']: row for row in rows if row['event'] == 'end'}
    order = {row['id']: at for at, row in enumerate(rows) if row['event'] == 'end'}
    steps = {row['id']: set(row['steps']) for row in rows if row['event'] == 'start'}
    bad = max([at for ident, at in order.items() if ends[ident]['why'] and set(want['steps']) <= steps.get(ident, set())], default=-1)
    for row in reversed([row for row in rows if row['event'] == 'start' and set(want['steps']) <= set(row['steps'])]):
        end = ends.get(row['id'])
        if not end:
            return None, 'the last run, ' + row['id'] + ', did not end'
        if end['why']:
            return None, 'the last run, ' + row['id'] + ', does not count: ' + end['why']
        if bad > order[row['id']]:
            return None, 'a run that ended after it does not count'
        if want['fresh'] and not row['fresh']:
            continue  # a pass in the working folder says nothing about a clone, and takes nothing back either
        if not want['fresh'] and not row['fresh'] and (row['place'] != want['place'] or want['place'] == '?'):
            continue  # other installed packages or local settings
        if utcnow() - datetime.datetime.fromisoformat(end['at']) > datetime.timedelta(hours=MAX_AGE_H):
            return None, 'the last pass is older than %d hours' % MAX_AGE_H
        known = origin(repo, row, runtime)
        if not known:
            return None, 'the record of run ' + row['id'] + ' is gone or does not say it passed'
        record, output = known
        argv = record.get('argv') or record.get('command')
        if row['steps'] == want['steps']:
            counts = runtime.chain_counts(argv, output)
        else:
            pieces, taken = dict(parts(argv, output, runtime)), []
            for step in want['steps']:
                at = row['steps'].index(step)
                if at not in pieces:
                    return None, 'run ' + row['id'] + ' does not say how this command alone ended'
                taken.append(pieces[at])
            counts = runtime.add_counts([runtime.test_counts(text) for text in taken])
            output = taken[0] if len(taken) == 1 else ''.join('orkest gate runs: %s\n%s' % pair for pair in zip(want['steps'], taken))
        why = clean(dict(counts, exit_code=0), output)
        if why:
            return None, 'run ' + row['id'] + ' does not count for this command: ' + why
        return dict(id=row['id'], kind=row['kind'], at=end['at'], commit=record.get('commit') or record.get('head_at_start'),
                    fresh=row['fresh'], output=output, counts=counts, duration_s=record.get('duration_s')), ''
    return None, 'it has not run on this content' + (' in a fresh clone' if want['fresh'] else '')


def named(found):
    """What a receipt or verdict keeps of the run it was taken from."""
    return {key: found[key] for key in ('id', 'kind', 'at', 'commit', 'fresh', 'duration_s')}


# --- A box is checked with the tests it affects ---------------------------------------------------------------------------


def durations(repo, runtime):
    try:
        found = json.loads((runtime.metadata(repo) / 'reuse' / 'durations.json').read_text(encoding='utf-8'))
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def remember_duration(repo, argv, seconds, runtime):
    try:
        path = runtime.metadata(repo) / 'reuse' / 'durations.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        runtime.save_json(path, dict(durations(repo, runtime), **{digest(steps_of(repo, argv, runtime)): round(seconds, 1)}))
    except (OSError, ValueError):
        pass


def names_tests(repo, argv, runtime):
    """True when a command says which tests to run: a test file, a Python test name, or a filter."""
    for folder, words in runtime.command_steps(runtime.inside(repo, argv)):
        tool, rest = runtime.python_step(words)
        if runtime.program(words[0]) in runtime.NODE_TOOLS:
            if '--' in words and any(not word.startswith('-') for word in words[words.index('--') + 1:]):
                return True
            rest = words[2:]
        elif runtime.program(words[0]) == 'node' and '--test' not in words:
            script = next((at for at, word in enumerate(words[1:], 1) if not word.startswith('-')), len(words))
            rest = words[script + 1:]
        shell = runtime.program(words[0]) in runtime.SHELLS and rest[:1] and not rest[0].startswith('-')
        if tool == 'script' or shell:  # the runner's own name says nothing: what follows it does
            rest = rest[1:]
            if tool == 'script' and runtime.step_targets((folder, ['python', '-m', 'unittest'] + rest))[0]:
                return True
        elif tool in runtime.TEST_RUNNERS and any(
                not (Path(repo) / name.replace('.', '/')).is_dir() for name in runtime.step_targets((folder, words))[0]):
            return True
        plain = [word for word in rest if not word.startswith('-')]
        tool = runtime.program(words[0])
        if tool == 'cargo' and plain[:1] == ['test'] and plain[1:]:
            return True
        if tool == 'npx' and plain[:1] in (['jest'], ['vitest']) and [word for word in plain[1:] if word != 'run']:
            return True
        for word in rest:
            if re.match(r'(-k|-t|-g|-run|--run|--tests|--grep|--filter|--testNamePattern|--testPathPattern|--test-name-pattern)', word):
                return True
            path = Path(repo) / folder / word.split('::')[0].split(':')[0]
            if not word.startswith('-') and '.' in posixpath.basename(word) and not path.is_dir() and TESTISH.search(word):
                return True
    return False


def affected_tests(repo, paths, runtime, limit=12):
    """The tests that change with `paths`: the test files among them, and those that name a changed file."""
    tests, stems = [], set()
    for path in sorted(paths):
        if TESTISH.search(path):
            tests.append(path)
        elif not runtime.is_doc_path(path):
            stems.add(re.sub(r'\..*$', '', posixpath.basename(path)))
    stems = sorted(stem for stem in stems if len(stem) > 2 and stem not in ('index', 'main', '__init__'))
    if stems:
        try:
            found = git(repo, 'grep', '--untracked', '-I', '-l', '-w', '-F', *[word for stem in stems for word in ('-e', stem)], '--', ':/',
                        codes=(0, 1)).splitlines()
        except (Unknown, OSError, subprocess.SubprocessError):
            found = []
        tests += [path for path in found if TESTISH.search(path) and not runtime.is_doc_path(path) and path not in tests]
    return tests[:limit]

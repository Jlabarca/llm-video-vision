"""Durable verification gates: a detached run, an atomic verdict, nothing to poll.

A long check is started with `orkest.py gate run` and finishes into `verdict.json` even when the
session that started it dies or compacts. The agent waits with one blocking `gate wait` and reports the
verdict. Stdlib only; verdict and run files are written as bytes through an atomic replace.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))  # python -I and PYTHONSAFEPATH drop the script directory
from orkest_core import python_name  # noqa: E402

HEARTBEAT_S = 5
LOST_AFTER_S = 15
DEFAULT_DEADLINE_S = 1800
DEFAULT_WAIT_S = 240
NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,40}')
OUTCOMES = ('pass', 'fail', 'not-qualifying', 'timeout', 'idle-timeout', 'killed', 'supervisor-lost', 'spawn-error')


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


REPLACE_ATTEMPTS = 8  # Windows refuses a replace while a reader holds the target open; it clears in milliseconds


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex[:6] + '.tmp')
    temp.write_bytes(data)
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(str(temp), str(path))
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.05 * (attempt + 1))


def write_json(path, value):
    write_atomic(path, (json.dumps(value, indent=2, sort_keys=True) + '\n').encode('utf-8'))


def load(path):
    try:
        return json.loads(Path(path).read_bytes().decode('utf-8'))
    except (OSError, ValueError):
        return None


def gates_root(repo, runtime):
    return runtime.metadata(repo) / 'gates'


def proc_start(pid):
    """An opaque creation stamp of a process, or None when unknown: the same pid with another stamp is another process."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            ok = ctypes.windll.kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                                        ctypes.byref(kernel), ctypes.byref(user))
            ctypes.windll.kernel32.CloseHandle(handle)
            return (created.dwHighDateTime << 32) | created.dwLowDateTime if ok else None
        except (OSError, AttributeError):
            return None
    try:
        return int(Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def pid_alive(pid, start=None):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if start is not None and proc_start(pid) not in (None, start):
        return False  # the pid now belongs to a different process
    if os.name == 'nt':
        # os.kill(pid, 0) would terminate the process on Windows; ask the OS instead.
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid, start=None):
    if not isinstance(pid, int) or pid <= 0:
        return
    if start is not None and proc_start(pid) not in (None, start):
        return  # never signal a recycled pid
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(pid)], capture_output=True)
        return
    import signal
    for target in (lambda: os.killpg(pid, signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
        try:
            target()
            return
        except (ProcessLookupError, PermissionError, OSError):
            continue


def diff_hash(repo):
    """Hash of tracked changes against HEAD: moves when source is edited during a run."""
    result = subprocess.run(['git', '-C', str(repo), 'diff', 'HEAD', '--no-ext-diff', '--binary'], capture_output=True)
    return hashlib.sha256(result.stdout).hexdigest() if result.returncode == 0 else ''


def is_ancestor(repo, first, second):
    """True when commit `first` is an ancestor of (or equal to) `second`."""
    try:
        return subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', first, second],
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def head_of(repo, attempts=5):
    """HEAD, or '' when Git cannot answer. A loaded machine can fail one spawn; never read that as a move."""
    for attempt in range(attempts):
        try:
            result = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                                    timeout=60)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.2 * (attempt + 1))
    return ''


def skips_of(counts):
    """Skips charged to the budget: native skips, not expected failures (an xfail is a known state)."""
    return counts.get('native_skipped', counts.get('skipped', 0))


def classify(code, counts, strict, skip_budget, deadline_hit=False, idle_hit=False, killed=False,
             head_moved=False, tree_moved=False, partial=False, head_unknown=False):
    """(outcome, qualifying, reasons). Only `pass` qualifies; a skip beyond the budget never does."""
    if killed:
        return 'killed', False, ['cancelled']
    if deadline_hit:
        return 'timeout', False, ['wall-deadline']
    if idle_hit:
        return 'idle-timeout', False, ['no-output-within-idle-limit']
    if code != 0 or counts.get('failed', 0) or counts.get('errors', 0):
        reasons = []
        if code != 0:
            reasons.append('exit-code-%s' % code)
        return 'fail', False, reasons
    reasons = []
    if strict:
        if counts.get('passed', 0) <= 0:
            reasons.append('no-passing-tests')
        if skips_of(counts) > skip_budget:
            reasons.append('skipped-%d-over-budget-%d' % (skips_of(counts), skip_budget))
        if partial:
            reasons.append('partial-run-reused-or-subset-results')
    if head_unknown:
        reasons.append('head-unreadable-at-end')  # unproven, not moved: rerun the gate
    elif head_moved:
        reasons.append('head-moved')
    if tree_moved:
        reasons.append('source-changed-during-run')
    if reasons:
        return 'not-qualifying', False, reasons
    return 'pass', True, []


def read_log(rundir, limit=8 * 1024 * 1024):
    path = rundir / 'output.log'
    try:
        size = path.stat().st_size
        with path.open('rb') as handle:
            if size > limit:
                handle.seek(size - limit)
            return handle.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


FAILURES_SHOWN = 200
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def log_lines(rundir):
    """Every line of the whole log, unlike `read_log`: a failure can be far above its last 8 MB."""
    try:
        with (rundir / 'output.log').open('rb') as handle:
            for raw in handle:
                yield raw.decode('utf-8', errors='replace')
    except OSError:
        return


def failed_names(lines):
    """Names of the failed and errored tests in runner output, each once, in order: unittest, pytest, vitest, jest,
    Playwright and dotnet test."""
    names = {}
    ruled = pytest = playwright = False
    jest = None  # the file of the jest block being read
    for line in lines:
        line = ANSI.sub('', line).rstrip()
        match = ruled and re.match(r'(?:FAIL|ERROR|UNEXPECTED SUCCESS): (.+)$', line)
        ruled = line == '=' * 70
        if match:
            names[match.group(1)] = None
        if re.match(r'=+ short test summary info =+$', line):
            pytest = True
        elif pytest and re.search(r'\b(passed|failed|errors?|skipped)\b.* in [\d.]+s\b', line) and \
                not re.match(r'(FAILED|ERROR) ', line):
            pytest = False
        elif pytest:
            match = re.match(r'(?:FAILED|ERROR) (.+?)(?: - .*)?$', line)
            if match:
                names[match.group(1)] = None
        if re.match(r'\s+\d+ failed$', line):
            playwright = True
        elif playwright:
            match = re.match(r'\s{4,}(\S.* \u203a .*?)[ \u2500-]*$', line)
            if match:
                names[match.group(1)] = None
            else:
                playwright = False
        match = re.match(r' FAIL  (.+ (?:> .+|\[ .+ \]))$', line)  # vitest
        if match:
            names[match.group(1)] = None
        match = re.match(r'(?:FAIL|PASS) +(\S+\.[cm]?[jt]sx?)(?: \(.*\))?$', line.lstrip())
        if match:
            jest = match.group(1)
        match = jest and re.match(r'  \u25cf (.+)$', line)
        if match and match.group(1) != 'Console':
            names[jest if match.group(1) == 'Test suite failed to run' else '%s > %s' % (jest, match.group(1))] = None
        match = re.match(r'  Failed (.+) \[(?:< )?\d[^\]]*\]$', line)  # dotnet test
        if match:
            names[match.group(1)] = None
    return list(names)


def failure_report(lines, counts, code, finished, log):
    """The `failures` keys of a verdict. An empty list means nothing failed; unknown names are None with a note."""
    names = failed_names(lines)
    counted = counts.get('failed', 0) + counts.get('errors', 0)
    notes = []
    if not names:
        if finished and code == 0 and not counted:
            return dict(failures=[], failures_total=0, failures_note=None)
        return dict(failures=None, failures_total=None, failures_note='failed test names are unknown: none recognised in '
                    'the output of this run; read the log %s' % log)
    if not finished:
        notes.append('the run did not finish, so the list may be incomplete')
    if len(names) > FAILURES_SHOWN:
        notes.append('cut: the first %d of %d names' % (FAILURES_SHOWN, len(names)))
    if len(names) != counted:
        notes.append('%d names found but the runner summary counted %d failed or errored' % (len(names), counted))
    return dict(failures=names[:FAILURES_SHOWN], failures_total=len(names),
                failures_note='; '.join(notes) + '; read the log %s' % log if notes else None)


def log_digest(rundir):
    digest = hashlib.sha256()
    try:
        with (rundir / 'output.log').open('rb') as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b''):
                digest.update(chunk)
    except OSError:
        pass
    return digest.hexdigest()


def write_verdict(rundir, verdict):
    """Write verdict.json exactly once. False when another writer got there first."""
    target = rundir / 'verdict.json'
    if target.exists():
        return False
    record_end(rundir, verdict)  # before the verdict: who waits for it then finds the slot free and the pass recorded
    lock = rundir / 'verdict.json.lock'
    try:
        handle = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            if time.time() - lock.stat().st_mtime > 10 and not target.exists():
                lock.unlink()  # a writer died between taking the lock and writing
                return write_verdict(rundir, verdict)
        except OSError:
            pass
        return False
    try:
        os.close(handle)
        if target.exists():
            return False
        write_json(target, verdict)
        return True
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def record_end(rundir, verdict):
    """Tell the reuse ledger how this gate ended (GDE-33). Without the row, its run is never taken for another check."""
    meta = load(rundir / 'run.json') or {}
    if not meta.get('reuse') or verdict.get('reused_from'):
        return
    try:
        import orkest
        import orkest_reuse
        repo, text = Path(meta['cwd']), (rundir / 'output.log').read_bytes().decode('utf-8', errors='replace')
        orkest_reuse.ended(repo, meta['reuse'], meta['id'], dict(verdict.get('counts') or {}, exit_code=verdict.get('exit_code')),
                           text, orkest, argv=meta['argv'], why='' if verdict.get('qualifying') else 'it did not qualify')
        orkest_reuse.remember_duration(repo, meta['argv'], verdict.get('duration_s') or 0, orkest)
    except Exception:
        pass


def reused_gate(repo, rundir, meta, found, runtime):
    """A gate answered by an earlier pass on this content: its own verdict at this HEAD, with that run's output and counts and
    its id in `reused_from`. Nothing ran."""
    meta = dict(meta, finished=now(), started_child=None, detached=None)
    write_json(rundir / 'run.json', meta)
    (rundir / 'output.log').write_bytes(found['output'].encode('utf-8'))
    verdict = build_verdict(repo, rundir, dict(meta, fresh_head=meta['head_at_start'] if meta['fresh'] else None), runtime, 0)
    write_verdict(rundir, dict(verdict, duration_s=0, counts=found['counts'], reused_from=found['named']))
    release_active(rundir.parent, meta)
    return dict(action='gate-verdict', **gate_view(rundir, load(rundir / 'verdict.json')))


def release_active(root, meta):
    active = root / (meta['name'] + '.active')
    held = load(active)
    if held and held.get('id') == meta['id']:
        try:
            active.unlink()
        except OSError:
            pass


SLOW_SPAWN_S = 1.0


def spawn_latency():
    """Seconds to start and finish one `git --version`: the cost every test subprocess pays on this host."""
    started = time.monotonic()
    try:
        subprocess.run(['git', '--version'], capture_output=True, timeout=60,
                       creationflags=0x08000000 if os.name == 'nt' else 0)  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return None
    return round(time.monotonic() - started, 2)


def build_verdict(repo, rundir, meta, runtime, code, outcome_hint=None, started_at=None):
    text = read_log(rundir)
    counts = runtime.chain_counts(meta.get('argv'), text)
    head_end = head_of(repo)
    flags = outcome_hint or {}
    session = meta.get('session')
    scoped = bool(meta.get('phase_fingerprint')) and not meta.get('phase_fingerprints')  # one phase; covering stays strict
    tree_moved = (any(phase_fingerprint(repo, p, runtime, session) != fp for p, fp in meta['phase_fingerprints'].items())
                  if meta.get('phase_fingerprints') else
                  phase_fingerprint(repo, meta.get('phase'), runtime, session) != meta['phase_fingerprint']
                  if meta.get('phase_fingerprint') else
                  bool(meta.get('source_fingerprint')) and diff_hash(repo) != meta['source_fingerprint'])
    head_moved = bool(meta['head_at_start']) and bool(head_end) and head_end != meta['head_at_start']
    # Freshness by content (v0.1-467): a phase gate whose own files are unchanged survives another run's commits on
    # top of its start. A gate without phase fingerprints (release, promotion, whole-tree) stays strict on HEAD.
    tolerated = head_moved and scoped and not tree_moved and is_ancestor(repo, meta['head_at_start'], head_end)
    outcome, qualifying, reasons = classify(
        code, counts, meta['strict'], meta['skip_budget'], deadline_hit=flags.get('deadline', False),
        idle_hit=flags.get('idle', False), killed=flags.get('killed', False),
        partial='TIERS PARTIAL' in text, head_moved=head_moved and not tolerated,
        head_unknown=bool(meta['head_at_start']) and not head_end, tree_moved=tree_moved)
    if flags.get('lost'):
        outcome, qualifying, reasons = 'supervisor-lost', False, ['supervisor-died-before-verdict']
    if flags.get('spawn_error'):
        outcome, qualifying, reasons = 'spawn-error', False, [flags['spawn_error']]
    latency = dict(start=meta.get('spawn_latency_s'), end=spawn_latency())
    slowest = max([value for value in latency.values() if value is not None] or [0])
    if outcome in ('timeout', 'idle-timeout', 'supervisor-lost') and slowest > SLOW_SPAWN_S:
        reasons = list(reasons) + ['slow-host:%gs' % slowest]
    started = datetime.datetime.fromisoformat(meta['started'])
    finished = datetime.datetime.now(datetime.timezone.utc)
    # Time spent queued for a slot is recorded apart; duration is the gate's own time.
    duration = round((finished - started).total_seconds() - (meta.get('queued_s') or 0), 1)
    budget = meta.get('budget_s')
    failures = failure_report(log_lines(rundir), counts, code, not (flags or outcome == 'killed'), rundir / 'output.log')
    return dict(
        failures, schema=1, id=meta['id'], name=meta['name'], state='final', outcome=outcome, qualifying=qualifying,
        exit_code=code, counts=counts, strict=meta['strict'], skip_budget=meta['skip_budget'], reasons=reasons,
        started=meta['started'], finished=finished.isoformat(), duration_s=duration, budget_s=budget,
        over_budget=bool(budget) and duration > budget, tier=meta.get('tier'), phase=meta.get('phase'),
        box=meta.get('box'), project=meta.get('project'), head_at_start=meta['head_at_start'], head_at_end=head_end,
        source_fingerprint=meta.get('source_fingerprint'), phase_fingerprint=meta.get('phase_fingerprint'),
        phases=meta.get('phases'), phase_fingerprints=meta.get('phase_fingerprints'),
        argv=meta['argv'], log='output.log',
        log_sha256=log_digest(rundir), log_tail='\n'.join(text.splitlines()[-40:]), host=meta.get('host'),
        detached=meta.get('detached'), supersedes=meta.get('supersedes'), superseded_by=None, spawn_latency_s=latency,
        queue=meta.get('queue'), queued_s=meta.get('queued_s'), queue_takeover=meta.get('queue_takeover'),
        started_child=meta.get('started_child'), fresh=bool(meta.get('fresh')), fresh_head=meta.get('fresh_head'),
        fresh_removed=meta.get('fresh_removed'))


def reconcile(repo, rundir, runtime):
    """The verdict of a run, synthesizing `supervisor-lost` when its supervisor died without writing one."""
    verdict = load(rundir / 'verdict.json')
    if verdict:
        return verdict
    meta = load(rundir / 'run.json')
    if not meta:
        return None
    try:
        age = time.time() - (rundir / 'heartbeat').stat().st_mtime
    except OSError:
        age = time.time() - datetime.datetime.fromisoformat(meta['started']).timestamp()
    alive = pid_alive(meta.get('supervisor_pid'), meta.get('supervisor_start'))
    if (not alive and age > LOST_AFTER_S) or age > meta.get('deadline_s', DEFAULT_DEADLINE_S) + 300:
        kill_tree(meta.get('child_pid'), meta.get('child_start'))
        meta = remove_fresh_dir(meta)
        write_verdict(rundir, build_verdict(repo, rundir, meta, runtime, -1, dict(lost=True)))
        release_active(rundir.parent, meta)
        for slot in slot_paths():
            release_slot(slot, meta['id'])
        return load(rundir / 'verdict.json')
    return None


QUEUE_POLL_S = 0.5
TAKEOVER_STALE_S = 10  # a takeover lock older than this belongs to a taker that died


def queue_dir():
    """Where the machine-wide gate slots live: ORKEST_GATE_QUEUE_DIR, else <system temp>/orkest-gate-queue."""
    import tempfile
    root = os.environ.get('ORKEST_GATE_QUEUE_DIR')
    return Path(root) if root else Path(tempfile.gettempdir()) / 'orkest-gate-queue'


def slots():
    """ORKEST_GATE_SLOTS gates may run at once on this machine; 1 by default and never fewer."""
    try:
        return max(1, int(os.environ.get('ORKEST_GATE_SLOTS') or 1))
    except ValueError:
        return 1


def slot_paths():
    return [queue_dir() / ('slot-%d.json' % index) for index in range(slots())]


def holders():
    """Who holds each slot now: gate id, repository, name and age in seconds."""
    rows = []
    for slot in sorted(queue_dir().glob('slot-*.json')):
        held = load(slot)
        if held:
            since = held.get('since_epoch')
            rows.append(dict(slot=slot.name, id=held.get('id'), repo=held.get('repo'), name=held.get('name'),
                             pid=held.get('pid'), age_s=round(time.time() - since, 1) if since else None))
    return rows


def claim(slot, holder):
    try:
        handle = os.open(str(slot), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(handle, json.dumps(holder).encode('utf-8'))
    os.close(handle)
    return True


def try_slot(meta, takeovers):
    """The slot this supervisor now holds, or None when every slot is held by a live gate."""
    queue_dir().mkdir(parents=True, exist_ok=True)
    holder = dict(id=meta['id'], repo=meta['cwd'], name=meta['name'], pid=os.getpid(), start=proc_start(os.getpid()),
                  since=now(), since_epoch=time.time())
    for slot in slot_paths():
        if claim(slot, holder):
            return slot
        held = load(slot)
        if held is None:
            try:
                if time.time() - slot.stat().st_mtime > 10:
                    slot.unlink()  # unreadable and old: a claimer died between create and write
            except OSError:
                pass
            continue
        if pid_alive(held.get('pid'), held.get('start')):
            continue
        # A dead holder: only the supervisor that creates the slot's takeover lock may replace it, so a live
        # holder's file is never moved or removed by a taker that judged an older holder.
        lock = slot.with_name(slot.name + '.takeover')
        if not claim(lock, holder):
            try:
                stale = time.time() - lock.stat().st_mtime > TAKEOVER_STALE_S
                if stale:
                    lock.unlink()  # its taker died mid-takeover
            except OSError:
                stale = False
            if not stale or not claim(lock, holder):
                continue
        try:
            if (load(slot) or {}).get('id') != held.get('id'):
                continue  # someone already took it over and claimed it
            try:
                slot.unlink()
            except OSError:
                continue
            takeovers.append(held)
            if claim(slot, holder):
                return slot
        finally:
            try:
                lock.unlink()
            except OSError:
                pass
    return None


def wait_for_slot(rundir, meta):
    """(slot, facts) before the child starts. A gate inside a gated run is nested and does not queue; while every
    slot is held the run is `queued`, keeps its heartbeat and honors cancel (facts then has cancelled=True)."""
    if os.environ.get('ORKEST_GATE_SLOT_HELD'):
        return None, dict(queue='nested', queued_s=0)
    if meta.get('no_queue'):
        return None, dict(queue='skipped', queued_s=0)
    began, takeovers, waited, last_beat = time.time(), [], False, 0
    while True:
        slot = try_slot(meta, takeovers)
        facts = dict(queue='waited' if waited else 'held', queued_s=round(time.time() - began, 1) if waited else 0)
        if takeovers:
            facts['queue_takeover'] = takeovers
        if slot:
            return slot, facts
        if not waited:
            waited = True
            write_json(rundir / 'run.json', dict(meta, queue_state='queued', queued_since=now()))
        tick = time.time()
        if tick - last_beat >= HEARTBEAT_S:
            (rundir / 'heartbeat').write_bytes(str(int(tick)).encode('ascii'))
            last_beat = tick
        if (rundir / 'cancel').exists():
            return None, dict(facts, cancelled=True)
        time.sleep(QUEUE_POLL_S)


def release_slot(slot, gate_id):
    """Remove the slot file only while it still names this gate."""
    if slot and (load(slot) or {}).get('id') == gate_id:
        try:
            slot.unlink()
        except OSError:
            pass


class FreshCloneError(ValueError):
    """A fresh clone that could not be made; `removed` says whether its temporary folder is gone again."""
    def __init__(self, message, removed):
        ValueError.__init__(self, message)
        self.removed = removed


def fresh_folder():
    """A new, empty folder for a fresh clone, under the system temp directory."""
    return Path(tempfile.mkdtemp(prefix='orkest-fresh-')).resolve()


def fresh_clone(repo, head, base=None):
    """H-3 (GDE-23): a plain `git clone` of the checkout at `head`, in a new folder outside it (never a worktree).

    `base` is the empty folder to clone into (one from `fresh_folder()` when omitted). Returns (folder to remove
    afterwards, clone path). Raises FreshCloneError, its folder already removed, when the folder would sit inside
    the checkout or Git cannot clone or check out `head`."""
    base = Path(base).resolve() if base else fresh_folder()
    root = Path(repo).resolve()
    if base == root or root in base.parents:
        raise FreshCloneError('fresh-clone-refused: the temporary folder %s is inside the checkout' % base,
                              remove_tree(base))
    clone = base / (root.name or 'clone')
    for argv in (['git', 'clone', '--quiet', '--no-checkout', str(root), str(clone)],
                 ['git', '-C', str(clone), 'checkout', '--quiet', '--detach', head]):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600)
            why = (done.stderr or done.stdout).strip() if done.returncode else None
        except (OSError, subprocess.SubprocessError) as error:
            why = str(error)
        if why is not None:
            raise FreshCloneError('fresh-clone-failed: %s' % (why or 'git exited non-zero')[:160], remove_tree(base))
    return base, clone


def remove_fresh_dir(meta):
    """A fresh gate whose supervisor was killed or lost: remove the clone it named; the verdict says whether."""
    if meta.get('fresh_dir') and 'fresh_removed' not in meta:
        return dict(meta, fresh_removed=remove_tree(meta['fresh_dir']))
    return meta


def remove_tree(path):
    """Remove a fresh clone. Git's read-only object files are made writable first; Python 3.8+ `rmtree` removes a
    junction as a link and never empties its target. A folder still busy after a few tries is reported, not raised."""
    def writable(function, name, *_):
        try:
            os.chmod(name, stat.S_IWRITE)
            function(name)
        except OSError:
            pass
    for _ in range(5):
        if not Path(path).exists():
            return True
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(str(path), onexc=writable)
            else:
                shutil.rmtree(str(path), onerror=writable)
        except OSError:
            pass
        if Path(path).exists():
            time.sleep(1)  # Windows frees a finished child's handles a moment later
    return not Path(path).exists()


def supervise(rundir, runtime):
    """Run the child, keep the heartbeat, enforce deadlines and always leave a verdict behind."""
    meta = load(rundir / 'run.json')
    repo = Path(meta['cwd'])
    slot, queue = wait_for_slot(rundir, meta)
    meta = dict(meta, **{key: value for key, value in queue.items() if key != 'cancelled'},
                queue_state='cancelled' if queue.get('cancelled') else 'started', started_child=now())
    write_json(rundir / 'run.json', meta)
    log = (rundir / 'output.log').open('wb')
    if queue.get('cancelled'):
        log.close()
        write_verdict(rundir, build_verdict(repo, rundir, meta, runtime, -1, dict(killed=True)))
        release_active(rundir.parent, meta)
        return 0
    kwargs = dict(env=dict(os.environ, ORKEST_GATE_SLOT_HELD=meta['id']))
    if os.name == 'nt':
        kwargs['creationflags'] = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (no visible console tab)
    else:
        kwargs['start_new_session'] = True
    flags = {}
    code = -1
    workdir, fresh_base = repo, None
    if meta.get('fresh'):
        # The folder is named in run.json before Git fills it, so a cancel or a lost-supervisor verdict removes it.
        meta = dict(meta, fresh_dir=str(fresh_folder()))
        write_json(rundir / 'run.json', meta)
        try:
            fresh_base, workdir = fresh_clone(repo, meta['head_at_start'], meta['fresh_dir'])
            meta = dict(meta, fresh_head=meta['head_at_start'])
            log.write(('orkest gate --fresh: %s cloned into %s\n' % (meta['head_at_start'], workdir)).encode('utf-8'))
            log.flush()
        except FreshCloneError as error:
            log.close()
            meta = dict(meta, fresh_removed=error.removed)
            write_verdict(rundir, build_verdict(repo, rundir, meta, runtime, 127, dict(spawn_error=str(error)[:200])))
            release_active(rundir.parent, meta)
            release_slot(slot, meta['id'])
            return 127
    # GDE-32: commands joined by a `&&` argument run in order, each without a shell; the first failure ends the gate.
    chain, place = runtime.split_chain(meta['argv']), [workdir]

    def launch():
        words = chain.pop(0)
        while words[0] == 'cd' and len(words) == 2 and chain:
            place[0] = place[0] / words[1]
            words = chain.pop(0)
        if chain or place[0] != workdir or runtime.CHAIN in meta['argv']:
            log.write(('orkest gate runs: %s\n' % runtime.quoted(words)).encode('utf-8'))
            log.flush()
        return subprocess.Popen(runtime.direct_argv(words), cwd=str(place[0]), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, **kwargs)
    try:
        child = launch()
    except OSError as error:
        log.close()
        if fresh_base:
            meta = dict(meta, fresh_removed=remove_tree(fresh_base))
        write_verdict(rundir, build_verdict(repo, rundir, meta, runtime, 127, dict(spawn_error=str(error)[:200])))
        release_active(rundir.parent, meta)
        release_slot(slot, meta['id'])
        return 127
    started = time.time()
    last_beat = 0
    last_size, last_change = -1, time.time()
    try:
        meta = dict(meta, child_pid=child.pid, child_start=proc_start(child.pid))
        write_json(rundir / 'run.json', meta)
        while True:
            code = child.poll()
            if code == 0 and chain and not (rundir / 'cancel').exists():
                try:
                    child = launch()
                except OSError as error:
                    log.write(('orkest gate: %s\n' % error).encode('utf-8'))
                    code = 127
                    break
                meta = dict(meta, child_pid=child.pid, child_start=proc_start(child.pid))
                write_json(rundir / 'run.json', meta)
                continue
            if code is not None:
                if code == 0 and chain:  # cancelled between two commands: the rest never ran
                    flags['killed'] = True
                break
            tick = time.time()
            if tick - last_beat >= HEARTBEAT_S:
                (rundir / 'heartbeat').write_bytes(str(int(tick)).encode('ascii'))
                last_beat = tick
            if (rundir / 'cancel').exists():
                flags['killed'] = True
            elif meta['deadline_s'] and tick - started > meta['deadline_s']:
                flags['deadline'] = True
            elif meta['idle_s']:
                try:
                    size = (rundir / 'output.log').stat().st_size
                except OSError:
                    size = 0
                if size != last_size:
                    last_size, last_change = size, tick
                elif tick - last_change > meta['idle_s']:
                    flags['idle'] = True
            if flags:
                kill_tree(child.pid)
                code = child.wait()
                break
            time.sleep(0.2)
    finally:
        if child.poll() is None:  # an error in the loop must not leave the check running behind a verdict
            kill_tree(child.pid, meta.get('child_start'))
            try:
                code = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                code = -1
        log.close()
        if fresh_base:
            meta = dict(meta, fresh_removed=remove_tree(fresh_base))
        try:
            verdict = build_verdict(repo, rundir, meta, runtime, code if code is not None else -1, flags)
        except Exception as error:  # a verdict is always written, even if building the full one fails
            verdict = dict(schema=1, id=meta['id'], name=meta['name'], state='final', outcome='fail', qualifying=False,
                           exit_code=code if code is not None else -1, counts={}, reasons=['verdict-build-failed: %s' % error],
                           started=meta['started'], finished=now(), argv=meta['argv'], log='output.log',
                           head_at_start=meta.get('head_at_start'), head_at_end='', phase=meta.get('phase'),
                           project=meta.get('project'), strict=meta.get('strict'), skip_budget=meta.get('skip_budget'))
        write_verdict(rundir, verdict)
        release_active(rundir.parent, meta)
        release_slot(slot, meta['id'])
    return 0


def resolve(root, ident):
    """A gate directory from an exact id, a unique id prefix or a name (its latest run)."""
    if not ident:
        raise ValueError('Name a gate id or name')
    if not root.is_dir():
        raise ValueError('No gate runs recorded')
    names = sorted(p.name for p in root.iterdir() if p.is_dir())
    if ident in names:
        return root / ident
    prefixed = [n for n in names if n.startswith(ident)]
    if len(prefixed) == 1:
        return root / prefixed[0]
    named = [n for n in names if (load(root / n / 'run.json') or {}).get('name') == ident]
    if named:
        return root / named[-1]
    raise ValueError('No unique gate matches ' + ident)


def row(repo, rundir, runtime):
    meta = load(rundir / 'run.json') or {}
    verdict = reconcile(repo, rundir, runtime)
    command = python_name() + ' -X utf8 %s --repo %s gate wait %s' % (Path(BIN / 'orkest.py').as_posix(),
                                                              Path(repo).as_posix(), rundir.name)
    entry = dict(id=rundir.name, name=meta.get('name'), state='final' if verdict else 'running',
                 started=meta.get('started'), session=meta.get('session'), deadline_s=meta.get('deadline_s'),
                 phase=meta.get('phase'), fresh=bool(meta.get('fresh')),
                 tier=meta.get('tier'), log=str(rundir / 'output.log'), acknowledged=(rundir / 'ack').exists())
    if verdict:
        entry.update(outcome=verdict['outcome'], qualifying=verdict['qualifying'], counts=verdict['counts'],
                     reasons=verdict['reasons'], duration_s=verdict['duration_s'], verdict=str(rundir / 'verdict.json'))
    else:
        entry.update(next_command=command + ' # ')
        if meta.get('queue_state') == 'queued':
            entry.update(state='queued', queued_since=meta.get('queued_since'), holders=holders())
    return entry


def listing(repo, runtime, live_only=False):
    root = gates_root(repo, runtime)
    if not root.is_dir():
        return []
    rows = [row(repo, root / p.name, runtime) for p in sorted(root.iterdir()) if p.is_dir()]
    if live_only:
        rows = [r for r in rows if r['state'] == 'running' or not r['acknowledged']]
    return rows


def live_summary(repo, runtime):
    """Compact facts for startup, `next` and the compaction handoff: live gates and unacknowledged verdicts."""
    try:
        return [dict((k, r[k]) for k in ('id', 'name', 'state', 'phase', 'fresh', 'outcome', 'next_command', 'verdict')
                     if k in r)
                for r in listing(repo, runtime, live_only=True)]
    except (OSError, ValueError):
        return []


def start_supervisor(rundir, repo, meta):
    command = [sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), 'supervise', str(rundir)]
    kwargs = dict(cwd=str(repo), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == 'nt':
        try:
            return subprocess.Popen(command, creationflags=0x08000000 | 0x00000200 | 0x01000000, **kwargs), True
        except OSError:
            return subprocess.Popen(command, creationflags=0x08000000 | 0x00000200, **kwargs), False
    return subprocess.Popen(command, start_new_session=True, **kwargs), True


def gate_phases(repo, phase, runtime):
    """The phases one run covers: none without --phase, every planned phase of the active run for `all`, or a
    comma-separated list."""
    if not phase:
        return []
    if str(phase) == 'all':
        try:
            planned = (runtime.active_state(repo).get('phases') or {})
        except (ValueError, OSError, AttributeError):
            planned = {}
        return sorted(planned, key=lambda p: (len(p), p))
    return [part.strip() for part in str(phase).split(',') if part.strip()]


def run(repo, options, runtime):
    argv = list(options.get('gate_command') or [])
    if not argv or any(not isinstance(a, str) or not a for a in argv):
        raise ValueError('gate run needs a command after --')
    if not all(runtime.split_chain(argv)):
        raise ValueError("gate run: a '&&' argument needs a command on both sides")
    name = options.get('name') or re.sub(r'[^a-z0-9-]+', '-', Path(argv[0]).stem.lower()).strip('-')[:40] or 'gate'
    if not NAME.fullmatch(name):
        raise ValueError('Gate name must be lowercase letters, digits and dashes')
    phases = gate_phases(repo, options.get('phase'), runtime)
    if options.get('phase') and not phases:
        raise ValueError('--phase all needs an active run with planned phases')
    if not options.get('dry'):
        for phase in phases:
            requires = phase_requires(repo, phase, runtime)
            if requires:
                import orkest_prep
                orkest_prep.refuse_unless_ready(repo, requires)
    if options.get('fresh') and phases and not options.get('replaces_proof'):
        runtime.refuse_useless_gate(repo, phases, argv, runtime.session_id(options))
    single = phases[0] if len(phases) == 1 else None
    import orkest_reuse
    requires = {}
    for phase in phases:
        requires.setdefault('ports', []).extend(phase_requires(repo, phase, runtime).get('ports') or [])
    try:
        planned = runtime.active_state(repo, runtime.session_id(options)).get('phases') or {}
    except (ValueError, OSError):
        planned = {}
    want = {} if options.get('dry') else orkest_reuse.describe(
        repo, argv, options.get('project'), runtime, fresh=bool(options.get('fresh')), requires=requires,
        owned={path for phase in phases for path in (planned.get(phase) or {}).get('paths') or []})
    found = None if options.get('dry') or options.get('rerun') else orkest_reuse.find(repo, want, runtime)[0]
    if single and not found and not options.get('fresh') and not options.get('dry') and (planned.get(single) or {}).get('paths'):
        open_now = runtime.phase_section((Path(repo) / runtime.active_state(repo, runtime.session_id(options))['target'])
                                         .read_text(encoding='utf-8'), single) or ''
        if re.search(r'(?m)^- \[ \] ', open_now):  # boxes are still being built
            runtime.refuse_whole(repo, options, planned[single], argv)
    root = gates_root(repo, runtime)
    root.mkdir(parents=True, exist_ok=True)
    active = root / (name + '.active')
    supersedes = None
    held = load(active)
    if not held and active.exists():
        try:
            if time.time() - active.stat().st_mtime > 10:
                active.unlink()  # unreadable and old: a starter died before recording its id
        except OSError:
            pass
    if held:
        prior = root / held.get('id', '')
        if prior.is_dir() and not reconcile(repo, prior, runtime):
            if not options.get('replace'):
                meta = load(prior / 'run.json') or {}
                raise ValueError('A gate run is live: %s (pid %s, started %s). Wait for it with `gate wait %s`, or '
                                 'cancel it with `gate cancel %s`, or pass --replace.' % (
                                     held['id'], meta.get('supervisor_pid'), meta.get('started'), held['id'], held['id']))
            supersede(repo, prior, runtime)
            supersedes = held['id']
        else:
            try:
                active.unlink()
            except OSError:
                pass
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    gate_id = '%s-%s-%s' % (stamp, name, uuid.uuid4().hex[:8])
    try:
        handle = os.open(str(active), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(handle, json.dumps(dict(id=gate_id)).encode('utf-8'))
        os.close(handle)
    except FileExistsError:
        raise ValueError('Another gate run for ' + name + ' started at the same moment; use `gate list --live`.')
    rundir = root / gate_id
    rundir.mkdir(parents=True)
    meta = dict(
        schema=1, id=gate_id, name=name, argv=argv, rerun=bool(options.get('rerun')), cwd=str(repo), head_at_start=head_of(repo),
        source_fingerprint=diff_hash(repo), phase_fingerprint=phase_fingerprint(repo, single, runtime), session=runtime.session_id(options), phase=single,
        phases=phases if len(phases) > 1 else None,
        phase_fingerprints={p: phase_fingerprint(repo, p, runtime) for p in phases} if len(phases) > 1 else None,
        box=options.get('box'), project=options.get('project'), tier=options.get('tier'),
        strict=bool(options.get('strict')), skip_budget=int(options.get('skip_budget') or 0),
        deadline_s=int(options.get('deadline_s') or DEFAULT_DEADLINE_S), idle_s=int(options.get('idle_s') or 0),
        budget_s=options.get('budget_s'), started=now(), supersedes=supersedes, no_queue=bool(options.get('no_queue')),
        fresh=bool(options.get('fresh')), reuse=want if want.get('key') else None,
        host=os.environ.get('COMPUTERNAME') or os.environ.get('HOSTNAME') or '', supervisor_pid=None, child_pid=None,
        spawn_latency_s=None if options.get('dry') else spawn_latency())
    if options.get('dry'):
        release_active(root, meta)
        rundir.rmdir()
        return dict(action='gate-dry', preview=meta)
    if found:
        return reused_gate(repo, rundir, meta, dict(found, named=orkest_reuse.named(found)), runtime)
    if not orkest_reuse.began(repo, want, gate_id, 'gate', runtime):
        meta = dict(meta, reuse=None)
    write_json(rundir / 'run.json', meta)
    (rundir / 'heartbeat').write_bytes(str(int(time.time())).encode('ascii'))
    process, detached = start_supervisor(rundir, repo, meta)
    meta = dict(meta, supervisor_pid=process.pid, supervisor_start=proc_start(process.pid), detached=detached)
    write_json(rundir / 'run.json', meta)
    return wait(repo, gate_id, options.get('max_wait'), runtime, options)


def phase_requires(repo, phase, runtime):
    """The phase's `> requires:` block from the active tracker, or {} when there is none."""
    try:
        import orkest_prep
        state = runtime.active_state(repo)
        path = state.get('target')
        if not path:
            return {}
        text = (Path(repo) / path).read_text(encoding='utf-8')
        return orkest_prep.parse_requires(runtime.phase_section(text, str(phase)) or '')
    except (OSError, ValueError):
        return {}


def phase_fingerprint(repo, phase, runtime, session=None):
    """Content hashes of the run's owned phase files (`session`'s run, default this process's), so a verdict can
    prove it ran on that source."""
    if not phase:
        return None
    try:
        record = (runtime.active_state(repo, session).get('phases') or {}).get(str(phase))
        return runtime.source_fingerprint(repo, record['paths']) if record else None
    except (ValueError, OSError, KeyError):
        return None


def supersede(repo, rundir, runtime):
    cancel(repo, rundir.name, runtime, wait_s=10)


def wait(repo, ident, max_s, runtime, options):
    """Block for the verdict, or answer `gate-running` after `max_s`. An unattended run comes back before its tool's own
    limit ends the call, and is told to call again and not to wait in the background (GDE-32)."""
    try:
        headless = ((runtime.active_state(repo, runtime.session_id(options)).get('options') or {}).get('lane') or
                    runtime.lane(options)) == 'unattended'
    except (ValueError, OSError):
        headless = False
    if max_s is None:
        max_s = runtime.unattended_wait() if headless else DEFAULT_WAIT_S
    root = gates_root(repo, runtime)
    rundir = resolve(root, ident)
    deadline = time.time() + max(0, float(max_s))
    while True:
        verdict = reconcile(repo, rundir, runtime)
        if verdict:
            return dict(action='gate-verdict', **gate_view(rundir, verdict))
        if time.time() >= deadline:
            entry = row(repo, rundir, runtime)
            return dict(action='gate-running', **entry, **(dict(waiting=runtime.WAITING) if headless else {}))
        time.sleep(0.25)


def gate_view(rundir, verdict):
    keys = ('id', 'name', 'outcome', 'qualifying', 'exit_code', 'counts', 'reasons', 'duration_s', 'budget_s',
            'over_budget', 'tier', 'head_at_start', 'head_at_end', 'strict', 'skip_budget', 'log_tail', 'detached',
            'spawn_latency_s', 'fresh')
    view = {k: verdict.get(k) for k in keys}
    view.update({k: verdict.get(k) for k in ('failures', 'failures_total', 'failures_note')})
    if 'failures' not in verdict:
        view['failures_note'] = 'failed test names are unknown: this verdict does not record them; read the log'
    if verdict.get('reused_from'):
        view['reused_from'] = verdict['reused_from']
    view['verdict'] = str(rundir / 'verdict.json')
    view['log'] = str(rundir / 'output.log')
    return view


def cancel(repo, ident, runtime, wait_s=10):
    root = gates_root(repo, runtime)
    rundir = resolve(root, ident)
    existing = load(rundir / 'verdict.json')
    if existing:
        return dict(action='gate-verdict', **gate_view(rundir, existing))
    write_atomic(rundir / 'cancel', now().encode('ascii'))
    deadline = time.time() + wait_s
    while time.time() < deadline:
        verdict = reconcile(repo, rundir, runtime)
        if verdict:
            return dict(action='gate-verdict', **gate_view(rundir, verdict))
        time.sleep(0.25)
    meta = load(rundir / 'run.json') or {}
    kill_tree(meta.get('child_pid'), meta.get('child_start'))
    kill_tree(meta.get('supervisor_pid'), meta.get('supervisor_start'))
    meta = remove_fresh_dir(meta)
    write_verdict(rundir, build_verdict(repo, rundir, meta, runtime, -1, dict(killed=True)))
    release_active(root, meta)
    for slot in slot_paths():
        release_slot(slot, meta.get('id'))
    verdict = None
    for _ in range(40):  # a slower writer may still be finishing its own verdict
        verdict = load(rundir / 'verdict.json')
        if verdict:
            break
        time.sleep(0.25)
    if not verdict:
        raise ValueError('Gate %s was cancelled but no verdict could be written; check %s' % (rundir.name, rundir))
    return dict(action='gate-verdict', **gate_view(rundir, verdict))


def acknowledge(repo, ident, runtime):
    rundir = resolve(gates_root(repo, runtime), ident)
    if not reconcile(repo, rundir, runtime):
        raise ValueError('Gate is still running; wait for its verdict before acknowledging it')
    write_atomic(rundir / 'ack', now().encode('ascii'))
    return dict(action='gate-acknowledged', id=rundir.name)


def ingest(repo, ident, runtime):
    """A qualifying verdict as (command, exit code, output, extra) for an ordinary verify receipt."""
    root = gates_root(repo, runtime)
    rundir = resolve(root, ident)
    verdict = reconcile(repo, rundir, runtime)
    if not verdict:
        raise ValueError('Gate is still running; `gate wait` first')
    return verdict, read_log(rundir)


def handoff_markdown(repo, runtime):
    """Markdown for the compaction handoff: the run lock, live gates and verdicts nobody has reported yet."""
    lines = []
    try:
        fields = runtime.lock_fields(repo, runtime.session_id({})) or runtime.lock_fields(repo)
    except (ValueError, OSError):
        fields = {}
    if fields:
        lines.append('- Run lock: session %s, target %s, host %s, heartbeat %s' % (
            fields.get('session', '?'), fields.get('target', '?'), fields.get('host', '?'), fields.get('heartbeat', '?')))
    base = python_name() + ' -X utf8 %s --repo %s' % (Path(BIN / 'orkest.py').as_posix(), Path(repo).as_posix())
    for entry in listing(repo, runtime, live_only=True):
        if entry['state'] == 'running':
            lines.append('- gate %s (%s) RUNNING since %s, deadline %ss, log %s' % (
                entry['id'], entry['name'], entry['started'], entry['deadline_s'], entry['log']))
            lines.append('  - wait with: `%s gate wait %s` #' % (base, entry['id']))
        else:
            lines.append('- gate %s (%s) finished %s (qualifying=%s), verdict %s - not yet acknowledged: report it, then '
                         '`%s gate ack %s` #' % (entry['id'], entry['name'], entry['outcome'], entry['qualifying'],
                                                 entry['verdict'], base, entry['id']))
    if not lines:
        return ''
    lines.append('- Resume rules: never relaunch a command that a gate above is running; wait for its verdict. Report any '
                 'unacknowledged verdict before anything else.')
    return '## Live gates and run lock\n' + '\n'.join(lines) + '\n'


def command(repo, options, runtime):
    query = list(options.get('query') or [])
    sub = query[0] if query else ''
    rest = query[1:]
    if sub == 'run':
        with runtime.LockRefresher(repo, runtime.session_id(options)):  # run waits in the foreground too
            return run(repo, dict(options, gate_command=options.get('gate_command') or rest), runtime)
    if sub in ('status', 'list'):
        live = bool(options.get('live'))
        if sub == 'status' and rest:
            return dict(action='gate-status', gates=[row(repo, resolve(gates_root(repo, runtime), rest[0]), runtime)])
        return dict(action='gate-list', gates=listing(repo, runtime, live_only=live))
    if sub == 'wait':
        if not rest:
            raise ValueError('gate wait needs an id or name')
        with runtime.LockRefresher(repo, runtime.session_id(options)):  # a blocked owner is still a live owner
            return wait(repo, rest[0], options.get('max_s'), runtime, options)
    if sub == 'cancel':
        if not rest:
            raise ValueError('gate cancel needs an id or name')
        return cancel(repo, rest[0], runtime)
    if sub == 'ack':
        if not rest:
            raise ValueError('gate ack needs an id or name')
        return acknowledge(repo, rest[0], runtime)
    raise ValueError('gate subcommands: run, status, wait, list, cancel, ack')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'supervise':
        sys.path.insert(0, str(BIN))
        import orkest as _runtime
        raise SystemExit(supervise(Path(sys.argv[2]), _runtime))
    if len(sys.argv) == 3 and sys.argv[1] == 'handoff':  # best effort for the compaction hook; always exits 0
        try:
            sys.path.insert(0, str(BIN))
            import orkest as _runtime
            sys.stdout.write(handoff_markdown(_runtime.migration.repository(sys.argv[2]), _runtime))
        except Exception:
            pass
        raise SystemExit(0)
    print('orkest_gate.py is started through `orkest.py gate`', file=sys.stderr)
    raise SystemExit(2)

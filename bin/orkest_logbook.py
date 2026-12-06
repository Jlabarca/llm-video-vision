"""Logbook rotation and tail: the live logbook stays small, its history moves verbatim into yearly archives.

Rule 1 holds across LOGBOOK plus its archives: rotation moves whole entries and never rewrites one.
"""
import re

from orkest_core import fence_step

LOG ='docs/orkest/LOGBOOK.md'
ARCHIVE_DIR = 'docs/orkest/logbook'
POINTER = '> Older entries:'


def split_entries(text):
    """(preamble, [entry]) where every `## ` entry keeps its exact bytes; fenced `## ` lines are not entries."""
    preamble, items, fence = [], [], None
    for line in text.splitlines(keepends=True):
        delimiter, fence_after = fence_step(line, fence)
        inside = fence is not None or delimiter
        fence = fence_after
        if not inside and line.startswith('## '):
            items.append(line)
            continue
        if items:
            items[-1] += line
        else:
            preamble.append(line)
    return ''.join(preamble), items


def entry_date(item):
    match = re.match(r'## (\d{4}-\d{2}-\d{2})\b', item)
    return match.group(1) if match else None


def entry_order(items):
    """'oldest-first', 'newest-first' or 'mixed' from the dated headings; equal dates are in order."""
    dated = [date for date in map(entry_date, items) if date]
    pairs = list(zip(dated, dated[1:]))
    if all(a <= b for a, b in pairs):
        return 'oldest-first'
    if all(a >= b for a, b in pairs):
        return 'newest-first'
    return 'mixed'


MIXED = 'Logbook dates are in mixed order (doctor logbook-order); rotation needs one order'


def mixed_reason(items):
    """MIXED plus where: the direction the dated headings start in and the first entry that breaks it."""
    dated = [date for date in map(entry_date, items) if date]
    pairs = [(a, b) for a, b in zip(dated, dated[1:]) if a != b]
    if not pairs:
        return MIXED
    newest_first = pairs[0][0] > pairs[0][1]
    for a, b in pairs:
        if (a < b) if newest_first else (a > b):
            return '%s: the entries run %s, then %s follows %s; put every entry in one order, then rotate' % (
                MIXED, 'newest-first' if newest_first else 'oldest-first', b, a)
    return MIXED


def _years(items):
    """Year per entry; an undated entry takes its nearest dated neighbour (earlier first)."""
    dates = [entry_date(item) for item in items]
    years = []
    for index, date in enumerate(dates):
        if date is None:
            before = next((dates[i] for i in range(index - 1, -1, -1) if dates[i]), None)
            after = next((dates[i] for i in range(index + 1, len(dates)) if dates[i]), None)
            date = before or after
        years.append(date[:4] if date else 'undated')
    return years


def archive_order(name):
    """Sort key for archive names/paths: `undated` holds entries older than any dated one, so it sorts first."""
    stem = name.rsplit('/', 1)[-1]
    stem = stem[:-3] if stem.endswith('.md') else stem
    return (stem != 'undated', stem)


def _pointer_preamble(preamble, names, newline):
    lines = preamble.splitlines(keepends=True)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith(POINTER):
            del lines[index]
            if index > 0 and not lines[index - 1].strip():
                del lines[index - 1]
    years = sorted((name.rsplit('/', 1)[-1][:-3] for name in names), key=archive_order)
    pointer = POINTER + ' ' + ', '.join('[%s](logbook/%s.md)' % (year, year) for year in years) + newline
    heading = next((i for i, line in enumerate(lines) if line.startswith('# ')), None)
    if heading is None:
        return pointer + newline + ''.join(lines)
    if not lines[heading].endswith(('\n', '\r')):
        lines[heading] += newline
    lines[heading + 1:heading + 1] = [newline, pointer]
    return ''.join(lines)


def plan_rotation(text, limits, archives=None):
    """None under the limits; else {'logbook', 'archives': {path: full new text}, 'moved': {path: count}}."""
    archives = dict(archives or {})
    if len(text.splitlines()) <= limits['logbook_lines'] and len(text.encode('utf-8')) <= limits['logbook_bytes']:
        return None
    preamble, items = split_entries(text)
    if len(items) < 2:
        return None
    newline = '\r\n' if '\r\n' in text else '\n'
    order_name = entry_order(items)
    if order_name == 'mixed':
        return None  # Rotating from either end would move the wrong entries; doctor reports logbook-order.
    dated = [date for date in map(entry_date, items) if date]
    newest_first = order_name == 'newest-first' and len(dated) >= 2 and dated[0] > dated[-1]
    # Oldest end first; the newest entry always stays.
    order = list(range(len(items) - 1, 0, -1)) if newest_first else list(range(len(items) - 1))
    lines = [len(item.splitlines()) for item in items]
    sizes = [len(item.encode('utf-8')) for item in items]
    remaining_lines = len(preamble.splitlines()) + sum(lines) + 1
    remaining_bytes = len(preamble.encode('utf-8')) + sum(sizes) + 200
    moved = set()
    for index in order:
        if remaining_lines <= limits['keep_lines'] and remaining_bytes <= limits['logbook_bytes']:
            break
        moved.add(index)
        remaining_lines -= lines[index]
        remaining_bytes -= sizes[index]
    if not moved:
        return None
    years = _years(items)
    grouped = {}
    for index in sorted(moved):
        grouped.setdefault(ARCHIVE_DIR + '/' + years[index] + '.md', []).append(items[index])
    written, counts = {}, {}
    for name, entries in grouped.items():
        if name in archives:
            base = archives[name]
            if base and not base.endswith(('\n', '\r')):
                base += newline
        else:
            base = '# Logbook ' + name.rsplit('/', 1)[-1][:-3] + newline + newline
        written[name] = base + ''.join(entries)
        counts[name] = len(entries)
    kept = [items[index] for index in range(len(items)) if index not in moved]
    names = set(archives) | set(written)
    logbook = _pointer_preamble(preamble, names, newline) + ''.join(kept)
    # Byte-identity invariant, checked on the texts about to be written: every original entry is in LOGBOOK or
    # appended verbatim to one archive, each archive keeps its previous bytes, and positions are restored exactly.
    restored = {}
    ok = split_entries(logbook)[1] == kept
    for name, entries in grouped.items():
        previous = archives.get(name)
        ok = ok and (previous is None or written[name].startswith(previous))
        appended = written[name][len(previous):] if previous is not None else written[name]
        ok = ok and split_entries(appended)[1][-len(entries):] == entries
        for index, item in zip(sorted(i for i in moved if ARCHIVE_DIR + '/' + years[i] + '.md' == name), entries):
            restored[index] = item
    restored.update((index, items[index]) for index in range(len(items)) if index not in moved)
    if not ok or [restored.get(index) for index in range(len(items))] != items:
        raise ValueError('Logbook rotation would not preserve every entry byte for byte')
    return dict(logbook=logbook, archives=written, moved=counts)


def existing_archives(repo):
    folder = repo / ARCHIVE_DIR
    if not folder.is_dir():
        return {}
    return {ARCHIVE_DIR + '/' + path.name: path.read_bytes().decode('utf-8')
            for path in sorted(folder.glob('*.md')) if path.is_file()}


def rotate_writes(repo, log, text):
    """Extra writes for a harness append: {path: text} including the trimmed LOGBOOK, or {} under the limits."""
    import orkest_doctor
    if log != LOG:
        return {}
    plan = plan_rotation(text, orkest_doctor.doc_limits(repo, []), existing_archives(repo))
    if not plan:
        return {}
    return dict(plan['archives'], **{LOG: plan['logbook']})


def rotate_command(repo, options, runtime):
    import orkest_doctor
    repo = runtime.migration.repository(repo)
    if runtime.lane(options) == 'unattended':
        raise ValueError('Logbook rotation is interactive only; the unattended lane never rotates')
    path = runtime.migration.checked_path(repo, LOG)
    result = dict(action='logbook-rotate', committed=False, archives={})
    if not path.is_file():
        return dict(result, reason='No logbook')
    dirty = runtime.git(repo, 'status', '--porcelain', '--untracked-files=all', '--', LOG, ARCHIVE_DIR)
    if dirty:
        raise ValueError('Logbook has local edits; commit or keep them first: ' + dirty)
    text = path.read_bytes().decode('utf-8')
    items = split_entries(text)[1]
    if entry_order(items) == 'mixed':
        raise ValueError(mixed_reason(items))
    plan = plan_rotation(text, orkest_doctor.doc_limits(repo, []), existing_archives(repo))
    if not plan:
        return dict(result, reason='Logbook is within its limits')
    result['archives'] = plan['moved']
    if options.get('dry') or options.get('no_commit'):
        return dict(result, reason='Preview; nothing written')
    session = runtime.session_id(options)
    if not session:
        raise ValueError('Logbook rotation needs the actual native session identity')
    writes = dict(plan['archives'], **{LOG: plan['logbook']})
    before = {name: (repo / name).read_bytes() if (repo / name).is_file() else None for name in writes}
    try:
        for name, text in writes.items():
            target = runtime.migration.checked_path(repo, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            runtime.migration.atomic_write(target, text.encode('utf-8'))
        summary = ', '.join('%d to %s' % (count, name) for name, count in sorted(plan['moved'].items()))
        commit = runtime.scoped_commit(repo, options, 'docs(orkest): rotate logbook\n\nMoved whole entries verbatim: ' +
                                       summary + '.', sorted(writes), session, ticket='')
    except (ValueError, OSError):
        for name, content in before.items():
            if content is None:
                (repo / name).unlink(missing_ok=True)
            else:
                runtime.migration.atomic_write(repo / name, content)
        raise
    return dict(result, committed=True, commit=commit)


def _chronological(text):
    items = split_entries(text)[1]
    dated = [date for date in map(entry_date, items) if date]
    return list(reversed(items)) if len(dated) >= 2 and dated[0] > dated[-1] else items


def tail(repo, count=5):
    """The newest `count` whole entries, oldest first, reaching into the newest archives when LOGBOOK is short."""
    path = repo / LOG
    items = _chronological(path.read_bytes().decode('utf-8')) if path.is_file() else []
    for name, text in sorted(existing_archives(repo).items(), key=lambda pair: archive_order(pair[0]), reverse=True):
        if len(items) >= count:
            break
        items = _chronological(text) + items
    return items[-count:] if count > 0 else []


def tail_command(repo, options, runtime):
    repo = runtime.migration.repository(repo)
    words = options.get('query') or []
    if len(words) > 2 or (len(words) == 2 and not words[1].isdigit()):
        raise ValueError('logbook tail takes one optional entry count')
    items = tail(repo, int(words[1]) if len(words) == 2 else 5)
    return dict(action='logbook-tail', headings=[item.splitlines()[0][3:].strip() for item in items], text=''.join(items))

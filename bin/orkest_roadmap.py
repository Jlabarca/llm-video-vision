"""Live roadmap (v0.1-468): the generated "At a glance" block of `docs/ROADMAP.md`, computed from the trackers.

The block sits between two markers. Everything outside them is authored (Final state, architecture diagrams, the
milestone fence) and is kept byte for byte; an authored section dated with `<!-- orkest:authored YYYY-MM-DD -->`
is listed as stale after STALE_DAYS. Inside the markers the helper writes only what it can compute: the dated
current state, progress by board column, the live trackers by column and done against total per tracker, as
Mermaid. The block names no commit, so a refresh on the same day with the same trackers changes nothing.

A missing end marker, or markers out of order, is reported and the file is left alone. Standard library only.
"""
import datetime
import re

BEGIN = '<!-- orkest:roadmap:begin -->'
END = '<!-- orkest:roadmap:end -->'
AUTHORED = re.compile(r'<!--\s*orkest:authored\s+(\d{4}-\d{2}-\d{2})\s*-->')
STALE_DAYS = 30
DEFAULT_PATH = 'docs/ROADMAP.md'
CHART_LIMIT = 12
COLUMN_ORDER = ('backlog', 'queued', 'running', 'blocked', 'done')


def label(text, limit=48):
    """Text safe inside a Mermaid quoted label."""
    text = re.sub(r'["`<>{}\[\]|#;]', ' ', str(text or '')).strip()
    text = re.sub(r'\s+', ' ', text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def node_id(index):
    return 't%d' % index


def facts(trackers, column_of):
    """[(tracker, column, stage, done, total)] for every tracker but cancelled ones, live first."""
    rows = []
    for tracker in trackers:
        column, stage = column_of(tracker)
        if column == 'cancelled':
            continue
        boxes = tracker.get('boxes') or []
        rows.append((tracker, column, stage, sum(1 for box in boxes if box.get('checked')), len(boxes)))
    return sorted(rows, key=lambda r: (r[1] == 'done', COLUMN_ORDER.index(r[1]) if r[1] in COLUMN_ORDER else 9,
                                       r[0].get('id') or r[0]['path']))


def render(trackers, column_of, today):
    """The generated block, markers included."""
    rows = facts(trackers, column_of)
    live = [r for r in rows if r[1] != 'done']
    counts = {column: sum(1 for r in rows if r[1] == column) for column in COLUMN_ORDER}
    done_boxes = sum(r[3] for r in live)
    total_boxes = sum(r[4] for r in live)
    name = lambda r: (r[0].get('id') + ': ' if r[0].get('id') else '') + (r[0].get('title') or r[0]['path'])
    lines = [BEGIN, '', '## At a glance', '',
             '_Generated %s by `orkest.py roadmap` from the trackers. Edit outside the markers; this block is '
             'rewritten._' % today.isoformat(), '',
             '**Current state (%s).** %d live tracker%s, %d of %d boxes done; %d running, %d queued, %d blocked, '
             '%d in backlog; %d promoted.' % (today.isoformat(), len(live), '' if len(live) == 1 else 's', done_boxes,
                                              total_boxes, counts['running'], counts['queued'], counts['blocked'],
                                              counts['backlog'], counts['done'])]
    blocked = [r for r in live if r[1] == 'blocked']
    if blocked:
        lines += ['', 'Blocked: ' + '; '.join('%s (%s)' % (name(r), r[2]) for r in blocked) + '.']
    if rows:
        lines += ['', '```mermaid', 'pie showData title Trackers by column']
        lines += ['    "%s" : %d' % (column, counts[column]) for column in COLUMN_ORDER if counts[column]]
        lines += ['```']
    if live:
        lines += ['', '```mermaid', 'flowchart LR']
        for column in COLUMN_ORDER[:-1]:
            members = [(i, r) for i, r in enumerate(live) if r[1] == column]
            if not members:
                continue
            lines.append('    subgraph %s["%s"]' % (column, column))
            for index, r in members:
                lines.append('        %s["%s<br/>%d/%d %s"]' % (node_id(index), label(name(r)), r[3], r[4], r[2]))
            lines.append('    end')
        lines += ['```']
        charted = live[:CHART_LIMIT]
        lines += ['', '```mermaid', 'xychart-beta', '    title "Boxes done against total"',
                  '    x-axis [%s]' % ', '.join('"%s"' % label(r[0].get('id') or r[0].get('title') or r[0]['path'], 16)
                                               for r in charted),
                  '    y-axis "boxes" 0 --> %d' % max([r[4] for r in charted] + [1]),
                  '    bar [%s]' % ', '.join(str(r[4]) for r in charted),
                  '    bar [%s]' % ', '.join(str(r[3]) for r in charted), '```']
        if len(live) > CHART_LIMIT:
            lines += ['', '_%d more live trackers are not charted._' % (len(live) - CHART_LIMIT)]
    lines += ['', END]
    return '\n'.join(lines) + '\n'


def stale_sections(text, today):
    """Authored sections whose date marker is older than STALE_DAYS: [{date, section}], section = nearest heading."""
    found, heading = [], None
    for line in text.splitlines():
        if line.startswith('#'):
            heading = line.lstrip('#').strip()
        match = AUTHORED.search(line)
        if match:
            try:
                stamp = datetime.date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if (today - stamp).days > STALE_DAYS:
                found.append(dict(date=stamp.isoformat(), section=heading))
    return found


def splice(text, block):
    """(new text, problem): the block replaces the marked one, or goes after the first H1 when there is none.

    The file keeps its own line endings: a CRLF file gets a CRLF block; authored text is never re-ended."""
    crlf = '\r\n' in text
    if crlf:
        block = block.replace('\n', '\r\n')
    newline = '\r\n' if crlf else '\n'
    begin, end = text.count(BEGIN), text.count(END)
    if begin == 0 and end == 0:
        match = re.search(r'(?m)^# .*\n', text)
        at = match.end() if match else 0
        head = text[:at]
        rest = text[at:]
        return head + (newline if head and not head.endswith(newline * 2) else '') + block + (
            newline + rest.lstrip('\r\n') if rest.strip() else ''), None
    if begin != 1 or end != 1 or text.index(BEGIN) > text.index(END):
        return text, 'The roadmap markers are unbalanced (%d begin, %d end); fix them by hand' % (begin, end)
    start = text.index(BEGIN)
    stop = text.index(END) + len(END)
    if text.startswith(newline, stop):
        stop += len(newline)
    return text[:start] + block + text[stop:], None


def skeleton(title):
    return ('# %s roadmap\n\n%s\n## Final state\n\n<!-- orkest:authored %s -->\n'
            'Describe the finish line here: what the product does when the roadmap is complete. This section and the '
            'architecture diagrams are written by people and kept as they are.\n'
            % (title, '%BLOCK%', datetime.date.today().isoformat()))


def refresh(repo, trackers, column_of, path=DEFAULT_PATH, today=None, create=False, project='Project'):
    """{path, changed, text, problem, stale} for the roadmap at `path`; writes nothing (the caller commits)."""
    today = today or datetime.date.today()
    block = render(trackers, column_of, today)
    target = repo / path
    if not target.is_file():
        if not create:
            return dict(path=path, changed=False, text=None, problem='No roadmap at ' + path, stale=[])
        text = skeleton(project).replace('%BLOCK%\n', block + '\n')
        return dict(path=path, changed=True, text=text, problem=None, stale=[])
    old = target.read_bytes().decode('utf-8')
    new, problem = splice(old, block)
    return dict(path=path, changed=new != old and problem is None, text=new if problem is None else None,
                problem=problem, stale=stale_sections(old, today))

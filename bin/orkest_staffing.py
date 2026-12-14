"""Who does the work of one task, and on which model tier (D-91, v0.1-476).

A plan names a tier per phase: high, med or low, never a model. `orkest-tiers.json` maps each tool to the names its
subagents take; unattended runs use the gateway's `tier-*` aliases. The coordinator runs on the session's model,
phases go to builders on their tier, and a fresh auditor on high gets the diff and the Done-when list, never the
coordinator's conclusion. A missing tier, table, name or Agent tool falls back to the run's own model or to one
worker, with the reason; nothing here fails a run. Pure functions; `orkest.py` reads, writes and logs.
"""
import json
import re

from orkest_core import PHASE_LABEL

TABLE = 'orkest-tiers.json'
TIERS = ('high', 'med', 'low')
MODES = ('auto', 'solo', 'team')
# Trackers from before v0.1-476 name a model in this column; reading one maps it to its tier.
MODEL_TIERS = {'fable': 'high', 'opus': 'high', 'sonnet': 'med', 'haiku': 'low', 'medium': 'med'}
PLACEHOLDERS = {'human', 'person', 'tbd', 'n/a', 'na', 'none', 'any', 'session'}
LINE = re.compile(r'(?m)^> Staffing: .*$')
AUDITOR_GETS = 'the diff and the "Done when" list, never the coordinator\'s conclusion'
OWN = "the run's own model"


def load_table(text):
    """(table, problem): the parsed table, or an empty one and why."""
    if text is None:
        return {}, TABLE + ' is missing'
    try:
        table = json.loads(text.lstrip('\ufeff'))
    except ValueError:
        return {}, TABLE + ' is not valid JSON'
    return (table, None) if isinstance(table, dict) else ({}, TABLE + ' is not an object')


def tier_of(cell):
    """high, med or low for a table cell (an old model name counts), or None."""
    words = re.findall(r'[a-z]+', (cell or '').lower())
    return next((w if w in TIERS else MODEL_TIERS[w] for w in words if w in TIERS or w in MODEL_TIERS), None)


def cell_spans(line):
    """(start, end) of each cell's text in a table row, split on every pipe without a backslash, as Markdown does."""
    bars = [m.start() for m in re.finditer(r'\\.|\|', line) if m.group(0) == '|']
    if not line.lstrip().startswith('|'):
        bars.insert(0, -1)
    if line[(bars[-1] if bars else -1) + 1:].strip():
        bars.append(len(line))
    spans = []
    for left, right in zip(bars, bars[1:]):
        body = line[left + 1:right]
        start = left + 1 + len(body) - len(body.lstrip())
        spans.append((start, max(start, left + 1 + len(body.rstrip()))))
    return spans


def cells_of(line):
    return [line[start:end] for start, end in cell_spans(line)]


def status_table(text):
    """(lines, header index, tier column, phase row indexes) of the Implementation Status table, or None."""
    lines = text.split('\n')
    start = next((i for i, line in enumerate(lines) if line.strip() == '## Implementation Status'), None)
    if start is None:
        return None
    for i in range(start + 1, len(lines)):
        if lines[i].startswith('## '):
            return None
        if lines[i].lstrip().startswith('|'):
            heads = [cell.lower() for cell in cells_of(lines[i])]
            column = next((heads.index(name) for name in ('tier', 'model') if name in heads), None)
            rows = []
            for j in range(i + 2, len(lines)):
                if not lines[j].lstrip().startswith('|'):
                    break
                rows.append(j)
            return None if column is None else (lines, i, column, rows)
    return None


def phase_of(cell):
    """The phase label of a table's first cell: `ORK-1.2`, `2a`, `Phase P0`, a link or a trailing title; a box or
    sub-row id such as `ORK-1.2.1` is no phase."""
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', cell).replace('*', '').replace('`', '').strip()
    match = re.match(r'(?:Phase\s+)?(?:[A-Z][A-Za-z0-9_-]*\.)?(' + PHASE_LABEL + r')(?=\s|$|[:—–])', text)
    return match.group(1) if match else None


def phase_tiers(text):
    """{phase: tier or None} from the Implementation Status table."""
    found = status_table(text)
    if not found:
        return {}
    lines, _, column, rows = found
    tiers = {}
    for index in rows:
        cells = cells_of(lines[index])
        phase = phase_of(cells[0]) if cells else None
        if phase and phase not in tiers:
            tiers[phase] = tier_of(cells[column]) if column < len(cells) else None
    return tiers


def normalize_tiers(text):
    """A new tracker's text with a Tier column: a known model name becomes its tier, another one is refused, and a
    placeholder (`-`, `human`, `TBD`) stays and counts as no tier. Only that column's characters change."""
    found = status_table(text)
    if not found:
        return text
    lines, header, column, rows = found

    def put(index, value):
        start, end = cell_spans(lines[index])[column]
        lines[index] = lines[index][:start] + value + lines[index][end:]

    if cells_of(lines[header])[column].lower() == 'model':
        put(header, 'Tier')
    for index in rows:
        cells = cells_of(lines[index])
        value = cells[column] if column < len(cells) else ''
        tier = tier_of(value)
        if tier and value != tier:
            put(index, tier)
        elif not tier and re.search(r'\w', value) and value.strip('*`_ ').lower() not in PLACEHOLDERS:
            raise ValueError('Phase ' + cells[0] + ' names "' + value + '"; a plan names a tier (high, med or low), never '
                             'a model')
    return '\n'.join(lines)


def resolve(table, tool, unattended, tier):
    """(model or None, reason or None): None means the run's own model, and the reason says why."""
    if tier not in TIERS:
        return None, 'no tier named, so ' + OWN
    if unattended:
        row, where = table.get('unattended'), 'unattended runs'
    else:
        row, where = (table.get('tools') or {}).get(tool) if isinstance(table.get('tools'), dict) else None, tool or 'this tool'
    name = row.get(tier) if isinstance(row, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip(), None
    if isinstance(row, dict) and tier in row:  # declared null: the tool runs subagents on the session's model
        return None, None
    return None, 'no name for tier ' + tier + ' in ' + where + ', so ' + OWN


def subagents(env):
    """(available, reason). Only the agent knows its own tools, so it says so (`--subagents off`, or the runner sets
    `ORKEST_SUBAGENTS`). An engine's "built-in agents off" flag proves nothing: such an engine may supply its own."""
    named = (env.get('ORKEST_SUBAGENTS') or '').strip().lower()
    if named in ('0', 'off', 'no', 'false'):
        return False, 'this run has no tool to start subagents'
    if named:
        return True, None
    return True, None


def mode_of(text, asked=None):
    """The staffing mode: what this run was asked for, else what the tracker's line says, else auto."""
    if asked in MODES:
        return asked
    line = LINE.search(text)
    match = re.match(r'> Staffing: (auto|solo|team)\b', line.group(0)) if line else None
    return match.group(1) if match else 'auto'


def staff(tiers, parallel, mode, table, tool, unattended, env, problem=None):
    """The staffing of one task.

    auto: parallel phases and med or low phases of a task with several phases go to builders; the coordinator does
    high phases and a single phase itself. solo: one worker. team: every phase goes to a builder. Without subagents
    every mode is one worker."""
    able, why = subagents(env)
    fallbacks = [problem + ', so ' + OWN] if problem else []
    if mode != 'solo' and not able:
        fallbacks.append(why + ', so one worker does everything')
    bare = [phase for phase, tier in tiers.items() if tier not in TIERS]
    if bare:
        fallbacks.append('no tier named for phase' + ('s ' if len(bare) > 1 else ' ') + ', '.join(bare) + ', so ' + OWN)
    split = mode != 'solo' and able
    phases = {}
    for phase, tier in tiers.items():
        apart = split and (mode == 'team' or phase in parallel or (len(tiers) > 1 and tier in ('med', 'low')))
        row = dict(tier=tier, by='builder' if apart else 'coordinator')
        if apart:
            model, reason = resolve(table, tool, unattended, tier)
            row['model'] = model or 'session'
            if reason and not problem and tier in TIERS:
                fallbacks.append('phase ' + phase + ': ' + reason)
        phases[phase] = row
    auditor = dict(tier='high', by='fresh auditor' if split else 'coordinator')
    if split:
        model, reason = resolve(table, tool, unattended, 'high')
        auditor.update(model=model or 'session', gets=AUDITOR_GETS)
        if reason and not problem:
            fallbacks.append('auditor: ' + reason)
    return dict(mode=mode, coordinator='session', phases=phases, auditor=auditor,
                parallel=sorted(p for p in parallel if p in phases and split), fallbacks=fallbacks)


def staffing_line(staffing):
    """The tracker's one Staffing line. It names tiers only: the next run may use another tool."""
    phases = staffing['phases']
    built = [p for p, row in phases.items() if row['by'] == 'builder']
    own = [p for p, row in phases.items() if row['by'] != 'builder']
    parts = [staffing['mode'], "coordinator on the session's model" + (
        ' does phase' + ('s ' if len(own) > 1 else ' ') + ', '.join(own) if own and built else
        ' does the work' if own else '')]
    for tier in TIERS + (None,):
        names = [p for p in built if phases[p]['tier'] == tier]
        if names:
            parts.append('phase' + ('s ' if len(names) > 1 else ' ') + ', '.join(names) + ' to ' +
                         ('builders' if len(names) > 1 else 'a builder') + ' on ' + (tier or "the session's model"))
    if staffing['parallel']:
        parts.append('phases ' + ', '.join(staffing['parallel']) + ' in parallel')
    parts.append('a fresh auditor on high gets ' + AUDITOR_GETS if staffing['auditor']['by'] == 'fresh auditor'
                 else 'the coordinator audits its own diff against the "Done when" list')
    if any('one worker' in reason for reason in staffing['fallbacks']):
        parts.append('one worker: no subagents in this run')
    return '> Staffing: ' + '; '.join(parts) + '.'


def with_line(text, line):
    """The tracker text with its one Staffing line replaced, or added under the title's quote block."""
    if LINE.search(text):
        return LINE.sub(lambda _: line, text, count=1)
    lines = text.split('\n')
    title = next((i for i, value in enumerate(lines) if re.match(r'^# [^#]', value)), None)
    if title is None:
        return text
    at = title + 1
    while at < len(lines) and not lines[at].strip():
        at += 1
    if at < len(lines) and lines[at].startswith('>'):
        while at < len(lines) and lines[at].startswith('>'):
            at += 1
        return '\n'.join(lines[:at] + [line] + lines[at:])
    return '\n'.join(lines[:title + 1] + ['', line] + lines[title + 1:])

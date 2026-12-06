"""Board requests (v0.1-468): a person's move on the board becomes a request the harness answers.

The board appends one JSON line per move to `<board dir>/requests.ndjson`:
`{request_id, ts, id or path, to, actor, reason?}` where `to` is a column id (backlog, queued, running, blocked,
done). The board dir is the repository's common Git directory, or the origin's when this checkout is a clone of a
local repository (see `board_dir` in orkest.py). `orkest.py requests` answers each new request once, with a
`board-request-result` line in `publish.ndjson`: `{request_id, outcome, code, column, stage, next_command?}`.
`outcome` is accepted, refused or needs-run; `code` is a stable id the board localizes:

  already            the tracker is already in that column
  parked             moved to backlog: the tracker moved to docs/orkest/parked/ (committed)
  unparked           moved out of backlog: back to docs/orkest/ (committed), queued
  held               moved to blocked: a person's hold with the reason (agents do not start it)
  released           moved out of blocked: the person's hold is cleared
  run-holds-it       refused: a run holds the tracker; ask that session or wait for it
  needs-run          running and done are earned by a run: next_command names it
  not-a-hold         refused: blocked by the run itself (stopped run, human boxes, awaiting promotion)
  unknown-tracker    refused: no tracker matches the request
  dirty-tracker      refused: the tracker file has uncommitted edits
  bad-request        refused: the line is not a valid request

Unattended runs never process requests (Rule 24). Standard library only.
"""
import datetime
import json
from pathlib import Path

COLUMNS = ('backlog', 'queued', 'running', 'blocked', 'done')
REQUEST_LIMIT = 4 * 1024 * 1024


def read_requests(folder):
    path = folder / 'requests.ndjson'
    if not path.is_file():
        return []
    if path.stat().st_size > REQUEST_LIMIT:
        raise ValueError('requests.ndjson is too large; the board should rotate it')
    rows = []
    for line in path.read_bytes().decode('utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(None)  # a torn or invalid line is answered as bad-request when it has no id
    return rows


def answer(runtime, repo, folder, request, outcome, code, tracker=None, detail=None, next_command=None):
    column, stage = runtime.tracker_board(repo, tracker) if tracker else (None, None)
    event = dict(ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), event='board-request-result',
                 request_id=request.get('request_id'), outcome=outcome, code=code, board_schema=2,
                 id=(tracker or {}).get('id'), path=(tracker or {}).get('path'), column=column, stage=stage)
    if detail:
        event['detail'] = detail  # English, for logs only; boards show the localized code
    if next_command:
        event['next_command'] = next_command
    with (folder / 'publish.ndjson').open('ab') as handle:
        handle.write((json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
    return event


def find(trackers, request):
    wanted = request.get('id') or request.get('path')
    for tracker in trackers:
        if wanted and wanted in (tracker.get('id'), tracker['path']):
            return tracker
    return None


def process(runtime, repo, options):
    """Answer every request not answered yet. Returns {action, answered: [...]}."""
    if runtime.lane(options) == 'unattended':
        raise ValueError('Rule 24: unattended runs never act on board requests')
    folder = runtime.board_dir(repo)
    state_file = folder / 'requests-state.json'
    state = runtime.read_json(state_file, {}) or {}
    handled = set(state.get('handled') or [])
    answered = []
    for request in read_requests(folder):
        if not isinstance(request, dict) or not isinstance(request.get('request_id'), str) or not request['request_id']:
            continue  # nothing to answer it by; the board sees no result and may resend
        if request['request_id'] in handled:
            continue
        answered.append(handle(runtime, repo, folder, request, options))
        handled.add(request['request_id'])
        state['handled'] = sorted(handled)
        runtime.save_json(state_file, state)  # after each answer: a crash never answers one request twice
    return dict(action='requests', answered=answered)


def handle(runtime, repo, folder, request, options):
    target = request.get('to')
    if target not in COLUMNS:
        return answer(runtime, repo, folder, request, 'refused', 'bad-request', detail='unknown column %r' % target)
    tracker = find(runtime.discover_all(repo), request)
    if tracker is None:
        return answer(runtime, repo, folder, request, 'refused', 'unknown-tracker')
    column, stage = runtime.tracker_board(repo, tracker)
    ident = tracker.get('id') or tracker['path']
    if column == target:
        return answer(runtime, repo, folder, request, 'accepted', 'already', tracker)
    if runtime.target_holder(repo, tracker['path']):
        return answer(runtime, repo, folder, request, 'refused', 'run-holds-it', tracker)
    if target in ('running', 'done'):
        return answer(runtime, repo, folder, request, 'needs-run', 'needs-run', tracker, next_command='/ork ' + ident)
    if target == 'blocked':
        runtime.set_hold(repo, ident, dict(actor=str(request.get('actor') or ''), reason=str(request.get('reason') or ''),
                                           request_id=request['request_id']))
        return answer(runtime, repo, folder, request, 'accepted', 'held', tracker)
    moves = target == 'backlog' or tracker.get('lifecycle') in ('planned', 'parked')
    if moves and runtime.git(repo, 'status', '--porcelain', '--', tracker['path']):
        return answer(runtime, repo, folder, request, 'refused', 'dirty-tracker', tracker)
    if column == 'blocked':
        if stage != 'person_hold':
            return answer(runtime, repo, folder, request, 'refused', 'not-a-hold', tracker)
        runtime.set_hold(repo, ident, None)
        if target == 'queued':
            return answer(runtime, repo, folder, request, 'accepted', 'released', tracker)
    session = runtime.session_id(options) or 'board-request-' + request['request_id']
    if target == 'backlog':
        moved = runtime.move_tracker(repo, tracker, 'docs/orkest/parked/' + Path(tracker['path']).name, session,
                                     'park', request)
        return answer(runtime, repo, folder, request, 'accepted', 'parked', moved)
    if tracker.get('lifecycle') in ('planned', 'parked'):  # target == 'queued'
        moved = runtime.move_tracker(repo, tracker, 'docs/orkest/' + Path(tracker['path']).name, session, 'unpark',
                                     request)
        return answer(runtime, repo, folder, request, 'accepted', 'unparked', moved)
    return answer(runtime, repo, folder, request, 'accepted', 'released', tracker)

"""H-9 (GDE-26): the tracker's board state on the run's own channel, as the agency board's `tracker.state` event.

A run in a container has no work-store key and should not get one. It reaches its own run's channel instead: the agency
kernel's fenced `POST <ORKEST_AFK_URL>/internal/agency/runs/<runId>/publish`, authenticated by the run-scoped token the
launcher wrote beside the project (`/orkest/run.token`, the run and its fence in `/orkest/run.json`). The board writes the
bound ticket's column from the newest state (D-68: the tracker wins; board status is never evidence).

Channels, first match wins:

  ORKEST_RUN_PUBLISH=file:<path>   append one JSON line {ts, eventType, payload} per state (tests, local runners)
  ORKEST_RUN_PUBLISH=off           publish nowhere
  ORKEST_AFK_URL + run.json/token  the kernel endpoint; ORKEST_RUN_JSON / ORKEST_RUN_TOKEN_FILE override the paths,
                                   ORKEST_AFK_WORKER_ID is the publishing agent

Payload (`tracker.state`): tracker, ticket, column (backlog, todo, in_progress, blocked, in_review, done, cancelled), stage,
and for Done: closed (`promoted` with receipt, `override` with by, `agent` with receipt), by, at, reason.
Delivery is best effort: it never fails a step, and the caller retries an undelivered state on the next step.
Standard library only."""
import datetime
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

EVENT = 'tracker.state'
TIMEOUT_S = 5.0

# tracker_board's (column, stage) to the board's column; a stage listed here wins over its column.
COLUMNS = dict(backlog='backlog', queued='todo', running='in_progress', blocked='blocked', done='done',
               cancelled='cancelled')
STAGES = dict(awaiting_promotion='in_review', manual_check='in_review')


def payload(tracker, column, stage, ticket=None, receipt=None, extra=None):
    """The `tracker.state` payload for a tracker in board `column`/`stage`."""
    body = dict(tracker=(tracker or {}).get('id') or (tracker or {}).get('path'),
                column=STAGES.get(stage) or COLUMNS.get(column, column), stage=stage)
    if ticket:
        body['ticket'] = ticket
    if body['column'] == 'done':
        closed = {'done_override': 'override', 'done_agent': 'agent'}.get(stage, 'promoted')
        body['closed'] = closed
        if receipt:
            body['receipt'] = receipt
    for key, value in (extra or {}).items():
        if value is not None:
            body[key] = value
    return body


def kernel_target():
    """(url, token, run id, fence, agent id) of the run's kernel channel, or None when this run has none."""
    base = (os.environ.get('ORKEST_AFK_URL') or '').strip().rstrip('/')
    run_file = Path(os.environ.get('ORKEST_RUN_JSON') or '/orkest/run.json')
    token_file = Path(os.environ.get('ORKEST_RUN_TOKEN_FILE') or '/orkest/run.token')
    if not base or not run_file.is_file() or not token_file.is_file():
        return None
    run = json.loads(run_file.read_text(encoding='utf-8'))
    run = run.get('run', run) if isinstance(run, dict) else {}
    run_id, fence = run.get('runId') or run.get('id'), run.get('fence')
    token = token_file.read_text(encoding='utf-8').strip()
    if not run_id or type(fence) is not int or not token:
        raise ValueError('run.json needs runId and an integer fence, and run.token a token')
    agent = (os.environ.get('ORKEST_AFK_WORKER_ID') or run.get('agentId') or 'orkest-harness').strip()
    return base + '/internal/agency/runs/' + str(run_id) + '/publish', token, str(run_id), fence, agent


def deliver(repo, body):
    """Publish `body` on the run's channel. Returns {channel, delivered, error?}, or None when there is no channel."""
    setting = (os.environ.get('ORKEST_RUN_PUBLISH') or '').strip()
    if setting == 'off':
        return None
    try:
        if setting.startswith('file:'):
            path = Path(setting[5:])
            line = dict(ts=datetime.datetime.now(datetime.timezone.utc).isoformat(), eventType=EVENT, payload=body)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('ab') as handle:
                handle.write((json.dumps(line, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
            return dict(channel='file', delivered=True)
        if setting:
            return dict(channel=setting, delivered=False, error='ORKEST_RUN_PUBLISH must be file:<path> or off')
        target = kernel_target()
        if target is None:
            return None
        url, token, _, fence, agent = target
        data = json.dumps(dict(fence=fence, eventType=EVENT, agentId=agent, toolId=None, payload=body)).encode('utf-8')
        request = urllib.request.Request(url, data=data, method='POST', headers={
            'Content-Type': 'application/json', 'Accept': 'application/json', 'X-Orkest-Worker-Token': token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the kernel is never behind a proxy
        with opener.open(request, timeout=TIMEOUT_S) as response:
            response.read()
            return dict(channel='kernel', delivered=200 <= response.status < 300)
    except urllib.error.HTTPError as error:
        return dict(channel='kernel', delivered=False, error='HTTP %d' % error.code)
    except Exception as error:  # best effort: a malformed run.json or agent id never fails the step
        return dict(channel='file' if setting else 'kernel', delivered=False,
                    error=(type(error).__name__ + ': ' + str(error))[:200])

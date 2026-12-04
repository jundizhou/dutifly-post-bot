"""Controller-owned, one-shot desktop reply tasks over existing durable drafts.

No platform client runs here. A current desktop Codex session performs the browser
operation, after the controller has durably reserved that single submission.
"""
from datetime import datetime, timedelta, timezone
import json
import re
import uuid
from urllib.parse import urlsplit

from . import codex_browser_tasks as browser_tasks
from .drafts import published_id
from .policy import channel_gate, digest, future, intent, now, render_candidate

ACTIVE = ('queued', 'running', 'submitting', 'result_unknown')
BLOCKERS = {'login_required', 'captcha_required', 'access_denied', 'browser_unavailable',
            'account_mismatch', 'target_changed', 'rules_disallow', 'draft_changed', 'other_read_failure'}


def _payload(task):
    return json.loads(task['payload_json'])


def _save(store, task, payload, **fields):
    values = {'payload_json': json.dumps(payload), 'updated_at': now(), **fields}
    store.db.execute('UPDATE codex_browser_tasks SET '+','.join(k+'=?' for k in values)+' WHERE id=?', (*values.values(), task['id']))


def _action(store, identifier):
    if isinstance(identifier, bool) or not isinstance(identifier, int) or identifier < 1:
        raise ValueError('action_id must be a positive integer')
    row = store.db.execute('SELECT * FROM actions WHERE id=?', (identifier,)).fetchone()
    if not row:
        raise ValueError('draft not found')
    return row


def busy(store, identifier):
    return store.db.execute("SELECT 1 FROM codex_browser_tasks WHERE kind='reply' AND json_extract(payload_json,'$.action_id')=? AND status IN ('queued','running','submitting','result_unknown')", (identifier,)).fetchone() is not None


def _source(store, action):
    row = store.db.execute('SELECT * FROM sources WHERE channel_id=? AND remote_id=?', (action['channel_id'], action['inbound_id'])).fetchone()
    if not row:
        raise ValueError('draft_source_missing')
    return json.loads(row['record_json'])


def _gate(config, store, action, payload=None):
    channel = next((c for c in config['channels'] if c['id'] == action['channel_id']), None)
    if not channel or channel['platform'] not in {'reddit', 'mock'}:
        raise ValueError('desktop_reply_platform_unsupported')
    if channel['platform'] == 'reddit' and channel.get('transport') != 'browser_use':
        raise ValueError('desktop_reply_requires_browser_authorization')
    reason = channel_gate(config, channel, 'approved_community_reply' if action['is_first'] else 'inbound_reply')
    if reason:
        raise ValueError(reason)
    if channel['account_id'] != action['account_id'] or channel['platform'] != action['platform']:
        raise ValueError('draft_account_changed')
    if action['status'] != 'draft':
        raise ValueError('draft_not_open')
    conversation = store.db.execute('SELECT * FROM conversations WHERE id=?', (action['conversation_id'],)).fetchone()
    if not conversation or conversation['stage'] == 'closed' or conversation['last_inbound_id'] != action['inbound_id']:
        raise ValueError('conversation_changed_or_closed')
    if store.db.execute('SELECT 1 FROM participants WHERE platform=? AND participant_id=? AND marketing_stop=1', (action['platform'], action['participant_id'])).fetchone():
        raise ValueError('participant_stop')
    source = _source(store, action)
    if intent(source['text']) == 'stop' or source.get('is_own') or source.get('is_bot'):
        raise ValueError('target_not_eligible')
    candidate = json.loads(action['candidate_json'])
    rendered, reason = render_candidate(candidate, config, channel, source, bool(action['is_first']))
    if reason or rendered != action['body'] or digest(rendered) != action['payload_hash']:
        raise ValueError(reason or 'draft_body_changed')
    if action['contract_version'] != config['_version']:
        raise ValueError('draft_contract_changed_regenerate')
    if candidate['action'] == 'share_requested_resource':
        reason = channel_gate(config, channel, 'share_requested_resource')
        if reason:
            raise ValueError(reason)
    # The existing draft already reserves one quota slot; do not count it twice.
    limits, day = config['limits'], now()[:10]
    reserved = "status IN ('draft','result_unknown','confirmed')"
    if action['is_first']:
        n = store.db.execute(f'SELECT COUNT(*) FROM actions WHERE is_first=1 AND COALESCE(submitted_at,created_at)>=? AND {reserved}', (day,)).fetchone()[0]
        if n > limits['first_replies_per_day'] or (action['created_at'] < day and n >= limits['first_replies_per_day']):
            raise ValueError('first_reply_quota')
        cutoff = (datetime.now(timezone.utc)-timedelta(hours=limits['contact_cooldown_hours'])).isoformat()
        if store.db.execute(f'SELECT 1 FROM actions WHERE id!=? AND platform=? AND participant_id=? AND is_first=1 AND created_at>=? AND {reserved}', (action['id'], action['platform'], action['participant_id'], cutoff)).fetchone():
            raise ValueError('participant_cooldown')
    else:
        n = store.db.execute(f'SELECT COUNT(*) FROM actions WHERE conversation_id=? AND is_first=0 AND COALESCE(submitted_at,created_at)>=? AND {reserved}', (conversation['id'], day)).fetchone()[0]
        if n > limits['followups_per_thread_per_day'] or (action['created_at'] < day and n >= limits['followups_per_thread_per_day']):
            raise ValueError('followup_quota')
    n = store.db.execute(f'SELECT COUNT(*) FROM actions WHERE conversation_id=? AND {reserved}', (conversation['id'],)).fetchone()[0]
    if n > limits['replies_per_thread']:
        raise ValueError('thread_reply_quota')
    rules_hash = None
    if channel['platform'] == 'reddit':
        from .reddit_ops import observation_gate
        reason = observation_gate(channel, store, 'approved_community_reply' if action['is_first'] else 'inbound_reply')
        if reason:
            raise ValueError(reason)
        rules_hash = store.db.execute('SELECT confirmed_rules_hash FROM reddit_state WHERE channel_id=?', (channel['id'],)).fetchone()[0]
    target = source['url']
    if channel['platform'] == 'reddit':
        parts = urlsplit(target)
        expected_sub = (channel.get('subreddit') or channel['community'].removeprefix('r/')).casefold()
        match = re.fullmatch(r'/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/[^?#]*)?/?', parts.path)
        if parts.scheme != 'https' or parts.hostname not in {'reddit.com','www.reddit.com','old.reddit.com'} or parts.username or parts.password or parts.port not in {None,443} or not match or match[1].casefold() != expected_sub or 't3_'+match[2] != conversation['thread_id']:
            raise ValueError('draft_target_invalid')
    elif urlsplit(target).hostname not in {'127.0.0.1','localhost','fixture.invalid'}:
        raise ValueError('synthetic_target_must_be_local')
    bindings = {'action_id': action['id'], 'contract_version': config['_version'], 'body_hash': digest(action['body']),
                'source_hash': digest(source), 'context_hash': action['context_hash'], 'parent_id': action['parent_id'],
                'thread_id': conversation['thread_id'], 'account_id': action['account_id'], 'target_url': target, 'rules_hash': rules_hash,
                'channel': {k:channel[k] for k in ('id','platform','community','account_id','subreddit') if k in channel}}
    if payload and any(payload.get(k) != v for k,v in bindings.items()):
        raise ValueError('reply_task_binding_changed')
    return bindings


def create(config, store, action_id):
    with store.transaction():
        action = _action(store, action_id)
        if busy(store, action_id) or store.db.execute("SELECT 1 FROM codex_browser_tasks WHERE kind='reply' AND json_extract(payload_json,'$.action_id')=? AND status='completed'", (action_id,)).fetchone():
            raise ValueError('draft_already_assigned_to_codex')
        payload = _gate(config, store, action)
        payload.update(body=action['body'], synthetic=action['platform']=='mock')
        identifier, stamp = uuid.uuid4().hex, now()
        if store.db.execute("SELECT COUNT(*) FROM codex_browser_tasks WHERE status IN ('queued','running','submitting','result_unknown')").fetchone()[0] >= 50:
            raise ValueError('at most 50 unfinished Codex browser tasks')
        store.db.execute("INSERT INTO codex_browser_tasks(id,query,status,created_at,updated_at,kind,payload_json) VALUES(?,?,'queued',?,?,'reply',?)", (identifier, f'Reply draft #{action_id} in '+payload['channel']['community'], stamp, stamp, json.dumps(payload)))
        store.event('codex_reply_queued', {'task_id':identifier,'action_id':action_id,'synthetic':payload['synthetic'],'auto_dispatch':False}, action['channel_id'], action['conversation_id'])
    return {'ok':True,'task_id':identifier,'status':'queued','auto_dispatch':False,'synthetic':payload['synthetic']}


def view(task):
    p = _payload(task)
    return {k:p.get(k) for k in ('action_id','account_id','parent_id','thread_id','target_url','body_hash','body','synthetic')} | {'scope':'synthetic_local_reply' if p['synthetic'] else 'one_public_reply', 'reconciliation_required':task['status'] in {'submitting','result_unknown'}}


def claim(config, store, identifier):
    with store.transaction():
        task = browser_tasks._row(store, identifier)
        if task['kind'] != 'reply' or (task['status'] != 'queued' and not (task['status']=='running' and not future(task['lease_until']))):
            raise ValueError('reply task is not claimable; submitted/unknown work must only be reconciled')
        payload = _payload(task)
        action = _action(store, payload['action_id'])
        _gate(config, store, action, payload)
        claim_id = uuid.uuid4().hex
        lease = (datetime.now(timezone.utc)+timedelta(minutes=20)).isoformat()
        _save(store, task, payload, status='running', claim_id=claim_id, lease_until=lease)
        store.event('codex_reply_claimed', {'task_id':identifier,'action_id':action['id']}, action['channel_id'])
    return {'task_id':identifier,'kind':'reply','claim_id':claim_id,'lease_until':lease,**view(task), 'rules_hash':payload['rules_hash'],
            'inbound_text':_source(store,action)['text'], 'browser_tool':'mcp__cua_repl',
            'required_steps':'Read target thread and current rules. Verify configured account, exact parent, unchanged inbound, no lock/removal/rejection, and required automation disclosure. Do not edit the locked body. Call authorize_ops_reply_submission immediately before clicking Submit once. Never click without successful authorization. A submitting/unknown task must be reconciled by reading the page, never re-submitted.'}


def _claimed(store, identifier, body, statuses, *, expiry=True):
    task = browser_tasks._row(store, identifier)
    if task['kind'] != 'reply' or task['status'] not in statuses or body.get('claim_id') != task['claim_id'] or (expiry and not future(task['lease_until'])):
        raise ValueError('reply claim is invalid, expired or closed')
    return task, _payload(task)


def _evidence(body, payload, *, receipt=False):
    evidence = body.get('evidence')
    if not isinstance(evidence,dict) or set(evidence) != {'tool','session','observed_urls'} or evidence['tool']!='mcp__cua_repl' or not isinstance(evidence['session'],str) or not 1<=len(evidence['session'])<=150:
        raise ValueError('desktop browser evidence required')
    urls=evidence['observed_urls']
    if not isinstance(urls,list) or not 1<=len(urls)<=10 or any(not isinstance(u,str) or len(u)>3000 for u in urls) or payload['target_url'] not in urls:
        raise ValueError('observed target URL required')
    for url in urls:
        p=urlsplit(url)
        allowed = p.scheme=='https' and p.hostname in {'reddit.com','www.reddit.com','old.reddit.com'} and p.port in {None,443}
        if payload['synthetic']:
            allowed = p.scheme=='http' and p.hostname in {'127.0.0.1','localhost'} or p.scheme=='https' and p.hostname=='fixture.invalid' or url.startswith('mock://reply/')
        if not allowed or p.username or p.password:
            raise ValueError('invalid browser evidence URL')
    return evidence


def authorize(config, store, identifier, body):
    with store.transaction():
        task,payload=_claimed(store,identifier,body,{'running'})
        action=_action(store,payload['action_id'])
        _gate(config,store,action,payload)
        evidence=_evidence(body,payload)
        observed=body.get('observation')
        expected={'account_id':payload['account_id'],'parent_id':payload['parent_id'],'body_hash':payload['body_hash'],'rules_hash':payload['rules_hash'],
                  'thread_read':True,'inbound_unchanged':True,'reply_allowed':True,'automation_disclosed':True}
        if observed!=expected:
            raise ValueError('page/account/rules/body verification must match the locked reply')
        submission_id=uuid.uuid4().hex
        deadline=(datetime.now(timezone.utc)+timedelta(seconds=60)).isoformat()
        payload.update(submission_id=submission_id,submission_deadline=deadline)
        _save(store,task,payload,status='submitting',evidence_json=json.dumps(evidence))
        store.db.execute("UPDATE actions SET status='result_unknown',submitted_at=?,error='codex_submission_pending' WHERE id=?",(now(),action['id']))
        store.event('codex_reply_submission_authorized',{'task_id':identifier,'action_id':action['id'],'body_hash':payload['body_hash'],'submission_deadline':deadline},action['channel_id'],action['conversation_id'])
    return {'ok':True,'task_id':identifier,'status':'submitting','submission_id':submission_id,'submit_before':deadline,'body':payload['body'],
            'instruction':'Click Submit once before the deadline. If interrupted, expired, stopped or uncertain, never click/retry: record unknown and reconcile existing comments only.'}


def finish(config, store, identifier, body, *, unknown=False):
    # Receipt/unknown recording must remain possible after global stop or lease expiry.
    with store.transaction():
        task,payload=_claimed(store,identifier,body,{'submitting','result_unknown'},expiry=False)
        if body.get('submission_id')!=payload.get('submission_id'):
            raise ValueError('submission receipt does not match authorized attempt')
        action=_action(store,payload['action_id'])
        if unknown:
            code=body.get('error')
            if code not in {'result_unknown','submission_interrupted','confirmation_not_found','authorization_expired'}:
                raise ValueError('invalid unknown result reason')
            _save(store,task,payload,status='result_unknown',error=code)
            store.db.execute("UPDATE actions SET status='result_unknown',error=? WHERE id=?",(code,action['id']))
            store.event('codex_reply_result_unknown',{'task_id':identifier,'action_id':action['id'],'error':code},action['channel_id'])
            return {'ok':True,'task_id':identifier,'status':'result_unknown','resubmit_allowed':False}
        evidence=_evidence(body,payload,receipt=True)
        receipt=body.get('receipt')
        if not isinstance(receipt,dict) or set(receipt)!={'url','remote_id','account_id','parent_id','body','visible'} or receipt['visible'] is not True or receipt['account_id']!=payload['account_id'] or receipt['parent_id']!=payload['parent_id'] or receipt['body']!=payload['body']:
            raise ValueError('visible receipt must match locked account, parent and full body')
        remote_id=published_id(payload['channel'],receipt['url'],payload['thread_id'])
        if remote_id!=receipt['remote_id'] or receipt['url'] not in evidence['observed_urls']:
            raise ValueError('receipt permalink/id must be observed and match the target thread')
        if store.db.execute('SELECT 1 FROM actions WHERE remote_id=? AND id!=?',(remote_id,action['id'])).fetchone():
            raise ValueError('receipt_already_used')
        if action['status']!='result_unknown' or digest(action['body'])!=payload['body_hash']:
            raise ValueError('draft_changed_during_submission')
        stamp=now()
        store.db.execute("UPDATE actions SET status='confirmed',remote_id=?,remote_url=?,confirmed_at=?,error=NULL WHERE id=?",(remote_id,receipt['url'],stamp,action['id']))
        store.db.execute("UPDATE conversations SET stage=CASE WHEN stage='closed' THEN stage ELSE 'waiting_for_reply' END,last_outbound_id=?,turn_count=turn_count+1 WHERE id=?",(remote_id,action['conversation_id']))
        if action['is_first']:
            store.db.execute('INSERT INTO participants(platform,participant_id,last_first_contact_at) VALUES(?,?,?) ON CONFLICT(platform,participant_id) DO UPDATE SET last_first_contact_at=excluded.last_first_contact_at',(action['platform'],action['participant_id'],stamp))
        _save(store,task,payload,status='completed',result_count=1,error=None,evidence_json=json.dumps(evidence))
        store.event('codex_reply_confirmed',{'task_id':identifier,'action_id':action['id'],'remote_id':remote_id,'synthetic':payload['synthetic'],'evidence_source':'desktop_agent_report'},action['channel_id'],action['conversation_id'])
    return {'ok':True,'task_id':identifier,'status':'completed','remote_id':remote_id,'synthetic':payload['synthetic']}


def block(store, identifier, body):
    with store.transaction():
        task,payload=_claimed(store,identifier,body,{'running'})
        if body.get('error') not in BLOCKERS:
            raise ValueError('invalid reply blocker')
        _save(store,task,payload,status='blocked',error=body['error'])
        store.event('codex_reply_blocked',{'task_id':identifier,'action_id':payload['action_id'],'error':body['error'],'external_publications':0})
    return {'ok':True,'task_id':identifier,'status':'blocked','external_publications':0}

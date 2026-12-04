"""Native Codex session transport with narrowly scoped owner origin approvals.

Uses the installed app-server protocol; never edits Codex's permission database.
All other approval requests fail closed. The executor owns process timeout/cancel.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
import threading
import time


def failure_event(error):
    """Retain actionable error categories without exposing upstream messages."""
    value = error if isinstance(error, dict) else {}
    text = json.dumps(value, ensure_ascii=False)
    info = value.get('codexErrorInfo') or value.get('codex_error_info') or {}
    connection = (info.get('httpConnectionFailed') or info.get('http_connection_failed') or {}) if isinstance(info, dict) else {}
    status = connection.get('httpStatusCode') or connection.get('http_status_code')
    if not isinstance(status, int):
        match = re.search(r'(?:unexpected status|HTTP)\s+(\d{3})', text, re.I)
        status = int(match.group(1)) if match else None
    if 'API_KEY_DISABLED' in text or 'api key is disabled' in text.lower():
        kind, code = 'executor_api_key_disabled', 'API_KEY_DISABLED'
    elif status in {401, 403}:
        kind, code = 'executor_authentication_failed', None
    elif status == 429:
        kind, code = 'executor_rate_limited', None
    elif status is not None and status >= 500:
        kind, code = 'executor_model_unavailable', None
    else:
        kind, code = 'executor_failed', None
    return {'type': 'session.failed', 'error': kind, 'http_status': status, 'provider_code': code}


def origin_approval(request, allowed_origins):
    """Honor only the owner's configured browser-origin grant, not tool content."""
    params = request.get('params', {})
    meta = params.get('_meta') or {}
    origin = meta.get('origin')
    return (
        request.get('method') == 'mcpServer/elicitation/request'
        and params.get('serverName') in {'node_repl', 'cua_repl'}
        and params.get('mode') == 'form'
        and meta.get('connector_id') == 'browser-use'
        and meta.get('codex_request_type') == 'approval_request'
        and meta.get('tool_name') == 'access_browser_origin'
        and origin in allowed_origins
        and meta.get('tool_params') == {'origin': origin}
        and params.get('requestedSchema') == {'type': 'object', 'properties': {}}
    )


NATIVE_CHROME_TOOLS = frozenset({'get_app_state', 'get_app_screenshot', 'press_key', 'paste', 'click', 'scroll'})


def app_approval(request, allowed_apps):
    """Honor the owner's existing native Chrome grant through the normal form.

    Only the documented native observation/navigation primitives for the
    approved app are accepted. Other apps and review requests remain denied;
    no permission database or browser-host identity is edited.
    """
    params = request.get('params', {})
    meta = params.get('_meta') or {}
    return (
        request.get('method') == 'mcpServer/elicitation/request'
        and params.get('serverName') == 'cua_repl'
        and params.get('mode') == 'form'
        and meta.get('connector_id') == 'computer-use'
        and meta.get('codex_approval_kind') == 'mcp_tool_call'
        and meta.get('tool_name') in NATIVE_CHROME_TOOLS
        and meta.get('tool_params') == {'app': 'com.google.Chrome'}
        and 'com.google.Chrome' in allowed_apps
        and params.get('requestedSchema') == {'type': 'object', 'properties': {}}
    )


CHECKPOINT_TOOL = 'dutifly_save_collected_post'


def run(command, prompt, schema, output, allowed_origins, allowed_apps=(), *,
        checkpoint_dir=None, finish_after_seconds=None, max_browser_calls=None):
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=sys.stderr, text=True)
    final = None
    denied = False
    last_failure = None
    thread_id = turn_id = None
    finish_requested = False
    browser_calls = 0
    started = time.monotonic()
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    incoming = Queue()

    def read_events():
        try:
            for line in proc.stdout:
                incoming.put(line)
        finally:
            incoming.put(None)

    reader = threading.Thread(target=read_events, daemon=True)
    reader.start()

    def emit(event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def send(value):
        proc.stdin.write(json.dumps(value) + '\n')
        proc.stdin.flush()

    def request(identifier, method, params):
        send({'id': identifier, 'method': method, 'params': params})

    def save_checkpoint(params):
        if (checkpoint_dir is None or params.get('tool') != CHECKPOINT_TOOL or denied or not turn_id
                or not isinstance(params.get('callId'), str) or not 1 <= len(params['callId']) <= 300
                or params.get('threadId') != thread_id or params.get('turnId') != turn_id
                or not isinstance(params.get('arguments'), dict)
                or set(params['arguments']) != {'post'}):
            return {'success': False, 'contentItems': [{'type': 'inputText', 'text': 'Collection checkpoint request is not authorized.'}]}
        ticket = hashlib.sha256(str(params.get('callId', '')).encode()).hexdigest()
        emit({'type': 'collection.checkpoint.requested', 'checkpoint_id': ticket,
              'thread_id': thread_id, 'post': params['arguments']['post']})
        ack_path = checkpoint_dir / (ticket + '.json')
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                ack = json.loads(ack_path.read_text())
                return {'success': ack.get('ok') is True,
                        'contentItems': [{'type': 'inputText', 'text': json.dumps(ack)}]}
            except FileNotFoundError:
                time.sleep(.05)
        return {'success': False, 'contentItems': [{'type': 'inputText', 'text': 'Host validation acknowledgement timed out; do not claim this post was saved.'}]}

    try:
        request(1, 'initialize', {
            'clientInfo': {'name': 'dutifly_collector', 'title': 'Dutifly remote collector', 'version': '0.1.0'},
            'capabilities': {'experimentalApi': True},
        })
        while True:
            due = finish_after_seconds is not None and time.monotonic() - started >= finish_after_seconds
            exhausted = max_browser_calls is not None and browser_calls >= max_browser_calls
            if thread_id and turn_id and not finish_requested and (due or exhausted):
                request(5, 'turn/steer', {'threadId': thread_id, 'expectedTurnId': turn_id,
                        'input': [{'type': 'text', 'text': 'Collection work budget reached. Stop discovering posts and chasing additional comment links now. Finish and checkpoint only the current fully observed post, including its Chinese translations. Preserve reading gaps honestly. Close only your task-owned tab if control is still available, call completion_summary once, and return the final structured result immediately. A smaller complete result is sufficient.', 'text_elements': []}]})
                emit({'type': 'collection.finish_requested', 'reason': 'time_budget' if due else 'browser_call_budget',
                      'browser_calls': browser_calls})
                finish_requested = True
            try:
                line = incoming.get(timeout=.2)
            except Empty:
                continue
            if line is None:
                return 1
            try:
                event = json.loads(line)
            except ValueError:
                continue
            method = event.get('method')
            params = event.get('params', {})
            if 'id' in event and method == 'item/tool/call':
                send({'id': event['id'], 'result': save_checkpoint(params)})
            elif 'id' in event and method:
                origin_accepted = origin_approval(event, allowed_origins)
                app_accepted = app_approval(event, allowed_apps)
                accepted = origin_accepted or app_accepted
                emit({'type': 'approval.resolved', 'method': method,
                      'requested_tool': (params.get('_meta') or {}).get('tool_name'),
                      'origin': (params.get('_meta') or {}).get('origin'),
                      'app': ((params.get('_meta') or {}).get('tool_params') or {}).get('app') if app_accepted else None,
                      'accepted': accepted, 'basis': 'owner_authorized_origin' if origin_accepted else 'owner_authorized_app' if app_accepted else 'not_authorized'})
                denied = denied or not accepted
                if method == 'mcpServer/elicitation/request':
                    response = {'action': 'accept' if accepted else 'decline',
                                'content': {} if accepted else None, '_meta': None}
                elif method in {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'}:
                    response = {'decision': 'decline'}
                elif method == 'item/permissions/requestApproval':
                    response = {'permissions': {}, 'scope': 'turn'}
                else:
                    send({'id': event['id'], 'error': {'code': -32601, 'message': 'Not authorized by collection owner'}})
                    continue
                send({'id': event['id'], 'result': response})
            elif event.get('id') == 5:
                emit({'type': 'collection.finish_acknowledged', 'accepted': not bool(event.get('error'))})
            elif event.get('error'):
                emit(failure_event(event['error']))
                return 1
            elif method == 'error':
                last_failure = failure_event(params.get('error'))
                if last_failure['error'] in {'executor_api_key_disabled', 'executor_authentication_failed'} or not params.get('willRetry', False):
                    emit(last_failure)
                    return 1
            elif event.get('id') == 1:
                send({'method': 'initialized', 'params': {}})
                options = {'cwd': os.getcwd(), 'approvalPolicy': 'on-request',
                           'approvalsReviewer': 'user', 'sandbox': 'read-only', 'ephemeral': False}
                if checkpoint_dir is not None:
                    options['dynamicTools'] = [{'type': 'function', 'name': CHECKPOINT_TOOL,
                        'description': 'Save one fully read public post with its original text, observed comments, unsent draft and Chinese translations. The controller validates actual browser evidence and the current task before saving. No publication or other actions are possible. Call immediately after completing each post, before reading another.',
                        'inputSchema': {'type': 'object', 'additionalProperties': False,
                                        'properties': {'post': schema['properties']['posts']['items']}, 'required': ['post']}}]
                request(2, 'thread/start', options)
            elif event.get('id') == 2:
                thread_id = event['result']['thread']['id']
                emit({'type': 'thread.started', 'thread_id': thread_id})
                match = re.search(r'采集机器人：([^。\n]{1,120})。', prompt)
                request(4, 'thread/name/set', {'threadId': thread_id,
                                             'name': '采集：' + (match.group(1) if match else '社区机器人')})
                request(3, 'turn/start', {'threadId': thread_id,
                                        'input': [{'type': 'text', 'text': prompt, 'text_elements': []}],
                                        'outputSchema': schema})
            elif event.get('id') == 3:
                turn_id = event.get('result', {}).get('turn', {}).get('id')
            elif method == 'turn/started':
                turn_id = params.get('turn', {}).get('id')
            elif method in {'item/started', 'item/completed'}:
                item = params.get('item', {})
                if item.get('type') in {'mcpToolCall', 'agentMessage', 'dynamicToolCall'}:
                    item = dict(item)
                    item['type'] = {'mcpToolCall': 'mcp_tool_call', 'agentMessage': 'agent_message', 'dynamicToolCall': 'dynamic_tool_call'}[item['type']]
                    emit({'type': method.replace('/', '.'), 'item': item})
                    if method == 'item/completed' and item['type'] == 'mcp_tool_call' and item.get('server') in {'cua_repl', 'node_repl'}:
                        browser_calls += 1
                if method == 'item/completed' and item.get('type') == 'agent_message' and item.get('phase') != 'commentary':
                    final = item.get('text')
            elif method == 'turn/completed':
                if params.get('turn', {}).get('status') != 'completed':
                    emit(failure_event(params['turn']['error']) if params.get('turn', {}).get('error') else last_failure or failure_event({}))
                    return 1
                if denied:
                    result = {'posts': [], 'evidence': {'tool': 'mcp__node_repl', 'session': 'An additional browser permission needs owner approval.', 'observed_urls': []}, 'error': 'browser_permission_required'}
                else:
                    result = json.loads(final or '')
                    if not isinstance(result, dict):
                        return 1
                output.write_text(json.dumps(result, ensure_ascii=False))
                emit({'type': 'turn.completed'})
                return 0
        return 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        proc.stdin.close()
        proc.stdout.close()
        reader.join(timeout=1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--schema', required=True, type=Path)
    parser.add_argument('--allowed-origin', action='append', default=[])
    parser.add_argument('--allowed-app', action='append', choices=['com.google.Chrome'], default=[])
    parser.add_argument('--checkpoint-dir', type=Path)
    parser.add_argument('--finish-after-seconds', type=float)
    parser.add_argument('--max-browser-calls', type=int)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    os.umask(0o077)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    try:
        return run(command, sys.stdin.read(), json.loads(args.schema.read_text()), args.output, set(args.allowed_origin), set(args.allowed_app),
                   checkpoint_dir=args.checkpoint_dir, finish_after_seconds=args.finish_after_seconds,
                   max_browser_calls=args.max_browser_calls)
    except (OSError, ValueError, KeyError, TypeError):
        return 1


if __name__ == '__main__':
    sys.exit(main())

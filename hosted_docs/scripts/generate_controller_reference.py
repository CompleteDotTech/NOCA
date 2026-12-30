#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate controller API references from local contracts and handler behavior.

No controller connections, credentials, service startup, or captured responses are
used. Computer imports its production app without entering lifespan. Browser and
terminal register only AST-extracted route signatures and their real models, so
schema generation cannot launch a browser or shell.
"""
from __future__ import annotations

import argparse
import ast
import copy
import importlib.util
import json
import shlex
import sys
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'hosted_docs' / 'apis'
SCHEMA_SNIPPETS = ROOT / 'hosted_docs' / 'snippets' / 'controller-schemas'
sys.path.insert(0, str(ROOT / 'controllers'))

from fastapi import APIRouter, FastAPI
from jsonschema import Draft202012Validator

METHODS = {'get', 'post', 'put', 'patch', 'delete', 'head', 'options'}

def obj(properties, required=None, description=None, additional=False):
    result = {'type': 'object', 'properties': properties,
              'required': list(properties) if required is None else required,
              'additionalProperties': additional}
    if description: result['description'] = description
    return result

def string(description=None):
    return {'type': 'string', **({'description': description} if description else {})}

def number(description=None):
    return {'type': 'number', **({'description': description} if description else {})}

def integer(description=None):
    return {'type': 'integer', **({'description': description} if description else {})}

def boolean(): return {'type': 'boolean'}
def nullable(schema): return {'anyOf': [schema, {'type': 'null'}]}
def ref(name): return {'$ref': '#/components/schemas/' + name}
def array(schema): return {'type': 'array', 'items': schema}
def enum(*values): return {'type': 'string', 'enum': list(values)}
def literal(value): return {'type': 'boolean' if isinstance(value, bool) else 'string', 'enum': [value]}
def response(schema, description='Successful response'):
    return {'description': description, 'content': {'application/json': {'schema': schema}}}

def operations(document):
    for path, item in document['paths'].items():
        for method, operation in item.items():
            if method in METHODS: yield path, method, operation


def signature_schema(name):
    """Register real decorators/models without importing runtime service modules."""
    directory = ROOT / 'controllers' / (name + '_controller')
    spec = importlib.util.spec_from_file_location(name + '_reference_models', directory / 'models/schemas.py')
    models = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = models
    spec.loader.exec_module(models)
    main = ast.parse((directory / 'main.py').read_text())
    app_call = next(n.value for n in main.body if isinstance(n, ast.Assign)
                    and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                    and n.value.func.id == 'FastAPI')
    options = {kw.arg: ast.literal_eval(kw.value) for kw in app_call.keywords
               if kw.arg in {'title', 'description', 'version'}}
    app = FastAPI(**options)
    for path in [*sorted((directory / 'api').glob('*_routes.py')), directory / 'main.py']:
        tree = ast.parse(path.read_text())
        namespace = {'APIRouter': APIRouter, 'app': app, **vars(models)}
        nodes = []
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == 'APIRouter':
                nodes.append(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                and d.func.attr in METHODS for d in node.decorator_list):
                node = copy.deepcopy(node)
                doc = ast.get_docstring(node)
                node.body = ([ast.Expr(value=ast.Constant(value=doc))] if doc else []) + [ast.Pass()]
                nodes.append(node)
        module = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
        exec(compile(module, str(path), 'exec'), namespace)
        if 'router' in namespace: app.include_router(namespace['router'])
    return app.openapi()


def add_common(document, name):
    document['info']['title'] = name.title() + ' controller API'
    document['info']['description'] = (
        'Endpoint input and response schemas for the current repository implementation. '
        'Requests require HTTPS and a controller bearer token. Configure the target address '
        'and trusted CA in your own client. '
        'Response schemas filled from handlers describe returned data; they do not add runtime validation.'
    )
    # A reserved example domain keeps snippets usable as templates.
    document['servers'] = [{'url': 'https://controller.example.com',
                            'description': 'Placeholder: replace with your controller HTTPS base URL.'}]
    document.setdefault('components', {})['securitySchemes'] = {
        'BearerAuth': {'type': 'http', 'scheme': 'bearer', 'description': 'Controller service token.'}}
    document['security'] = [{'BearerAuth': []}]
    for path, method, op in operations(document):
        op['security'] = [{'BearerAuth': []}]
        op.setdefault('tags', [path.strip('/').split('/')[0] or 'service'])
        op['x-fern-slug'] = method + '-' + (path.strip('/').replace('/', '-').replace('{', '').replace('}', '') or 'root')
    return document


def normalize_literals(document):
    """Retain JSON Schema const and expose its equivalent enum to Fern."""
    def visit(value):
        if isinstance(value, dict):
            if 'const' in value:
                value['enum'] = [value['const']]
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(document)


def request_example(schema, document, field=''):
    """Build a minimal, synthetic request from the supported schema."""
    if '$ref' in schema:
        return request_example(document['components']['schemas'][schema['$ref'].split('/')[-1]], document, field)
    if 'const' in schema:
        return schema['const']
    if 'default' in schema:
        return schema['default']
    if 'enum' in schema:
        return schema['enum'][0]
    for union in ('oneOf', 'anyOf'):
        if union in schema:
            variant = next(s for s in schema[union] if s.get('type') != 'null')
            return request_example(variant, document, field)
    kind = schema.get('type')
    if kind == 'object':
        return {key: request_example(schema['properties'][key], document, key)
                for key in schema.get('required', [])}
    if kind == 'array':
        if field == 'keys':
            return ['ctrl', 'c']
        return [request_example(schema['items'], document, field)
                for _ in range(max(1, schema.get('minItems', 0)))]
    if kind == 'boolean':
        return True
    if kind in {'integer', 'number'}:
        return max(1, schema.get('minimum', 0), schema.get('exclusiveMinimum', 0) + 1)
    if kind == 'string':
        examples = {
            'state_id': 'state_example', 'root_id': 'root_example',
            'artifact_id': 'artifact_example', 'ref': '@e1',
            'session_id': 'session_example', 'operation_id': 'operation_example',
            'download_id': 'session_download_0', 'target_id': 'target_example',
            'url': 'https://example.com', 'command': 'pwd', 'key': 'enter',
            'text': 'Example text', 'content': 'Example text', 'path': 'example.txt',
            'option_index': '0',
        }
        return examples.get(field, 'example')
    raise ValueError(f'Cannot generate a request example for {field}: {schema}')


def add_curl_examples(document):
    """Override Fern's cURL snippets so certificate trust is always explicit."""
    def checked_example(schema, field=''):
        value = request_example(schema, document, field)
        Draft202012Validator({**schema, 'components': document['components']}).validate(value)
        return value

    for path, method, op in operations(document):
        url_path = path
        query = []
        for parameter in op.get('parameters', []):
            if not parameter.get('required'):
                continue
            value = checked_example(parameter['schema'], parameter['name'])
            if parameter['in'] == 'path':
                url_path = url_path.replace('{' + parameter['name'] + '}', str(value))
            elif parameter['in'] == 'query':
                if path == '/command/working-directory' and parameter['name'] == 'path':
                    value = '.'
                query.append((parameter['name'], value))
        url = document['servers'][0]['url'].rstrip('/') + url_path
        if query:
            url += '?' + urlencode(query)
        parts = [f'curl -X {method.upper()} --fail --show-error',
                 '  --cacert /path/to/ca.pem',
                 '  -H "Authorization: Bearer $NOCA_SERVICE_TOKEN"']
        body = op.get('requestBody', {}).get('content', {}).get('application/json')
        if body is not None:
            example = checked_example(body['schema'])
            parts += ['  -H "Content-Type: application/json"',
                      '  --data ' + shlex.quote(json.dumps(example, indent=2, ensure_ascii=False))]
        parts.append('  ' + shlex.quote(url))
        if path == '/artifacts/{artifact_id}':
            parts.append('  --output screenshot.png')
        op['x-codeSamples'] = [{'lang': 'curl', 'label': 'cURL', 'source': ' \\\n'.join(parts)}]


def shared_errors(document, name):
    schemas = document['components'].setdefault('schemas', {})
    schemas['HTTPError'] = obj({'detail': string('Human-readable error; inspect HTTP status.')})
    for path, method, op in operations(document):
        errors = {401: 'Missing or empty bearer authorization.',
                  403: 'Bearer token is not accepted.',
                  503: 'Service authentication is not configured.'}
        if name == 'browser':
            if path not in {'/', '/health', '/test', '/test-browser'}:
                errors[500] = 'Browser/provider or handler failure; an effect may already have occurred.'
            if path not in {'/', '/health', '/test', '/test-browser', '/session/initiate', '/session/list', '/session/count'}:
                errors[404] = 'Session, indexed element, or download is unavailable.'
            if path in {'/navigation/go_to_url', '/interaction/copy_element_text', '/interaction/select_dropdown_option'}:
                errors[422] = 'Invalid input, empty element text, or invalid dropdown selection.'
        else:
            if path not in {'/', '/health', '/test', '/status'}:
                errors[500] = 'Unhandled route error. Some utility handlers also wrap service-unavailable errors as 500.'
            if path == '/operation/{operation_id}': errors[404] = 'Operation is absent, or cancellation was requested after completion.'
            if path == '/file/read':
                errors[404] = 'The file read failed, including path, permission, or decoding failures.'
                op['responses']['413'] = response(ref('HTTPError'), op['responses']['413']['description'])
            if path in {'/file/write', '/command/working-directory'} and method == 'post': errors[400] = 'File write or directory selection failed.'
        for status, description in errors.items():
            key = str(status)
            if key in op['responses']:
                # A 422 can be either FastAPI validation data or a handler detail string.
                prior = op['responses'][key]['content']['application/json']['schema']
                op['responses'][key] = response({'anyOf': [prior, ref('HTTPError')]}, description + ' Request-model validation can also return field errors.')
            else: op['responses'][key] = response(ref('HTTPError'), description)


def browser_responses(document):
    schemas = document['components']['schemas']
    schemas['StringResult'] = obj({'result': string('Operation-specific text; may contain page or interaction content.')})
    schemas['Tab'] = obj({'target_id': string(), 'url': string(), 'title': string()})
    schemas['BrowserTab'] = obj({'target_id': string(), 'url': string(), 'title': string()}, required=[], additional=True,
        description='Tab model serialized by browser-use. Fields beyond the common tab identifiers depend on the installed browser-use version.')
    schemas['SessionList'] = obj({'total_sessions': integer(), 'max_sessions': integer(), 'sessions': array({'anyOf': [
        obj({'session_id': string(), 'active_downloads': integer(), 'has_browser': boolean(), 'has_context': boolean()}),
        obj({'session_id': string(), 'error': string()})]})})
    schemas['SessionCount'] = obj({'active_sessions': integer(), 'max_sessions': integer()})
    schemas['CurrentState'] = obj({'result': obj({
        'url': string(), 'title': string(), 'tabs': array(ref('BrowserTab')),
        'current_target_id': nullable(string()),
        'help': string(), 'interactive_elements': string('Indexed DOM representation, not an array.'),
        'scroll_info': obj({'pixels_above': number(), 'pixels_below': number(), 'total_height': number()}),
        'viewport_height': number(), 'tab_count': integer()}),
        'screenshot': nullable(string('Base64 image data when browser-use supplies a screenshot.'))})
    schemas['CreateTabResult'] = obj({'result': obj({'message': string(), 'initial_tab_count': integer(),
        'current_tab_count': integer(), 'new_tab_url': string(), 'target_id': string(),
        'all_tabs': array(ref('Tab')), 'success': literal(True)})})
    schemas['SwitchTabResult'] = obj({'result': obj({'message': string(), 'switched_to_target_id': string(),
        'current_tab': ref('Tab'), 'available_tabs': array(ref('Tab'))})})
    schemas['CloseTabResult'] = obj({'result': obj({'message': string(), 'closed_tab': ref('Tab'),
        'remaining_tabs': array(ref('Tab')), 'remaining_tab_count': integer()})})
    # These event results are intentionally passed through by the implementation.
    schemas['ProviderResult'] = obj({'result': {
        'description': 'JSON-serializable browser-use event result, returned without a controller response model. Its structure depends on the installed provider; no narrower type is enforced.',
        'anyOf': [string(), {'type': 'object', 'additionalProperties': True}, array({}), number(), boolean(), {'type': 'null'}]}})
    schemas['ElementInfo'] = obj({'tagName': string(), 'href': string(), 'hasDownloadAttr': boolean(),
        'isLink': boolean(), 'attributes': {'type': 'object', 'additionalProperties': True}})
    schemas['ActiveBrowserDownload'] = obj({'id': string(), 'status': literal('in_progress'),
        'url': string(), 'suggested_filename': string(), 'automatic': literal(True)})
    schemas['CompletedBrowserDownload'] = obj({'id': string(), 'path': string(), 'status': literal('completed'),
        'automatic': literal(True), 'file_name': string()})
    schemas['TrackedDownload'] = obj({'status': enum('started', 'in_progress', 'completed', 'failed'),
        'started_at': number('Monotonic event-loop timestamp, not Unix time.'), 'element_info': ref('ElementInfo'),
        'path': string(), 'completed_at': number(), 'error': string(), 'failed_at': number()},
        required=['status', 'started_at', 'element_info'], description='Path/completed_at appear on completion; error/failed_at appear on failure. Internal task objects are omitted.')
    schemas['ListedTrackedDownload'] = copy.deepcopy(schemas['TrackedDownload'])
    schemas['ListedTrackedDownload']['properties']['id'] = string()
    schemas['ListedTrackedDownload']['required'].append('id')
    schemas['DownloadStatus'] = obj({'result': {'anyOf': [ref('ActiveBrowserDownload'), ref('CompletedBrowserDownload'), ref('TrackedDownload')]}})
    schemas['DownloadList'] = obj({'result': array({'anyOf': [ref('ActiveBrowserDownload'), ref('CompletedBrowserDownload'), ref('ListedTrackedDownload')]})})
    active = copy.deepcopy(schemas['ActiveBrowserDownload']);active['properties']['progress_percent'] = literal('unknown');active['required'].append('progress_percent')
    completed = copy.deepcopy(schemas['CompletedBrowserDownload']);completed['properties'].update({'progress_percent': {'type': 'integer', 'enum': [100]}, 'file_size': integer(), 'file_exists': boolean()});completed['required'] += ['progress_percent', 'file_size', 'file_exists']
    schemas['DownloadProgress'] = obj({'result': {'anyOf': [active, completed,
        obj({'download_id': string(), 'status': enum('started', 'in_progress'), 'elapsed_time_seconds': number(), 'started_at': number(), 'element_info': ref('ElementInfo')}),
        obj({'download_id': string(), 'status': literal('completed'), 'total_time_seconds': number(), 'file_path': string(), 'completed_at': number()}),
        obj({'download_id': string(), 'status': literal('failed'), 'total_time_seconds': number(), 'error': string(), 'failed_at': number()})]}})
    mapping = {'/session/list': 'SessionList', '/session/count': 'SessionCount', '/state/get_current_state': 'CurrentState',
        '/navigation/create_new_tab': 'CreateTabResult', '/navigation/switch_tab': 'SwitchTabResult', '/navigation/close_tab': 'CloseTabResult',
        '/interaction/get_dropdown_options': 'ProviderResult', '/interaction/select_dropdown_option': 'ProviderResult',
        '/download/get_status': 'DownloadStatus', '/download/get_all': 'DownloadList', '/download/get_progress': 'DownloadProgress'}
    for path, method, op in operations(document):
        if path == '/session/initiate': continue
        if path == '/':
            schema = obj({'message': string(), 'version': string(), 'description': string(),
                          'endpoints': obj({k: string() for k in ['session','navigation','interaction','state','download','docs','health']})})
        elif path == '/health': schema = obj({'status': literal('healthy'), 'message': string(), 'version': string()})
        elif path in {'/test', '/test-browser'}: schema = obj({'status': literal('ok'), 'message': string()})
        else: schema = ref(mapping.get(path, 'StringResult'))
        op['responses']['200'] = response(schema)
    notes = {
        '/session/initiate': 'Create an API session. Chromium connects when the first browser operation needs it. An omitted body or empty object uses default browser arguments. When the session limit is reached, the controller cleans up and removes the oldest session.',
        '/session/cleanup': 'Removes the API session after cleanup. In Linux shared-CDP mode, only the selected tab is closed; external Chromium and profile/download files remain. Background transfers are not guaranteed cancelled.',
        '/session/list': 'List tracked sessions. `has_browser` indicates that a browser object exists, not that its connection is ready. `has_context` does not establish that the session has a separate browser context.',
        '/state/get_current_state': 'Returns the current page, tabs, indexed DOM text, and optional screenshot. Obtain fresh indices after navigation, tab switching, or DOM changes.',
        '/interaction/click_element': 'The result is descriptive text. A recognized download click embeds its tracking ID in that text; no top-level download_id is returned. A lost response does not prove no click occurred.',
        '/interaction/input_text': 'Enter text into the element identified by an integer `index` from the current page state. The controller does not check a saved observation or suppress duplicate requests.',
        '/interaction/scroll': 'Signed x/y deltas select direction. Defaults are x=0 and y=500. Explicit y=0 also uses the 500 fallback; null can fail direction comparison.',
        '/interaction/get_dropdown_options': 'Passes through the browser-use options event result. Selection expects option entries with index and text, possibly encoded as JSON text; inspect the returned value rather than assuming a fixed controller model.',
        '/interaction/select_dropdown_option': 'option_index is a string. The controller reads options and maps that index to option text before dispatching selection. The selection event result is passed through unchanged.',
        '/interaction/paste_text': 'Requires an INPUT or TEXTAREA. Replaces the whole value with clipboard text, emits input/change events, and checks readback; does not send an OS paste shortcut.',
        '/navigation/switch_tab': 'Use a full target_id. Substring matching selects the first matching tab and is not a tab-authorization boundary.',
        '/navigation/close_tab': 'Uses first matching full/substring target ID. closed_tab.target_id echoes the supplied identifier; remaining tabs contain full IDs.',
        '/download/get_status': 'Find a download by its browser-monitor ID, completed-file ID, filename, or controller tracking ID. The response fields depend on how the download is tracked. A timeout or lost response does not cancel the transfer.',
        '/download/get_all': 'List downloads from the browser monitor, completed files, and controller tracking. These records belong to the session and are removed on cleanup or restart; downloaded files may remain.',
        '/download/get_progress': 'Browser-monitor progress can be the string `unknown`. Completed files report 100; controller records report timing and state instead of a percentage. Completed-file IDs are supported here; filename lookup is specific to the status endpoint.'}
    for path, method, op in operations(document):
        if path in notes: op['description'] = notes[path]
    return document


def terminal_responses(document):
    schemas = document['components']['schemas']
    metadata = obj({'operation_id': string(), 'command': string(), 'status': enum('pending','running','completed','failed','cancelled'),
        'started_at': number(), 'completed_at': nullable(number()), 'timeout': nullable(number()),
        'working_directory': string(), 'elapsed_time': number()})
    schemas['ActiveOperationsResponse']['properties']['operations'] = {'type': 'object', 'additionalProperties': metadata}
    schemas['StatusResponse'] = {'anyOf': [obj({'server_status': literal('running'), 'terminal_operator_status': literal('active'),
        'working_directory': nullable(string()), 'state_info': nullable(string('Text representation of shared state, not a nested JSON object.')),
        'api_design': string(), 'endpoints': obj({
            'command_execution': obj({k: string() for k in ['sync','async','working_directory']}),
            'file_operations': obj({k: string() for k in ['read','write','is_directory','exists']}),
            'operation_management': obj({k: string() for k in ['status','list_all','cancel','output','state','cleanup']})}),
        'usage_pattern': obj({'sync_operations': string(), 'async_operations': obj({k: string() for k in ['step_1','step_2','step_3']})})}),
        obj({'server_status': literal('running'), 'terminal_operator_status': literal('error'), 'error': string()})]}
    for path, method, op in operations(document):
        schema = None
        if path == '/': schema = obj({'message': string(), 'version': string(), 'description': string(),
            'endpoints': obj({k: array(string()) for k in ['command_execution','file_operations','operation_management','utility']})})
        elif path == '/health': schema = obj({'status': literal('healthy'), 'message': string(), 'version': string(), 'python_version': string()})
        elif path == '/test': schema = obj({'status': literal('ok'), 'message': string()})
        elif path == '/status': schema = ref('StatusResponse')
        elif path == '/operation/{operation_id}' and method == 'delete': schema = obj({'message': string()})
        elif path == '/operation/cleanup': schema = ref('TerminalResponse')
        if schema: op['responses']['200'] = response(schema)
    notes = {
        ('/command/execute','post'): 'Runs shell text in the shared persistent shell. HTTP 200 can contain success=false. Up to 1 MiB of normalized UTF-8 text fits in `output` with `output_tail` set to null. For longer results, `output` holds the beginning and `output_tail` holds up to 4,096 bytes from the end within the same 1 MiB limit. `output_truncated=true` indicates an omitted middle section. The exit status is preserved. Timeout defaults to 300 seconds. Null or zero selects 30. The timer covers submission and execution, excluding lock waits and setup. No duplicate-execution suppression is provided.',
        ('/command/execute-async','post'): 'Start a background command and return an operation ID with status `started`. Poll that ID for execution status and results. `working_directory` changes the shared directory before the command is queued. An invalid directory returns HTTP 500.',
        ('/command/working-directory','post'): 'path is a required query parameter, not a JSON body. Relative values resolve against the service process directory. The recorded directory applies before a later shell command.',
        ('/operation/{operation_id}','get'): 'running can mean waiting for the shared shell lock. If `result.output_truncated` is true, `result.output` and `result.output_tail` contain the beginning and end of the command output within a combined 1 MiB limit. elapsed_time continues increasing after completion. Use completed_at minus started_at for finished duration.',
        ('/operation/{operation_id}','delete'): 'Marks the operation cancelled immediately. Commands waiting for the lock are skipped. After dispatch, the command can still affect the target. The service holds the lock and drains output until completion, shell exit, or the original timeout.',
        ('/operation/','get'): 'Includes completed records awaiting cleanup. Values contain metadata, not the nested final result; request the individual operation to retrieve its result.',
        ('/operation/output','post'): 'Returns the last assembled `output`, `output_tail`, and `output_truncated` flag from the shared shell. Both parts share the 1 MiB limit per command. Cancelled commands leave this result unchanged.',
        ('/operation/state','post'): 'output is a text representation containing working_directory, active_operations, and process_alive. It is not a nested JSON object.',
        ('/operation/cleanup','post'): 'Removes records with completion timestamps. Does not reset the shell, clear environment variables, or cancel running work.',
        ('/file/read','post'): 'Reads text directly through filesystem APIs, preserving newline sequences. If the file or the UTF-8 representation of its decoded text exceeds 1 MiB, the route returns HTTP 413 without partial content. Other read failures return HTTP 404. Relative paths use the tracked directory. Null encoding selects the service default.',
        ('/file/write','post'): 'Encodes before opening, then replaces file content. No parent creation or atomic rename. A failed write becomes HTTP 400. File operations execute outside the shell command lock.',
        ('/file/exists','post'): 'Returns the string True or False under output. Relative paths use the tracked directory. A helper failure may be represented by success=false at HTTP 200.',
        ('/file/is-directory','post'): 'Returns the string True or False under output. This is a filesystem predicate, not a shell command.'}
    for path, method, op in operations(document):
        if (path,method) in notes:op['description'] = notes[path,method]
    return document


def computer_contract(document):
    """Project source contracts onto currently admitted action shapes.

The public model contains reserved variants rejected by StrictReconciler. The
reference must not advertise those variants as executable capabilities.
"""
    schemas = document['components']['schemas']
    excluded = {'BrowserJavascriptAction', 'ClipboardWriteAndPasteAction', 'ZoomPointTarget'}
    def supported(value):
        if isinstance(value, dict):
            for union in ('oneOf','anyOf'):
                if union in value:
                    value[union] = [v for v in value[union] if v.get('$ref','').split('/')[-1] not in excluded]
            if 'discriminator' in value:
                mapping=value['discriminator'].get('mapping',{})
                value['discriminator']['mapping']={k:v for k,v in mapping.items() if v.split('/')[-1] not in excluded}
            props=value.get('properties',{})
            props.pop('expect',None)
            if 'confidence' in props:
                props['confidence']['description']='Optional confidence. Values below the configured verification_confidence_threshold are refused; the default threshold is 0.7.'
            for child in value.values():supported(child)
        elif isinstance(value,list):
            for child in value:supported(child)
    supported(schemas)
    for name in ('TypeTextAction','KeyboardTypeRequest'):
        schemas[name]['properties']['target']=ref('FocusedTarget')
        schemas[name]['properties']['replace']['const']=False
        schemas[name]['properties']['replace']['description']='Must be false. To replace text through accessibility, use set_text on a node that supports it.'
    # The accessibility convenience route validates a semantic-only lane.
    semantic={'ClickAction','ScrollAction','PressAction','FocusAction','SetValueAction','SetTextAction','IncrementAction','DecrementAction','SelectAction','ExpandAction','CollapseAction','InvokeAction'}
    action=schemas['AccessibilityActionRequest']['properties']['action']
    action['oneOf']=[v for v in action['oneOf'] if v['$ref'].split('/')[-1] in semantic]
    action['discriminator']['mapping']={k:v for k,v in action['discriminator']['mapping'].items() if v.split('/')[-1] in semantic}
    for name in ('ClickAction','ScrollAction'):
        cloned=copy.deepcopy(schemas[name]);cloned['properties']['target']=ref('SemanticRefTarget')
        if name=='ClickAction':
            cloned['properties']['count'].update({'const':1,'maximum':1})
            cloned['properties']['button']={'type':'string','enum':['left','right'],'default':'left'}
        semantic_name='Semantic'+name;cloned['title']=semantic_name;schemas[semantic_name]=cloned
        for v in action['oneOf']:
            if v['$ref'].split('/')[-1]==name:v['$ref']=ref(semantic_name)['$ref']
        for k,v in action['discriminator']['mapping'].items():
            if v.split('/')[-1]==name:action['discriminator']['mapping'][k]=ref(semantic_name)['$ref']
    # Drop unused components after projection, leaving response/error schemas intact.
    reachable=set()
    def collect(value):
        if isinstance(value,dict):
            reference=value.get('$ref','')
            if reference.startswith('#/components/schemas/'):
                name=reference.split('/')[-1]
                if name not in reachable:
                    reachable.add(name);collect(schemas[name])
            for child in value.values():collect(child)
        elif isinstance(value,list):
            for child in value:collect(child)
    collect(document['paths'])
    document['components']['schemas']={k:v for k,v in schemas.items() if k in reachable}
    descriptions = {
        '/actions': 'Submit an ordered batch of 1–20 actions against one `state_id`. All actions must support the same execution mode: accessibility (`semantic`) or screen input (`visual`). Returns each action’s result and any new observation captured after execution.',
        '/accessibility/action': 'Perform one accessibility action on a node from a saved observation. The `action` field selects the operation and its required fields. Requires `computer.act.semantic` scope, and the selected node must support the operation.',
        '/mouse/click': 'Click an accessibility node or a screen target. A node reference uses a supported accessibility operation; a screen point or region uses pointer input.',
        '/mouse/moveTo': 'Move the pointer to a visual target over `duration_ms`. Coordinates are interpreted against the supplied visual observation. Requires `computer.act.visual` scope.',
        '/mouse/drag': 'Drag from `from` to `to` using the selected button, duration, and interpolation steps. Both endpoints belong to the supplied visual observation. Requires `computer.act.visual` scope.',
        '/mouse/scroll': 'Scroll an accessibility node or a screen target in the requested direction. Accessibility scrolling uses operations supported by the node; its amount does not specify an exact pixel distance.',
        '/keyboard/type': 'Type text into the currently focused target, with optional spacing between characters. `replace` must be false; replacing a semantic node value uses `set_text` through the accessibility action API.',
        '/keyboard/keyPress': 'Press and release a key on the focused target, optionally repeating it with an interval between presses. Requires `computer.act.visual` scope.',
        '/keyboard/hotkey': 'Press the keys in the `keys` array as a combination on the focused target. Requires `computer.act.visual` scope.',
        '/keyboard/keyDownUp': 'Hold a key on the focused target for `duration_ms`, then release it within the same action. This route does not leave a key held for a later request. Requires `computer.act.visual` scope.',
        '/accessibility/roots': 'Discover observable roots, filtered by application, process, root kind, or text query. Returned root identifiers select the scope of a subsequent observation.',
        '/accessibility/windows': 'List window roots using the application, process, and text filters. This is the window-only form of root discovery.',
        '/accessibility/snapshot': 'Capture and retain a semantic observation of the selected root. Returns a `state_id`, an accessibility outline, and node references for subsequent reads and actions.',
        '/accessibility/search': 'Search nodes in a retained semantic state using the supplied query and filters. Results refer to that observation; searching does not capture a new live state.',
        '/accessibility/expand': 'Return more of the retained accessibility tree beneath a node reference. This reads an observation; it does not expand a widget in the target application.',
        '/accessibility/inspect': 'Read the stored properties and advertised actions of a node in a retained semantic state.',
        '/accessibility/read-text': 'Read text from a node in a retained semantic state, subject to the request limits and protected-content rules.',
        '/accessibility/capabilities': 'Report the semantic provider and its observation and action capabilities. Use these flags to determine which accessibility operations are available on this target.',
        '/accessibility/diagnostics': 'Return semantic provider diagnostics for troubleshooting accessibility access. Requires `computer.debug` scope.',
        '/screenshot/': 'Capture and retain a visual observation, returning coordinate metadata and an artifact reference. Select a root or display, not both. Image bytes are retrieved through the artifact endpoint.',
        '/screenshot/screen': 'Return screen geometry used to interpret display and desktop coordinates. This does not capture an image.',
        '/screenshot/capabilities': 'Report the visual provider and its supported capture and input capabilities.',
        '/artifacts/{artifact_id}': 'Retrieve a retained screenshot artifact as PNG or JPEG bytes. The artifact must belong to the authenticated identity and still be stored by the controller.',
        '/debug/inputConfig': 'Inspect the active input configuration and physical-input state. Requires `computer.debug` scope.',
        '/debug/validKeys': 'List the key names accepted by the active input provider. Requires `computer.debug` scope.',
        '/health/live': 'Check that the controller process is responding. This does not establish that the operating-system integrations are ready.',
        '/health/ready': 'Report readiness of the controller dependencies. Returns HTTP 503 with `data.ready: false` when readiness checks fail.',
    }
    for path, method, op in operations(document):
        op['description'] = descriptions[path]
    return document


def verify(document):
    def visit(value):
        if isinstance(value, dict):
            if '$ref' in value:
                reference=value['$ref'];assert reference.startswith('#/'), reference
                found=document
                for part in reference[2:].split('/'):found=found[part.replace('~1','/').replace('~0','~')]
            for child in value.values():visit(child)
        elif isinstance(value,list):
            for child in value:visit(child)
    visit(document)
    for path,method,op in operations(document):
        assert op['responses'], (method,path)
        for status, res in op['responses'].items():
            for media, content in res.get('content',{}).items():
                assert content.get('schema'), (method,path,status,media)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    from computer_controller.main import app
    docs={'computer':computer_contract(copy.deepcopy(app.openapi())),
          'browser':browser_responses(signature_schema('browser')),
          'terminal':terminal_responses(signature_schema('terminal'))}
    for name,doc in docs.items():
        add_common(doc,name)
        if name != 'computer':shared_errors(doc,name)
        normalize_literals(doc)
        add_curl_examples(doc)
        verify(doc)
        content=json.dumps(doc,indent=2,ensure_ascii=False,sort_keys=True)+'\n'
        outputs = {
            OUTPUT / (name + '.openapi.json'): content,
            SCHEMA_SNIPPETS / (name + '.mdx'): (
                '<Accordion title="Copy complete OpenAPI schema">\n\n'
                f'```json {name}.openapi.json maxLines=20\n{content}```\n\n'
                '</Accordion>\n'
            ),
        }
        for path, rendered in outputs.items():
            if args.check:
                if not path.exists() or path.read_text() != rendered:
                    raise SystemExit(f'Out of date: {path.relative_to(ROOT)}')
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(rendered)
        print(f'{name}: {sum(1 for _ in operations(doc))} operations, complete input/response references')

if __name__=='__main__':main()

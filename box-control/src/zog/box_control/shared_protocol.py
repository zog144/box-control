"""Provisional shared compilation wire validation; no content tree reads.

Matches image-build 9175bacb metadata.identity. Server must independently
validate the same fields and all protected path/peer/manifest semantics.
"""
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from .errors import RuntimeOperationError
from .root_protocol import MAX_MESSAGE

CONTRACT = 'zog-shared-compilation-v1'
CAPABILITIES = {'contract': CONTRACT, 'features': [
    'lifecycle', 'finite-jobs', 'authoritative-status']}
TERMINAL = {'open':'ready', 'workspace-open':'ready',
            'workspace-release':'released', 'integrate':'integrated',
            'release':'released'}
FIELDS = {
    'open': {'contract','pipeline_id','attempt_id','root_id','compiler_generation',
             'compiler_root','compiler_manifest_identity','integrity_policy','package_order'},
    'workspace-open': {'root_id','package','source','output','preparation_identity','prefix'},
    'workspace-release': {'root_id','package','workspace_request'},
    'integrate': {'root_id','package','index','prefix','output','result_identity',
                  'output_inventory','replacement','workspace_release'},
    'release': {'root_id','reason'},
}


def need(condition, message):
    if not condition:
        raise RuntimeOperationError(message)


def digest(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'),
                         allow_nan=False).encode()
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RuntimeOperationError('invalid shared request metadata') from exc
    return hashlib.sha256(raw).hexdigest()


def wire_size(value):
    try:
        raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, TypeError, UnicodeError) as exc:
        raise RuntimeOperationError('invalid shared wire metadata') from exc
    need(len(raw) <= MAX_MESSAGE, 'shared request exceeds bounded RPC framing')


def hex_id(value, length=64):
    return type(value) is str and re.fullmatch('[0-9a-f]{%d}' % length, value) is not None


def name(value):
    return type(value) is str and re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9+_.-]*', value) is not None


def prefix(value):
    need(type(value) is list, 'invalid shared integration prefix')
    seen = set()
    for row in value:
        need(type(row) is dict and set(row) == {'package','result','integration'}
             and name(row['package']) and hex_id(row['result']) and hex_id(row['integration'])
             and row['package'] not in seen, 'invalid shared integration prefix row')
        seen.add(row['package'])


def canonical_path(value):
    need(type(value) is str and value.startswith('/') and value != '/'
         and '\x00' not in value and '..' not in PurePosixPath(value).parts
         and str(PurePosixPath(value)) == value and not value.startswith('//'),
         'invalid canonical shared path')
    return Path(value)


def inventory(rows, *, hashes=None):
    need(type(rows) is list, 'invalid shared inventory')
    seen = set()
    for row in rows:
        need(type(row) is dict and {'path','kind','mode'} <= set(row),
             'invalid shared inventory row')
        path, kind, mode = (row[k] for k in ('path','kind','mode'))
        need(type(path) is str and path and not path.startswith('/')
             and '\x00' not in path and '..' not in PurePosixPath(path).parts
             and str(PurePosixPath(path)) == path and path != '.' and path not in seen,
             'invalid or duplicate shared output path')
        seen.add(path)
        need(type(mode) is int and 0 <= mode <= 0o7777 and not mode & 0o6000,
             'invalid shared output mode')
        keys = {'path','kind','mode'}
        if kind == 'file':
            if 'sha256' in row:
                need(hashes is not False and hex_id(row['sha256']), 'invalid output digest')
                keys.add('sha256')
            else:
                need(hashes is not True, 'required output digest missing')
        elif kind == 'symlink':
            keys.add('target')
            need(type(row.get('target')) is str and row['target'] and '\x00' not in row['target'],
                 'invalid output symlink target')
        else:
            need(kind == 'directory', 'unsupported shared output type')
        need(set(row) == keys, 'unexpected shared inventory fields')


def canonical_request(project_root, raw, request_id):
    project = canonical_path(str(project_root))
    need(type(raw) is dict and type(raw.get('operation')) is str, 'invalid shared request')
    op = raw['operation']
    need(op in FIELDS, 'unsupported shared operation')
    fields = FIELDS[op] | {'operation'}
    if op == 'release' and raw.get('reason') == 'complete':
        fields |= {'prefix'}
    need(set(raw) == fields and hex_id(raw.get('root_id'), 32),
         'invalid shared operation fields')
    need(hex_id(request_id) and digest(raw) == request_id, 'shared request identity differs')
    state = project / 'state/image-build'
    if op == 'open':
        need(raw['contract'] == CONTRACT and hex_id(raw['pipeline_id'], 32)
             and name(raw['attempt_id']) and hex_id(raw['compiler_generation'])
             and hex_id(raw['compiler_manifest_identity']), 'invalid shared compiler binding')
        need(raw['root_id'] == digest(dict(pipeline=raw['pipeline_id'],
             attempt=raw['attempt_id'],contract=CONTRACT))[:32], 'shared root identity differs')
        need(canonical_path(raw['compiler_root']) ==
             state/'generations'/raw['compiler_generation']/'root', 'foreign shared compiler root')
        order = raw['package_order']
        need(type(order) is list and bool(order) and all(name(x) for x in order)
             and len(set(order)) == len(order), 'invalid shared package order')
        need(raw['integrity_policy'] in ('full','development','development-final-sha256'),
             'unknown shared integrity policy')
    elif op == 'release':
        need(raw['reason'] in ('complete','abandoned'), 'invalid shared release reason')
    else:
        need(name(raw['package']), 'invalid shared package name')
    if 'prefix' in raw:
        prefix(raw['prefix'])
    if op == 'workspace-open':
        source, output = canonical_path(raw['source']), canonical_path(raw['output'])
        need(source.parent == output.parent and source.name == 'source' and output.name == 'output'
             and source.parent.name == raw['package']
             and source.parent.parent.name == 'packages'
             and source.parent.parent.parent.parent == state/'attempts'
             and hex_id(raw['preparation_identity']), 'foreign shared workspace path or preparation')
    elif op == 'workspace-release':
        need(hex_id(raw['workspace_request']), 'invalid workspace request identity')
    elif op == 'integrate':
        canonical_path(raw['output'])
        need(type(raw['index']) is int and raw['index'] == len(raw['prefix'])
             and hex_id(raw['result_identity']) and hex_id(raw['workspace_release']),
             'invalid shared integration identity')
        inventory(raw['output_inventory'])
        replacement = raw['replacement']
        need(type(replacement) is dict, 'invalid shared replacement intent')
        if replacement:
            need(set(replacement) == {'policy','packages'}
                 and replacement['policy'] == 'replace-inherited-package-dependencies-v1'
                 and type(replacement['packages']) is dict
                 and set(replacement['packages']) == {raw['package']}
                 and hex_id(replacement['packages'][raw['package']]), 'invalid shared replacement binding')
    return json.loads(json.dumps(raw, allow_nan=False))


def receipt(value, request, request_id, binding, *, status=False):
    states = {TERMINAL[request['operation']]}
    if status:
        states |= {'absent','pending','unresolved'}
    need(type(value) is dict and set(value) == {'request_id','root_id','state','binding'}
         and value['request_id'] == request_id and value['root_id'] == request['root_id']
         and value['state'] in states and value['binding'] == binding
         and type(value['binding'].get('uid')) is int and type(value['binding'].get('gid')) is int,
         'foreign or incomplete shared receipt')
    return value

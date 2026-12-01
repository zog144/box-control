"""Durable finite build jobs. Mutation callers hold the project lock."""
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import time

from .boot import current_boot_id
from .durability import replace_json, remove_file, synchronize_directory, _blocked_projects
from .errors import RecoveryRequired, RuntimeOperationError, PersistenceError
from .retention import Retention, TOKEN, WINDOW_SECONDS
from .build_protocol import (canonical_registration, canonical_request, identity,
                             INHERITED_EXECUTION_CONTRACT)


class BuildJobs:
    def __init__(self, control):
        self.control = control
        self.project = control.project
        self.project.validate_external_state()
        self.directory = self.project.state_dir / 'build-job'
        self.resources = self.project.state_dir / 'build-resource'
        self.transport = control.systemd_transport
        self.marker = self.project.state_dir / 'mutation-incomplete.json'

    def path(self, entity):
        kind, key = entity.split(':')
        return (self.resources if kind == 'resource' else self.directory) / (identity(key)+'.json')

    def load(self, entity):
        try:
            raw = json.loads(self.path(entity).read_text())
            if raw['schema'] != 1 or raw['entity'] != entity: raise ValueError('invalid build record')
            return raw
        except FileNotFoundError as exc:
            raise RuntimeOperationError(f'unknown build identity: {entity}') from exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RecoveryRequired(f'cannot read build record {entity}: {exc}') from exc

    @staticmethod
    def require_inherited(raw):
        # Historical identity-bearing records are evidence only. Do not
        # reinterpret their old effective-user selection after an upgrade.
        if raw.get('execution_contract') != INHERITED_EXECUTION_CONTRACT:
            raise RecoveryRequired('legacy build identity is inspection-only; refusing execution replay')

    def save(self, raw):
        replace_json(self.path(raw['entity']), raw)

    def point(self, entity, *, preparing=False):
        replace_json(self.marker, {'schema': 3, 'build_entity': entity, 'preparing': preparing})

    RELEASE_RECOVERY = 'zog-build-release-recovery-v1'

    def _release_marker(self, raw):
        return {'schema': self.RELEASE_RECOVERY, 'build_entity': raw['entity'],
                'intent_sha256': self._prune_digest(raw['intent'])}

    def _read_marker(self):
        try:
            return json.loads(self.marker.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise RecoveryRequired('unreadable build recovery marker') from exc

    def guard_release_recovery(self, entity=None):
        """Before ordinary recovery: never replay a retained registration."""
        marker = self._read_marker()
        if marker is None:
            return
        if marker.get('schema') == self.RELEASE_RECOVERY:
            raise RecoveryRequired('explicit same-resource release recovery required')
        if marker.get('schema') == 3:
            target = marker.get('build_entity', '')
            if target.startswith('resource:') and target != entity:
                if self.path(target).exists():
                    record = self.load(target)
                    if record.get('state') == 'registering':
                        raise RecoveryRequired('explicit registration disposition required')

    def begin_release_recovery(self, resource_id):
        """Transfer a retained pre-job marker atomically, without unlinking it.

        Only the exact public release is admitted; no general recovery,
        retention, or new work is performed while this interlock is held.
        Caller holds the original ProjectLock.
        """
        entity = 'resource:' + identity(resource_id)
        marker = self._read_marker()
        if marker is None or marker.get('build_entity') != entity:
            return False
        old = marker == {'schema': 3, 'build_entity': entity, 'preparing': False}
        recovery = marker.get('schema') == self.RELEASE_RECOVERY
        if not old and not recovery:
            return False
        raw = self.load(entity)
        self.require_inherited(raw)
        if old and raw.get('state') != 'registering':
            return False
        if (raw.get('resource_id') != resource_id
                or canonical_registration(raw['intent']) != raw['intent']
                or raw.get('state') not in ('registering', 'releasing', 'released')):
            raise RecoveryRequired('release recovery record differs')
        self.project._validate_controller_state()
        # Partial publication and other recovery evidence cannot be ignored.
        for entry in self.project.state_dir.iterdir():
            if (entry.name.startswith(self.marker.name + '.')
                    or any(entry.name == name or entry.name.startswith(name + '.')
                           for name in ('session-recovery-pending.json',
                                        'build-pruning.json', 'retention-incomplete.json'))):
                raise RecoveryRequired('other recovery evidence remains')
        for directory in (self.resources, self.directory):
            if directory.exists():
                for entry in directory.iterdir():
                    if entry.suffix != '.json':
                        raise RecoveryRequired('partial build record publication remains')
                    if directory == self.directory:
                        job = self.load('job:' + entry.stem)
                        if job['request']['build_root_id'] == resource_id:
                            raise RecoveryRequired('pre-job release has associated job evidence')
        selected = self._release_marker(raw)
        if recovery and marker != selected:
            raise RecoveryRequired('release recovery marker differs')
        if old:
            replace_json(self.marker, selected)
        # A visible replacement may have failed its parent directory barrier.
        synchronize_directory(self.marker.parent)
        return True

    def finish_release_recovery(self, resource_id):
        raw = self.load('resource:' + identity(resource_id))
        if raw.get('state') != 'released' or self._read_marker() != self._release_marker(raw):
            raise RecoveryRequired('release recovery has not reached its terminal state')
        # The row can be visible after an interrupted rename; re-establish its
        # directory barrier before removing the only remaining admission fence.
        synchronize_directory(self.resources)
        remove_file(self.marker)
        _blocked_projects.discard(self.project.path)

    def admission(self, entity=None):
        self.guard_release_recovery(entity)
        if self.marker.exists():
            marker = json.loads(self.marker.read_text())
            if marker.get('schema') == 3:
                target = marker['build_entity']
                absent = marker.get('preparing') is True and not self.path(target).exists()
                record = None if absent else self.load(target)
                if record is not None:
                    self.require_inherited(record)
                if target != entity and record is not None:
                    if target.startswith('job:'):
                        record = self.refresh(record['job_id'])
                        if record['state'] == 'unknown':
                            raise RecoveryRequired('build outcome remains unknown; explicit cancellation required')
                    elif record['state'] == 'releasing':
                        self.release_root(record['resource_id'])
                    elif record['state'] != 'released':
                        self.register(record['resource_id'], **record['intent'])
                remove_file(self.marker)
                _blocked_projects.discard(self.project.path)
        for path in sorted(self.directory.glob('*.json')):
            raw = self.load('job:'+path.stem)
            if raw['state'] in {'starting', 'unknown', 'cancelling'}:
                self.require_inherited(raw)
                if raw['entity'] == entity:
                    continue
                raw = self.refresh(raw['job_id'])
                if raw['state']=='unknown':
                    raise RecoveryRequired(f"build job {path.stem} has an unknown outcome")
                remove_file(self.marker)
                _blocked_projects.discard(self.project.path)

    def call(self, operation, **kwargs):
        try:
            return self.transport.build_call(operation, project_root=self.project.path, **kwargs)
        except PersistenceError:
            raise
        except Exception as exc:
            raise RecoveryRequired(f'build mechanism failed; retain resources and retry observation: {exc}') from exc

    def clock(self):
        # Separate signing domain while reusing durable clock/identity helpers.
        retention = Retention(self.project)
        retention.identity = self.project.state_dir / 'build-request-identity.json'
        return retention

    def issue(self):
        return self.clock().issue()

    @staticmethod
    def job_id(request_id):
        if not isinstance(request_id, str) or not TOKEN.fullmatch(request_id):
            raise RuntimeOperationError('controller-issued build request identity required')
        return hashlib.sha256(request_id.encode()).hexdigest()[:32]

    def validate_id(self, request_id):
        raw = self.clock().clock()
        body, signature = request_id.rsplit('-',1)
        match = TOKEN.fullmatch(request_id)
        expected = hmac.new(bytes.fromhex(raw['key']),body.encode(),hashlib.sha256).hexdigest()
        issued = int(match[1],16)/1000
        if not hmac.compare_digest(signature,expected) or not issued <= raw['clock'] < issued+WINDOW_SECONDS:
            raise RuntimeOperationError('unknown or expired build request identity')

    def register(self, resource_id, **intent):
        entity = 'resource:'+identity(resource_id)
        intent = canonical_registration(intent)
        path = self.path(entity)
        if path.exists():
            raw = self.load(entity)
            self.require_inherited(raw)
            if raw['intent'] != intent: raise RuntimeOperationError('resource identity belongs to different inputs')
            if raw['state'] == 'ready': return raw
            if raw['state'] == 'released': raise RuntimeOperationError('resource registration already released')
        else:
            raw = {'schema':1, 'execution_contract':INHERITED_EXECUTION_CONTRACT,
                   'entity':entity, 'resource_id':resource_id, 'intent':intent, 'state':'registering'}
            self.point(entity, preparing=True)
            self.save(raw)
        self.point(entity)
        self.call('register', resource_id=resource_id, **intent)
        raw['state']='ready'
        self.save(raw)
        return raw

    def submit(self, request_id, request):
        job_id = self.job_id(request_id)
        entity = 'job:'+job_id
        try:
            request = canonical_request(request)
        except (ValueError, RuntimeError, TypeError) as exc:
            raise RuntimeOperationError(str(exc)) from exc
        if self.path(entity).exists():
            raw = self.load(entity)
            self.require_inherited(raw)
            if raw['request'] != request: raise RuntimeOperationError('request identity belongs to different build intent')
            if raw.get('completed_at') is not None and self.clock().clock()['clock'] >= Retention.deadline(request_id, raw['completed_at']):
                raise RuntimeOperationError('build request identity expired')
            return raw
        self.validate_id(request_id)
        resource = self.load('resource:'+request['build_root_id'])
        self.require_inherited(resource)
        if resource['state'] != 'ready': raise RecoveryRequired('build resource is not ready')
        for path in self.directory.glob('*.json'):
            prior = self.load('job:'+path.stem)
            if prior['request']['build_root_id'] == request['build_root_id'] and not prior['process_cleanup_complete']:
                self.require_inherited(prior)
            if prior['request']['build_root_id'] == request['build_root_id'] and not prior['process_cleanup_complete']:
                raise RuntimeOperationError('build workspaces already have an unfinished writer')
        raw = dict(schema=1, execution_contract=INHERITED_EXECUTION_CONTRACT,
                   entity=entity, job_id=job_id, request_id=request_id, request=request,
                   runtime_id='build-'+job_id, state='prepared', outcome=None, error=None,
                   invocation_id=None, journal_reference=None, exit_code=None, signal=None,
                   process_cleanup_complete=False, resources_released=False, completed_at=None,
                   boot_id=self.control.boot_id_provider(), cancel_requested=False)
        self.point(entity, preparing=True)
        self.save(raw)
        self.point(entity)
        info = self.call('prepare',job_id=job_id,request=request)
        raw.update(unit_name=info['unit_name'],slice_name=info['slice_name'],resolved_executable=info['resolved_executable'],state='starting')
        self.save(raw)
        try:
            self.call('start',job_id=job_id,request=request)
        except PersistenceError:
            # The durable 'starting' record prevents a retry from starting twice.
            raise
        return self.refresh(job_id)

    def refresh(self, job_id):
        raw = self.load('job:'+identity(job_id))
        self.require_inherited(raw)
        if raw['process_cleanup_complete']: return raw
        self.point(raw['entity'])
        if raw['state'] == 'prepared':
            # No start intent has been saved. Resume the same bound preparation.
            info = self.call('prepare',job_id=job_id,request=raw['request'])
            raw.update(unit_name=info['unit_name'],slice_name=info['slice_name'],resolved_executable=info['resolved_executable'],state='starting',boot_id=self.control.boot_id_provider())
            self.save(raw)
            self.call('start',job_id=job_id,request=raw['request'])
        if raw['cancel_requested']:
            self.call('cancel',job_id=job_id,build_root_id=raw['request']['build_root_id'],expected_invocation_id=raw['invocation_id'])
        observed = self.call('observe', job_id=job_id,build_root_id=raw['request']['build_root_id'])
        if 'journal_barrier' in observed:
            raw['journal_barrier'] = observed['journal_barrier']
        evidence = observed.get('terminal_evidence')
        if not observed.get('exists') and evidence is not None:
            # The privileged broker recorded PID1's terminal evidence before the
            # hook returned. Absence now proves that this incarnation has drained.
            if evidence.get('boot_id') != str(raw['boot_id']).replace('-','') or raw['boot_id'] != self.control.boot_id_provider():
                raise RecoveryRequired('exit evidence boot differs')
            invocation=evidence.get('invocation_id')
            if not invocation or (raw['invocation_id'] and raw['invocation_id'] != invocation):
                raise RecoveryRequired('exit evidence Invocation identity differs')
            raw['exit_evidence_source']='exit-hook'
            observed=dict(evidence,exists=True,transient=True,active_state='inactive',cgroup_empty=True)
        if not observed.get('exists'):
            if raw['outcome'] is None:
                raw.update(state='unknown', outcome='unknown', error='attempted build unit absent; original outcome unknown')
                self.save(raw)
                return raw
            empty = True
        else:
            invocation = observed.get('invocation_id')
            if not observed.get('transient') or observed.get('fragment_path','') not in ('', '/run/systemd/transient/'+raw['unit_name']) or observed.get('drop_in_paths'):
                raise RecoveryRequired('build unit ownership evidence differs')
            if raw['boot_id'] != self.control.boot_id_provider():
                raise RecoveryRequired('build unit exists in a different boot; refusing to adopt')
            if raw['invocation_id'] and raw['invocation_id'] != invocation:
                raise RecoveryRequired('build Invocation identity differs')
            if invocation:
                raw.update(invocation_id=invocation,journal_reference=f"_BOOT_ID={raw['boot_id']} _SYSTEMD_INVOCATION_ID={invocation}")
            empty = observed.get('cgroup_empty') is True
            code, status = observed.get('ExecMainCode'), observed.get('ExecMainStatus')
            ended = bool(observed.get('ExecMainExitTimestampMonotonic'))
            if ended and code == 1:
                raw['exit_code']=status
            elif ended and code in (2,3):
                raw['signal']=status
            if raw['outcome'] in (None,'unknown') and empty and observed.get('active_state') in ('inactive','failed'):
                result = observed.get('result')
                # Cancellation can itself trigger systemd's stop timeout.
                # Preserve service_result while reporting requested cancellation.
                if raw['cancel_requested']: outcome='cancelled'
                elif result == 'timeout': outcome='timeout'
                elif not invocation or not ended: outcome='fault'
                elif code in (2,3): outcome='signal'
                elif code == 1 and status == 0 and result == 'success': outcome='success'
                elif code == 1 and status != 0 and result == 'exit-code': outcome='nonzero-exit'
                else: outcome='fault'
                raw.update(outcome=outcome,service_result=result)
            if raw['outcome'] is None:
                raw['state']='running'
        # Save all available evidence BEFORE stop/reset/unload.
        self.save(raw)
        if raw['outcome'] is not None and empty:
            if raw['outcome']=='unknown' and not raw['cancel_requested']:
                raw['state']='unknown'
                self.save(raw)
                return raw
            raw['state']='cleanup'
            self.save(raw)
            done = self.call('cleanup',job_id=job_id,build_root_id=raw['request']['build_root_id'])
            if done:
                raw.update(process_cleanup_complete=True,state='completed',completed_at=self.clock().clock()['clock'])
            self.save(raw)
        return raw

    def cancel(self, job_id):
        raw = self.load('job:'+identity(job_id))
        self.require_inherited(raw)
        if raw['process_cleanup_complete']: return raw
        self.point(raw['entity'])
        raw.update(cancel_requested=True,state='cancelling')
        self.save(raw)
        self.call('cancel',job_id=job_id,build_root_id=raw['request']['build_root_id'],expected_invocation_id=raw['invocation_id'])
        return self.refresh(job_id)

    def release_job(self, job_id):
        raw = self.load('job:'+identity(job_id))
        self.require_inherited(raw)
        if not raw['process_cleanup_complete']: raise RuntimeOperationError('cannot release unfinished build job')
        self.point(raw['entity'])
        raw['resources_released']=True
        self.save(raw)
        return raw

    def release_root(self, resource_id):
        raw = self.load('resource:'+identity(resource_id))
        self.require_inherited(raw)
        if raw['state']=='released': return raw
        for path in self.directory.glob('*.json'):
            job=self.load('job:'+path.stem)
            if job['request']['build_root_id']==resource_id and not job['resources_released']:
                raise RuntimeOperationError('build resource still retained by a job')
        marker = self._read_marker()
        if marker is not None and marker.get('schema') == self.RELEASE_RECOVERY:
            if marker != self._release_marker(raw):
                raise RecoveryRequired('release recovery marker differs')
        else:
            self.point(raw['entity'])
        raw['state']='releasing'
        self.save(raw)
        self.call('release',build_root_id=resource_id)
        raw['state']='released'
        raw['released_at']=self.clock().clock()['clock']
        self.save(raw)
        return raw

    @staticmethod
    def _prune_digest(record):
        return hashlib.sha256(json.dumps(record, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest()

    def _prune_item(self, resource, jobs, now):
        """Create evidence only from complete, expired inherited records."""
        if (resource.get('execution_contract') != INHERITED_EXECUTION_CONTRACT
                or resource['state'] != 'released'
                or now < resource.get('released_at', now) + WINDOW_SECONDS):
            return None
        rid = identity(resource['resource_id'])
        related = [j for j in jobs if j['request']['build_root_id'] == rid]
        if any(j.get('execution_contract') != INHERITED_EXECUTION_CONTRACT
               or not j['resources_released'] or not j['process_cleanup_complete']
               or j['completed_at'] is None
               or now < Retention.deadline(j['request_id'], j['completed_at'])
               for j in related):
            return None
        return {'resource_id': rid, 'resource_sha256': self._prune_digest(resource),
                'jobs': {identity(j['job_id']): self._prune_digest(j) for j in related},
                'forgotten': False}

    def _validate_pruning(self, raw):
        """Verify the whole plan before any remote or local deletion."""
        try:
            if (type(raw) is not dict or set(raw) != {'schema', 'execution_contract', 'deletions'}
                    or raw['schema'] != 2
                    or raw['execution_contract'] != INHERITED_EXECUTION_CONTRACT
                    or type(raw['deletions']) is not list or not raw['deletions']):
                raise ValueError('unsupported pruning intent')
            seen_resources, seen_jobs = set(), set()
            for item in raw['deletions']:
                if (type(item) is not dict or set(item) !=
                        {'resource_id', 'resource_sha256', 'jobs', 'forgotten'}
                        or type(item['forgotten']) is not bool or type(item['jobs']) is not dict):
                    raise ValueError('invalid pruning entry')
                rid = identity(item['resource_id'])
                if rid in seen_resources:
                    raise ValueError('duplicate resource')
                seen_resources.add(rid)
                entries = [('resource:' + rid, item['resource_sha256'])]
                for job_id, digest in item['jobs'].items():
                    identity(job_id)
                    if job_id in seen_jobs:
                        raise ValueError('duplicate job')
                    seen_jobs.add(job_id)
                    entries.append(('job:' + job_id, digest))
                for entity, digest in entries:
                    if (type(digest) is not str or len(digest) != 64
                            or any(c not in '0123456789abcdef' for c in digest)):
                        raise ValueError('invalid record digest')
                    if not self.path(entity).exists():
                        if not item['forgotten']:
                            raise ValueError('record missing before acknowledged forget')
                        continue
                    record = self.load(entity)
                    self.require_inherited(record)
                    if self._prune_digest(record) != digest:
                        raise ValueError('pruning record changed')
                # A newly appearing job must not be orphaned by this plan.
                for path in self.directory.glob('*.json'):
                    job = self.load('job:' + path.stem)
                    if job['request']['build_root_id'] == rid and job['job_id'] not in item['jobs']:
                        raise ValueError('unplanned job retains pruning resource')
        except (ValueError, TypeError, KeyError, RuntimeOperationError) as exc:
            raise RecoveryRequired(f'invalid build pruning journal: {exc}') from exc

    def prune(self):
        journal = self.project.state_dir/'build-pruning.json'
        if not journal.exists():
            resources = [self.load('resource:'+p.stem) for p in self.resources.glob('*.json')]
            if not any(r['state']=='released' for r in resources): return
            now = self.clock().clock()['clock']
            jobs = [self.load('job:'+p.stem) for p in self.directory.glob('*.json')]
            selected = [item for resource in resources
                        if (item := self._prune_item(resource, jobs, now)) is not None]
            if not selected: return
            raw = {'schema': 2, 'execution_contract': INHERITED_EXECUTION_CONTRACT,
                   'deletions': selected}
            self._validate_pruning(raw)
            replace_json(journal, raw)
        else:
            try:
                raw = json.loads(journal.read_text())
            except (OSError, ValueError) as exc:
                raise RecoveryRequired(f'cannot read build pruning journal: {exc}') from exc
            # A historical plan has no proof of which records were validated
            # or whether forget succeeded. Upgrade only if every referenced
            # record still exists and the complete selection is eligible.
            if isinstance(raw, dict) and raw.get('schema') == 1:
                try:
                    if set(raw) != {'schema', 'deletions'} or not raw['deletions']:
                        raise ValueError('invalid historical pruning intent')
                    now = self.clock().clock()['clock']
                    jobs = [self.load('job:'+p.stem) for p in self.directory.glob('*.json')]
                    selected = []
                    for old in raw['deletions']:
                        if set(old) != {'resource_id', 'job_ids'}:
                            raise ValueError('invalid historical pruning entry')
                        resource = self.load('resource:' + identity(old['resource_id']))
                        item = self._prune_item(resource, jobs, now)
                        if (item is None or type(old['job_ids']) is not list
                                or sorted(old['job_ids']) != sorted(item['jobs'])):
                            raise ValueError('historical pruning evidence incomplete')
                        selected.append(item)
                    raw = {'schema': 2, 'execution_contract': INHERITED_EXECUTION_CONTRACT,
                           'deletions': selected}
                    self._validate_pruning(raw)
                except (ValueError, KeyError, TypeError, RuntimeOperationError) as exc:
                    raise RecoveryRequired('historical pruning requires inspection; retained journal') from exc
                replace_json(journal, raw)
        self._validate_pruning(raw)
        for item in raw['deletions']:
            rid = item['resource_id']
            if not item['forgotten']:
                # Server forget is idempotent for a released/absent resource.
                # A lost reply may repeat only forget, never prepare/start.
                self.call('forget', build_root_id=rid)
                item['forgotten'] = True
                replace_json(journal, raw)
            for job_id in item['jobs']:
                remove_file(self.path('job:' + job_id))
            remove_file(self.path('resource:' + rid))
        remove_file(journal)

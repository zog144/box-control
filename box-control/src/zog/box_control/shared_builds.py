"""Shared compilation controller lifecycle, separate from inherited-v2.

Provisional source slice. Do not enable the public mutator until the
privileged counterpart and shared finite-job routing are jointly reviewed.
"""
import json
import os

from .durability import replace_json, synchronize_directory, _blocked_projects
from .errors import RecoveryRequired, RuntimeOperationError
from .locking import ProjectLock
from .shared_protocol import (CAPABILITIES, CONTRACT, TERMINAL, canonical_request,
                              digest, inventory, receipt, wire_request, root_status, cleanup_proven)

# Explicit source gate, not a caller flag or a transport fallback.
CLIENT_COMPLETE = False


class SharedBuilds:
    def __init__(self, control):
        self.control = control
        self.project = control.project
        self.directory = self.project.state_dir / 'build-shared'
        self.transport = control.systemd_transport
        self.binding = dict(project_root=str(self.project.path), uid=os.geteuid(), gid=os.getegid())

    def _records(self):
        self.project._validate_controller_state()
        if not self.directory.exists():
            return []
        result = []
        try:
            for path in sorted(self.directory.iterdir()):
                if path.suffix != '.json':
                    raise RecoveryRequired('partial shared record publication remains')
                raw = json.loads(path.read_text())
                if (type(raw) is not dict or set(raw) not in ({
                    'schema','request_id','request','sequence','binding','receipt'},
                    {'schema','request_id','request','sequence','binding','receipt','absence_proof'})
                    or raw['schema'] != CONTRACT or raw['request_id'] != path.stem
                    or raw['binding'] != self.binding
                    or type(raw['sequence']) is not int or raw['sequence'] < 0):
                    raise RecoveryRequired('invalid or foreign shared record')
                request = canonical_request(self.project.path, raw['request'], path.stem)
                if raw['receipt'] is not None:
                    receipt(raw['receipt'], request, path.stem, self.binding)
                if 'absence_proof' in raw:
                    if (raw['receipt'] is not None or request['operation']!='release'
                            or request['reason']!='abandoned'
                            or not self._unaccepted(root_status(raw['absence_proof'],request['root_id'],self.binding))):
                        raise RecoveryRequired('invalid unaccepted-opening abandonment proof')
                result.append(raw)
        except (OSError, ValueError, KeyError, TypeError, RuntimeOperationError) as exc:
            raise RecoveryRequired('cannot establish shared ledger custody') from exc
        return result

    @staticmethod
    def _unaccepted(result):
        return (result['state']=='absent' and cleanup_proven(result)
                and not result['jobs'] and not result['prefix']
                and result['import_io'] is None and not result['integrations'])

    @staticmethod
    def _closed(rows):
        last=rows[-1]
        return (last['request']['operation']=='release' and
                (last['receipt'] is not None or 'absence_proof' in last))

    def _groups(self, records):
        groups = {}
        for raw in records:
            groups.setdefault(raw['request']['root_id'], []).append(raw)
        for rows in groups.values():
            rows.sort(key=lambda row: row['sequence'])
            if [row['sequence'] for row in rows] != list(range(len(rows))):
                raise RecoveryRequired('shared operation sequence differs')
            for index, row in enumerate(rows):
                self._admit(rows[:index], row['request'])
        return groups

    def guard_ordinary_admission(self):
        # No metadata or syscall is added to ordinary build transport.
        # Only a shared ledger under this Project introduces a fence.
        if not self.directory.exists() and not self.directory.is_symlink():
            return
        for rows in self._groups(self._records()).values():
            last = rows[-1]
            if not self._closed(rows):
                raise RecoveryRequired('shared compilation owns Project admission')

    def _admit(self, rows, request):
        op = request['operation']
        if not rows:
            if op != 'open':
                raise RecoveryRequired('no locally bound shared root')
            return
        # An interrupted first import may be abandoned without finishing
        # the copy. Keep its original unresolved intent forever; only the
        # exact abandoned release may follow it, and the server must prove
        # cleanup before its receipt closes admission.
        if (len(rows)==1 and rows[0]['request']['operation']=='open'
                and rows[0]['receipt'] is None and op=='release'
                and request['reason']=='abandoned'):
            return
        if any(row['receipt'] is None for row in rows):
            raise RecoveryRequired('earlier shared operation remains unresolved')
        opened = rows[0]['request']
        if opened['operation'] != 'open' or op == 'open':
            raise RecoveryRequired('shared root open identity differs')
        if rows[-1]['request']['operation'] == 'release':
            raise RecoveryRequired('shared root already released')
        prefix = []
        work = None
        released = None
        for row in rows[1:]:
            prior = row['request']
            action = prior['operation']
            if action == 'workspace-open':
                work, released = row, None
            elif action == 'workspace-release':
                released = row
            elif action == 'integrate':
                prefix.append(dict(package=prior['package'], result=prior['result_identity'],
                                   integration=digest(row['receipt'])))
                work, released = None, None
        if op == 'release':
            if work is not None and released is None:
                raise RecoveryRequired('shared workspace still retained')
            if request['reason'] == 'complete' and (
                    request['prefix'] != prefix or [x['package'] for x in prefix] != opened['package_order']):
                raise RecoveryRequired('shared integration incomplete')
            return
        order = opened['package_order']
        if len(prefix) >= len(order) or request['package'] != order[len(prefix)]:
            raise RecoveryRequired('shared package order differs')
        if 'prefix' in request and request['prefix'] != prefix:
            raise RecoveryRequired('shared integration prefix differs')
        if op == 'workspace-open':
            if work is not None:
                raise RecoveryRequired('shared workspace already retained')
            package = (self.project.state_dir/'image-build/attempts'/opened['attempt_id']
                       /'packages'/request['package'])
            if request['source'] != str(package/'source') or request['output'] != str(package/'output'):
                raise RecoveryRequired('shared workspace belongs to another attempt')
        elif op == 'workspace-release':
            if work is None or released is not None or request['workspace_request'] != work['request_id']:
                raise RecoveryRequired('shared workspace release identity differs')
        elif op == 'integrate':
            if (work is None or released is None or request['output'] != work['request']['output']
                    or request['workspace_release'] != digest(released['receipt'])):
                raise RecoveryRequired('shared integration lacks matching released workspace')
            inventory(request['output_inventory'], hashes=opened['integrity_policy'] == 'full')

    def _remote(self, operation, **kwargs):
        try:
            return self.transport.shared_compilation(operation, project_root=self.project.path, **kwargs)
        except Exception as exc:
            raise RecoveryRequired('shared controller operation unresolved') from exc

    @staticmethod
    def _local_gate():
        if not CLIENT_COMPLETE:
            raise RecoveryRequired('shared finite-job port not yet reviewed; no isolated fallback')

    def _capabilities(self):
        self._local_gate()
        if self._remote('capabilities') != CAPABILITIES:
            raise RecoveryRequired('exact shared privileged contract unavailable')

    def _check_fences(self):
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        if self.project.path in _blocked_projects:
            raise RecoveryRequired('ordinary Project mutation remains unresolved')
        if self.project.state_dir.exists():
            for path in self.project.state_dir.iterdir():
                if any(path.name == name or path.name.startswith(name + '.') for name in (
                        'mutation-incomplete.json','session-recovery-pending.json',
                        'retention-incomplete.json','build-pruning.json')):
                    raise RecoveryRequired('ordinary Project recovery evidence remains')
        # Until shared job routing is integrated, do not overlap ordinary jobs.
        from .build_jobs import BuildJobs
        jobs = BuildJobs(self.control)
        if jobs.directory.exists():
            for path in jobs.directory.iterdir():
                if path.suffix != '.json':
                    raise RecoveryRequired('partial ordinary build job evidence remains')
                job = jobs.load('job:' + path.stem)
                if job.get('process_cleanup_complete') is not True or job.get('resources_released') is not True:
                    raise RecoveryRequired('ordinary build job still retained')
        if jobs.resources.exists():
            for path in jobs.resources.iterdir():
                if path.suffix != '.json' or jobs.load('resource:' + path.stem).get('state') != 'released':
                    raise RecoveryRequired('ordinary build resource still retained')

    def _request(self, raw, request_id, operation):
        request = canonical_request(self.project.path, raw, request_id)
        wire_request(self.project.path, request, request_id, operation)
        return request

    def call(self, raw, request_id, *, recovery_only=False):
        request = self._request(raw, request_id, 'call')
        if recovery_only and request['operation']!='integrate':
            raise RuntimeOperationError('exact retained integration required')
        # Disabled locally before creating even the lock or local intent.
        if not CLIENT_COMPLETE:
            raise RecoveryRequired('shared finite-job port not yet reviewed; no isolated fallback')
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        with ProjectLock(self.project.lock_file, timeout_seconds=self.control.mutation_lock_timeout_seconds):
            self._check_fences()
            # A recovery daemon refuses capability advertisement. An exact
            # retained integration may first reconcile authoritative status;
            # new integration and absent-operation retries still require the
            # full execution capability.
            groups = self._groups(self._records())
            rows = groups.get(request['root_id'], [])
            previous = next((row for row in rows if row['request_id'] == request_id), None)
            path = self.directory / (request_id + '.json')
            # Refuse a retired opening before consulting even the remote
            # capability. Recovery mode cannot reopen it, nor can enabled mode.
            if (previous is not None and request['operation']=='open'
                    and previous['receipt'] is None and len(rows)>1):
                raise RecoveryRequired('interrupted shared opening is being abandoned; no import replay')
            recovering_integration = request['operation']=='integrate' and previous is not None
            if recovery_only and not recovering_integration:
                raise RecoveryRequired('no retained integration intent; recovery cannot admit work')
            if request['operation'] not in ('release','workspace-release') and not recovering_integration:
                self._capabilities()
            if previous is not None:
                if previous['request'] != request:
                    raise RecoveryRequired('retained shared intent differs')
                synchronize_directory(self.directory)
                if 'absence_proof' in previous:
                    raise RecoveryRequired('opening abandoned without accepted import; read absence proof')
                if previous['receipt'] is not None:
                    self._verify_terminal(request)
                    return previous['receipt']
                # Serialized status pending is the server's exact lifecycle
                # roll-forward permission. Never applies to finite job starts.
                observed = receipt(self._remote('status', request=request, request_id=request_id),
                                   request, request_id, self.binding, status=True)
                if observed['state'] == TERMINAL[request['operation']]:
                    self._verify_terminal(request)
                    previous['receipt'] = observed
                    replace_json(path, previous)
                    return observed
                if recovering_integration:
                    if observed['state']=='pending':
                        current=self.root_status(request['root_id'])
                        if (current['state']!='ready' or current['pending']!=request_id):
                            raise RecoveryRequired('shared pending integration identity differs')
                        # The privileged dispatcher independently limits
                        # recovery mode to the same durable applying plan.
                        # No fallback to a new integration if it refuses.
                    elif observed['state']=='absent':
                        if recovery_only:
                            raise RecoveryRequired('integration not accepted; recovery cannot admit work')
                        self._capabilities()
                if observed['state'] not in ('absent','pending'):
                    # The exact server deliberately reports unresolved for
                    # an interrupted opening. An abandoned release can still
                    # proceed against its retained opening record, not retry
                    # the import. Never extend this exception to jobs or a
                    # different lifecycle operation.
                    if not (request['operation']=='release' and request['reason']=='abandoned'
                            and len(rows)==2 and rows[0]['request']['operation']=='open'
                            and rows[0]['receipt'] is None
                            and rows[-1]['request_id']==request_id):
                        raise RecoveryRequired('shared operation still unresolved')
                    state=self.root_status(request['root_id'])
                    if (state['state']!='opening' or state['pending'] is not None
                            or state['jobs'] or state['prefix'] or state['integrations']):
                        raise RecoveryRequired('interrupted opening abandonment unresolved')
            else:
                for other in groups.values():
                    if other is not rows and not self._closed(other):
                        raise RecoveryRequired('another shared root owns Project admission')
                self._admit(rows, request)
                if request['operation'] in ('workspace-release','integrate','release'):
                    from .shared_jobs import SharedJobs
                    SharedJobs(self.control).require_quiet(request['root_id'], success=request['operation']=='integrate')
                previous = dict(schema=CONTRACT, request_id=request_id, request=request,
                                sequence=len(rows),binding=self.binding,receipt=None)
                replace_json(path, previous)
            result = receipt(self._remote('call', request=request, request_id=request_id),
                             request, request_id, self.binding)
            self._verify_terminal(request)
            previous['receipt'] = result
            replace_json(path, previous)
            return result

    def _verify_terminal(self, request):
        if request['operation']=='release':
            result=self.root_status(request['root_id'])
            if not cleanup_proven(result):
                raise RecoveryRequired('privileged root release cleanup unproven')

    def status(self, raw, request_id):
        request = self._request(raw, request_id, 'status')
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        # Status never creates state or sends a mutating operation. A missing
        # local row is not proof of protected root absence or safe reclamation.
        records = self._records()
        self._groups(records)
        previous = next((row for row in records if row['request_id'] == request_id), None)
        if previous is None:
            return dict(request_id=request_id,root_id=request['root_id'],
                        state='unresolved',binding=self.binding)
        if previous['request'] != request:
            raise RecoveryRequired('retained shared intent differs')
        self._local_gate()
        result = receipt(self._remote('status', request=request, request_id=request_id),
                         request, request_id, self.binding, status=True)
        if previous['receipt'] is not None and result != previous['receipt']:
            raise RecoveryRequired('privileged status differs from terminal receipt')
        return result

    def root_status(self, root_id):
        from .shared_protocol import hex_id
        if not hex_id(root_id,32):
            raise RuntimeOperationError('invalid shared root identity')
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        self._local_gate()
        return root_status(self._remote('root_status',root_id=root_id),root_id,self.binding)

    def reclamation_status(self, root_id):
        """Evidence only; no local record removal or privileged forget."""
        from .shared_jobs import SharedJobs
        result=self.root_status(root_id)
        rows=self._groups(self._records()).get(root_id,[])
        if rows and not self._closed(rows):
            raise RecoveryRequired('local shared root release remains unresolved')
        SharedJobs(self.control).require_quiet(root_id)
        if not cleanup_proven(result):
            raise RecoveryRequired('protected shared cleanup remains unresolved')
        if rows and 'absence_proof' in rows[-1] and not self._unaccepted(result):
            raise RecoveryRequired('unaccepted opening absence no longer established')
        return result

    def abandon_unaccepted_open(self, raw, request_id):
        """Explicit local disposition, not a fabricated privileged release receipt.

        If no protected opening was ever accepted, retain both producer open
        intent and abandonment intent. Only exact authoritative absence closes
        this ledger. If the daemon has an opening record, use ordinary release.
        """
        request=self._request(raw,request_id,'call')
        if request['operation']!='open':
            raise RuntimeOperationError('exact original shared open intent required')
        if not CLIENT_COMPLETE:
            raise RecoveryRequired('shared finite-job port not yet reviewed; no isolated fallback')
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        rid=request['root_id']
        release=dict(operation='release',root_id=rid,reason='abandoned')
        key=digest(release)
        with ProjectLock(self.project.lock_file,timeout_seconds=self.control.mutation_lock_timeout_seconds):
            self._check_fences()
            self._local_gate()
            groups=self._groups(self._records())
            rows=groups.get(rid,[])
            if any(other is not rows and not self._closed(other) for other in groups.values()):
                raise RecoveryRequired('another shared root owns Project admission')
            if rows and (len(rows)>2 or rows[0]['request']!=request or rows[0]['receipt'] is not None
                         or (len(rows)==2 and (rows[1]['request']!=release or rows[1]['receipt'] is not None))):
                raise RecoveryRequired('opening is not an unaccepted abandonment candidate')
            from .shared_jobs import SharedJobs
            if any(row['shared_binding']['root_id']==rid for row in SharedJobs(self.control).records()):
                raise RecoveryRequired('shared job evidence retains opening')
            if not rows:
                first=dict(schema=CONTRACT,request_id=request_id,request=request,sequence=0,
                           binding=self.binding,receipt=None)
                replace_json(self.directory/(request_id+'.json'),first)
                rows=[first]
            if len(rows)==1:
                second=dict(schema=CONTRACT,request_id=key,request=release,sequence=1,
                            binding=self.binding,receipt=None)
                replace_json(self.directory/(key+'.json'),second)
            else:
                second=rows[1]
                synchronize_directory(self.directory)
            result=self.root_status(rid)
            if not self._unaccepted(result):
                raise RecoveryRequired('unaccepted opening absence not established; retain abandonment intent')
            second['absence_proof']=result
            replace_json(self.directory/(key+'.json'),second)
            return result

    def abandon_open(self, raw, request_id):
        """Bind exact original open without issuing it, then abandon normally.

        The newer privileged server retires unpublished roots under the
        independently selected grant and returns an actual release receipt.
        """
        request=self._request(raw,request_id,'call')
        if request['operation']!='open':
            raise RuntimeOperationError('exact original shared open intent required')
        if not CLIENT_COMPLETE:
            raise RecoveryRequired('shared finite-job port not yet reviewed; no isolated fallback')
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        rid=request['root_id']
        release=dict(operation='release',root_id=rid,reason='abandoned')
        key=digest(release)
        with ProjectLock(self.project.lock_file,timeout_seconds=self.control.mutation_lock_timeout_seconds):
            self._check_fences()
            self._local_gate()
            groups=self._groups(self._records())
            rows=groups.get(rid,[])
            if any(other is not rows and not self._closed(other) for other in groups.values()):
                raise RecoveryRequired('another shared root owns Project admission')
            if rows and (len(rows)>2 or rows[0]['request']!=request
                         or (len(rows)==2 and rows[1]['request']!=release)):
                raise RecoveryRequired('opening is not an abandonment candidate')
            from .shared_jobs import SharedJobs
            if any(row['shared_binding']['root_id']==rid for row in SharedJobs(self.control).records()):
                raise RecoveryRequired('shared job evidence retains opening')
            if not rows:
                first=dict(schema=CONTRACT,request_id=request_id,request=request,sequence=0,
                           binding=self.binding,receipt=None)
                replace_json(self.directory/(request_id+'.json'),first)
                rows=[first]
            if len(rows)==1:
                second=dict(schema=CONTRACT,request_id=key,request=release,sequence=1,
                            binding=self.binding,receipt=None)
                replace_json(self.directory/(key+'.json'),second)
            else:
                synchronize_directory(self.directory)
        # The durable abandonment row excludes competing admission/import
        # between locks. call performs exact status/receipt reconciliation.
        return self.call(release,key)

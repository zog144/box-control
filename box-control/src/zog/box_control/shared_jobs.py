"""Shared finite jobs reuse the inherited job observation/cleanup machine.

Separate metadata store, separate privileged RPC, no isolated resource
registration or root copy. The shared lifecycle ledger is the durable fence.
"""
from contextlib import contextmanager
import time
from .build_jobs import BuildJobs
from .durability import synchronize_directory
from .errors import RecoveryRequired, RuntimeOperationError
from .locking import ProjectLock
from .shared_protocol import CONTRACT, canonical_job, job_binding, hex_id
from .shared_builds import SharedBuilds


class SharedJobs(BuildJobs):
    def __init__(self, control):
        super().__init__(control)
        self.directory=self.project.state_dir/'build-shared-job'
        self.shared=SharedBuilds(control)

    def clock(self):
        clock=super().clock()
        clock.identity=self.project.state_dir/'shared-build-request-identity.json'
        return clock

    def require_inherited(self, raw):
        if raw.get('execution_contract')!=CONTRACT or raw.get('peer_binding')!=self.shared.binding:
            raise RecoveryRequired('foreign shared job custody')

    def load(self, entity):
        if not entity.startswith('job:'):
            raise RecoveryRequired('shared jobs never load isolated root registrations')
        self.project._validate_controller_state()
        raw=super().load(entity)
        self.require_inherited(raw)
        if (raw.get('job_id')!=entity[4:] or self.job_id(raw['request_id'])!=raw['job_id']
                or raw.get('shared_binding')!=job_binding(raw['request']['build_root_id'],
                                                        raw['shared_binding']['workspace_request'])):
            raise RecoveryRequired('shared job identity differs')
        canonical_job(raw['request'],raw['shared_binding'])
        return raw

    def records(self):
        self.project._validate_controller_state()
        if not self.directory.exists():
            return []
        rows=[]
        for path in self.directory.iterdir():
            if path.suffix!='.json':
                raise RecoveryRequired('partial shared job publication remains')
            rows.append(self.load('job:'+path.stem))
        return rows

    def require_quiet(self, root_id, *, success=False):
        # The privileged daemon must independently establish process/mount
        # cleanup. Local job bits are necessary, never sufficient proof.
        for row in self.records():
            if row['shared_binding']['root_id']==root_id:
                if row['process_cleanup_complete'] is not True or row['resources_released'] is not True:
                    raise RecoveryRequired('shared job still retained')
                if success and row['outcome']=='unknown':
                    raise RecoveryRequired('unknown shared job outcome')

    def _workspace(self, root_id, workspace_request):
        binding=job_binding(root_id,workspace_request)
        rows=self.shared._groups(self.shared._records()).get(root_id,[])
        if (not rows or rows[-1]['request']['operation']!='workspace-open'
                or rows[-1]['request_id']!=workspace_request or rows[-1]['receipt'] is None):
            raise RecoveryRequired('shared workspace is not ready for jobs')
        return binding

    @contextmanager
    def session(self, root_id, workspace_request, *, recovery=False):
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        # Refuse before state allocation while exact tuple is incomplete.
        self.shared._local_gate()
        if not recovery:
            self.shared._capabilities()
        with ProjectLock(self.project.lock_file,timeout_seconds=self.control.mutation_lock_timeout_seconds):
            self.shared._check_fences()
            self._workspace(root_id,workspace_request)
            self.records()
            yield

    def point(self, entity, *, preparing=False):
        # Never overwrite the ordinary mutation marker. The shared ledger
        # plus per-job write-ahead record fences all supported operations.
        pass

    def call(self, operation, **kwargs):
        if operation not in ('prepare','start','observe','cleanup','cancel'):
            raise RecoveryRequired('isolated build operation forbidden for shared job')
        row=self.load('job:'+kwargs.pop('job_id'))
        if 'build_root_id' in kwargs and kwargs.pop('build_root_id')!=row['shared_binding']['root_id']:
            raise RecoveryRequired('shared job root differs')
        if 'request' in kwargs and kwargs['request']!=row['request']:
            raise RecoveryRequired('shared command intent differs')
        if operation=='cancel' and getattr(self,'_cancel_already_reconciled',False):
            return None
        # PID1 may briefly have neither a readable child nor a settled
        # terminal observation during exit. Only these two exact observation
        # conditions are retryable; no prepare/start/cancel/cleanup redispatch.
        for attempt in range(6):
            try:
                result=self.transport.shared_build_call(operation,project_root=self.project.path,
                    **row['shared_binding'],job_id=row['job_id'],request_id=row['request_id'],**kwargs)
                break
            except RuntimeOperationError as exc:
                if (operation=='observe' and str(exc) in (
                        'live build child PID/cgroup unavailable',
                        'live shared child mount readback disappeared') and attempt<5):
                    time.sleep(.1)
                    continue
                raise RecoveryRequired('shared job mechanism unresolved; preserve original intent') from exc
            except Exception as exc:
                raise RecoveryRequired('shared job mechanism unresolved; preserve original intent') from exc
        if operation=='prepare':
            if (type(result) is not dict or result.get('request')!=row['request']
                    or result.get('shared_binding')!=row['shared_binding']
                    or result.get('request_id')!=row['request_id']):
                raise RecoveryRequired('foreign shared preparation evidence')
        if operation=='cancel' and result is not None:
            raise RecoveryRequired('invalid shared cancellation acknowledgement')
        if operation=='cleanup' and type(result) is not bool:
            raise RecoveryRequired('invalid shared cleanup evidence')
        if operation=='observe':
            if type(result) is not dict:
                raise RecoveryRequired('invalid shared job observation')
            # The same durable job token and workspace are used throughout
            # the retry. Do not accept another invocation even if readback
            # recovered. Inherited refresh/history also check boot/ownership.
            if attempt and row['invocation_id']:
                inv=result.get('invocation_id')
                terminal=result.get('terminal_evidence') or result.get('terminal')
                if ((result.get('exists') and inv!=row['invocation_id'])
                        or (inv is not None and inv!=row['invocation_id'])
                        or (terminal is not None and terminal.get('invocation_id')!=row['invocation_id'])):
                    raise RecoveryRequired('shared observation retry invocation differs')
        return result

    def submit_shared(self, request_id, request, root_id, workspace_request):
        binding=self._workspace(root_id,workspace_request)
        request=canonical_job(request,binding)
        job_id=self.job_id(request_id)
        entity='job:'+job_id
        if self.path(entity).exists():
            row=self.load(entity)
            if row['request']!=request or row['shared_binding']!=binding:
                raise RuntimeOperationError('shared command identity belongs to different intent')
            synchronize_directory(self.directory)
            return row
        self.validate_id(request_id)
        for row in self.records():
            if row['shared_binding']['root_id']==root_id and row['process_cleanup_complete'] is not True:
                raise RecoveryRequired('unfinished shared job writer')
        row=dict(schema=1,execution_contract=CONTRACT,entity=entity,job_id=job_id,
            request_id=request_id,request=request,shared_binding=binding,peer_binding=self.shared.binding,
            runtime_id='build-'+job_id,state='prepared',outcome=None,error=None,
            invocation_id=None,journal_reference=None,exit_code=None,signal=None,
            process_cleanup_complete=False,resources_released=False,completed_at=None,
            boot_id=self.control.boot_id_provider(),cancel_requested=False)
        self.save(row)
        # Existing refresh persists starting BEFORE calling start. A retry
        # from starting observes, never dispatches another start.
        return self.refresh(job_id)

    def cancel_request(self, request_id, request, root_id, workspace_request):
        binding=self._workspace(root_id,workspace_request)
        request=canonical_job(request,binding)
        job_id=self.job_id(request_id)
        entity='job:'+job_id
        if self.path(entity).exists():
            raw=self.load(entity)
            if raw['request']!=request or raw['shared_binding']!=binding:
                raise RecoveryRequired('shared cancellation checkpoint differs')
            synchronize_directory(self.directory)
            return self.cancel(job_id)
        self.validate_id(request_id)
        for raw in self.records():
            if raw['shared_binding']['root_id']==root_id and not raw['process_cleanup_complete']:
                raise RecoveryRequired('another shared job writer remains unresolved')
        # This is cancellation intent, not execution admission. Persist it
        # before even reconciling preparation; never call submit or start.
        raw=dict(schema=1,execution_contract=CONTRACT,entity=entity,job_id=job_id,
            request_id=request_id,request=request,shared_binding=binding,peer_binding=self.shared.binding,
            runtime_id='build-'+job_id,state='cancelling',outcome=None,error=None,
            invocation_id=None,journal_reference=None,exit_code=None,signal=None,
            process_cleanup_complete=False,resources_released=False,completed_at=None,
            boot_id=self.control.boot_id_provider(),cancel_requested=True,cancel_before_start=True)
        self.save(raw)
        return self._cancel_recovery(raw)

    def operate(self, operation, job_id):
        raw=self.load('job:'+job_id)
        # The daemon retains cleaned observation even after integration/root
        # release. Read it under the lock without requiring a live workspace.
        if raw['process_cleanup_complete']:
            self.shared._local_gate()
            with ProjectLock(self.project.lock_file,timeout_seconds=self.control.mutation_lock_timeout_seconds):
                raw=self.load('job:'+job_id)
                if not raw['process_cleanup_complete']:
                    raise RecoveryRequired('shared job cleanup evidence changed')
                self._history(raw)
                if operation=='release_job':
                    raw['resources_released']=True
                    self.save(raw)
                return raw
        # Refresh may start a prepared command; it checks the full gate
        # again from the exact retained row under the Project lock.
        with self.session(raw['shared_binding']['root_id'],raw['shared_binding']['workspace_request'],recovery=True):
            raw=self.load('job:'+job_id)
            synchronize_directory(self.directory)
            if operation=='cancel':
                return self.cancel(job_id)
            return getattr(self,operation)(job_id)

    def _prepared(self, raw):
        info=self.call('prepare',job_id=raw['job_id'],request=raw['request'])
        if (type(info) is not dict or any(info.get(k)!=v for k,v in (
                ('request',raw['request']),('request_id',raw['request_id']),
                ('shared_binding',raw['shared_binding']))) or
                not all(isinstance(info.get(k),str) and info[k] for k in
                        ('unit_name','slice_name','resolved_executable'))):
            raise RecoveryRequired('foreign shared preparation evidence')
        raw.update(unit_name=info['unit_name'],slice_name=info['slice_name'],
                   resolved_executable=info['resolved_executable'])
        self.save(raw)

    def _cancel_unstarted(self, raw):
        # Reconcile preparation only if the durable local state establishes
        # that no start could have been sent. Prepare never executes a command.
        if not raw.get('cancel_not_started_proven'):
            try:
                self.call('cancel',job_id=raw['job_id'],expected_invocation_id=None)
            except RecoveryRequired as exc:
                # Exact 770f2825 compatibility: a missing privileged
                # preparation was explicitly refused, not a lost response.
                # Newer daemons retire unprepared tokens directly.
                if (not raw.get('cancel_before_start')
                        or not isinstance(exc.__cause__,RuntimeOperationError)
                        or str(exc.__cause__)!='shared job was not prepared'):
                    raise
                self._prepared(raw)
                self.call('cancel',job_id=raw['job_id'],expected_invocation_id=None)
            # Exact #65 cancel(None) acknowledges only non-attempted start
            # and authoritative absence of this unit/slice. Persist before cleanup.
            raw['cancel_not_started_proven']=True
            self.save(raw)
        if not self.call('cleanup',job_id=raw['job_id']):
            return raw
        observed=self.call('observe',job_id=raw['job_id'])
        if (observed.get('exists') is not False or
                observed.get('terminal')!={'success':False,'reason':'not-started'}):
            raise RecoveryRequired('unstarted shared cleanup evidence differs')
        if 'preparation_absent' in observed:
            if (type(observed['preparation_absent']) is not bool
                    or observed.get('cancelled_before_start') is not True
                    or observed.get('start_attempted') is not False
                    or observed.get('process_cleanup_complete') is not True):
                raise RecoveryRequired('invalid unprepared command retirement evidence')
            raw['preparation_absent']=observed['preparation_absent']
        raw.update(state='completed',outcome='cancelled',process_cleanup_complete=True,
                   completed_at=self.clock().clock()['clock'])
        self.retain_observation(raw,observed)
        self.save(raw)
        return raw

    def cancel(self, job_id):
        raw=self.load('job:'+job_id)
        if raw['process_cleanup_complete']:
            self._history(raw)
            return raw
        if not raw['cancel_requested']:
            raw.update(cancel_requested=True,cancel_before_start=raw['state']=='prepared',
                       state='cancelling')
            self.save(raw)
        return self._cancel_recovery(raw)

    def _cancel_recovery(self, raw):
        if raw.get('cancel_before_start') or raw.get('cancel_not_started_proven'):
            return self._cancel_unstarted(raw)
        observed=self.call('observe',job_id=raw['job_id'])
        # A lost cleanup reply may already have produced historical evidence.
        if observed.get('exists') is False and observed.get('terminal') is not None:
            if raw['outcome'] is None or not self.call('cleanup',job_id=raw['job_id']):
                raise RecoveryRequired('historical shared cancellation requires retained outcome')
            self._validate_history(raw,observed)
            raw.update(process_cleanup_complete=True,state='completed',
                       completed_at=self.clock().clock()['clock'])
            self.retain_observation(raw,observed)
            self.save(raw)
            return raw
        inv=observed.get('invocation_id')
        if not observed.get('exists') and observed.get('terminal_evidence') is None:
            # No invocation is NOT proof of no start. Only the server's
            # explicit non-attempted cancellation acknowledgement is sufficient.
            try:
                return self._cancel_unstarted(raw)
            except RecoveryRequired:
                # A completed absence acknowledgement is already durable;
                # a later cleanup/readback failure must not erase it.
                if raw.get('cancel_not_started_proven'):
                    raise
                raw.update(state='unknown',outcome='unknown',
                           error='attempted shared build outcome unknown')
                self.save(raw)
                raise
        if (not hex_id(inv,32) or inv=='0'*32 or
                raw['boot_id']!=self.control.boot_id_provider() or
                (raw['invocation_id'] and raw['invocation_id']!=inv) or
                (observed.get('exists') and (observed.get('transient') is not True
                  or observed.get('drop_in_paths') or observed.get('fragment_path','') not in
                  ('','/run/systemd/transient/'+raw['unit_name'])))):
            raise RecoveryRequired('shared cancellation invocation differs')
        raw.update(invocation_id=inv,journal_reference=f"_BOOT_ID={raw['boot_id']} _SYSTEMD_INVOCATION_ID={inv}")
        self.retain_observation(raw,observed)
        self.save(raw)
        # Terminal evidence needs cleanup, not a stop of an absent service.
        if not (observed.get('shared_terminal') or observed.get('terminal_evidence')):
            self.call('cancel',job_id=raw['job_id'],expected_invocation_id=inv)
        # Inherited refresh will observe and classify cancellation. Suppress
        # its redundant cancel call only inside this already reconciled path.
        self._cancel_already_reconciled=True
        try:
            result=super().refresh(raw['job_id'])
        finally:
            self._cancel_already_reconciled=False
        if result['process_cleanup_complete']:
            self._history(result)
        return result

    def refresh(self, job_id):
        raw=self.load('job:'+job_id)
        if raw['process_cleanup_complete']:
            self._history(raw)
            return raw
        if raw['cancel_requested']:
            return self._cancel_recovery(raw)
        if raw['state']=='prepared':
            self.shared._capabilities()
        result=super().refresh(job_id)
        if result['process_cleanup_complete']:
            self._history(result)
        return result

    def _validate_history(self, raw, observed):
        terminal=observed.get('terminal')
        if observed.get('exists') is not False or type(terminal) is not dict:
            raise RecoveryRequired('historical shared terminal evidence absent')
        if raw.get('cancel_not_started_proven'):
            if terminal!={'success':False,'reason':'not-started'}:
                raise RecoveryRequired('historical unstarted evidence differs')
        elif (terminal.get('invocation_id')!=raw['invocation_id'] or not raw['invocation_id']
                or terminal.get('boot_id')!=str(raw['boot_id']).replace('-','')
                or type(terminal.get('success')) is not bool
                or (raw['outcome']=='success' and terminal['success'] is not True)):
            raise RecoveryRequired('historical shared invocation/outcome differs')
        if 'shared_terminal' in raw and raw['shared_terminal']!=terminal:
            raise RecoveryRequired('historical shared terminal evidence changed')

    def _history(self, raw):
        observed=self.call('observe',job_id=raw['job_id'])
        self._validate_history(raw,observed)
        self.retain_observation(raw,observed)
        self.save(raw)

    def retain_observation(self, raw, observed):
        # Exact privileged per-job accounting must be saved before cleanup.
        # No synthetic zero for a missing counter.
        terminal=observed.get('shared_terminal',observed.get('terminal'))
        if terminal is not None:
            if (type(terminal) is not dict or
                    (terminal!={'success':False,'reason':'not-started'} and
                     (terminal.get('boot_id')!=str(raw['boot_id']).replace('-','')
                      or not hex_id(terminal.get('invocation_id'),32)
                      or terminal['invocation_id']!=(observed.get('invocation_id') or raw.get('invocation_id'))))):
                raise RecoveryRequired('foreign shared terminal observation')
        for key,target in (('shared_io','shared_io'),('io','shared_io'),
                           ('last_live_io','last_live_io'),('final_slice_io','final_slice_io'),
                           ('shared_terminal','shared_terminal'),('terminal','shared_terminal')):
            if key in observed and (observed[key] is not None or target not in raw):
                if target=='shared_terminal' and target in raw and raw[target]!=observed[key]:
                    raise RecoveryRequired('shared terminal evidence changed')
                raw[target]=observed[key]
        evidence=observed.get('cgroup_io')
        if evidence is not None:
            if (type(evidence) is not dict or evidence.get('job_id')!=raw['job_id']
                    or evidence.get('boot_id')!=str(raw['boot_id']).replace('-','')
                    or evidence.get('invocation_id')!=(observed.get('invocation_id') or raw.get('invocation_id'))
                    or not isinstance(evidence.get('io_stat'),str)
                    or len(evidence['io_stat'])>65536):
                raise RecoveryRequired('foreign shared cgroup I/O evidence')
            raw['cgroup_io']=evidence
        # Historical final slice is a distinct sample; don't substitute
        # zeros or rewrite earlier raw cgroup evidence if unavailable.
        # BuildJobs saves validated evidence before cleanup; historical paths
        # save after their exact terminal identity checks. Do not write early.

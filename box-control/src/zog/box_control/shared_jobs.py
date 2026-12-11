"""Shared finite jobs reuse the inherited job observation/cleanup machine.

Separate metadata store, separate privileged RPC, no isolated resource
registration or root copy. The shared lifecycle ledger is the durable fence.
"""
from contextlib import contextmanager
from .build_jobs import BuildJobs
from .durability import synchronize_directory
from .errors import RecoveryRequired, RuntimeOperationError
from .locking import ProjectLock
from .shared_protocol import CONTRACT, canonical_job, job_binding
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
    def session(self, root_id, workspace_request):
        self.project.require_state_allowed()
        self.project._validate_controller_state()
        # Refuse before state allocation while exact tuple is incomplete.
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
        try:
            result=self.transport.shared_build_call(operation,project_root=self.project.path,
                **row['shared_binding'],job_id=row['job_id'],request_id=row['request_id'],**kwargs)
        except Exception as exc:
            raise RecoveryRequired('shared job mechanism unresolved; preserve original intent') from exc
        if operation=='cleanup' and type(result) is not bool:
            raise RecoveryRequired('invalid shared cleanup evidence')
        if operation=='observe' and type(result) is not dict:
            raise RecoveryRequired('invalid shared job observation')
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

    def operate(self, operation, job_id):
        raw=self.load('job:'+job_id)
        with self.session(raw['shared_binding']['root_id'],raw['shared_binding']['workspace_request']):
            raw=self.load('job:'+job_id)
            synchronize_directory(self.directory)
            if operation=='cancel' and raw['state']=='prepared':
                # Preparation may have reached the server, but no start was
                # sent. Never run refresh's prepared->start transition on cancel.
                raw.update(cancel_requested=True,state='cancelling')
                self.save(raw)
            return getattr(self,operation)(job_id)

    def retain_observation(self, raw, observed):
        # Exact privileged per-job accounting must be saved before cleanup.
        # No synthetic zero for a missing counter.
        evidence=observed.get('cgroup_io')
        if evidence is not None:
            if (type(evidence) is not dict or evidence.get('job_id')!=raw['job_id']
                    or evidence.get('boot_id')!=str(raw['boot_id']).replace('-','')
                    or evidence.get('invocation_id')!=observed.get('invocation_id')
                    or not isinstance(evidence.get('io_stat'),str)
                    or len(evidence['io_stat'])>65536):
                raise RecoveryRequired('foreign shared cgroup I/O evidence')
            raw['cgroup_io']=evidence
        if observed.get('cgroup_empty') is True and observed.get('active_state') in ('inactive','failed'):
            self.save(raw)

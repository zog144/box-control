"""Source-only lifecycle ledger tests; the privileged companion is not assumed."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from zog.box_control.api import BoxControl
from zog.box_control.errors import RecoveryRequired, RuntimeOperationError
from zog.box_control.project import Project
from zog.box_control.runtime.root_control import RootControlSystemdTransport
from zog.box_control import shared_builds
from zog.box_control.shared_protocol import CAPABILITIES, CONTRACT, TERMINAL, digest


class Server:
    """Contract simulator, not evidence of privileged import/job implementation."""
    def __init__(self):
        self.calls = []
        self.results = {}
        self.lose = False
        self.uncertain = False
        self.pending = False
        self.job_calls = []
        self.start_lost = False
        self.live = False
        self.jobs = {}
        self.started=set()
        self.cleaned=set()
        self.cancelled=set()
        self.prepare_loss=None
        self.observe_unavailable=0
        self.observe_error='live build child PID/cgroup unavailable'
        self.root_pending=None
        self.root_state='released'
        self.old_cancel=False
        self.foreign = False
        self.capabilities = CAPABILITIES

    def shared_compilation(self, operation, *, project_root, **kw):
        self.calls.append(operation)
        if operation == 'capabilities':
            return self.capabilities
        if operation=='root_status':
            return dict(root_id=kw['root_id'],state=self.root_state,binding=shared_builds.SharedBuilds(SimpleNamespace(project=Project(project_root),systemd_transport=self)).binding,pending=self.root_pending,prefix=[],import_io=None,integrations=[],footprint_absent=True,jobs=[],cleanup_verified=True)
        request, key = kw['request'], kw['request_id']
        binding = shared_builds.SharedBuilds(SimpleNamespace(
            project=Project(project_root),systemd_transport=self)).binding
        answer = dict(request_id=key,root_id=request['root_id'],
                      state=TERMINAL[request['operation']],binding=binding)
        if operation == 'status':
            return self.results.get(key,dict(answer,state='unresolved' if self.uncertain else 'pending' if self.pending else 'absent'))
        if self.foreign:
            return dict(answer,root_id='f'*32)
        self.results[key] = answer
        if self.lose:
            self.lose = False
            raise OSError('lost reply')
        return answer

    def shared_build_call(self,operation,*,project_root,root_id,workspace_id,workspace_request,job_id,request_id,**kw):
        self.job_calls.append((operation,job_id))
        assert workspace_id==workspace_request[:32]
        if operation=='prepare':
            if self.prepare_loss=='before':
                self.prepare_loss=None
                raise OSError('prepare not accepted')
            self.jobs[job_id]=kw['request']
            if self.prepare_loss=='after':
                self.prepare_loss=None
                raise OSError('lost prepare reply')
            return dict(unit_name='unit-'+job_id,slice_name='slice-'+job_id,resolved_executable='/bin/cc',
                request=kw['request'],request_id=request_id,
                shared_binding=dict(root_id=root_id,workspace_id=workspace_id,workspace_request=workspace_request))
        if operation=='start':
            self.started.add(job_id)
            if self.start_lost:
                raise OSError('lost start response')
            return {}
        if operation=='observe':
            if self.observe_unavailable:
                self.observe_unavailable-=1
                raise RuntimeOperationError(self.observe_error)
            if job_id in self.cleaned:
                terminal=(dict(success=False,reason='not-started') if job_id not in self.started else
                    dict(invocation_id='a'*32,boot_id='b'*32,success=job_id not in self.cancelled))
                return dict(exists=False,terminal=terminal,io=None,last_live_io=None,
                            final_slice_io=dict(available=True,devices={},manager_read_bytes=0,manager_write_bytes=0))
            if self.start_lost:
                return dict(exists=False)
            return dict(exists=True,transient=True,invocation_id='a'*32,
                active_state='active' if self.live else 'inactive',cgroup_empty=not self.live,
                ExecMainCode=1,ExecMainStatus=0,ExecMainExitTimestampMonotonic=1,
                result='success',cgroup_io=dict(job_id=job_id,boot_id='b'*32,
                    invocation_id='a'*32,io_stat='8:0 rbytes=12 wbytes=34'))
        if operation=='cleanup':
            self.cleaned.add(job_id)
            return True
        if operation=='cancel':
            if self.old_cancel and job_id not in self.jobs:
                raise RuntimeOperationError('shared job was not prepared')
            if kw['expected_invocation_id'] is None and job_id in self.started:
                raise OSError('attempted start not absent')
            self.cancelled.add(job_id)
            self.live=False
            return None
        raise AssertionError(operation)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    # Exercise the real Project lock, durable ledger, facade and ordinary
    # admission gate. Explicitly model a future complete client only here.
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    project = Project(tmp_path/'project')
    project.path.mkdir()
    server = Server()
    control = BoxControl(project,systemd_transport=server,mutation_lock_timeout_seconds=0,boot_id_provider=lambda:'b'*32)
    pipeline, attempt = '1'*32, 'image-'+'2'*32
    root = digest(dict(pipeline=pipeline,attempt=attempt,contract=CONTRACT))[:32]
    state = project.state_dir/'image-build'
    opened = dict(operation='open',contract=CONTRACT,pipeline_id=pipeline,
        attempt_id=attempt,root_id=root,compiler_generation='3'*64,
        compiler_root=str(state/'generations'/('3'*64)/'root'),
        compiler_manifest_identity='4'*64,integrity_policy='development',package_order=['libpng','freetype'])
    def workspace(name='libpng',prefix=None):
        package=state/'attempts'/attempt/'packages'/name
        return dict(operation='workspace-open',root_id=root,package=name,
            source=str(package/'source'),output=str(package/'output'),
            preparation_identity='5'*64,prefix=[] if prefix is None else prefix)
    def call(request):
        return control.shared_call(request,digest(request))
    return SimpleNamespace(project=project,server=server,control=control,opened=opened,
                           workspace=workspace,call=call,root=root)


def enabled(monkeypatch):
    monkeypatch.setattr(shared_builds,'CLIENT_COMPLETE',True)


def test_incomplete_client_refuses_before_state(fixture):
    f=fixture
    with pytest.raises(RecoveryRequired,match='not yet reviewed'):
        f.call(f.opened)
    assert not f.project.state_dir.exists() and not f.server.calls
    assert not hasattr(f.control,'shared_root_contract')


def test_lost_reply_and_fresh_controller_reconcile_exact_receipt(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.lose=True
    with pytest.raises(RecoveryRequired):
        f.call(f.opened)
    ledger=f.project.state_dir/'build-shared'
    original=json.loads(next(ledger.iterdir()).read_text())
    assert original['receipt'] is None
    fresh=BoxControl(f.project,systemd_transport=f.server)
    for operation in (
        fresh.issue_build_request_id,
        fresh.issue_application_request_id,
        lambda: fresh.register_build_root(resource_id='f'*32,prepared_root='/tmp/root',
            source_directory='/tmp/source',output_directory='/tmp/output',input_manifest_id='manifest'),
        lambda: fresh.register_workspace('fixture',1),
        lambda: fresh.cancel_application_launch('fixture',request_id='abc'),
        lambda: fresh.refresh_application_preparation('fixture'),
        lambda: fresh.abandon_application_operation('abc'),
        fresh.recover_interrupted_session,
    ):
        with pytest.raises(RecoveryRequired,match='owns Project'):
            operation()
    result=fresh.shared_call(f.opened,digest(f.opened))
    assert result==f.server.results[digest(f.opened)]
    assert f.server.calls.count('call')==1
    assert fresh.shared_call(f.opened,digest(f.opened))==result
    assert f.server.calls.count('call')==1


def test_order_release_and_integration_prefix(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened)
    with pytest.raises(RecoveryRequired,match='order'):
        f.call(f.workspace('freetype'))
    workspace=f.workspace()
    f.call(workspace)
    with pytest.raises(RecoveryRequired,match='workspace still retained'):
        f.call(dict(operation='release',root_id=f.root,reason='abandoned'))
    release=dict(operation='workspace-release',root_id=f.root,package='libpng',
                 workspace_request=digest(workspace))
    receipt=f.call(release)
    integration=dict(operation='integrate',root_id=f.root,package='libpng',index=0,prefix=[],
        output=workspace['output'],result_identity='6'*64,output_inventory=[
            dict(path='usr/lib/libpng.so',kind='file',mode=0o755)],
        replacement={},workspace_release=digest(receipt))
    with pytest.raises(RecoveryRequired,match='released workspace'):
        f.call(dict(integration,workspace_release='7'*64))
    integrated=f.call(integration)
    prefix=[dict(package='libpng',result='6'*64,integration=digest(integrated))]
    with pytest.raises(RecoveryRequired,match='prefix'):
        f.call(f.workspace('freetype'))
    with pytest.raises(RecoveryRequired,match='incomplete'):
        f.call(dict(operation='release',root_id=f.root,reason='complete',prefix=prefix))
    f.call(dict(operation='release',root_id=f.root,reason='abandoned'))
    shared_builds.SharedBuilds(f.control).guard_ordinary_admission()
    with pytest.raises(RecoveryRequired,match='already released'):
        f.call(f.workspace('freetype',prefix))


@pytest.mark.parametrize('defect',['foreign-root','wrong-id','legacy-selector','unknown-policy',
                                     'oversize'])
def test_invalid_open_refused_before_state(fixture,monkeypatch,defect):
    enabled(monkeypatch)
    f=fixture
    request=dict(f.opened)
    if defect=='foreign-root': request['compiler_root']='/tmp/foreign'
    elif defect=='wrong-id': request['root_id']='f'*32
    elif defect=='legacy-selector': request['uid']=0
    elif defect=='unknown-policy': request['integrity_policy']='none'
    else: request['package_order']=['a'*(1024*1024)]
    with pytest.raises(RuntimeOperationError):
        f.call(request)
    assert not f.project.state_dir.exists() and not f.server.calls


def test_unresolved_remote_and_missing_local_status(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    assert f.control.shared_status(f.opened,digest(f.opened))['state']=='unresolved'
    assert not f.server.calls and not f.project.state_dir.exists()
    f.server.foreign=True
    with pytest.raises(RuntimeOperationError,match='foreign'):
        f.call(f.opened)
    f.server.uncertain=True
    f.server.foreign=False
    with pytest.raises(RecoveryRequired,match='still unresolved'):
        f.call(f.opened)
    assert f.server.calls.count('call')==1
    with pytest.raises(RecoveryRequired):
        f.call(f.workspace())


def test_old_server_cannot_allocate_shared_record(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.capabilities={}
    with pytest.raises(RecoveryRequired,match='unavailable'):
        f.call(f.opened)
    assert not (f.project.state_dir/'build-shared').exists()
    assert f.server.calls==['capabilities']


def test_transport_separate_wire_contract(fixture,monkeypatch):
    f=fixture
    transport=RootControlSystemdTransport()
    captured=[]
    monkeypatch.setattr(transport,'_request',lambda operation,**payload:
                        captured.append((operation,payload)))
    transport.shared_compilation('call',project_root=f.project.path,
                                 request=f.opened,request_id=digest(f.opened))
    assert captured==[('shared_compilation_call',dict(project_root=str(f.project.path),
        shared_contract=CONTRACT,request=f.opened,request_id=digest(f.opened)))]
    with pytest.raises(RuntimeOperationError):
        transport.shared_compilation('call',project_root=f.project.path,
            request=f.opened,request_id=digest(f.opened),uid=0)
    assert len(captured)==1

def command(f,workspace):
    key=digest(workspace)
    return dict(build_root_id=f.root,source_workspace_id=key[:32]+'-source',
        output_workspace_id=key[:32]+'-output',command=['cc','--version'],environment={'PATH':'/bin'},
        working_directory='/image-build/source',startup_timeout_seconds=5,execution_timeout_seconds=10,
        termination_grace_seconds=3,resource_limits={'thread-count-maximum':32,'memory-maximum-bytes':100000000},
        read_only_root=True,network_access=False)


def submit(f,workspace):
    key=digest(workspace)
    token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    return f.control.submit_shared_build_job(request_id=token,root_id=f.root,
        workspace_request=key,**command(f,workspace))


def test_shared_job_completion_and_release_fence(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);workspace=f.workspace();f.call(workspace)
    row=submit(f,workspace)
    assert row['outcome']=='success' and row['process_cleanup_complete']
    assert row['cgroup_io']['io_stat']=='8:0 rbytes=12 wbytes=34'
    release=dict(operation='workspace-release',root_id=f.root,package='libpng',workspace_request=digest(workspace))
    with pytest.raises(RecoveryRequired,match='still retained'):
        f.call(release)
    f.control.release_shared_build_job(row['job_id'])
    f.call(release)
    assert [op for op,_ in f.server.job_calls]==['prepare','start','observe','cleanup','observe','observe']
    assert not (f.project.state_dir/'build-resource').exists()
    assert not (f.project.state_dir/'build-job').exists()


def test_uncertain_start_never_replayed_and_unknown_refused(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);workspace=f.workspace();f.call(workspace)
    key=digest(workspace);token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    f.server.start_lost=True
    from zog.box_control.build_jobs import BuildJobs
    with pytest.raises(RecoveryRequired):
        f.control.submit_shared_build_job(request_id=token,root_id=f.root,workspace_request=key,**command(f,workspace))
    job=BuildJobs.job_id(token)
    assert f.control.inspect_shared_build_job(job)['state']=='starting'
    observed=f.control.refresh_shared_build_job(job)
    assert observed['outcome']=='unknown' and not observed['process_cleanup_complete']
    assert [op for op,_ in f.server.job_calls].count('start')==1
    with pytest.raises(RecoveryRequired,match='unfinished'):
        submit(f,workspace)
    with pytest.raises(RuntimeOperationError):
        f.control.release_shared_build_job(job)


def test_cancel_shared_running_job(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);workspace=f.workspace();f.call(workspace)
    f.server.live=True
    row=submit(f,workspace)
    assert row['state']=='running'
    cancelled=f.control.cancel_shared_build_job(row['job_id'])
    assert cancelled['outcome']=='cancelled' and cancelled['process_cleanup_complete']
    f.control.release_shared_build_job(row['job_id'])
    assert [op for op,_ in f.server.job_calls].count('start')==1


def test_inventory_reference_preserves_logical_identity(fixture,monkeypatch):
    f=fixture
    transport=RootControlSystemdTransport()
    calls=[]
    monkeypatch.setattr(transport,'_request',lambda op,**kw:calls.append((op,kw)))
    rows=[dict(path='usr/share/'+str(i)+'-'+'x'*120,kind='file',mode=420) for i in range(10000)]
    req=dict(operation='integrate',root_id=f.root,package='libpng',index=0,prefix=[],
        output=f.workspace()['output'],result_identity='6'*64,output_inventory=rows,
        replacement={},workspace_release='7'*64)
    key=digest(req)
    transport.shared_compilation('call',project_root=f.project.path,request=req,request_id=key)
    wire=calls[0][1]
    assert wire['request_id']==key
    assert 'output_inventory' not in wire['request']
    ref=wire['request']['inventory_ref']
    assert ref['rows_sha256']==digest(rows) and ref['rows_count']==len(rows)
    from zog.box_control.shared_protocol import wire_size
    wire_size(dict(operation=calls[0][0],**wire))
    reconstructed={k:v for k,v in wire['request'].items() if k!='inventory_ref'}
    reconstructed['output_inventory']=rows
    assert digest(reconstructed)==key


def test_lifecycle_pending_exact_retry_not_start(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.foreign=True
    with pytest.raises(RuntimeOperationError):
        f.call(f.opened)
    f.server.foreign=False
    f.server.pending=True
    f.call(f.opened)
    assert f.server.calls.count('call')==2 and not f.server.job_calls

@pytest.mark.parametrize('cut',['before','after'])
def test_cancel_reconciles_preparation_without_start(fixture,monkeypatch,cut):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);workspace=f.workspace();f.call(workspace)
    key=digest(workspace);token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    f.server.prepare_loss=cut
    from zog.box_control.build_jobs import BuildJobs
    with pytest.raises(RecoveryRequired):
        f.control.submit_shared_build_job(request_id=token,root_id=f.root,workspace_request=key,**command(f,workspace))
    jid=BuildJobs.job_id(token)
    row=f.control.cancel_shared_build_job(jid)
    assert row['outcome']=='cancelled' and row['cancel_not_started_proven']
    assert row['process_cleanup_complete'] and not row['resources_released']
    assert not f.server.started
    f.control.release_shared_build_job(jid)
    f.call(dict(operation='workspace-release',root_id=f.root,package='libpng',workspace_request=key))
    f.call(dict(operation='release',root_id=f.root,reason='abandoned'))
    assert f.control.refresh_shared_build_job(jid)['shared_terminal']=={'success':False,'reason':'not-started'}


def test_abandon_interrupted_open_never_recopies(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.foreign=True
    with pytest.raises(RuntimeOperationError):f.call(f.opened)
    original=(f.project.state_dir/'build-shared'/(digest(f.opened)+'.json')).read_bytes()
    f.server.foreign=False
    f.call(dict(operation='release',root_id=f.root,reason='abandoned'))
    with pytest.raises(RecoveryRequired,match='no import replay'):f.call(f.opened)
    assert (f.project.state_dir/'build-shared'/(digest(f.opened)+'.json')).read_bytes()==original
    assert f.control.shared_reclamation_status(f.root)['cleanup_verified']

def test_cancel_producer_checkpoint_before_local_job(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    key=digest(work)
    token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    row=f.control.cancel_shared_build_request(request_id=token,root_id=f.root,
            workspace_request=key,**command(f,work))
    assert row['outcome']=='cancelled' and row['cancel_not_started_proven']
    assert not f.server.started
    assert f.control.submit_shared_build_job(request_id=token,root_id=f.root,
            workspace_request=key,**command(f,work))==row
    assert not f.server.started

def test_observe_only_transient_retry(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    f.server.observe_unavailable=2
    row=submit(f,work)
    assert row['outcome']=='success'
    assert [op for op,_ in f.server.job_calls].count('start')==1
    assert [op for op,_ in f.server.job_calls].count('observe')==4

def test_absent_open_abandonment_retains_explicit_proof(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.root_state='absent'
    result=f.control.shared_abandon_unaccepted_open(f.opened,digest(f.opened))
    assert result['state']=='absent' and result['cleanup_verified']
    assert f.control.shared_reclamation_status(f.root)==result
    assert not f.server.results
    with pytest.raises(RecoveryRequired,match='no import replay'):
        f.call(f.opened)
    f.control.issue_build_request_id()

def test_unaccepted_disposition_refuses_opening_then_release_reconciles(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.server.root_state='opening'
    with pytest.raises(RecoveryRequired,match='absence not established'):
        f.control.shared_abandon_unaccepted_open(f.opened,digest(f.opened))
    with pytest.raises(RecoveryRequired,match='no import replay'):
        f.call(f.opened)
    f.server.uncertain=True
    # Simulate terminal transition at the privileged release itself.
    original=f.server.shared_compilation
    def remote(op,**kw):
        result=original(op,**kw)
        if op=='call' and kw['request']['operation']=='release':
            f.server.root_state='released'
        return result
    monkeypatch.setattr(f.server,'shared_compilation',remote)
    assert f.call(dict(operation='release',root_id=f.root,reason='abandoned'))['state']=='released'
    assert f.control.shared_reclamation_status(f.root)['cleanup_verified']

@pytest.mark.parametrize('old',[False,True])
def test_cancel_direct_or_exact_legacy_refusal(fixture,monkeypatch,old):
    enabled(monkeypatch)
    f=fixture
    f.server.old_cancel=old
    f.call(f.opened);work=f.workspace();f.call(work)
    key=digest(work)
    token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    row=f.control.cancel_shared_build_request(request_id=token,root_id=f.root,
        workspace_request=key,**command(f,work))
    assert row['outcome']=='cancelled'
    assert [op for op,_ in f.server.job_calls].count('prepare')==int(old)
    assert not f.server.started

def test_abandon_open_real_receipt_without_import(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    receipt=f.control.shared_abandon_open(f.opened,digest(f.opened))
    assert receipt['state']=='released'
    assert len(f.server.results)==1
    assert digest(f.opened) not in f.server.results
    with pytest.raises(RecoveryRequired,match='no import replay'):
        f.call(f.opened)

def test_recovery_only_server_refuses_new_work_allows_bound_retirement(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    key=digest(work)
    token=f.control.issue_shared_build_request_id(root_id=f.root,workspace_request=key)
    f.server.capabilities={}
    with pytest.raises(RecoveryRequired,match='exact shared privileged contract unavailable'):
        f.control.submit_shared_build_job(request_id=token,root_id=f.root,workspace_request=key,**command(f,work))
    row=f.control.cancel_shared_build_request(request_id=token,root_id=f.root,workspace_request=key,**command(f,work))
    assert row['outcome']=='cancelled' and not f.server.started
    f.control.release_shared_build_job(row['job_id'])
    f.call(dict(operation='workspace-release',root_id=f.root,package='libpng',workspace_request=key))
    f.call(dict(operation='release',root_id=f.root,reason='abandoned'))
    assert f.control.shared_reclamation_status(f.root)['cleanup_verified']
    assert f.control.refresh_shared_build_job(row['job_id'])['process_cleanup_complete']

@pytest.mark.parametrize('error',[
    'live shared child mount readback disappeared',
    'live build child PID/cgroup unavailable',
])
def test_observe_retry_same_bound_job_and_invocation(fixture,monkeypatch,error):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    f.server.live=True
    row=submit(f,work)
    assert row['invocation_id']=='a'*32
    f.server.live=False
    f.server.observe_error=error;f.server.observe_unavailable=2
    calls=[]
    real=f.server.shared_build_call
    def capture(op,**kw):
        calls.append((op,kw))
        return real(op,**kw)
    monkeypatch.setattr(f.server,'shared_build_call',capture)
    result=f.control.refresh_shared_build_job(row['job_id'])
    assert result['outcome']=='success' and result['invocation_id']==row['invocation_id']
    observations=[kw for op,kw in calls if op=='observe']
    assert len(observations)==4 and all(x==observations[0] for x in observations)
    assert not any(op=='start' for op,_ in calls)

@pytest.mark.parametrize('error,count',[
    ('live shared child mount readback disappeared',6),
    ('live shared mount identity differs',1),
    ('shared job invocation replaced',1),
    ('live shared child mount readback disappeared: other error',1),
])
def test_observe_retry_is_bounded_and_exact(fixture,monkeypatch,error,count):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    f.server.live=True
    row=submit(f,work)
    f.server.observe_error=error;f.server.observe_unavailable=20
    before=len(f.server.job_calls)
    with pytest.raises(RecoveryRequired,match='unresolved'):
        f.control.refresh_shared_build_job(row['job_id'])
    assert f.server.job_calls[before:]==[('observe',row['job_id'])]*count
    assert f.control.inspect_shared_build_job(row['job_id'])==row

def test_observe_retry_rejects_replaced_invocation(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    f.server.live=True
    row=submit(f,work)
    f.server.observe_error='live shared child mount readback disappeared'
    f.server.observe_unavailable=1
    real=f.server.shared_build_call
    def replace(op,**kw):
        result=real(op,**kw)
        if op=='observe':result['invocation_id']='e'*32
        return result
    monkeypatch.setattr(f.server,'shared_build_call',replace)
    with pytest.raises(RecoveryRequired,match='retry invocation differs'):
        f.control.refresh_shared_build_job(row['job_id'])
    assert f.control.inspect_shared_build_job(row['job_id'])==row

def test_start_error_named_like_observation_is_not_replayed(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    real=f.server.shared_build_call
    def fail(op,**kw):
        if op=='start':
            f.server.job_calls.append((op,kw['job_id']))
            raise RuntimeOperationError('live shared child mount readback disappeared')
        return real(op,**kw)
    monkeypatch.setattr(f.server,'shared_build_call',fail)
    with pytest.raises(RecoveryRequired):
        submit(f,work)
    assert [op for op,_ in f.server.job_calls].count('start')==1

def test_recovery_reconcile_requires_existing_intent(fixture,monkeypatch):
    enabled(monkeypatch)
    f=fixture
    f.call(f.opened);work=f.workspace();f.call(work)
    key=digest(work)
    released=f.call(dict(operation='workspace-release',root_id=f.root,package='libpng',workspace_request=key))
    req=dict(operation='integrate',root_id=f.root,package='libpng',index=0,prefix=[],
        output=work['output'],result_identity='6'*64,
        output_inventory=[dict(path='usr',kind='directory',mode=493)],
        replacement={},workspace_release=digest(released))
    before=f.server.calls.count('call')
    with pytest.raises(RecoveryRequired,match='no retained integration intent'):
        f.control.shared_reconcile_integration(req,digest(req))
    assert f.server.calls.count('call')==before
    f.server.foreign=True
    with pytest.raises(RuntimeOperationError):f.call(req)
    f.server.foreign=False
    f.server.capabilities={}
    before=f.server.calls.count('call')
    with pytest.raises(RecoveryRequired,match='integration not accepted'):
        f.control.shared_reconcile_integration(req,digest(req))
    assert f.server.calls.count('call')==before
    f.server.pending=True
    f.server.root_state='ready';f.server.root_pending='f'*64
    with pytest.raises(RecoveryRequired,match='pending integration identity differs'):
        f.control.shared_reconcile_integration(req,digest(req))
    assert f.server.calls.count('call')==before
    f.server.root_pending=digest(req)
    result=f.control.shared_reconcile_integration(req,digest(req))
    assert result['state']=='integrated'
    assert f.control.shared_reconcile_integration(req,digest(req))==result
    assert f.server.calls.count('call')==before+1

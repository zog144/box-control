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
        self.foreign = False
        self.capabilities = CAPABILITIES

    def shared_compilation(self, operation, *, project_root, **kw):
        self.calls.append(operation)
        if operation == 'capabilities':
            return self.capabilities
        request, key = kw['request'], kw['request_id']
        binding = shared_builds.SharedBuilds(SimpleNamespace(
            project=Project(project_root),systemd_transport=self)).binding
        answer = dict(request_id=key,root_id=request['root_id'],
                      state=TERMINAL[request['operation']],binding=binding)
        if operation == 'status':
            return self.results.get(key,dict(answer,state='pending' if self.uncertain else 'absent'))
        if self.foreign:
            return dict(answer,root_id='f'*32)
        self.results[key] = answer
        if self.lose:
            self.lose = False
            raise OSError('lost reply')
        return answer


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    # Exercise the real Project lock, durable ledger, facade and ordinary
    # admission gate. Explicitly model a future complete client only here.
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    project = Project(tmp_path/'project')
    project.path.mkdir()
    server = Server()
    control = BoxControl(project,systemd_transport=server,mutation_lock_timeout_seconds=0)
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

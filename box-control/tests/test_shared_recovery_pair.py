"""Exact #65 production daemon recovery boundaries; disposable hosted PID1 only."""
import hashlib
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from zog.box_control import shared_builds
from zog.box_control.api import BoxControl
from zog.box_control.errors import RecoveryRequired
from zog.box_control.project import Project
from zog.box_control.runtime.root_control import RootControlSystemdTransport
from zog.box_control.build_jobs import BuildJobs
from zog.box_control.shared_protocol import digest
from zog.root_control import shared_execution as e, shared_compilation as s
from zog.root_control.build import BuildBackend
from zog.root_control.daemon import RootControlDaemon
from zog.root_control.systemd import BusctlSystemdBackend
from test_shared_compilation import Fixture, rows, save, write

pytestmark=pytest.mark.skipif(os.environ.get('ZOG_SHARED_PID1')!='1' or os.geteuid()!=0,
                             reason='explicit actual hosted PID1 lane')


class CutTransport(RootControlSystemdTransport):
    def __init__(self,path,cut):
        super().__init__(path)
        self.cut=cut
        self.calls=[]
        self.errors=[]
    def shared_build_call(self,operation,**kw):
        self.calls.append(operation)
        if self.cut==operation+'-before':
            self.cut=None
            raise OSError('request not sent')
        try:
            result=super().shared_build_call(operation,**kw)
        except Exception as exc:
            self.errors.append((operation,str(exc)))
            raise
        if self.cut==operation+'-after':
            self.cut=None
            raise OSError('response lost')
        return result


@pytest.mark.parametrize('cut',['checkpoint-only','prepare-before','prepare-after','start-before','opening','absent-opening','start-after','producer','producer-cancel','unpublished-release','recovery-mode','applying-recovery','mount-readback'])
def test_actual_recovery_pair(cut,monkeypatch):
    monkeypatch.setattr(shared_builds,'CLIENT_COMPLETE',True)
    with tempfile.TemporaryDirectory(dir='/var/lib',prefix='zog-shared-recovery-') as temp:
        newer=os.environ.get('ZOG_SHARED_NEW_SERVER')=='1'
        if cut in ('unpublished-release','recovery-mode','applying-recovery','mount-readback') and not newer:
            pytest.skip('new server supports actual unpublished release receipt')
        f=Fixture(Path(temp),'development')
        c=f.project/'fixture.c';c.write_text('#include <unistd.h>\nint main(void){sleep(3);return 0;}')
        subprocess.run(['gcc','-static','-O2',str(c),'-o',str(f.source/'usr/bin/fixture')],check=True)
        f.original=rows(f.source,True);f.manifest['outputs']=f.original
        save(f.source.parent/'manifest.json',f.manifest)
        f.open['compiler_manifest_identity']=s.digest(f.manifest)
        approvals=f.store.parent/'approvals';approvals.mkdir(mode=0o700)
        grant=dict(schema='zog-shared-execution-selection-v1',project=str(f.project),peer=[0,0],
            selection=f.open,project_backing=e.backing_identity(f.project,(0,0)),
            state_backing=e.backing_identity(f.project/'state',(0,0)),
            generation_inode=s.inode(f.source.stat()))
        p=approvals/(hashlib.sha256(str(f.project).encode()).hexdigest()+'-'+f.rid+'.json')
        save(p,grant);p.chmod(0o600)
        socketpath=f.store.parent/'control.sock'
        def daemon(recovery=False, interrupt=False):
            socketpath.unlink(missing_ok=True)
            child=os.fork()
            if child==0:
                try:
                    e.CAPABILITY_COMPLETE=True
                    if cut=='opening':
                        def fail_snapshot(*args,**kwargs):
                            raise OSError('interrupted compiler import after opening record')
                        s.snapshot=fail_snapshot
                    if interrupt:
                        real_replace=os.replace
                        def replace(src,dst,*args,**kwargs):
                            result=real_replace(src,dst,*args,**kwargs)
                            if Path(dst)==f.root/'usr/bin/alpha':os._exit(73)
                            return result
                        os.replace=replace
                    if cut=='mount-readback':
                        # Inject the actual /proc readback disappearance at
                        # the protected server, not a client-side mock reply.
                        real_stat=Path.stat
                        lost=[False]
                        def stat_path(path,*args,**kwargs):
                            if (not lost[0] and path.parts[:2]==('/','proc')
                                    and len(path.parts)==4 and path.name=='root'
                                    and path.parts[2].isdigit()):
                                lost[0]=True
                                raise FileNotFoundError(str(path))
                            return real_stat(path,*args,**kwargs)
                        Path.stat=stat_path
                    systemd=BusctlSystemdBackend()
                    ordinary=BuildBackend(systemd,directory=f.store.parent/'ordinary')
                    options={'mode':'recovery'} if recovery else {}
                    shared=e.SharedExecution(systemd,f.store,approvals,ordinary,**options)
                    RootControlDaemon(socketpath,systemd_backend=systemd,shared_execution=shared).serve()
                except BaseException:
                    import traceback;traceback.print_exc()
                    os._exit(71)
            deadline=time.monotonic()+10
            while not socketpath.exists():
                assert time.monotonic()<deadline
                time.sleep(.05)
            return child
        pid=daemon(interrupt=cut=='applying-recovery')
        try:
            deadline=time.monotonic()+10
            while not socketpath.exists():
                assert time.monotonic()<deadline
                time.sleep(.05)
            transport=CutTransport(socketpath,cut)
            control=BoxControl(Project(f.project),systemd_transport=transport)
            def call(req):return control.shared_call(req,digest(req))
            from zog.image_build.box_control_adapter import BoxControlExecutionAdapter
            from zog.image_build.configuration import input_manifest
            from zog.image_build.shared_compilation import abandon
            adapter=BoxControlExecutionAdapter(control,startup_timeout_seconds=15,termination_grace_seconds=3,
                wait_timeout_seconds=30,resource_limits={'thread-count-maximum':32,'memory-maximum-bytes':128*1024*1024},
                input_manifest_id=input_manifest)
            attempt=f.project/'state/image-build/attempts'/f.attempt
            producer_dir=attempt/'shared-compilation'
            builder=SimpleNamespace(runner=SimpleNamespace(execute=adapter),state=control.project.state_dir)
            def reclaim(packages):
                from zog.image_build.cleanup import _shared_release_proof
                record=dict(pipeline_id=f.open['pipeline_id'],selection=str(f.source.parent),
                            policy=dict(controller=builder.runner.execute.configuration()))
                # The actual producer proof routine correlates the original
                # receipts and retained jobs; no ledger deletion, no mock proof.
                proof=_shared_release_proof(builder,attempt,record,control,packages)
                assert proof['root_id']==f.rid
                assert (f.path/'record.json').is_file()
                assert (producer_dir/'release.json').is_file()
                return proof
            def binding_only():
                save(producer_dir/'binding.json',{k:v for k,v in f.open.items() if k!='operation'})
            def accepted_open(receipt):
                binding_only()
                save(producer_dir/'open.json',dict(schema=1,request=f.open,request_id=digest(f.open),receipt=receipt))
            if cut=='unpublished-release':
                binding_only()
                # The real producer can abandon its binding before an open
                # checkpoint or any local/protected open record exists.
                os.kill(pid,signal.SIGTERM);os.waitpid(pid,0)
                pid=daemon(recovery=True)
                assert adapter.shared_root_contract is None
                abandon(builder,attempt)
                import json
                final=json.loads((producer_dir/'release.json').read_text())['receipt']
                assert final['state']=='released'
                abandon(builder,attempt)
                proof=control.shared_reclamation_status(f.rid)
                assert proof['state']=='released' and proof['cleanup_verified'] and proof['footprint_absent']
                assert proof['import_io'] is None and not f.root.exists()
                assert not reclaim([])['jobs']
                with pytest.raises(RecoveryRequired,match='no import replay'):call(f.open)
                return
            if cut=='absent-opening':
                # Latest server requires a durable retired-open tombstone.
                # Mere current absence must not authorize reclamation.
                state=control.shared_root_status(f.rid)
                assert not state['cleanup_verified'] and not state['footprint_absent']
                assert not f.path.exists()
                with pytest.raises(RecoveryRequired,match='absence not established'):
                    control.shared_abandon_unaccepted_open(f.open,digest(f.open))
                final=control.shared_abandon_open(f.open,digest(f.open))
                assert final['state']=='released'
                proof=control.shared_reclamation_status(f.rid)
                assert proof['state']=='released' and proof['cleanup_verified'] and proof['footprint_absent']
                assert (f.path/'record.json').is_file()
                with pytest.raises(RecoveryRequired,match='no import replay'):call(f.open)
                return
            if cut=='opening':
                with pytest.raises(RecoveryRequired):call(f.open)
                assert control.shared_root_status(f.rid)['state']=='opening'
                original=(control.project.state_dir/'build-shared'/(digest(f.open)+'.json')).read_bytes()
                binding_only()
                save(producer_dir/'open.json',dict(schema=1,request=f.open,request_id=digest(f.open)))
                os.kill(pid,signal.SIGTERM);os.waitpid(pid,0)
                pid=daemon(recovery=True)
                assert adapter.shared_root_contract is None
                abandon(builder,attempt)
                import json
                assert json.loads((producer_dir/'release.json').read_text())['receipt']['state']=='released'
                assert control.shared_reclamation_status(f.rid)['cleanup_verified']
                assert control.shared_root_status(f.rid)['import_io'] is None
                assert not reclaim([])['jobs']
                with pytest.raises(RecoveryRequired,match='no import replay'):call(f.open)
                assert (control.project.state_dir/'build-shared'/(digest(f.open)+'.json')).read_bytes()==original
                return
            accepted_open(call(f.open))
            f.call=call
            package,workspace,_=f.workspace('alpha')
            key=digest(workspace);wid=key[:32]
            request_id=control.issue_shared_build_request_id(root_id=f.rid,workspace_request=key)
            jid=BuildJobs.job_id(request_id)
            command=dict(build_root_id=f.rid,source_workspace_id=wid+'-source',output_workspace_id=wid+'-output',
                command=['/usr/bin/fixture'],environment={'PATH':'/usr/bin'},working_directory='/image-build/source',
                startup_timeout_seconds=15,execution_timeout_seconds=20,termination_grace_seconds=3,
                resource_limits={'thread-count-maximum':32,'memory-maximum-bytes':128*1024*1024},
                read_only_root=True,network_access=False)
            if cut in ('producer','producer-cancel','applying-recovery','mount-readback','recovery-mode'):
                from zog.image_build.box_control_adapter import BoxControlExecutionAdapter
                from zog.image_build.runner import BuildExecutionRequest
                from zog.image_build.configuration import input_manifest
                binding=f.project/'state/image-build/attempts'/f.attempt/'shared-compilation'/'binding.json'
                save(binding,{k:v for k,v in f.open.items() if k!='operation'})
                receipt=call(workspace)
                save(package/'shared-workspace.json',dict(schema=1,request=workspace,request_id=key,receipt=receipt))
                adapter=BoxControlExecutionAdapter(control,startup_timeout_seconds=15,termination_grace_seconds=3,
                    wait_timeout_seconds=30,resource_limits=command['resource_limits'],input_manifest_id=input_manifest)
                request=BuildExecutionRequest(root=f.source,source=package/'source',output=package/'output',
                    command=('/usr/bin/fixture',),environment={'PATH':'/usr/bin'},
                    working_directory='/image-build/source',timeout_seconds=20)
                checkpoint=package/'build.controller.json'
                if cut in ('producer-cancel','recovery-mode'):
                    from zog.image_build.configuration import shared_input_binding
                    binding=shared_input_binding(request,checkpoint,control.project.state_dir)
                    from zog.box_control.shared_protocol import job_binding
                    from zog.box_control.durability import replace_json
                    saved=dict(binding=binding,shared_binding=job_binding(f.rid,key),
                               arguments=command,request_id=request_id,job_id=jid,resource_id=f.rid)
                    replace_json(checkpoint,saved)
                    if cut=='recovery-mode':
                        os.kill(pid,signal.SIGTERM);os.waitpid(pid,0)
                        pid=daemon(recovery=True)
                        assert adapter.shared_root_contract is None
                        with pytest.raises(RecoveryRequired):
                            control.submit_shared_build_job(request_id=request_id,root_id=f.rid,workspace_request=key,**command)
                    abandon(builder,attempt)
                    row=control.inspect_shared_build_job(jid)
                    assert row['outcome']=='cancelled' and row['resources_released']
                    assert transport.calls.count('start')==0
                    if newer:
                        assert row['preparation_absent'] is True
                        assert 'prepare' not in transport.calls
                    proof=adapter.shared_reclamation_status(f.rid)
                    assert proof['cleanup_verified'] and proof['footprint_absent']
                    assert (f.path/'record.json').is_file()
                    assert control.refresh_shared_build_job(jid)['shared_terminal']==row['shared_terminal']
                    assert reclaim([package])['jobs']=={jid:request_id}
                    return
                result=adapter.execute_for_attempt(request,checkpoint)
                assert result.exit_code==0 and result.cleanup_complete
                assert adapter.execute_for_attempt(request,checkpoint)==result
                import json
                saved=json.loads(checkpoint.read_text())
                row=control.inspect_shared_build_job(saved['job_id'])
                assert row['resources_released'] and row['process_cleanup_complete']
                assert row['final_slice_io']['available'] is True
                assert not (f.source.parent/'controller-resources.json').exists()
                adapter.release_shared_workspace_jobs(package)
                release_req=dict(operation='workspace-release',root_id=f.rid,package='alpha',workspace_request=key)
                released=call(release_req)
                save(package/'shared-workspace-release.json',dict(schema=1,request=release_req,
                    request_id=digest(release_req),receipt=released))
                if cut=='applying-recovery':
                    write(package/'output/usr/bin/alpha','alpha')
                    import json
                    prep=json.loads((package/'prepared.json').read_text())
                    output=dict(inputs=prep['inputs'],outputs=rows(package/'output',False))
                    output['identity']=s.digest(output);save(package/'result.json',output)
                    req=dict(operation='integrate',root_id=f.rid,package='alpha',index=0,prefix=[],
                        output=str(package/'output'),result_identity=output['identity'],
                        output_inventory=output['outputs'],
                        replacement={'policy':s.REPLACEMENT,'packages':{'alpha':f.manifest['packages']['alpha']['identity']}},
                        workspace_release=s.digest(released))
                    integration_path=producer_dir/'integration-000000.json'
                    save(integration_path,dict(schema=1,request=req,request_id=digest(req)))
                    with pytest.raises(RecoveryRequired):call(req)
                    assert os.waitstatus_to_exitcode(os.waitpid(pid,0)[1])==73
                    pid=daemon(recovery=True)
                    assert f.record()['pending']['phase']=='applying'
                    with pytest.raises(RecoveryRequired):
                        fresh=BoxControl(Project(f.project),systemd_transport=transport)
                        fresh.issue_shared_build_request_id(root_id=f.rid,workspace_request=key)
                    # Same request, exact durable pending key, no fresh
                    # execution capability, no second compiler import.
                    integrated=control.shared_reconcile_integration(req,digest(req))
                    assert integrated['state']=='integrated'
                    save(integration_path,dict(schema=1,request=req,request_id=digest(req),receipt=integrated))
                    assert f.record()['pending'] is None
                    assert len(f.record()['prefix'])==1
                    assert f.record()['io']['completed_full_imports']==1
                    assert (f.root/'usr/bin/alpha').read_text()=='alpha'
                    assert control.shared_reconcile_integration(req,digest(req))['state']=='integrated'
                if cut=='mount-readback':
                    assert ('observe','live shared child mount readback disappeared') in transport.errors
                # Use the actual producer recovery port for final release,
                # including after roll-forward in recovery-only daemon mode.
                abandon(builder,attempt)
                proof=adapter.shared_reclamation_status(f.rid)
                assert proof['cleanup_verified'] and proof['footprint_absent']
                assert (f.path/'record.json').is_file()
                assert control.inspect_shared_build_job(saved['job_id'])['resources_released']
                assert control.refresh_shared_build_job(saved['job_id'])['shared_terminal']==row['shared_terminal']
                assert reclaim([package])['jobs']=={saved['job_id']:saved['request_id']}
                assert transport.calls.count('start')==1
                return
            fresh=BoxControl(Project(f.project),systemd_transport=transport)
            if cut=='recovery-mode':
                os.kill(pid,signal.SIGTERM);os.waitpid(pid,0)
                pid=daemon(recovery=True)
                with pytest.raises(RecoveryRequired):
                    fresh.submit_shared_build_job(request_id=request_id,root_id=f.rid,workspace_request=key,**command)
                row=fresh.cancel_shared_build_request(request_id=request_id,root_id=f.rid,workspace_request=key,**command)
                assert row['preparation_absent'] is True
                assert 'prepare' not in transport.calls
            elif cut=='checkpoint-only':
                row=fresh.cancel_shared_build_request(request_id=request_id,root_id=f.rid,workspace_request=key,**command)
            else:
                with pytest.raises(RecoveryRequired):
                    control.submit_shared_build_job(request_id=request_id,root_id=f.rid,workspace_request=key,**command)
                row=fresh.cancel_shared_build_job(jid)
            if cut=='start-after':
                deadline=time.monotonic()+15
                while not row['process_cleanup_complete']:
                    assert time.monotonic()<deadline
                    time.sleep(.1)
                    row=fresh.refresh_shared_build_job(jid)
                assert row['outcome']=='cancelled' and row['invocation_id']
                assert row['shared_terminal']['success'] is False
                assert not row.get('cancel_not_started_proven')
            else:
                assert row['outcome']=='cancelled' and row['cancel_not_started_proven']
                assert row['shared_terminal']=={'success':False,'reason':'not-started'}
                assert 'cgroup_io' not in row
            assert row['process_cleanup_complete'] and not row['resources_released']
            fresh.release_shared_build_job(jid)
            call(dict(operation='workspace-release',root_id=f.rid,package='alpha',workspace_request=key))
            call(dict(operation='release',root_id=f.rid,reason='abandoned'))
            assert fresh.refresh_shared_build_job(jid)['shared_terminal']==row['shared_terminal']
            result=fresh.shared_reclamation_status(f.rid)
            assert result['cleanup_verified'] and result['footprint_absent']
            assert result['jobs'][0]['terminal']==row['shared_terminal']
            assert transport.calls.count('start')==(1 if cut in ('start-before','start-after') else 0)
            assert not f.root.exists()
        finally:
            os.kill(pid,signal.SIGTERM);os.waitpid(pid,0)
            # Emergency fixture-only cleanup after an assertion. Never
            # count it as evidence of successful supported recovery.
            for side in (f.path/'shared-jobs').glob('*.json'):
                unit=f'zog-{f.project.name}-build{side.stem}'
                for suffix in ('.service','.slice'):
                    subprocess.run(['systemctl','stop',unit+suffix],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    subprocess.run(['systemctl','reset-failed',unit+suffix],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            anchor=approvals/'workspace-anchors'
            if anchor.exists():
                for target in sorted(anchor.rglob('*'),key=lambda x:len(x.parts),reverse=True):
                    if target.name in ('source','output') and e.SharedExecution._mount_row(target):
                        subprocess.run(['umount',str(target)],check=True)

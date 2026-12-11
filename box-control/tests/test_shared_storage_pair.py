"""Actual #65 storage with real client socket; finite-job mechanism simulated.

This is deliberately not a real root-control daemon integration test.
The pinned server has no shared daemon dispatcher or systemd job adapter.
"""
import json
import os
from pathlib import Path
import socket
import tempfile
from threading import Event, Thread

import pytest

from zog.box_control.api import BoxControl
from zog.box_control.errors import RecoveryRequired
from zog.box_control.project import Project
from zog.box_control.runtime.root_control import RootControlSystemdTransport
from zog.box_control import shared_builds
from zog.box_control.shared_protocol import CAPABILITIES, digest
from zog.root_control import shared_compilation as storage
from zog.root_control.protocol import decode, encode
from test_shared_compilation import Fixture, rows, write, save
from test_shared_builds import Server, command


@pytest.mark.skipif(os.geteuid()!=0 or os.getegid()!=0,reason='actual protected storage root test')
def test_eight_packages_single_protected_import(monkeypatch):
    monkeypatch.setattr(shared_builds,'CLIENT_COMPLETE',True)
    with tempfile.TemporaryDirectory(dir='/var/lib',prefix='zog-box-shared-pair-') as temp:
        base=Path(temp)
        f=Fixture(base,'development')
        f.open['package_order']=['alpha','beta']+[f'pkg{i}' for i in range(3,9)]
        jobs=Server()
        calls=[]; errors=[]; copies=[]
        pending_interrupt=[True]
        original=storage.snapshot
        def count(source,*args,**kw):
            copies.append(source)
            return original(source,*args,**kw)
        monkeypatch.setattr(storage,'snapshot',count)
        original_apply=f.backend._apply
        def interrupt(path,pending):
            if pending_interrupt[0]:
                pending_interrupt[0]=False
                raise OSError('injected interruption after staged integration intent')
            return original_apply(path,pending)
        monkeypatch.setattr(f.backend,'_apply',interrupt)
        sock=base/'pair.sock'
        done=Event()
        peer_binding=dict(project_root=str(f.project),uid=0,gid=0)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(sock));listener.listen(4);listener.settimeout(.2)
            def serve():
                try:
                    while not done.is_set():
                        try: conn,_=listener.accept()
                        except socket.timeout: continue
                        with conn:
                            import struct
                            pid,uid,gid=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                            assert pid>0 and (uid,gid)==(0,0)
                            req=decode(conn)
                            op=req.pop('operation');calls.append(op)
                            assert req.pop('shared_contract')==storage.CONTRACT
                            project=req.pop('project_root')
                            assert project==str(f.project)
                            try:
                                if op=='shared_compilation_capabilities': result=CAPABILITIES
                                elif op=='shared_compilation_call':
                                    result=f.backend.call(project,req['request'],req['request_id'],_peer=(uid,gid))
                                elif op=='shared_compilation_status':
                                    result=f.backend.status(project,req['request'],req['request_id'],_peer=(uid,gid))
                                elif op=='shared_compilation_root_status':
                                    result=f.backend.root_status(project,req['root_id'],_peer=(uid,gid))
                                    # Only the prospective cleanup-proof envelope is
                                    # simulated; underlying storage counters are real.
                                    result.update(binding=peer_binding,jobs=[],cleanup_verified=result['footprint_absent'])
                                elif op.startswith('shared_build_'):
                                    assert f.root.is_dir()
                                    result=jobs.shared_build_call(op.removeprefix('shared_build_'),project_root=project,**req)
                                else: raise AssertionError(op)
                            except Exception as e:
                                conn.sendall(encode(dict(ok=False,error=str(e))))
                            else:
                                conn.sendall(encode(dict(ok=True,result=result)))
                except BaseException as exc: errors.append(exc)
            thread=Thread(target=serve,daemon=True);thread.start()
            try:
                control=BoxControl(Project(f.project),systemd_transport=RootControlSystemdTransport(sock),
                                   boot_id_provider=lambda:'b'*32)
                def call(req): return control.shared_call(req,digest(req))
                call(f.open)
                protected_inode=(f.root/'usr/bin/compiler').stat().st_ino
                prefix=[]
                for i,name in enumerate(f.open['package_order']):
                    package=f.project/'state/image-build/attempts'/f.attempt/'packages'/name
                    (package/'source').mkdir(parents=True);(package/'output').mkdir()
                    inputs=dict(toolchain=f.generation,compilation_environment='shared',
                                integrity_policy='development',shared_prefix=prefix,package=name)
                    prep=dict(inputs=inputs,shared_root=dict(root_id=f.rid,compiler_generation=f.generation,
                        compiler_manifest_identity=storage.digest(f.manifest),prefix=prefix))
                    save(package/'prepared.json',prep)
                    workspace=dict(operation='workspace-open',root_id=f.rid,package=name,
                        source=str(package/'source'),output=str(package/'output'),preparation_identity=digest(prep),prefix=prefix)
                    call(workspace)
                    key=digest(workspace)
                    token=control.issue_shared_build_request_id(root_id=f.rid,workspace_request=key)
                    from types import SimpleNamespace
                    job=control.submit_shared_build_job(request_id=token,root_id=f.rid,workspace_request=key,
                        **command(SimpleNamespace(root=f.rid),workspace))
                    assert job['outcome']=='success' and job['process_cleanup_complete']
                    control.release_shared_build_job(job['job_id'])
                    write(package/'output/usr/bin'/name,name)
                    result=dict(inputs=inputs,outputs=rows(package/'output',False))
                    result['identity']=digest(result);save(package/'result.json',result)
                    released=call(dict(operation='workspace-release',root_id=f.rid,package=name,workspace_request=key))
                    replacement=({'policy':storage.REPLACEMENT,'packages':{name:f.manifest['packages'][name]['identity']}}
                                 if name in f.manifest['packages'] else {})
                    integration=dict(operation='integrate',root_id=f.rid,package=name,index=i,prefix=prefix,
                        output=workspace['output'],result_identity=result['identity'],output_inventory=result['outputs'],
                        replacement=replacement,workspace_release=digest(released))
                    if i==0:
                        with pytest.raises(RecoveryRequired):call(integration)
                        assert f.record()['pending']['phase']=='applying'
                        assert f.record()['prefix']==[]
                    integrated=call(integration)
                    prefix=prefix+[dict(package=name,result=result['identity'],integration=digest(integrated))]
                    assert (f.root/'usr/bin/compiler').stat().st_ino==protected_inode
                info=control.shared_root_status(f.rid)
                assert info['import_io']['completed_full_imports']==1
                assert info['import_io']['hash_bytes']==0
                assert len(info['integrations'])==8
                assert len(copies)==9 and copies.count(f.source)==1
                assert all(i['io']['hash_bytes']==0 for i in info['integrations'])
                assert rows(f.source,True)==f.original
                call(dict(operation='release',root_id=f.rid,reason='complete',prefix=prefix))
                assert control.shared_reclamation_status(f.rid)['footprint_absent']
                assert not f.root.exists()
                assert calls.count('shared_build_start')==8
                assert not any(c.startswith('build_') for c in calls)
                print('SHARED_STORAGE_PAIR_IMPORTS=1 INTEGRATIONS=8 SIMULATED_JOBS=8')
            finally:
                done.set();thread.join(timeout=5)
                assert not thread.is_alive() and not errors

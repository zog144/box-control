"""R5-shaped source fixture: separate processes, actual peer and #56 daemon.

No real compiler record, PID1 build, or native deployment is touched.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import BoundedSemaphore, Event, Thread
from types import SimpleNamespace

import pytest

from zog.box_control.build_jobs import BuildJobs
from zog.box_control.durability import replace_json
from zog.box_control.project import Project
from zog.root_control.build import BuildBackend
from zog.root_control.daemon import RootControlDaemon
from zog.root_control.protocol import decode
from zog.root_control.systemd import BusctlSystemdBackend

RID = "a" * 32
SCHEMA = "zog-build-release-recovery-v1"
CHILD = r"""
import json, os, sys
from pathlib import Path
from zog.box_control.api import BoxControl
from zog.box_control.project import Project
from zog.box_control.errors import RecoveryRequired
from zog.box_control.runtime.root_control import RootControlSystemdTransport
from zog.box_control import build_jobs as b, durability as d

project = Project(Path(sys.argv[1]))
rid, sock, action = sys.argv[2:]
control = BoxControl(project, systemd_transport=RootControlSystemdTransport(
    Path(sock), timeout_seconds=3), mutation_lock_timeout_seconds=0)
marker = project.state_dir / "mutation-incomplete.json"
entity = "resource:" + rid
def die():
    os._exit(75)
if action == "unlink":
    original = b.remove_file
    def remove(path):
        original(path)
        if path == marker: die()
    b.remove_file = remove
elif action == "unlink-before-sync":
    original = d.synchronize_directory
    def sync(path):
        if path == marker.parent and not marker.exists(): die()
        return original(path)
    d.synchronize_directory = sync
elif action == "intent":
    original = b.replace_json
    def replace(path, value):
        original(path, value)
        if path == marker and value.get("schema") == "zog-build-release-recovery-v1": die()
    b.replace_json = replace
elif action == "intent-before-sync":
    original = d.synchronize_directory
    def sync(path):
        if (path == marker.parent and marker.exists()
            and json.loads(marker.read_text()).get("schema") == "zog-build-release-recovery-v1"):
            die()
        return original(path)
    d.synchronize_directory = sync
elif action in ("before-row", "releasing", "released"):
    original = b.BuildJobs.save
    def save(self, value):
        if value.get("state") == "releasing" and action == "before-row": die()
        original(self, value)
        if value.get("state") == action: die()
    b.BuildJobs.save = save
elif action == "reply":
    original = b.BuildJobs.call
    def call(self, operation, **kw):
        result = original(self, operation, **kw)
        if operation == "release": die()
        return result
    b.BuildJobs.call = call

if action in ("probe", "same-register", "other-register"):
    try:
        if action == "probe":
            with control._mutation(): pass
        else:
            record = b.BuildJobs(control).load(entity)
            control.register_build_root(resource_id=rid if action == "same-register" else "b"*32,
                                        **record["intent"])
    except RecoveryRequired:
        sys.exit(42)
    sys.exit(0)
result = control.release_build_root(rid)
assert result["state"] == "released"
"""


@pytest.fixture
def pair(tmp_path):
    assert (os.geteuid(), os.getegid()) == (0, 0), "run the exact pair as actual root"
    project = Project(tmp_path / "disposable-project")
    project.path.mkdir()
    project.state_dir.mkdir()
    assert not project.path.is_relative_to(Path.home().resolve())
    marker = project.state_dir / "mutation-incomplete.json"
    row = project.state_dir / "build-resource" / (RID + ".json")
    original = dict(schema=1, execution_contract="zog-build-inherited-peer-v2",
                    entity="resource:" + RID, resource_id=RID, state="registering",
                    intent=dict(prepared_root=str(project.state_dir/"image-build/attempts/fixture/prepared"),
                                source_directory=str(project.state_dir/"image-build/attempts/fixture/source"),
                                output_directory=str(project.state_dir/"image-build/attempts/fixture/output"),
                                input_manifest_id="disposable-r5-shaped"))
    replace_json(row, original)
    replace_json(marker, dict(schema=3, build_entity=original["entity"], preparing=False))
    backend = BuildBackend(BusctlSystemdBackend(), tmp_path / "protected")
    resource = backend.resource_path(project.path, RID)
    sock = tmp_path / "pair.sock"
    daemon = RootControlDaemon(sock)
    daemon.build = backend
    calls, errors = [], []
    done = Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(sock))
        server.listen(4)
        server.settimeout(0.2)
        def serve():
            try:
                while not done.is_set():
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        peer = daemon._kernel_peer(conn)
                        assert peer == (0, 0)
                        request = decode(conn)
                        calls.append(request["operation"])
                        assert request["operation"] == "build_release"
                        assert request["build_root_id"] == RID
                        assert request["project_root"] == str(project.path)
                        slot = BoundedSemaphore(1)
                        slot.acquire()
                        daemon._serve_request(conn, request, slot, peer=peer)
            except BaseException as exc:
                errors.append(exc)
        thread = Thread(target=serve, daemon=True)
        thread.start()
        def run(action, expected):
            result = subprocess.run([sys.executable, "-B", "-c", CHILD,
                                     str(project.path), RID, str(sock), action],
                                    capture_output=True, text=True, timeout=20)
            assert result.returncode == expected, (action, result.stdout, result.stderr)
        try:
            yield SimpleNamespace(run=run, marker=marker, row=row, original=original,
                                  calls=calls, resource=resource, backend=backend)
        finally:
            done.set()
            thread.join(timeout=5)
            assert not thread.is_alive() and not errors


@pytest.mark.skipif(os.environ.get("ZOG_R5_BASELINE") != "1", reason="original client only")
@pytest.mark.parametrize("boundary", ["unlink", "unlink-before-sync"])
def test_baseline_reproduces_unfenced_registering_row(pair, boundary):
    pair.run(boundary, 75)
    assert not pair.marker.exists()
    assert json.loads(pair.row.read_text()) == pair.original
    # A separate process enters unrelated normal mutation without replaying
    # the old registration or knowing that release was requested.
    pair.run("probe", 0)
    assert not pair.calls
    assert not pair.resource.exists()


@pytest.mark.skipif(os.environ.get("ZOG_R5_BASELINE") == "1", reason="successor only")
@pytest.mark.parametrize("boundary", ["intent", "intent-before-sync", "before-row",
                                      "releasing", "reply", "released",
                                      "unlink", "unlink-before-sync"])
def test_interruption_keeps_fence_until_terminal_release(pair, boundary):
    pair.run(boundary, 75)
    saved = json.loads(pair.row.read_text())
    assert saved["intent"] == pair.original["intent"]
    assert saved["resource_id"] == RID
    if boundary in ("unlink", "unlink-before-sync"):
        # Old marker is never unlinked during the handoff. These failpoints
        # now occur only AFTER the terminal row is durable.
        assert saved["state"] == "released"
        assert not pair.marker.exists()
        pair.run("probe", 0)
    else:
        marker = json.loads(pair.marker.read_text())
        assert marker["schema"] == SCHEMA and marker["build_entity"] == pair.original["entity"]
        assert saved["state"] == ("released" if boundary == "released" else
                                  "releasing" if boundary in ("releasing", "reply") else "registering")
        before = pair.row.read_bytes(), pair.marker.read_bytes()
        prior = list(pair.calls)
        pair.run("probe", 42)
        pair.run("same-register", 42)
        pair.run("other-register", 42)
        assert (pair.row.read_bytes(), pair.marker.read_bytes()) == before
        assert pair.calls == prior
    pair.run("retry", 0)
    row = json.loads(pair.row.read_text())
    assert row["state"] == "released" and row["released_at"] > 0
    assert {k:v for k,v in row.items() if k not in ("state", "released_at")} == {
        k:v for k,v in pair.original.items() if k != "state"}
    assert not pair.marker.exists()
    assert pair.calls == ["build_release"] * (2 if boundary == "reply" else 1)
    assert not pair.backend.directory.exists()
    assert not pair.resource.exists()
    pair.run("retry", 0)
    assert pair.calls == ["build_release"] * (2 if boundary == "reply" else 1)


@pytest.mark.skipif(os.environ.get("ZOG_R5_BASELINE") == "1", reason="successor only")
def test_old_marker_blocks_unrelated_admission_before_release(pair):
    prior = pair.row.read_bytes(), pair.marker.read_bytes()
    pair.run("probe", 42)
    pair.run("other-register", 42)
    assert (pair.row.read_bytes(), pair.marker.read_bytes()) == prior
    assert not pair.calls
    pair.run("retry", 0)
    assert pair.calls == ["build_release"]

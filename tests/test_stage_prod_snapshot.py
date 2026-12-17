"""stage_prod_snapshot.py: from a captured snapshot to a frozen case.

Built from a snapshot that capture_prod_run.py really wrote (against a fake
ops tree), so the two scripts are held to one layout.
"""
import datetime
import json
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "utils"))

import capture_prod_run as cap  # noqa: E402
import stage_prod_snapshot as stage  # noqa: E402
from mur_maap import frozen as fz  # noqa: E402
from tests.test_capture_prod_run import RUN, build_day_window, put  # noqa: E402

DEST = "s3://team-bucket/regression"


def make_snapshot(tmp_path):
    ops = tmp_path / "ops"
    days = [RUN - datetime.timedelta(days=k) for k in (4, 3, 2, 1)]
    for d in days:
        build_day_window(ops, d)
    put(ops, "/nas4/cyc4out/2026/2026102009_MRVA4_Global.c06", b"c06-rea")
    root = tmp_path / "snap"
    snap = cap.Snapshot(str(root), RUN, cap.Ops(str(ops)))
    run = {"run_date": RUN.isoformat(), "status": "complete", "exact": True,
           "days": {}}
    for d in days:
        mode = cap.P.mode_for(RUN, d)
        snap.capture_day_inputs(d, mode)
        run["days"][cap.P.tag(d)] = {"date": d.isoformat(), "mode": mode}
    y, doy = cap.P.yd(days[-1])
    put(ops, "%s/v4/%d/%03dnrt/x-MUR.nc" % (cap.P.L4_1KM_ROOT, y, doy), b"l4")
    put(ops, "/nas4/cyc4out/2026/2026102309_MRVA4_Global_inputs.txt", b"in")
    snap.capture_day_outputs(days[-1], "nrt")
    cap.write_json(str(pathlib.Path(snap.dir) / "run.json"), run)
    return stage.LocalSnapshot(root, RUN)


def test_case_maps_every_bic_to_pool_hrefs_by_real_name(tmp_path):
    snap = make_snapshot(tmp_path)
    case, plan = stage.build_case(snap, DEST)
    assert sorted(case["days"]) == ["2026_293", "2026_294", "2026_295", "2026_296"]
    hrefs = case["granules"]["MODISA"]["2026_296"]
    assert len(hrefs) == 2
    assert all(h.startswith(DEST + "/l2p_pool/MODISA/") and h.endswith("_2026296.nc")
               for h in hrefs)
    assert case["roots"]["chained"] == DEST + "/20261024/chained"
    assert case["prod"]["2026_296"]["l4"]["1km"].endswith("x-MUR.nc")
    assert case["prod"]["2026_296"]["inputs_txt"].endswith("_inputs.txt")
    # isolated gets prod's c06 for T-4 as T-3's prior; chained gets none
    assert "mur/csp/2026/2026102009_MRVA4_Global.c06" in plan["isolated"]
    assert not any(k.endswith(".c06") for k in plan["chained"])
    fz.FrozenCase(case, "chained")          # loads as a valid case
    assert case["notes"] == []


def test_a_rebuilt_bic_within_the_run_is_noted(tmp_path):
    snap = make_snapshot(tmp_path)
    files = snap.json("files.json")
    rel = next(f for f in files["files"] if f["rel"].startswith("days/2026_294/bic/"))
    rel["md5"] = "0" * 32
    (snap.dir / "files.json").write_text(json.dumps(files))
    case, _ = stage.build_case(snap, DEST)
    assert any(n["kind"] == "input-changed-within-run" for n in case["notes"])


def test_verify_catches_a_corrupt_copy(tmp_path):
    snap = make_snapshot(tmp_path)
    assert stage.verify(snap) == []
    ref = snap.pool_refs()[0]
    (snap.pool / ref[0] / ref[1] / ref[2]).write_bytes(b"truncated")
    assert len(stage.verify(snap)) == 1


def test_build_dry_run_needs_no_credentials(tmp_path, capsys):
    snap = make_snapshot(tmp_path)
    rc = stage.main(["build", "--run-date", RUN.isoformat(), "--local", str(snap.root),
                     "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    # No credentials, so the team bucket cannot be looked up: a placeholder.
    assert f"case ready: {stage.DRY_RUN_DEST}/20261024/case.json" in out
    rc = stage.main(["build", "--run-date", RUN.isoformat(), "--local", str(snap.root),
                     "--dry-run", "--dest", DEST + "/"])
    assert rc == 0
    assert f"case ready: {DEST}/20261024/case.json" in capsys.readouterr().out


def test_pull_says_when_the_capture_host_has_no_snapshot(monkeypatch, tmp_path):
    import subprocess as sp
    import types
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(stdout="20261120\n20261121\nlost+found\n", returncode=0)
    monkeypatch.setattr(sp, "run", fake_run)
    a = types.SimpleNamespace(host="me@capture-host", snap_root="/data1/me/", ssh_opt=["-p 22"],
                              local=str(tmp_path), run_date=datetime.date(2026, 11, 23), dry_run=False,
                              allow_partial=False)
    with pytest.raises(SystemExit, match=r"(?s)20261123/run.json does not exist.*20261120, 20261121"):
        stage.cmd_pull(a)
    assert calls[0][:4] == ["ssh", "-p", "22", "me@capture-host"]
    assert all(c[0] != "rsync" for c in calls)


# --- publish: from the capture host ------------------------------------------

class FakeS3:
    """Records uploads in order; stands in for stage.S3 with real writes."""

    def __init__(self, present=()):
        self.dry_run = False
        self.workspace = None
        self.objects = {u: 1 for u in present}
        self.sent = []

    def size(self, uri):
        return self.objects.get(uri)

    def put_file(self, path, uri):
        self.sent.append(uri)
        self.objects[uri] = pathlib.Path(path).stat().st_size
        return True

    def put_json(self, obj, uri):
        self.sent.append(uri)
        self.objects[uri] = 1

    def copy(self, src, dest):
        self.objects[dest] = 1


def _publish(monkeypatch, root, fake, *extra):
    monkeypatch.setattr(stage, "S3", lambda dry_run=False: fake)
    return stage.main(["publish", "--snap-root", str(root), "--dest", DEST,
                       "--since", "100000", *extra])


def test_publish_sends_a_complete_snapshot_with_run_json_last(tmp_path, monkeypatch):
    snap = make_snapshot(tmp_path)
    fake = FakeS3()
    assert _publish(monkeypatch, snap.root, fake, "--snapshot-only") == 0
    snapshot = [u for u in fake.sent if "/snapshot/" in u]
    assert snapshot[-1] == f"{DEST}/20261024/snapshot/run.json"
    assert not any("/l2p_pool/" in u for u in fake.sent)
    assert f"{DEST}/20261024/case.json" not in fake.objects


def test_publish_full_writes_the_case_and_pool(tmp_path, monkeypatch):
    snap = make_snapshot(tmp_path)
    fake = FakeS3()
    assert _publish(monkeypatch, snap.root, fake) == 0
    assert fake.sent[-1] == f"{DEST}/20261024/case.json"
    assert any("/l2p_pool/MODISA/" in u for u in fake.sent)


def test_publish_skips_what_is_already_there_or_unfinished(tmp_path, monkeypatch, capsys):
    snap = make_snapshot(tmp_path)
    fake = FakeS3(present=[f"{DEST}/20261024/case.json"])
    assert _publish(monkeypatch, snap.root, fake) == 0
    assert fake.sent == []
    assert "already published" in capsys.readouterr().out

    run = snap.run
    run["status"] = "capturing"
    (snap.dir / "run.json").write_text(json.dumps(run))
    fake = FakeS3()
    assert _publish(monkeypatch, snap.root, fake) == 0
    assert fake.sent == []
    assert "status 'capturing'; skipped" in capsys.readouterr().out


def test_publish_reports_a_corrupt_snapshot_and_sends_nothing(tmp_path, monkeypatch):
    snap = make_snapshot(tmp_path)
    rel = snap.files()[0]["rel"]
    (snap.dir / rel).write_bytes(b"changed after capture")
    fake = FakeS3()
    assert _publish(monkeypatch, snap.root, fake) == 1
    assert fake.sent == []


def test_publish_without_a_team_bucket_says_to_pass_dest(tmp_path, monkeypatch):
    snap = make_snapshot(tmp_path)
    fake = FakeS3()
    fake.workspace = object()
    monkeypatch.setattr(stage, "S3", lambda dry_run=False: fake)
    import mur_maap.workspace as ws
    monkeypatch.setattr(ws, "regression_root_for", lambda config, bucket: None)
    with pytest.raises(SystemExit, match="--dest"):
        stage.main(["publish", "--snap-root", str(snap.root),
                    "--config", str(tmp_path / "none.json")])


def test_local_run_dates_honours_since(tmp_path):
    for name in ("20261201", "20261210", "notadate", "20261399"):
        (tmp_path / name).mkdir()
    today = datetime.date(2026, 12, 12)
    assert stage.local_run_dates(tmp_path, 5, today) == [datetime.date(2026, 12, 10)]
    assert len(stage.local_run_dates(tmp_path, None, today)) == 2

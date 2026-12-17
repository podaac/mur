#!/usr/bin/env python3
"""Bring a prod run snapshot to S3 and turn it into a frozen regression case.

capture_prod_run.py writes the snapshot on the prod side. Two ways to get it
to S3:

  ON THE CAPTURE HOST (it has a MAAP token, e.g. the host that runs
  cron_mur_maap.sh, and can read the snapshot root):

  publish  every complete snapshot under --snap-root that is not in S3 yet:
           verify, then build. Idempotent and locked, so it can run from cron
           as often as you like (utils/cron_publish_snapshots.sh).

  FROM A THIRD MACHINE (ssh to the capture host plus MAAP credentials):

  pull    rsync <snap-root>/<YYYYMMDD>/ plus the L2P pool files it references
  verify  check every file against files.json, and every pool file against
          its md5 name
  build   upload to <dest>/<YYYYMMDD>/snapshot/ and <dest>/l2p_pool/, seed
          the isolated and chained data roots by server-side copy, and write
          <dest>/<YYYYMMDD>/case.json for run_mur_maap.py --frozen-case
  all     pull, verify, build

  python utils/stage_prod_snapshot.py publish --snap-root /path/to/mur_snapshots
  python utils/stage_prod_snapshot.py all --run-date 2026-10-24 \\
      --host <user>@<capture host> --snap-root /path/to/mur_snapshots \\
      --local ~/mur_snapshots

WHERE IT GOES
  --dest defaults to <team bucket>/regression. The team bucket is looked up
  among the paths the MAAP token is authorized for (maap.team_bucket in
  --config, as for run_mur_maap.py), so no bucket name lives in this script
  or in a crontab.

  <dest>/<YYYYMMDD>/snapshot/   the snapshot as captured; run.json is written
                                last, so its presence means the upload finished
  <dest>/<YYYYMMDD>/case.json   the frozen case (not with --snapshot-only)
  <dest>/l2p_pool/<SENSOR>/<md5>/<name>   granules, shared across cases

  A granule's basename is its real name, which is what the container's
  localize_manifest and SensorTable's filename patterns need.

  --snapshot-only uploads just the snapshot: enough for
  compare_maap_prod_inputs.py --prod-snapshot to read prod's side in a MAAP
  workspace, without the L2P granules a replay needs (most of the volume).
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import pathlib
import shlex
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "utils"))

import prod_paths as P  # noqa: E402
from mur_maap import frozen as fz  # noqa: E402

CHUNK = 8 * 1024 * 1024


def md5_file(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                return h.hexdigest()
            h.update(b)


def stamp(run_date: datetime.date) -> str:
    return run_date.strftime("%Y%m%d")


# --- reading a local snapshot ---------------------------------------------

class LocalSnapshot:
    def __init__(self, local_root, run_date: datetime.date):
        self.root = pathlib.Path(local_root).expanduser()
        self.run_date = run_date
        self.dir = self.root / stamp(run_date)
        self.pool = self.root / "l2p_pool"

    def json(self, rel):
        return json.loads((self.dir / rel).read_text())

    @property
    def run(self) -> Dict:
        return self.json("run.json")

    def day_tags(self) -> List[str]:
        days = self.dir / "days"
        return sorted(p.name for p in days.iterdir() if p.is_dir()) if days.is_dir() else []

    def l2p(self, day_tag) -> Dict:
        p = self.dir / "days" / day_tag / "l2p.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def files(self) -> List[Dict]:
        return self.json("files.json")["files"]

    def pool_refs(self) -> List[Tuple[str, str, str]]:
        """(sensor, name, md5) for every granule any day of the run used."""
        refs = set()
        for t in self.day_tags():
            for sensor, per in self.l2p(t).items():
                for items in per.values():
                    for g in items:
                        if g.get("md5"):
                            refs.add((sensor, g["name"], g["md5"]))
        return sorted(refs)

    def day_files(self) -> Dict[str, List[Tuple[str, str]]]:
        """day tag -> [(rel inside the day, md5)] from files.json."""
        out: Dict[str, List[Tuple[str, str]]] = {}
        for f in self.files():
            parts = f["rel"].split("/", 2)
            if parts[0] == "days" and len(parts) == 3:
                out.setdefault(parts[1], []).append((parts[2], f["md5"]))
        return out


# --- pull / verify ----------------------------------------------------------

def rsync(args: List[str], dry_run=False):
    cmd = ["rsync", "-a", "--partial", *args]
    print("+", " ".join(cmd))
    if not dry_run:
        subprocess.run(cmd, check=True)


def remote_has_snapshot(a, name: str) -> None:
    """Fail with a readable message, not an rsync error, when the capture
    host has no snapshot for this run date."""
    root = a.snap_root.rstrip("/")
    ssh = ["ssh", *(w for o in a.ssh_opt for w in shlex.split(o)), a.host]
    q = shlex.quote
    probe = (f"test -f {q(root)}/{q(name)}/run.json && echo OK || "
             f"ls -1 {q(root)} 2>/dev/null")
    out = subprocess.run([*ssh, probe], capture_output=True, text=True).stdout
    if out.strip() == "OK":
        return
    have = [n for n in out.split() if n.isdigit() and len(n) == 8]
    raise SystemExit(
        f"{a.host}:{root}/{name}/run.json does not exist.\n"
        f"  snapshots there: {', '.join(have) if have else 'none'}\n"
        f"  Run capture_prod_run.py once --run-date ... --snap-root {root} "
        f"on {a.host.split('@')[-1]} first (and check its exit status / "
        f"log), or point --host / --snap-root at where it was written.")


def cmd_pull(a):
    snap = LocalSnapshot(a.local, a.run_date)
    snap.dir.mkdir(parents=True, exist_ok=True)
    remote = f"{a.host}:{a.snap_root.rstrip('/')}"
    ssh = ["-e", "ssh " + " ".join(a.ssh_opt)] if a.ssh_opt else []
    if not a.dry_run:
        remote_has_snapshot(a, stamp(a.run_date))
    rsync([*ssh, f"{remote}/{stamp(a.run_date)}/", f"{snap.dir}/"], a.dry_run)
    run = snap.run
    if run.get("status") != "complete" and not a.allow_partial:
        raise SystemExit(f"snapshot status is {run.get('status')!r}; "
                         f"--allow-partial to stage it anyway")
    refs = snap.pool_refs()
    if refs:
        listing = snap.dir / ".pool-files.txt"
        listing.write_text("".join(f"{s}/{n}/{m}\n" for s, n, m in refs))
        rsync([*ssh, f"--files-from={listing}", f"{remote}/l2p_pool/", f"{snap.pool}/"],
              a.dry_run)
    print(f"pulled {snap.dir} and {len(refs)} pool file(s)")
    return 0


def verify(snap: LocalSnapshot, jobs=8, pool=True) -> List[str]:
    """Problems found, empty when every byte is what prod hashed."""
    checks = [(snap.dir / f["rel"], f["md5"], f["rel"]) for f in snap.files()]
    if pool:
        checks += [(snap.pool / s / n / m, m, f"l2p_pool/{s}/{n}")
                   for s, n, m in snap.pool_refs()]

    def one(item):
        path, want, label = item
        if not path.is_file():
            return f"missing: {label}"
        got = md5_file(path)
        return None if got == want else f"md5 differs: {label} ({got} != {want})"

    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        return [p for p in ex.map(one, checks) if p]


def cmd_verify(a):
    problems = verify(LocalSnapshot(a.local, a.run_date))
    for p in problems:
        print("  " + p)
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


# --- the case -------------------------------------------------------------

def pool_href(dest: str, sensor: str, name: str, md5: str) -> str:
    return f"{dest.rstrip('/')}/l2p_pool/{sensor}/{md5}/{name}"


def granule_map(snap: LocalSnapshot, dest: str) -> Tuple[Dict, List[Dict]]:
    """sensor -> BIC day tag -> [pool hrefs], plus the conflicts and gaps.

    Within one run prod builds each BIC once (nrtMRVA.py's "just written"
    check), so every day's L2Plist for a given BIC normally agrees. When they
    do not, the earliest day wins, the same rule as fz.seed_plan.
    """
    out: Dict[str, Dict[str, List[str]]] = {}
    notes: List[Dict] = []
    for t in snap.day_tags():
        for sensor, per in snap.l2p(t).items():
            for bic_day, items in per.items():
                missing = [g["name"] for g in items if not g.get("md5")]
                if missing:
                    notes.append({"kind": "granule-missing-at-capture", "day": t,
                                  "sensor": sensor, "bic_day": bic_day,
                                  "names": missing})
                hrefs = [pool_href(dest, sensor, g["name"], g["md5"])
                         for g in items if g.get("md5")]
                have = out.setdefault(sensor, {}).get(bic_day)
                if have is None:
                    out[sensor][bic_day] = hrefs
                elif have != hrefs:
                    notes.append({"kind": "l2plist-changed-within-run", "day": t,
                                  "sensor": sensor, "bic_day": bic_day})
    return out, notes


def bic_conflicts(day_files: Dict[str, List[Tuple[str, str]]]) -> List[Dict]:
    seen: Dict[str, Tuple[str, str]] = {}
    out = []
    for t in sorted(day_files):
        for rel, md5 in day_files[t]:
            if rel in seen and seen[rel][1] != md5:
                out.append({"kind": "input-changed-within-run", "file": rel,
                            "first_day": seen[rel][0], "day": t})
            seen.setdefault(rel, (t, md5))
    return out


def prod_outputs(snap: LocalSnapshot, snap_href: str) -> Dict[str, Dict]:
    """Day tag -> hrefs of prod's own outputs, for the compare step."""
    out: Dict[str, Dict] = {}
    for f in snap.files():
        parts = f["rel"].split("/")
        if parts[0] != "outputs":
            continue
        t, kind = parts[1], parts[2]
        href = f"{snap_href}/{f['rel']}"
        d = out.setdefault(t, {"csp": {}, "l4": {}, "caches": {}, "logs": {}})
        name = parts[-1]
        if kind == "csp":
            if name.endswith("_inputs.txt"):
                d["inputs_txt"] = href
            else:
                d["csp"][name.rsplit(".", 1)[-1]] = href
        elif kind == "l4":
            d["l4"][parts[3]] = href
        elif kind in ("caches", "logs"):
            d[kind][name] = href
    return out


def build_case(snap: LocalSnapshot, dest: str) -> Tuple[Dict, Dict[str, Dict[str, str]]]:
    """case.json, and the {variant: {root key: snapshot rel}} seeding plan."""
    run = snap.run
    case_root = f"{dest.rstrip('/')}/{stamp(snap.run_date)}"
    snap_href = f"{case_root}/snapshot"
    granules, notes = granule_map(snap, dest)
    day_files = snap.day_files()
    notes += bic_conflicts(day_files)
    plan = fz.seed_plan(day_files, P.STABLAT, snap.run_date)
    days = {t: {"date": v["date"], "mode": v["mode"]}
            for t, v in run["days"].items() if t in day_files}
    case = {
        "schema": fz.SCHEMA,
        "run_date": run["run_date"],
        "exact": run.get("exact", False),
        "source": {"host": run.get("host"), "snapshot": snap_href,
                   "captured": run.get("finished_at"),
                   "nrtMRVA_py_md5": run.get("nrtMRVA_py_md5"),
                   "cyc4_md5": (run.get("cyc4_code") or {}).get("md5")},
        "days": days,
        "granules": granules,
        "roots": {v: f"{case_root}/{v}" for v in fz.VARIANTS},
        "prod": prod_outputs(snap, snap_href),
        "notes": notes,
    }
    return case, plan


# --- upload ---------------------------------------------------------------

class S3:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.workspace = None
        if dry_run:
            self.s3 = None
            return
        from mur_maap import auth
        from mur_maap.client import MaapPyClient
        from mur_maap.version import ALGORITHM_VERSION
        if not auth.load():
            raise SystemExit("No MAAP token: set MAAP_PGT or write ~/.maap-token")
        self.workspace = MaapPyClient(queue="__read_only__",
                                      version=ALGORITHM_VERSION).workspace
        self.s3 = self.workspace.s3()

    @staticmethod
    def split(uri):
        bucket, _, key = uri[len("s3://"):].partition("/")
        return bucket, key

    def size(self, uri) -> Optional[int]:
        if self.dry_run:
            return None
        b, k = self.split(uri)
        try:
            return self.s3.head_object(Bucket=b, Key=k)["ContentLength"]
        except Exception:                                  # noqa: BLE001
            return None

    def put_file(self, path, uri):
        if self.size(uri) == os.path.getsize(path):
            return False
        if not self.dry_run:
            b, k = self.split(uri)
            self.s3.upload_file(str(path), b, k)
        return True

    def put_json(self, obj, uri):
        print("  write", uri)
        if not self.dry_run:
            b, k = self.split(uri)
            self.s3.put_object(Bucket=b, Key=k, ContentType="application/json",
                               Body=json.dumps(obj, indent=1, sort_keys=True).encode())

    def copy(self, src, dest):
        if not self.dry_run:
            sb, sk = self.split(src)
            db, dk = self.split(dest)
            self.s3.copy_object(Bucket=db, Key=dk, CopySource={"Bucket": sb, "Key": sk})


# Shown, never used, when a dry run has no credentials to look the bucket up.
DRY_RUN_DEST = "s3://<team bucket>/regression"


def load_config(path) -> Dict:
    """The pipeline config, for maap.team_bucket; {} when there is none,
    which searches the account's team buckets for the project's name."""
    p = pathlib.Path(path).expanduser() if path else None
    if p and p.is_file():
        return json.loads(p.read_text())
    return {}


def resolve_dest(a, s3: "S3") -> str:
    """--dest as given, else <team bucket>/regression from the token."""
    if a.dest:
        return a.dest.rstrip("/")
    if s3.workspace is None:
        return DRY_RUN_DEST
    from mur_maap.workspace import regression_root_for
    root = regression_root_for(load_config(a.config), s3.workspace)
    if not root:
        raise SystemExit(
            "No team bucket found among the paths this MAAP token is authorized "
            "for (see maap.team_bucket in config.maap.example.json). Pass --dest "
            "s3://... to name one.")
    return root


def upload_all(s3: S3, jobs: List[Tuple[pathlib.Path, str]], workers=8) -> int:
    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        return sum(ex.map(lambda j: s3.put_file(*j), jobs))


def snapshot_uploads(snap: LocalSnapshot, case_root: str):
    """(data files, metadata files) to send. The metadata goes second and
    run.json last of all, so a reader that finds run.json in S3 finds the whole
    snapshot -- and publish's "already there" check can rely on it."""
    data = [(snap.dir / f["rel"], f"{case_root}/snapshot/{f['rel']}") for f in snap.files()]
    meta = []
    for t in snap.day_tags():
        for name in ("trigger.json", "l2p.json"):
            p = snap.dir / "days" / t / name
            if p.exists():
                meta.append((p, f"{case_root}/snapshot/days/{t}/{name}"))
    for extra in ("logs/nrtMRVA.log", "files.json", "run.json"):
        if (snap.dir / extra).exists():
            meta.append((snap.dir / extra, f"{case_root}/snapshot/{extra}"))
    return data, meta


def build_one(snap: LocalSnapshot, dest: str, s3: S3, *, snapshot_only=False,
              skip_verify=False) -> str:
    """Upload one snapshot (and, unless snapshot_only, make it a case).
    Returns the href of what marks it done."""
    if not skip_verify:
        problems = verify(snap, pool=not snapshot_only)
        if problems:
            for p in problems[:20]:
                print("  " + p)
            raise SystemExit(f"{len(problems)} file(s) fail verification; not uploading")
    case_root = f"{dest.rstrip('/')}/{stamp(snap.run_date)}"
    data, meta = snapshot_uploads(snap, case_root)
    print(f"uploading {len(data)} snapshot file(s) to {case_root}/snapshot/")
    n = upload_all(s3, data)
    if not snapshot_only:
        pool = [(snap.pool / s / nm / m, pool_href(dest, s, nm, m))
                for s, nm, m in snap.pool_refs()]
        print(f"uploading {len(pool)} pool granule(s) (already present are skipped)")
        n += upload_all(s3, pool)
    for path, uri in meta:                 # in order: run.json last
        n += s3.put_file(path, uri)
    print(f"  {n} object(s) sent")
    if snapshot_only:
        return f"{case_root}/snapshot/run.json"

    case, plan = build_case(snap, dest)
    for variant, keys in plan.items():
        root = case["roots"][variant]
        print(f"seeding {variant}: {len(keys)} object(s) -> {root}")
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda kv: s3.copy(f"{case_root}/snapshot/{kv[1]}", f"{root}/{kv[0]}"),
                        keys.items()))
    s3.put_json(case, f"{case_root}/case.json")
    for note in case["notes"]:
        print("  note:", json.dumps(note))
    return f"{case_root}/case.json"


def done_marker(dest: str, run_date: datetime.date, snapshot_only: bool) -> str:
    case_root = f"{dest.rstrip('/')}/{stamp(run_date)}"
    return f"{case_root}/snapshot/run.json" if snapshot_only else f"{case_root}/case.json"


def print_next_steps(marker: str, run_date: datetime.date):
    if marker.endswith("case.json"):
        print(f"\ncase ready: {marker}")
        print(f"  python utils/regress_mur_maap.py run --case {marker} "
              f"--config config.maap.json --variant both")
    else:
        print(f"\nsnapshot ready: {marker}")
    day = run_date - datetime.timedelta(days=1)
    print(f"  python utils/compare_maap_prod_inputs.py --date {day} --prod-snapshot")


def cmd_build(a):
    snap = LocalSnapshot(a.local, a.run_date)
    s3 = S3(dry_run=a.dry_run)
    dest = resolve_dest(a, s3)
    marker = build_one(snap, dest, s3, snapshot_only=a.snapshot_only,
                       skip_verify=a.skip_verify)
    print_next_steps(marker, a.run_date)
    return 0


def cmd_all(a):
    cmd_pull(a)
    if not a.dry_run:
        problems = verify(LocalSnapshot(a.local, a.run_date), pool=not a.snapshot_only)
        if problems:
            for p in problems[:20]:
                print("  " + p)
            raise SystemExit(f"{len(problems)} problem(s); not uploading")
    a.skip_verify = True
    return cmd_build(a)


# --- publish: run on the capture host itself ------------------------------

def local_run_dates(root: pathlib.Path, since: Optional[int],
                    today: Optional[datetime.date] = None) -> List[datetime.date]:
    """Snapshot run dates under root, oldest first; only the last `since`
    days of them when since is set."""
    today = today or datetime.date.today()
    out = []
    if root.is_dir():
        for p in root.iterdir():
            if p.is_dir() and p.name.isdigit() and len(p.name) == 8:
                try:
                    d = datetime.datetime.strptime(p.name, "%Y%m%d").date()
                except ValueError:
                    continue
                if since is None or (today - d).days <= since:
                    out.append(d)
    return sorted(out)


def _lock(root: pathlib.Path):
    """An exclusive lock on <root>/.publish.lock, or None if another publish
    holds it. Cron may start the next one before a slow upload finishes."""
    import fcntl
    fh = open(root / ".publish.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_publish(a):
    root = pathlib.Path(a.snap_root).expanduser()
    if not root.is_dir():
        raise SystemExit(f"--snap-root {root} is not a directory")
    lock = None if a.dry_run else _lock(root)
    if lock is None and not a.dry_run:
        print(f"{now()} another publish holds {root}/.publish.lock; exiting")
        return 0
    s3 = S3(dry_run=a.dry_run)
    dest = resolve_dest(a, s3)
    dates = [a.run_date] if a.run_date else local_run_dates(root, a.since)
    print(f"{now()} publish {len(dates)} snapshot(s) under {root} -> {dest}"
          + (" (snapshot only)" if a.snapshot_only else ""))
    failed = 0
    for d in dates:
        snap = LocalSnapshot(root, d)
        label = stamp(d)
        if not (snap.dir / "run.json").is_file():
            print(f"  {label}: no run.json yet; skipped")
            continue
        status = snap.run.get("status")
        if status != "complete" and not a.allow_partial:
            print(f"  {label}: status {status!r}; skipped (--allow-partial to send it)")
            continue
        marker = done_marker(dest, d, a.snapshot_only)
        if not a.force and s3.size(marker) is not None:
            print(f"  {label}: already published ({marker})")
            continue
        print(f"{now()} {label}: publishing")
        try:
            build_one(snap, dest, s3, snapshot_only=a.snapshot_only)
        except (Exception, SystemExit) as exc:             # noqa: BLE001
            # One bad snapshot must not stop the rest; the next run retries it.
            failed += 1
            print(f"  {label}: FAILED: {exc}")
            continue
        print_next_steps(marker, d)
    print(f"{now()} done, {failed} failure(s)")
    return 1 if failed else 0


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--run-date", required=True, type=datetime.date.fromisoformat,
                       help="the day nrtMRVA.py ran (the snapshot's name)")
        p.add_argument("--local", default="~/mur_snapshots",
                       help="local snapshot root (default: %(default)s)")
        p.add_argument("--dry-run", action="store_true")

    def remote(p):
        p.add_argument("--host", default=os.environ.get("MUR_PROD_HOST"),
                       required=not os.environ.get("MUR_PROD_HOST"),
                       help="ssh target of the capture host, e.g. user@host "
                            "(default: $MUR_PROD_HOST)")
        p.add_argument("--snap-root", required=True,
                       help="capture_prod_run.py's --snap-root on the prod host")
        p.add_argument("--ssh-opt", action="append", default=[],
                       help="extra ssh option, repeatable")
        p.add_argument("--allow-partial", action="store_true")

    def dest(p):
        p.add_argument("--dest",
                       help="S3 prefix for cases and the shared pool (default: "
                            "<team bucket>/regression, the team bucket found "
                            "from the MAAP token)")
        p.add_argument("--config", default=str(REPO / "config.maap.json"),
                       help="pipeline config, read for maap.team_bucket "
                            "(default: %(default)s; optional)")
        p.add_argument("--snapshot-only", action="store_true",
                       help="upload the snapshot alone: no L2P pool, no "
                            "seeded roots, no case.json")

    def build_opts(p):
        p.add_argument("--skip-verify", action="store_true")

    for name, fn, extra in (("pull", cmd_pull, [remote]), ("verify", cmd_verify, []),
                            ("build", cmd_build, [dest, build_opts]),
                            ("all", cmd_all, [remote, dest, build_opts])):
        p = sub.add_parser(name)
        common(p)
        for e in extra:
            e(p)
        p.set_defaults(func=fn)

    p = sub.add_parser("publish", help="on the capture host: send every "
                       "complete snapshot not yet in S3")
    p.add_argument("--snap-root", required=True,
                   help="capture_prod_run.py's --snap-root, on this host")
    p.add_argument("--run-date", type=datetime.date.fromisoformat,
                   help="only this run (default: every one in the last --since days)")
    p.add_argument("--since", type=int, default=7,
                   help="days back to look for snapshots (default: %(default)s)")
    p.add_argument("--force", action="store_true",
                   help="send again even if S3 already has it")
    p.add_argument("--allow-partial", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    dest(p)
    p.set_defaults(func=cmd_publish)
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())

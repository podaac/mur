# MUR Input Collection Utilities

Scripts for collecting MRVA input files for a given analysis day into a zip archive, useful for comparing production vs containerized pipeline inputs.

## Scripts

### bundle_prod_static.sh

Bundles the **semi-static** reference files (grid masks, OSI-SAF transform
matrices, seasonal climatology, polar-cap edge) from the production tree
into a single gzip'd tar archive. The resulting `.tar.gz` untars into a
top-level `static-resources/` directory that matches the layout in
[static input data](https://podaac.github.io/mur/static-data.html) and the defaults in
`config.example.json`.

Run on the production host (or anywhere `/home/tmchin`, `/nas2` etc. are
mounted):

```bash
# Default output path: ./static-resources_YYYYMMDD.tar.gz
./bundle_prod_static.sh

# Explicit output path
./bundle_prod_static.sh /tmp/static-resources.tar.gz

# Override source roots if your install differs from the defaults
GRIDS_DIR=/alt/grids ICE_DIR=/alt/ice \
SEASONAL_DIR=/alt/seasonal POLARCAP_FILE=/alt/CylinderP01_edge.bip \
    ./bundle_prod_static.sh
```

To install on the pipeline host (defaults assume the pipeline config's
`./testing/static-resources` path):

```bash
tar -xzf static-resources_YYYYMMDD.tar.gz -C mur/testing/
```

### measure_static_sizes.py

Reports exact on-disk sizes of every static/semi-static reference file the
containerized pipeline touches, split into what's irreducible (no generator
exists), what's regeneratable at build time from much smaller inputs (the
`saf2north.mat`/`saf2south.mat` pairs and `CylinderP01_edge.bip` — see
`landice/data_creation/`), and what's optional/unconfirmed (dead code paths,
undocumented file families). Run this **before** deciding how to bundle
static data for distribution — it's the answer to "how big is this, and can
any of it be generated from smaller source files."

Two ways to point it at your data:

- **`--root` / `STATIC_RESOURCES_ROOT`** — a single static-resources root
  laid out per [static input data](https://podaac.github.io/mur/static-data.html)
  (`root/{grids,mat,seasonal,landice}/...`). This is what `config.json`'s
  `landice.static_resources_dir` / `mrva.static_resources_dir` points at —
  use it on the **engineering/container test host**, where static data
  lives under one root (e.g. `/path/to/mur/testing/static-resources`)
  rather than scattered across separate NAS paths.
- **Individual source-root env vars** — same variables as
  `bundle_prod_static.sh` (`GRIDS_DIR`, `ICE_DIR`, `SEASONAL_DIR`,
  `POLARCAP_FILE`), plus `L4_DIR` and `SEASONAL25_DIR` for the two
  optional/unconfirmed file families. Use these on the **production/ops
  host**, where files are scattered across `/home/tmchin/grids`,
  `/home/tmchin/ice`, etc. with no single common root. Any of these set
  explicitly always override whatever `--root` derives, so the two can be
  mixed (a root plus one override).

If you don't know the static-resources root on your engineering host, find
it with `find /data3 /data1 -maxdepth 4 \( -iname static-resources -o -iname maskGLOBp01deg.gds \) 2>/dev/null`.

```bash
# Engineering host: point at the single static-resources root
python utils/measure_static_sizes.py --root /path/to/mur/testing/static-resources --json static_sizes.json

# Production/ops host: no root, defaults to the scattered production paths
python utils/measure_static_sizes.py --json static_sizes.json

# Dry run against the local test fixtures (no prod/engineering mounts needed):
python utils/measure_static_sizes.py --root landice/tests/in
```

### collect_prod_inputs.py

Collects input files from the **production** system. Paths and sensor parameters are derived from `mur-internal/cyc4/nrtMRVA.py` and `mrva4com.m`.

Run this on the production server where `/nas2/`, `/nas4/`, etc. are mounted.

```bash
# List all files needed for an analysis day (no zip created)
python collect_prod_inputs.py --date 2026-03-29 --list-only

# Create a zip using DOY instead of date
python collect_prod_inputs.py --doy 88 --year 2026

# Specify output path
python collect_prod_inputs.py --date 2026-03-29 -o /tmp/prod_088.zip

# Bundle today's REA inputs (analysis day = run_date - 4)
python collect_prod_inputs.py --rea --run-date 2026-06-01

# Bundle today's NRT inputs (analysis day = run_date - 1)
python collect_prod_inputs.py --run-date 2026-06-01
```

### collect_container_inputs.py

Collects input files from the **containerized** pipeline. Reads paths and sensor parameters from the pipeline's JSON config file.

Run this on the container test server where the pipeline output directories exist.

```bash
# List files (resolve config paths relative to base-dir)
python collect_container_inputs.py -c config.json --date 2026-03-29 \
    --base-dir /path/to/data --list-only

# Create a zip
python collect_container_inputs.py -c config.json --doy 88 --year 2026 \
    --base-dir /path/to/data

# Specify output path
python collect_container_inputs.py -c config.json --date 2026-03-29 \
    --base-dir /path/to/data -o /tmp/container_088.zip

# REA bundle keyed off a run date
python collect_container_inputs.py -c config.json --rea --run-date 2026-06-01 \
    --base-dir /path/to/data
```

### REA vs NRT mode

Both scripts accept a run-mode flag (`--mode {nrt,rea}`, or the `--rea` shorthand)
and an optional `--run-date YYYY-MM-DD` alternative to `--date`/`--doy`. The mode
does **not** change which file paths are read — REA and NRT pull from the same
production trees (`/nas2/bic`, `/nas2/iquam`, `/nas/ftp/.../landice`,
`/nas4/cyc4out`) with the same sensor list and day-range windows.

What `--mode` actually controls:

- **Latency** when `--run-date` is given. Analysis date is derived as
  `run_date - latency_days(mode)`; latencies match
  `mur-internal/cyc4/nrtMRVA.py:38-40` (`NRT_LATENCY_DAYS=1`,
  `REA_LATENCY_DAYS=4`). With `--date`/`--doy`, the mode does not affect the
  analysis day.
- **Labeling.** The default output zip is named
  `prod_{mode}_inputs_{YEAR}_{DOY}.zip` /
  `container_{mode}_inputs_{YEAR}_{DOY}.zip`, the banner prints `Run mode: NRT`
  or `Run mode: REA`, and a top-level `manifest.json` is written into every zip
  recording `mode`, `analysis_date`, `analysis_doy`, `latency_days`, `run_date`
  (if used), and `source` (`prod` or `container`).

## What Gets Collected

For a given analysis day, both scripts collect:

| Data Type | DOY Range | Source |
|-----------|-----------|--------|
| Land/Ice (p011 + p01) | Analysis DOY only | OSI-SAF derived masks |
| iQUAM (buoy) | DOY +/- 3 | NOAA iQUAM |
| BIC (per sensor) | DOY +/- 2 | L2P satellite data |
| MRVA coefficients | Previous day | Prior MRVA run output (.c00-.c11, .u06-.u08) |

The container script can optionally collect **raw L2P .nc granule files** with `--include-l2p` (off by default as this can be thousands of files).

## Zip Structure

Both scripts use a common internal zip layout for easy comparison:

```
bic/AMSR2R/2026/Global_AMSR2R_2026_088.bic.gz
bic/MODISA/2026/Global_MODISA_2026_088.bic.gz
iquam/2026/Global_IQUAM0_2026_088.bii
landice-p011/2026/landice_2026_088.gds.gz
landice-p01/2026/landiceP01_2026_088.gds.gz
csp/2026/2026032809_MRVA4_Global.c06
l2p/AMSR2R/2026/088/*.nc          (container --include-l2p only)
```

## Finding analysis days where prod/container input granules match

Late-arriving L2P granules cause prod and container to ingest different
inputs on the same analysis day, which makes apples-to-apples output
comparisons impossible. To sweep many days cheaply and find ones where
the two pipelines agreed:

### scan_prod_l2plists.py / scan_container_l2plists.py

These produce a compact JSON ledger of the granule basenames recorded in
each `L2Plist_*.txt` file across a DOY range. No data is copied — only
the small text files are read.

```bash
# On the prod host
python utils/scan_prod_l2plists.py --start-doy 100 --end-doy 160 --year 2026 \
    -o prod_l2plist_scan_2026.json

# On the container host
python utils/scan_container_l2plists.py -c containerized-mur/config.container.json \
    --base-dir /path/to/data --start-doy 100 --end-doy 160 --year 2026 \
    -o container_l2plist_scan_2026.json
```

### find_matching_days.py

Ranks candidate analysis days by total granule mismatch (only-prod +
only-cont) across all sensors and the +/-dayrange window:

```bash
python utils/find_matching_days.py \
    --prod prod_l2plist_scan_2026.json \
    --container container_l2plist_scan_2026.json \
    --top 20 --json ranking.json
```

A day with `mismatch=0` means both pipelines saw the same L2P granule set
for every sensor across DOY +/-2 — that's a good candidate for a clean
output comparison. By default sensors that are missing on one side are
excluded from the comparison; pass `--include-missing` to penalise them
instead.

## Comparing a MAAP day's inputs against production (`compare_maap_prod_inputs.py`)

Fetches the input logs both pipelines already write, from MAAP's DPS job
outputs and (over one `ssh … bash -s`) from the prod host, and diffs them
stage by stage: MRVA's ingest log (`<YYYYMMDD>09_MRVA4_Global_inputs.txt`,
points per sensor/day), the MRVA job's parameters (notably `prior_csp_file`),
the per-BIC `L2Plist_*.txt` granule lists, landice `icefiles_*.txt`, and
iQUAM `.bii` sizes. Logs only, so no data is downloaded. Runs anywhere with
`maap-py` and a MAAP token (`MAAP_PGT` or `~/.maap-token`).

```bash
python utils/compare_maap_prod_inputs.py --date 2026-10-20 --host <user>@<prod host>
python utils/compare_maap_prod_inputs.py --date 2026-10-20 --skip-remote   # MAAP side only
# A mirror with a different layout: override the remote roots
python utils/compare_maap_prod_inputs.py --date 2026-10-20 --host <user>@<prod host> \
    --bic-root /mirror/bic --csp-root /mirror/cyc4out --iquam-root /mirror/iquam
```

Raw files from both sides, `report.json` and a self-contained `report.html`
land in `./maap_vs_prod_<YYYY>_<DDD>/`.

The report also lists where the day's L4 granules are: the data root and the
team bucket (`maap.team_bucket`), with sizes. A team copy that is missing or a
different size gets flagged, because a teammate comparing against "MAAP" would
be looking at a different file. `share_l4.py --copy` fixes it. `--data-root`
overrides `maap.workspace_root`, for example after moving the data root to the
team bucket.

## L2P download orphan capture (`l2p_capture.py`)

Proves, in real time, how many L2P granules the **hourly incremental** download
misses and the **daily deep-sync** later recovers. Because the deep-sync writes
only files that are *missing* on disk, the files it writes each day are exactly
the orphans the incremental runs failed to fetch (see `L2P_orphan_report.html`
for the mechanism).

It works by recording, after each download run, every `.nc` file whose mtime is
newer than a run-start marker — i.e. exactly what that run just wrote — into an
append-only daily JSONL ledger. The two cron wrappers already call it:

- `run_l2p_download_cron.sh` → `record --run-type incremental` (per sensor)
- `run_l2p_deepsync_cron.sh` → `record --run-type deepsync --sensor ALL`, then
  emits a rolling `report`

Manual use:

```bash
# After a run, capture what was written (marker = file touched at run start)
python utils/l2p_capture.py record --config config.prod.json --sensor MODIST \
    --run-type incremental --marker /tmp/.runstart \
    --ledger-dir "$MUR_LOG_DIR/l2p_ledger" --log-watermarks

# --sensor ALL reads l2p.active_sensors from the config (used by deep-sync)
python utils/l2p_capture.py record --config config.prod.json --sensor ALL \
    --run-type deepsync --marker /tmp/.runstart \
    --ledger-dir "$MUR_LOG_DIR/l2p_ledger"

# Summarise the trailing window: incremental vs deep-sync (orphan) counts,
# orphan rate, and the recovered granules grouped by observation day
python utils/l2p_capture.py report --ledger-dir "$MUR_LOG_DIR/l2p_ledger" \
    --days 9 --json /tmp/orphans.json
```

A granule whose **first** capture in the window is a deep-sync run is a proven
orphan. The ledger lives under `${MUR_LEDGER_DIR:-$MUR_LOG_DIR/l2p_ledger}` as
`downloads_YYYYMMDD.jsonl`; the deep-sync also writes
`l2p_orphan_summary_YYYYMMDD.{log,json}` to `$MUR_LOG_DIR`.

### Cron schedule

```cron
# Hourly incremental download (mirrors prod mur_cron timing), now ledger-logged
0  * * * * /bin/bash ~/containerized-mur/run_l2p_download_cron.sh AMSR2R_FINAL
10 * * * * /bin/bash ~/containerized-mur/run_l2p_download_cron.sh AMSR2R_RT
20 * * * * /bin/bash ~/containerized-mur/run_l2p_download_cron.sh AVMTBG
30 * * * * /bin/bash ~/containerized-mur/run_l2p_download_cron.sh MODISA
40 * * * * /bin/bash ~/containerized-mur/run_l2p_download_cron.sh MODIST

# Daily deep-sync (catch-up) BEFORE MRVA — records orphans + writes the summary
0  4 * * * /bin/bash ~/containerized-mur/run_l2p_deepsync_cron.sh 9
```

The deep-sync wrapper emits the orphan report itself, so no separate report cron
is needed. To watch the running miss-rate:

```bash
cat "$MUR_LOG_DIR"/l2p_orphan_summary_$(date +%Y%m%d).log
```

### l4_delta_anim.py

Difference images between MUR L4 granules. By default it makes a 14-frame GIF
of how each day's 25 km SST changed from the day before, read from the
promoted granules under `<workspace_root>/mur/l4/`. The lag, resolution,
field, NRT/REA choice and colour scale are all options; `--pair A B` instead
differences any two granules (e.g. MAAP against ops) as one PNG.

```bash
python utils/l4_delta_anim.py                                  # 25 km, lag 1, last 14 days
python utils/l4_delta_anim.py --lag 3 --fps 1
python utils/l4_delta_anim.py --lag 0 --mode rea --base-mode nrt   # what reanalysis changed
python utils/l4_delta_anim.py --resolution 1km --stride 10     # 1 km, every 10th cell
python utils/l4_delta_anim.py --pair maap.nc ops.nc --labels MAAP ops --vmax 0.5
```

Inside a MAAP workspace, `--root /projects/my-private-bucket` reads the
granules through the bucket mount instead of downloading them, which matters
for 1 km (~750 MB each).

### share_l4.py

Copies promoted L4 netCDFs from the data root to the team bucket, so
teammates (who cannot read your personal workspace) can download them.
`run_mur_maap.py` does this for each granule as it is made; this catches up
the ones made earlier or whose copy failed. Reports by default, `--copy` to
act. The destination is whatever `maap.team_bucket` resolves to (see
`config.maap.example.json`), so no bucket name is needed on the command line.

```bash
python utils/share_l4.py --config config.maap.json            # what would be copied
python utils/share_l4.py --config config.maap.json --copy
python utils/share_l4.py --config config.maap.json --copy --only '*/25km/2026/*'
```

### migrate_workspace_root.py

Copies the pipeline's whole `mur/` tree from one data root to another, for
moving `maap.workspace_root` from a personal workspace to a team bucket.
Server-side copies, resumable, nothing deleted; hrefs inside manifests and
sidecar STAC items are repointed on the way. `dps_output/` is not touched.
The destination defaults to the team bucket found by name (`--match`,
default `mur`).

```bash
python utils/migrate_workspace_root.py            # report, copy nothing
python utils/migrate_workspace_root.py --copy
python utils/migrate_workspace_root.py --verify
```

## Regression replay of a prod run (capture → stage → replay → compare)

A frozen regression case is one prod `nrtMRVA.py` run, replayed on MAAP with
exactly the inputs prod used. It covers the REA day T-4 and the NRT days
T-3..T-1. That is one prod run, because a single daily run analyses T-9..T-1.
The replay runs through the registered MAAP containers. See the
`mur_maap/frozen.py` docstring for what the two variants do.

### 1. `capture_prod_run.py` (on the prod host, or one that mounts its disks)

Copy `capture_prod_run.py` and `prod_paths.py` into the same directory on the
prod host. The script is stdlib only and runs on python3.12. Start it from
cron five minutes before `nrtMRVA.py`, in the same host's crontab so both use
the same clock.

Start with `check`. It is read-only and prints one line per root, per input
kind for each day, and for whether the granules named in the L2Plists can be
opened. It exits 1 if a capture would come out incomplete. Run it on the host
you plan to capture from. If that host mounts the ops disks under different
paths than the prod host does, add `--map PROD=LOCAL` (repeatable) to this
command and to the later ones.

```bash
python3.12 capture_prod_run.py check --snap-root /path/to/mur_snapshots
python3.12 capture_prod_run.py check --map /nas2=/mnt/nas2 --run-date 2026-11-19
```

If `watch` cannot see the `nrtMRVA.py` process, which is the case on any host
other than the one running prod, it waits until every wanted day has started.
It treats the run as over once the logs have then been quiet for `--idle`
minutes (default 15).

```bash
# crontab (nrtMRVA.py runs at 05 07)
00 07 * * *  nice -n 19 /usr/bin/python3.12 ~/mur/utils/capture_prod_run.py watch \
    --snap-root /path/to/mur_snapshots --keep 14 >> ~/logs/capture_prod_run.log 2>&1

# Rehearse once without copying anything
python3.12 capture_prod_run.py watch --snap-root /path/to/mur_snapshots --dry-run --no-l2p

# A past run, as it is on disk now (marked exact: false)
python3.12 capture_prod_run.py once --run-date 2026-10-24 --snap-root /path/to/mur_snapshots
```

- **Run date:** taken from the `Today = Year Y Day D` header that the run writes
  to `nrtMRVA.log`, not from the clock.
- **Inputs:** each day's inputs are copied when its `MRVA_<Y>_<DDD>.log`
  appears.
- **Outputs:** the L4, coefficients, write-once caches and logs are copied
  once each day's csp2nc log goes quiet.
- **L2P granules:** copied from the server's own download tree into
  `l2p_pool/<SENSOR>/<name>/<md5>`. A granule already in the pool is not
  copied again. If a name turns up again with different content, the new copy
  is kept beside the old one and counted in `run.json`.
- **Safety:** it never writes under an ops path, and on any error it logs and
  exits 0.

### 2. `stage_prod_snapshot.py`: snapshot to the team bucket

**On the capture host (recommended).** If the host that holds the snapshots
also has a MAAP token, for example the host that runs `cron_mur_maap.sh` with
`~/.maap-token`, it can upload directly. No laptop is needed in between.

```bash
# crontab: hourly through the afternoon; anything already sent is skipped
30 13-18 * * *  MUR_SNAP_ROOT=/path/to/mur_snapshots ~/mur/utils/cron_publish_snapshots.sh

# by hand
python utils/stage_prod_snapshot.py publish --snap-root /path/to/mur_snapshots
python utils/stage_prod_snapshot.py publish --snap-root /path/to/mur_snapshots --dry-run
```

`publish` handles every snapshot from the last `--since` days (7 by default)
whose `run.json` says `complete` and that is not in S3 yet. It checks every
md5, then uploads. A lock file in the snapshot root makes an overlapping run
exit. A snapshot that fails is reported and retried on the next run, and the
rest still go.

**From a third machine.** This one needs ssh to the capture host and MAAP
credentials:

```bash
python utils/stage_prod_snapshot.py all --run-date 2026-10-24 \
    --host <user>@<capture host> --snap-root /path/to/mur_snapshots   # or set MUR_PROD_HOST
```

**Where it goes.** Both forms upload to `<team bucket>/regression/`. The team
bucket is looked up among the S3 paths the MAAP token is authorized for, the
same way `run_mur_maap.py` finds it (`maap.team_bucket` in `--config`).
Neither the scripts nor the crontab name a bucket. `--dest s3://...`
overrides the lookup.

- `regression/<YYYYMMDD>/snapshot/`: the snapshot. `run.json` is written last,
  so its presence means the upload is complete.
- `regression/l2p_pool/<SENSOR>/<md5>/<name>`: L2P granules, shared across
  cases.
- `regression/<YYYYMMDD>/{isolated,chained}/`: the data roots, seeded by
  server-side copy.
- `regression/<YYYYMMDD>/case.json`: the frozen case.

`--snapshot-only` sends the snapshot and nothing else. That leaves out the
L2P granules, which are most of the volume, and the case, so a replay is not
possible. It is enough for a spot check:

### Spot checks in a MAAP workspace (`compare_maap_prod_inputs.py --prod-snapshot`)

```bash
python utils/compare_maap_prod_inputs.py --date 2026-10-20 --prod-snapshot
python utils/compare_maap_prod_inputs.py --date 2026-10-20 --prod-snapshot --mode nrt
```

This is the same comparison as `--host`, but prod's side is read from the
uploaded snapshot, so it needs no ssh. Each snapshot's `files.json` records
the original prod path of every file it captured. A day appears in several
runs' snapshots: NRT in the runs of T-1 to T-3, and REA in the run of T-4.
With `--mode auto` the latest run is used, which is what prod's disk held
afterwards. `--prod-run-date` picks a specific run.

With a snapshot it also compares the L4 itself. It downloads MAAP's promoted
granule for the same day and mode, from the data root or the team bucket,
along with prod's own granule from the snapshot, and reports per field the
mean, RMS, p99 and maximum of MAAP minus prod. These are the same statistics,
with the same "expected" labels for known prod quirks, as
`regress_mur_maap.py compare`. The 1 km pair is about 1.5 GB, so the
downloads are kept under `<out>/cache/` for re-runs. `--stride` (default 4)
thins the 1 km grid, and `--no-l4-fields` skips the L4 comparison.

### 3. `regress_mur_maap.py` (MAAP workspace)

```bash
python utils/regress_mur_maap.py run --config config.maap.json \
    --case s3://<team bucket>/regression/20261024/case.json --variant both
python utils/regress_mur_maap.py compare \
    --case s3://<team bucket>/regression/20261024/case.json
```

`run` starts `run_mur_maap.py --date <run date> -p=-4:-1 --frozen-case ...`
once for each variant. The replay never queries CMR and never runs landice or
iquam, which fetch live OSI-SAF and NOAA data. It does not copy to the team
`mur/l4/`, publish STAC items or submit cog jobs. Every job is tagged
`MUR-REGRESS-<YYYYMMDD>-<variant>`.

`compare` writes `report.json` and `report.html`, covering:
- the inputs log;
- the coefficient files;
- difference statistics for the L4 fields;
- for chained, each rebuilt BIC and its L2Plist against prod's.

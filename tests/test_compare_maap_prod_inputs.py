"""Comparing a day's inputs between MAAP and production.

Everything here is the parsing and selection the comparison rests on: if a
DPS key, a makebiq log line or the ssh dump is misread, the report says the
two pipelines disagree when they do not, or worse, agree when they do not.
"""
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "utils"))

import compare_maap_prod_inputs as cmp  # noqa: E402


def test_dps_key_with_workspace_prefix():
    f = cmp.parse_dps_key(
        "someuser/dps_output/mur-mrva_1756/2.0.12/2026/10/08/18/10/20/964098/"
        "csp/2026/2026100709_MRVA4_Global_inputs.txt")
    assert f.algo == "mur-mrva_1756"
    assert f.job.endswith("/2026/10/08/18/10/20/964098")
    assert f.rel == "csp/2026/2026100709_MRVA4_Global_inputs.txt"
    assert f.name == "2026100709_MRVA4_Global_inputs.txt"
    assert f.ts == (2026, 10, 8, 18, 10, 20, 964098)
    assert f.when == "2026-10-08 18:10:20Z"


def test_dps_key_with_a_tag_level_and_at_bucket_root():
    f = cmp.parse_dps_key(
        "dps_output/mur-l2p_1756/2.0.19/MUR-L2P/2026/10/21/03/00/01/7/"
        "L2Plist_Global_MODISA_2026_293.txt")
    assert f.algo == "mur-l2p_1756"
    assert f.rel == "L2Plist_Global_MODISA_2026_293.txt"
    assert f.ts[:3] == (2026, 10, 21)


def test_non_dps_key_is_ignored():
    assert cmp.parse_dps_key("someuser/mur/bic/AMSR2R/2026/293.bic.gz") is None


def test_run_times_order_numerically_not_lexically():
    early = cmp.parse_dps_key("dps_output/a/v/2026/10/08/18/10/20/99/x")
    late = cmp.parse_dps_key("dps_output/a/v/2026/10/08/18/10/20/100/x")
    assert early.ts < late.ts


def test_inputs_txt():
    rt, rows = cmp.parse_inputs_txt(
        "RealTime 0 0 0 (realtime if this line exists)\n"
        "AMSR2R 2026 291 1234567 points\n"
        "MODIST 2026 293 0 points (no file)\n"
        "IQUAM0 2026 290 0 points (invalid nday=0)\n")
    assert rt is True
    assert rows[("AMSR2R", 2026, 291)] == (1234567, "")
    assert rows[("MODIST", 2026, 293)] == (0, "(no file)")
    assert rows[("IQUAM0", 2026, 290)] == (0, "(invalid nday=0)")


def test_inputs_txt_without_realtime_line_is_rea():
    rt, _ = cmp.parse_inputs_txt("AMSR2R 2026 291 5 points\n")
    assert rt is False


def test_file_names_compare_by_basename():
    prod = "/nas2/l2p/x/20261020-A.nc\n/nas2/l2p/x/20261020-B.nc\n\n"
    maap = "/data/input/20261020-B.nc\n/data/input/20261020-C.nc\n"
    d = cmp.diff_names(cmp.file_names(prod), cmp.file_names(maap))
    assert d["common"] == 1
    assert d["only_prod"] == ["20261020-A.nc"]
    assert d["only_maap"] == ["20261020-C.nc"]


def test_remote_dump_round_trip():
    dump = (
        "@@@BEGIN /nas2/bic/A/L2Plist.txt\n"
        "/x/g1.nc\n/x/g2.nc\n\n"
        "@@@END /nas2/bic/A/L2Plist.txt\n"
        "@@@MISSING /nas2/bic/B/L2Plist.txt\n"
        "@@@SIZE /nas2/iquam/2026/Global_IQUAM0_2026_293.bii 40960\n"
        "@@@MISSING /nas2/iquam/2026/Global_IQUAM0_2026_294.bii\n")
    text, size = cmp.parse_remote_dump(dump)
    assert cmp.file_names(text["/nas2/bic/A/L2Plist.txt"]) == ["g1.nc", "g2.nc"]
    assert text["/nas2/bic/B/L2Plist.txt"] is None
    assert size["/nas2/iquam/2026/Global_IQUAM0_2026_293.bii"] == 40960
    assert size["/nas2/iquam/2026/Global_IQUAM0_2026_294.bii"] is None


def test_remote_script_quotes_paths():
    script = cmp.remote_script(["/a b/c.txt"], ["/d.bii"])
    assert "emit '/a b/c.txt'" in script
    assert "size /d.bii" in script


def test_find_params_digs_through_job_json():
    job = {"job": {"params": {"inputs": {"prior_csp_file": "s3://b/k.c06",
                                         "mode": "nrt",
                                         "unrelated": 1}}}}
    assert cmp.find_params(job) == {"prior_csp_file": "s3://b/k.c06", "mode": "nrt"}


def _f(ts):
    return cmp.parse_dps_key(f"dps_output/mur-mrva_1/v/{ts}/0/x")


def test_choose_mrva_matches_prods_kind_by_default():
    nrt = (_f("2026/10/21/01/00/00"), True)
    rea = (_f("2026/10/24/01/00/00"), False)
    nrt_again = (_f("2026/10/22/01/00/00"), True)
    cands = [nrt, rea, nrt_again]
    assert cmp.choose_mrva(cands, "auto", prod_realtime=True) is nrt_again
    assert cmp.choose_mrva(cands, "auto", prod_realtime=False) is rea
    assert cmp.choose_mrva(cands, "auto", prod_realtime=None) is rea   # latest
    assert cmp.choose_mrva(cands, "nrt", prod_realtime=False) is nrt_again


def test_choose_mrva_falls_back_when_no_run_of_that_kind():
    only_nrt = [(_f("2026/10/21/01/00/00"), True)]
    assert cmp.choose_mrva(only_nrt, "rea", prod_realtime=None) is only_nrt[0]
    assert cmp.choose_mrva([], "auto", prod_realtime=True) is None


def _sample_report(prior_csp="s3://b/2026101909_MRVA4_Global.c06"):
    return {
        "date": "2026-10-20", "year": 2026, "doy": 293, "host": "prod-host",
        "generated": "2026-10-28 12:00 UTC",
        "differences": {"mrva_ingest": 1, "l2p": 1, "landice": 0, "iquam": 0},
        "mrva_ingest": {
            "prod_file": "/nas4/cyc4out/2026/2026102009_MRVA4_Global_inputs.txt",
            "prod_realtime": False, "maap_realtime": True,
            "maap_job": "u/dps_output/mur-mrva_1/v/2026/10/21/01/00/00/1",
            "maap_when": "2026-10-21 01:00:00Z",
            "candidates": [{"when": "2026-10-21 01:00:00Z", "realtime": True,
                            "job": "u/dps_output/mur-mrva_1/v/2026/10/21/01/00/00/1"}],
            "rows": [
                {"sensor": "AMSR2R", "year": 2026, "doy": 293, "prod": 1000,
                 "prod_note": "", "maap": 990, "maap_note": "", "match": False},
                {"sensor": "MODIST", "year": 2026, "doy": 294, "prod": 0,
                 "prod_note": "(no file)", "maap": 0, "maap_note": "(no file)",
                 "match": True},
            ]},
        "mrva_params": {"mode": "nrt", "prior_csp_file": prior_csp},
        "l2p": [{"sensor": "MODISA", "year": 2026, "doy": 293,
                 "prod_missing": False, "maap_versions": ["2026-10-21 00:00:00Z"],
                 "prod": 3, "maap": 2, "common": 2,
                 "only_prod": ["<late>.nc"], "only_maap": [], "note": "1"}],
        "landice": {"prod": 2, "maap": 2, "common": 2, "only_prod": [],
                    "only_maap": [], "prod_file": "/p/icefiles.txt",
                    "maap_key": "u/mur/landice/icefiles.txt"},
        "iquam": [{"year": 2026, "doy": 293, "prod": 10, "maap": 10, "match": True}],
    }


def test_html_report_shows_each_stage_and_escapes_names():
    page = cmp.render_html(_sample_report())
    assert page.startswith("<!doctype html>")
    for heading in ("MRVA ingest", "MRVA job parameters", "L2P granules per BIC",
                    "Land/ice", "iQUAM"):
        assert heading in page
    assert "-10" in page and "-1.00%" in page          # AMSR2R 1000 -> 990
    assert "&lt;late&gt;.nc" in page and "<late>" not in page
    assert "no run of the same kind" in page            # prod REA vs MAAP NRT
    assert "bootstrapped" not in page


def test_html_report_warns_when_mrva_bootstrapped():
    page = cmp.render_html(_sample_report(prior_csp=None))
    assert "bootstrapped" in page


def test_find_params_reads_dps_hyphenated_names_and_keeps_empty_values():
    # The shape of a real mur-mrva outputs_result-*.context.json (2026/293).
    ctx = {"job_specification": {"params": [{"name": "prior-csp-file"}]},
           "inputs": {"mode": "nrt", "prior-csp-file": "", "doy": "293"}}
    assert cmp.find_params(ctx) == {"mode": "nrt", "prior_csp_file": ""}


def test_html_report_shows_l4_copies_and_flags_a_missing_team_copy():
    report = _sample_report()
    report["l4"] = {"data_root": "s3://ws/u", "team_root": "s3://team",
                    "granules": [{"mode": "nrt", "resolution": "25km", "key": "k",
                                  "data_root": 100, "team": None, "match": False}]}
    page = cmp.render_html(report)
    assert "L4 granules" in page and "s3://team" in page and "share_l4.py" in page
    assert "L4 granules" not in cmp.render_html(_sample_report())


# --- prod's side from an uploaded snapshot ----------------------------------

import datetime  # noqa: E402

import pytest  # noqa: E402


def _runs():
    d = datetime.date
    return {
        d(2026, 10, 21): {"days": {"2026_293": {"mode": "nrt"}}},
        d(2026, 10, 23): {"days": {"2026_293": {"mode": "nrt"}}},
        d(2026, 10, 24): {"days": {"2026_293": {"mode": "rea"}}},
        d(2026, 10, 25): {"days": {"2026_294": {"mode": "rea"}}},
    }


def test_snapshot_run_follows_the_mode():
    d = datetime.date
    assert cmp.choose_snapshot_run(_runs(), "2026_293", "auto") == d(2026, 10, 24)
    assert cmp.choose_snapshot_run(_runs(), "2026_293", "rea") == d(2026, 10, 24)
    assert cmp.choose_snapshot_run(_runs(), "2026_293", "nrt") == d(2026, 10, 23)
    assert cmp.choose_snapshot_run(_runs(), "2026_300", "auto") is None


def test_snapshot_index_prefers_the_days_own_copy():
    files = {"files": [
        {"src": "/p/bic/A.bic", "rel": "days/2026_292/bic/A.bic", "size": 1},
        {"src": "/p/bic/A.bic", "rel": "days/2026_293/bic/A.bic", "size": 2},
        {"src": "/p/bic/A.bic", "rel": "days/2026_294/bic/A.bic", "size": 3},
        {"src": "/p/csp/x_inputs.txt", "rel": "outputs/2026_293/csp/x_inputs.txt",
         "size": 9},
    ]}
    idx = cmp.snapshot_index(files, "2026_293", "s3://b/regression/20261024/snapshot")
    assert idx["/p/bic/A.bic"] == (
        "s3://b/regression/20261024/snapshot/days/2026_293/bic/A.bic", 2)
    assert idx["/p/csp/x_inputs.txt"][1] == 9


class _SnapMaap:
    def __init__(self, objects):
        self.objects = objects

    def text(self, key):
        return self.objects.get(key)


def test_fetch_snapshot_reads_prod_paths_from_the_snapshot():
    import json
    root = "s3://b/regression"
    snap = f"{root}/20261024/snapshot"
    objects = {
        f"{snap}/run.json": json.dumps({"days": {"2026_293": {"mode": "rea"}}}),
        f"{snap}/files.json": json.dumps({"files": [
            {"src": "/p/in.txt", "rel": "outputs/2026_293/csp/in.txt", "size": 5},
            {"src": "/p/a.bii", "rel": "days/2026_293/iquam/a.bii", "size": 77}]}),
        f"{snap}/outputs/2026_293/csp/in.txt": "MODISA 2026 293 10 points\n",
    }
    text, size, info = cmp.fetch_snapshot(
        _SnapMaap(objects), root, datetime.date(2026, 10, 20), "auto", None,
        ["/p/in.txt", "/p/missing.txt"], ["/p/a.bii"])
    assert info["href"] == snap and info["mode"] == "rea"
    assert text == {"/p/in.txt": "MODISA 2026 293 10 points\n", "/p/missing.txt": None}
    assert size == {"/p/a.bii": 77}


def test_fetch_snapshot_says_what_it_found_when_nothing_matches():
    with pytest.raises(SystemExit, match="no prod snapshot"):
        cmp.fetch_snapshot(_SnapMaap({}), "s3://b/regression",
                           datetime.date(2026, 10, 20), "auto", None, [], [])


def test_snapshot_l4_finds_prods_netcdf_per_resolution():
    href = "s3://b/regression/20261024/snapshot"
    files = {"files": [
        {"rel": "outputs/2026_293/l4/1km/v4/2026/293/a-MUR-GLOB-v02.0-fv04.1.nc"},
        {"rel": "outputs/2026_293/l4/1km/v4/2026/293/a.nc.md5"},
        {"rel": "outputs/2026_293/l4/25km/v4/2026/293/b-MUR25.nc"},
        {"rel": "outputs/2026_294/l4/1km/v4/2026/294/c.nc"},
    ]}
    assert cmp.snapshot_l4(files, "2026_293", href) == {
        "1km": f"{href}/outputs/2026_293/l4/1km/v4/2026/293/a-MUR-GLOB-v02.0-fv04.1.nc",
        "25km": f"{href}/outputs/2026_293/l4/25km/v4/2026/293/b-MUR25.nc"}


def test_l4_fields_say_why_when_maap_has_no_granule(tmp_path):
    class M:
        data_root, team_root = "s3://d", None

        def size(self, uri):
            return None

        def download(self, uri, dest):
            return None
    info = {"mode": "rea", "run_date": datetime.date(2026, 10, 24),
            "l4": {"1km": "s3://b/x.nc"}}
    out = cmp.compare_l4_fields(M(), info, datetime.date(2026, 10, 20), tmp_path, 4)
    assert [r["result"]["ok"] for r in out["resolutions"]] == [None, None]
    assert "missing" in out["resolutions"][0]["result"]["why"]
    html = cmp.render_html({"date": "2026-10-20", "year": 2026, "doy": 293,
                            "l4_fields": out, "differences": {"l4_fields": 0}})
    assert "L4 fields, MAAP minus prod (REA)" in html


def _l4(path, offset):
    import netCDF4
    import numpy as np
    with netCDF4.Dataset(path, "w") as ds:
        ds.createDimension("time", 1)
        ds.createDimension("lat", 4)
        ds.createDimension("lon", 8)
        v = ds.createVariable("analysed_sst", "f4", ("time", "lat", "lon"))
        v.units = "kelvin"
        v[:] = 290.0 + np.arange(32, dtype="f4").reshape(1, 4, 8) * 0 + offset


def test_l4_fields_diff_real_granules(tmp_path):
    pytest.importorskip("netCDF4")
    prod, maap_nc = tmp_path / "p.nc", tmp_path / "m.nc"
    _l4(prod, 0.0)
    _l4(maap_nc, 0.25)

    class M:
        data_root, team_root = "s3://d", None

        def size(self, uri):
            return 1

        def download(self, uri, dest):
            return prod if uri.startswith("s3://b/") else maap_nc
    info = {"mode": "nrt", "run_date": datetime.date(2026, 10, 21),
            "l4": {"1km": "s3://b/p.nc", "25km": "s3://b/p.nc"}}
    out = cmp.compare_l4_fields(M(), info, datetime.date(2026, 10, 20), tmp_path, 1)
    one = out["resolutions"][0]
    assert one["maap"].startswith("s3://d/") and "nrt" in one["maap"]
    sst = one["result"]["fields"]["analysed_sst"]
    assert one["result"]["ok"] is False and abs(sst["mean"] - 0.25) < 1e-6
    html = cmp.render_html({"date": "2026-10-20", "year": 2026, "doy": 293,
                            "l4_fields": out, "differences": {"l4_fields": 2}})
    assert "analysed_sst" in html and "+0.2500" in html

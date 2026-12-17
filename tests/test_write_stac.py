"""Tests for common/bin/write_stac.py, the in-container STAC emitter.

The point of this file is that the containers cannot validate their own
output. write_stac.py is stdlib-only on purpose -- there is no pip in either
the cog image (debian-slim plus gdal-bin) or the mrva image (a MATLAB Runtime
image), and python3 is present in both only as an awscli dependency. So the
check that it emits real STAC happens here, against the real pystac, before
any image is built.

pystac is optional: these tests skip rather than fail when it is absent, so
the suite still runs on a machine that has not installed it. The structural
tests below do not need it and always run.
"""
import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / "common" / "bin" / "write_stac.py"


def _load():
    spec = importlib.util.spec_from_file_location("write_stac", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


write_stac = _load()


GRANULE = ("netcdf/GLOB/JPL/MUR/v4/2026/279nrt/"
           "20261006090000-JPL-L4_GHRSST-SSTfnd-MUR-GLOB-v02.0-fv04.1.nc")
STEM = "20261006090000-JPL-L4_GHRSST-SSTfnd-MUR-GLOB-v02.0-fv04.1"


def _touch(root: pathlib.Path, rel: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return rel


def _run(tmp_path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--output-dir", str(tmp_path), *args],
        capture_output=True, text=True)


def _granule_item(tmp_path, **kw):
    _touch(tmp_path, GRANULE)
    proc = _run(
        tmp_path,
        "--collection", "mur-sst-l4",
        "--item-id", "mur-l4-20261006-nrt",
        "--datetime", "2026-10-06T09:00:00Z",
        "--property", "mur:mode=nrt",
        "--property", "mur:doy=279",
        "--asset", f"data={GRANULE}",
        *kw.get("extra", []),
    )
    assert proc.returncode == 0, proc.stderr
    return proc


# --- layout -----------------------------------------------------------------

def test_the_catalog_lands_where_maap_looks_for_it(tmp_path):
    """`catalog.json` at the root of the staged-out directory is the trigger.

    MAAP's ingest finds metadata by that exact filename at that exact place;
    one directory deeper and the job stages out successfully and publishes
    nothing.
    """
    _granule_item(tmp_path)
    assert (tmp_path / "catalog.json").is_file()


def test_the_hierarchy_matches_what_normalize_and_save_produces(tmp_path):
    """<cid>/collection.json and <cid>/<iid>/<iid>.json.

    Matched deliberately: the documented examples build the catalog with
    pystac's normalize_and_save, so this is the shape the ingest service
    actually sees in production, and a self-rolled flatter layout would be
    testing a path nobody else exercises.
    """
    _granule_item(tmp_path)
    assert (tmp_path / "mur-sst-l4" / "collection.json").is_file()
    assert (tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
            / "mur-l4-20261006-nrt.json").is_file()


def test_catalog_json_is_written_last(tmp_path):
    """A crash midway must not leave a catalog for MAAP to ingest.

    Absent metadata is a missing layer. Half-written metadata is a published
    lie -- an item in the catalogue pointing at assets that were never
    described.
    """
    _touch(tmp_path, GRANULE)
    item = write_stac.build_item(
        "mur-l4-20261006-nrt", "mur-sst-l4", "2026-10-06T09:00:00Z",
        {"data": GRANULE})
    written = write_stac.write_catalog(
        str(tmp_path), "mur-sst-l4", "t", "d", [item])
    assert written[-1].endswith("catalog.json")


# --- asset hrefs: the thing MAAP resolves -----------------------------------

def test_asset_hrefs_are_relative_to_the_item_file(tmp_path):
    """The ingest service resolves relative hrefs to absolute s3:// URLs.

    This is why no product has to be copied to an invented S3 key: the file
    stays in dps_output and the item becomes its address. An absolute local
    path here would be published verbatim and resolve to nothing.
    """
    _granule_item(tmp_path)
    item = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                       / "mur-l4-20261006-nrt.json").read_text())
    href = item["assets"]["data"]["href"]
    assert not href.startswith("/")
    assert not href.startswith("s3://")
    assert href == f"../../{GRANULE}"


def test_every_asset_href_resolves_to_a_real_file(tmp_path):
    """Walked from the item's own directory, exactly as the ingest does."""
    _granule_item(tmp_path)
    item_dir = tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
    item = json.loads((item_dir / "mur-l4-20261006-nrt.json").read_text())
    for asset in item["assets"].values():
        assert (item_dir / asset["href"]).resolve().is_file()


def test_a_missing_output_file_is_refused(tmp_path):
    """Publishing an item that points at nothing is worse than publishing none.

    The layer appears in the catalogue and fails only when someone tries to
    draw it, which is a bug report from a stranger rather than a failed job.
    """
    proc = _run(tmp_path, "--collection", "c", "--item-id", "i",
                "--datetime", "2026-10-06T09:00:00Z",
                "--asset", "data=nope.nc")
    assert proc.returncode == 2
    assert "no such output file" in proc.stderr


def test_no_assets_is_refused(tmp_path):
    proc = _run(tmp_path, "--collection", "c", "--item-id", "i",
                "--datetime", "2026-10-06T09:00:00Z")
    assert proc.returncode == 2
    assert "refusing to write an empty item" in proc.stderr


# --- the additive collection ------------------------------------------------

def test_a_second_item_does_not_unlink_the_first(tmp_path):
    """Both L4 resolutions can be described into one directory.

    Rewriting collection.json from only the item in hand dropped the earlier
    item's `item` link -- and an item the collection does not link to is one
    the ingest service never walks to, so it is silently not published. Found
    by describing both granules into a single directory.
    """
    a = _touch(tmp_path, "a_sst.tif")
    b = _touch(tmp_path, "b_sst.tif")
    for item_id, asset in (("mur-cog-20261006-1km", a),
                           ("mur-cog-20261006-25km", b)):
        proc = _run(tmp_path, "--collection", "mur-sst-l4-browse",
                    "--item-id", item_id,
                    "--datetime", "2026-10-06T09:00:00Z",
                    "--asset", f"sst={asset}")
        assert proc.returncode == 0, proc.stderr

    coll = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "collection.json").read_text())
    linked = sorted(l["href"] for l in coll["links"] if l["rel"] == "item")
    assert linked == [
        "mur-cog-20261006-1km/mur-cog-20261006-1km.json",
        "mur-cog-20261006-25km/mur-cog-20261006-25km.json",
    ]


def test_re_describing_the_same_item_does_not_duplicate_its_link(tmp_path):
    """Re-running a day is idempotent, which is how MAAP's ingest behaves too:
    the same item id in the same collection overwrites rather than accrues."""
    asset = _touch(tmp_path, "a_sst.tif")
    for _ in range(3):
        _run(tmp_path, "--collection", "mur-sst-l4-browse",
             "--item-id", "mur-cog-20261006-1km",
             "--datetime", "2026-10-06T09:00:00Z",
             "--asset", f"sst={asset}")
    coll = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "collection.json").read_text())
    assert sum(1 for l in coll["links"] if l["rel"] == "item") == 1


def test_an_unreadable_sibling_item_is_skipped_not_fatal(tmp_path):
    asset = _touch(tmp_path, "a_sst.tif")
    bad = tmp_path / "mur-sst-l4-browse" / "junk"
    bad.mkdir(parents=True)
    (bad / "junk.json").write_text("{not json")
    proc = _run(tmp_path, "--collection", "mur-sst-l4-browse",
                "--item-id", "mur-cog-20261006-1km",
                "--datetime", "2026-10-06T09:00:00Z",
                "--asset", f"sst={asset}")
    assert proc.returncode == 0, proc.stderr
    assert "ignoring unreadable item" in proc.stderr


# --- media types, roles and render hints ------------------------------------

def test_a_netcdf_asset_is_typed_as_netcdf(tmp_path):
    _granule_item(tmp_path)
    item = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                       / "mur-l4-20261006-nrt.json").read_text())
    assert item["assets"]["data"]["type"] == "application/x-netcdf"


def test_a_tif_asset_is_typed_as_a_cloud_optimized_geotiff(tmp_path):
    """The profile matters: it is how a client knows it can range-request
    rather than download 400 MB to draw a thumbnail."""
    asset = _touch(tmp_path, f"{STEM}_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261006-1km",
         "--datetime", "2026-10-06T09:00:00Z", "--asset", f"sst={asset}")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261006-1km"
                       / "mur-cog-20261006-1km.json").read_text())
    assert "profile=cloud-optimized" in item["assets"]["sst"]["type"]
    assert "visual" in item["assets"]["sst"]["roles"]


def test_a_cog_asset_carries_an_explicit_rescale(tmp_path):
    """Without one, titiler stretches each request to the range it happens to
    see, so the same field looks different between days and between tiles --
    plausible, and not comparable."""
    asset = _touch(tmp_path, f"{STEM}_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261006-1km",
         "--datetime", "2026-10-06T09:00:00Z", "--asset", f"sst={asset}")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261006-1km"
                       / "mur-cog-20261006-1km.json").read_text())
    assert item["assets"]["sst"]["mur:render"]["rescale"] == "-2,35"


def test_the_render_table_matches_the_client_side_copy():
    """mur_maap/stac.py builds viewer URLs from its own copy of this table.

    A parity test rather than an import, because write_stac.py has to run
    inside a container that cannot see the mur_maap package. If these drift,
    a layer drawn from the catalogue and the same layer drawn from a notebook
    get different colour scales.
    """
    sys.path.insert(0, str(REPO))
    from mur_maap import stac as client_stac
    assert write_stac.RENDER == client_stac.RENDER


# --- properties -------------------------------------------------------------

def test_numeric_properties_are_numbers_not_strings(tmp_path):
    """STAC properties are queryable. `"279"` does not answer a numeric
    range filter, so a day-of-year stored as a string is unsearchable."""
    _granule_item(tmp_path)
    props = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                        / "mur-l4-20261006-nrt.json").read_text())["properties"]
    assert props["mur:doy"] == 279
    assert props["mur:mode"] == "nrt"


def test_a_property_can_be_forced_to_an_exact_type(tmp_path):
    _granule_item(tmp_path, extra=["--property", 'mur:levels:=[7, 8, 9]'])
    props = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                        / "mur-l4-20261006-nrt.json").read_text())["properties"]
    assert props["mur:levels"] == [7, 8, 9]


def test_a_crs_is_asserted_because_ghrsst_declares_none(tmp_path):
    """GHRSST L4 carries no grid_mapping and no CRS variable, which is why the
    COG step passes -a_srs EPSG:4326. The item says the same thing, so a
    client does not have to open the file to place it."""
    _granule_item(tmp_path)
    props = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                        / "mur-l4-20261006-nrt.json").read_text())["properties"]
    assert props["proj:epsg"] == 4326


def test_the_footprint_is_global(tmp_path):
    _granule_item(tmp_path)
    item = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261006-nrt"
                       / "mur-l4-20261006-nrt.json").read_text())
    assert item["bbox"] == [-180.0, -90.0, 180.0, 90.0]


@pytest.mark.parametrize("given,expected", [
    ("2026-10-06T09:00:00Z", "2026-10-06T09:00:00Z"),
    ("2026-10-06T09:00:00+00:00", "2026-10-06T09:00:00Z"),
    ("2026-10-06T09:00:00", "2026-10-06T09:00:00Z"),
    ("2026-10-06T04:00:00-05:00", "2026-10-06T09:00:00Z"),
])
def test_datetimes_are_normalized_to_utc_with_a_z(given, expected):
    assert write_stac._iso(given) == expected


def test_a_junk_datetime_is_refused(tmp_path):
    _touch(tmp_path, GRANULE)
    proc = _run(tmp_path, "--collection", "c", "--item-id", "i",
                "--datetime", "yesterday", "--asset", f"data={GRANULE}")
    assert proc.returncode != 0
    assert "ISO-8601" in proc.stderr


# --- validated against the real library -------------------------------------

def _pystac():
    return pytest.importorskip(
        "pystac",
        reason="pystac is a dev-only dependency; the containers ship none")


def test_the_emitted_catalog_validates_against_pystac(tmp_path):
    """The whole reason this file exists.

    write_stac.py hand-builds JSON because neither image has pip. That is
    only defensible if something independent confirms the JSON is really
    STAC, and `pystac` with its JSON schemas is that something.
    """
    ps = _pystac()
    _touch(tmp_path, GRANULE)
    for field in ("sst", "anom"):
        _touch(tmp_path, f"{STEM}_{field}.tif")
    _granule_item(tmp_path)
    _run(tmp_path, "--collection", "mur-sst-l4",
         "--item-id", "mur-cog-20261006-1km",
         "--datetime", "2026-10-06T09:00:00Z",
         "--asset", f"sst={STEM}_sst.tif",
         "--asset", f"anom={STEM}_anom.tif")

    root = ps.read_file(str(tmp_path / "catalog.json"))
    seen = 0
    for coll in root.get_children():
        coll.validate()
        for item in coll.get_items():
            item.validate()
            seen += 1
    assert seen == 2


def test_pystac_resolves_every_asset_to_a_real_file(tmp_path):
    """pystac's own href resolution, not ours -- the closest proxy available
    offline for what MAAP's ingest does to the relative hrefs."""
    ps = _pystac()
    _granule_item(tmp_path)
    root = ps.read_file(str(tmp_path / "catalog.json"))
    for coll in root.get_children():
        for item in coll.get_items():
            for key, asset in item.assets.items():
                assert pathlib.Path(asset.get_absolute_href()).is_file(), key


# --- one table, so the collection and its items cannot disagree -------------

def test_the_collection_declares_no_item_assets(tmp_path):
    """MAAP's STAC API merges item_assets into EVERY item on read, including
    the keys an item does not have, with no href -- and titiler then raises
    {"detail": "'href'"} walking them. That broke the 1 km product, which
    produces sst and anom while the collection described five fields; MUR25
    tiled fine because it produces all five. Verified against the live API.
    """
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse", "--item-id", "i",
         "--datetime", "2026-10-09T09:00:00Z", "--asset", "sst=g_sst.tif")
    coll = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "collection.json").read_text())
    assert "item_assets" not in coll


def test_an_item_declares_only_the_assets_it_actually_has(tmp_path):
    """Every asset must carry an href. One without is what titiler dies on."""
    for field in ("sst", "anom"):
        _touch(tmp_path, f"g_{field}.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse", "--item-id", "i",
         "--datetime", "2026-10-09T09:00:00Z",
         "--asset", "sst=g_sst.tif", "--asset", "anom=g_anom.tif")
    item = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "i" / "i.json").read_text())
    assert sorted(item["assets"]) == ["anom", "sst"]
    for key, asset in item["assets"].items():
        assert asset.get("href"), key


def test_every_asset_says_what_it_is(tmp_path):
    """Without a description a STAC browser falls back to the media type and
    shows "Cloud-Optimized GeoTIFF image", which tells a reader nothing the
    icon did not."""
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261009-1km",
         "--datetime", "2026-10-09T09:00:00Z", "--asset", "sst=g_sst.tif")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261009-1km"
                       / "mur-cog-20261009-1km.json").read_text())
    description = item["assets"]["sst"]["description"]
    assert "Celsius" in description
    assert len(description) > 40


def test_viewer_links_are_links_and_never_assets(tmp_path):
    """titiler computes an item's zoom bounds across all of its ASSETS and
    dies on the first it cannot open. A PNG or an HTML page added as an asset
    would break the tiling these links exist to make reachable."""
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261009-1km",
         "--datetime", "2026-10-09T09:00:00Z",
         "--stac-collection", "u__mur-cog_1756__2.0.17",
         "--asset", "sst=g_sst.tif")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261009-1km"
                       / "mur-cog-20261009-1km.json").read_text())

    for asset in item["assets"].values():
        assert asset["type"].startswith("image/tiff"), asset

    rels = {l["rel"]: l for l in item["links"]}
    assert rels["preview"]["type"] == "image/png"
    assert rels["alternate"]["type"] == "text/html"
    assert "u__mur-cog_1756__2.0.17" in rels["preview"]["href"]


def test_no_links_when_the_collection_id_is_unknown(tmp_path):
    """A link built from a guessed id looks right and 404s."""
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261009-1km",
         "--datetime", "2026-10-09T09:00:00Z", "--asset", "sst=g_sst.tif")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261009-1km"
                       / "mur-cog-20261009-1km.json").read_text())
    assert not [l for l in item["links"] if l["rel"] in ("preview", "alternate")]


RENDER_EXT = "https://stac-extensions.github.io/render/v2.0.0/schema.json"


def test_render_hints_are_carried_in_properties_too(tmp_path):
    """A viewer should not have to read `links` to style the layer.

    The links carry the same URLs and do survive ingest, but only a client
    that follows rel=alternate benefits. `renders` is the field a generic
    STAC client reads for its defaults, and without it titiler falls back to
    the Float32 dtype range.
    """
    _touch(tmp_path, "g_sst.tif")
    _touch(tmp_path, "g_anom.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261011-1km",
         "--datetime", "2026-10-11T09:00:00Z",
         "--stac-collection", "u__mur-cog_1756__2.0.18",
         "--asset", "sst=g_sst.tif", "--asset", "anom=g_anom.tif")
    props = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261011-1km"
                        / "mur-cog-20261011-1km.json").read_text())["properties"]

    assert set(props["renders"]) == {"sst", "anom"}
    assert "u__mur-cog_1756__2.0.18" in props["mur:map_url"]
    assert "u__mur-cog_1756__2.0.18" in props["mur:image_url"]


def test_renders_rescale_is_the_spec_type_not_titilers(tmp_path):
    """[[min, max]] in the block, `rescale=-2,35` in the URL.

    RENDER stores titiler's query-string spelling because the URLs need it.
    The Render extension types the same field as an array of number pairs, so
    a string fails validation and is ignored -- silently leaving the viewer on
    its own default, which is the whole problem the block exists to fix.
    """
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261011-1km",
         "--datetime", "2026-10-11T09:00:00Z",
         "--stac-collection", "u__mur-cog_1756__2.0.18",
         "--asset", "sst=g_sst.tif")
    item = json.loads((tmp_path / "mur-sst-l4-browse" / "mur-cog-20261011-1km"
                       / "mur-cog-20261011-1km.json").read_text())

    assert item["properties"]["renders"]["sst"]["rescale"] == [[-2.0, 35.0]]
    assert "rescale=-2%2C35" in item["properties"]["mur:map_url"]
    assert RENDER_EXT in item["stac_extensions"]


def test_the_render_extension_is_not_declared_without_renders(tmp_path):
    """The schema makes `renders` required of anything claiming the extension.

    Granule items are netCDF, which no tile server draws, so their renders
    block is empty -- declaring the extension anyway made every one of them
    invalid. Caught by pystac, not by reading the schema.
    """
    _touch(tmp_path, "g.nc")
    _run(tmp_path, "--collection", "mur-sst-l4",
         "--item-id", "mur-l4-20261011-nrt",
         "--datetime", "2026-10-11T09:00:00Z", "--asset", "granule=g.nc")
    item = json.loads((tmp_path / "mur-sst-l4" / "mur-l4-20261011-nrt"
                       / "mur-l4-20261011-nrt.json").read_text())

    assert "renders" not in item["properties"]
    assert RENDER_EXT not in item["stac_extensions"]


def test_the_collection_title_carries_the_version(tmp_path):
    """Four collections called the same thing is how you open a stale one.

    Every version forks a new collection and they all take one title from
    COLLECTIONS, so the catalogue listing cannot be navigated without
    opening each entry. The version is not visible inside a job -- MAAP
    stamps processing:version on ingest -- but the published collection id
    ends in it.
    """
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261011-1km",
         "--datetime", "2026-10-11T09:00:00Z",
         "--stac-collection", "u__mur-cog_1756__2.0.19",
         "--asset", "sst=g_sst.tif")
    coll = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "collection.json").read_text())
    assert coll["title"].endswith(" v2.0.19"), coll["title"]


def test_an_unknown_version_leaves_the_title_alone(tmp_path):
    """A fragment of a malformed id appended to the title helps nobody."""
    _touch(tmp_path, "g_sst.tif")
    _run(tmp_path, "--collection", "mur-sst-l4-browse",
         "--item-id", "mur-cog-20261011-1km",
         "--datetime", "2026-10-11T09:00:00Z",
         "--asset", "sst=g_sst.tif")
    coll = json.loads(
        (tmp_path / "mur-sst-l4-browse" / "collection.json").read_text())
    assert " v" not in coll["title"], coll["title"]


# --- team-bucket links ------------------------------------------------------

def test_shared_hrefs_are_alternate_links_not_properties():
    """DPS indexes every item property in one Elasticsearch index shared by
    all MAAP users, capped at 1000 fields. 2.0.21 put these hrefs in
    properties and its jobs failed with "Limit of total fields [1000] has
    been exceeded". Links are not indexed."""
    item = write_stac.build_item(
        "i", "mur-sst-l4", "2026-12-09T09:00:00Z",
        {"data": "netcdf/a.nc"}, {"mur:mode": "nrt"},
        shared={"data": "s3://team/mur/l4/1km/2026/a.nc",
                "data25": "s3://team/mur/l4/25km/2026/b.nc"})
    alt = [l for l in item["links"] if l["href"].startswith("s3://")]
    assert alt == [{"rel": "alternate",
                    "href": "s3://team/mur/l4/1km/2026/a.nc",
                    "title": "Team bucket copy: MUR L4 SST granule (1 km)",
                    "type": write_stac.NETCDF_TYPE}]
    assert not [k for k in item["properties"] if "shared" in k]


# --- republishing ingested items into a team collection ---------------------

def _ingested_l4(item_id="mur-l4-20261208-nrt"):
    """An item as dps-stac serves it, 2.0.21 shape: absolute assets, MAAP's
    ingest stamps, and the shared hrefs as properties."""
    return {
        "type": "Feature", "stac_version": "1.0.0", "id": item_id,
        "collection": "someuser_jpl__mur-mrva_1756__2.0.21",
        "geometry": write_stac.GLOBAL_GEOMETRY, "bbox": [-180, -90, 180, 90],
        "properties": {
            "datetime": "2026-12-08T09:00:00Z", "mur:mode": "nrt",
            "created": "x", "processing:version": "2.0.21",
            "maap-dps:username": "someuser_jpl", "maap-dps:tag": "t",
            "mur:shared_href": "s3://team/mur/l4/1km/2026/a.nc",
            "mur:shared_href_25km": "s3://team/mur/l4/25km/2026/b.nc",
        },
        "assets": {
            "data": {"href": "s3://ws/u/dps_output/x/a.nc"},
            "data25": {"href": "s3://ws/u/dps_output/x/b.nc"},
            "dps-metadata": {"href": "s3://ws/u/dps_output/x/m.met.json"},
        },
        "links": [
            {"rel": "self", "href": "https://dps-stac/collections/c/items/i"},
            {"rel": "root", "href": "https://dps-stac/"},
            {"rel": "preview", "href": "https://titiler/p.png"},
            {"rel": "via", "href": "https://dps-stac/old", "title": "Originally"},
        ],
    }


def test_a_republished_item_sheds_what_ingest_stamps():
    """MAAP stamps these afresh; kept, they would name the original job --
    and a property the shared DPS index has not seen fails the job."""
    item = write_stac.republishable(_ingested_l4(), "mur-sst-l4")
    assert item["collection"] == "mur-sst-l4"
    assert set(item["properties"]) == {"datetime", "mur:mode"}
    assert set(item["assets"]) == {"data", "data25"}
    assert item["assets"]["data"]["href"] == "s3://ws/u/dps_output/x/a.nc"


def test_2021_shared_properties_become_links():
    item = write_stac.republishable(_ingested_l4(), "mur-sst-l4")
    alt = {l["href"]: l["title"] for l in item["links"] if l["rel"] == "alternate"}
    assert alt == {
        "s3://team/mur/l4/1km/2026/a.nc":
            "Team bucket copy: MUR L4 SST granule (1 km)",
        "s3://team/mur/l4/25km/2026/b.nc":
            "Team bucket copy: MUR25 L4 SST granule (0.25 deg)",
    }


def test_structural_links_point_into_the_new_catalog_and_others_survive():
    item = write_stac.republishable(_ingested_l4(), "mur-sst-l4")
    rels = [(l["rel"], l["href"]) for l in item["links"]]
    assert ("self", "mur-l4-20261208-nrt.json") in rels
    assert ("root", "../../catalog.json") in rels
    assert not any("dps-stac/collections/c" in h for _, h in rels)
    assert ("preview", "https://titiler/p.png") in rels
    assert ("via", "https://dps-stac/old") in rels


def test_republish_writes_one_catalog_for_the_team_collection(tmp_path):
    spec = tmp_path / "items.json"
    spec.write_text(json.dumps({"collection": "mur-sst-l4", "items": [
        _ingested_l4("mur-l4-20261208-nrt"), _ingested_l4("mur-l4-20261207-nrt"),
        _ingested_l4("mur-l4-20261207-nrt")]}))
    out = tmp_path / "out"
    assert write_stac.main(["--republish", str(spec), "--output-dir", str(out)]) == 0
    catalog = json.loads((out / "catalog.json").read_text())
    assert [l["href"] for l in catalog["links"] if l["rel"] == "child"] == [
        "mur-sst-l4/collection.json"]
    coll = json.loads((out / "mur-sst-l4" / "collection.json").read_text())
    assert sorted(l["href"] for l in coll["links"] if l["rel"] == "item") == [
        "mur-l4-20261207-nrt/mur-l4-20261207-nrt.json",
        "mur-l4-20261208-nrt/mur-l4-20261208-nrt.json"]


def test_republish_refuses_a_collection_that_is_not_the_teams(tmp_path):
    spec = tmp_path / "items.json"
    spec.write_text(json.dumps({"collection": "someone-else",
                                "items": [_ingested_l4()]}))
    assert write_stac.main(["--republish", str(spec),
                            "--output-dir", str(tmp_path / "o")]) == 2
    assert not (tmp_path / "o" / "catalog.json").exists()

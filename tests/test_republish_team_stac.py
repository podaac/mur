"""utils/republish_team_stac.py: which items go into the team collections."""
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "utils"))

import republish_team_stac as r  # noqa: E402

COLLECTIONS = [
    "someuser_jpl__mur-mrva_1756__2.0.9",
    "someuser_jpl__mur-mrva_1756__2.0.14",
    "someuser_jpl__mur-cog_1756__2.0.14",
    "someone__mur-mrva_1__9.9.9",
]


def _item(iid, assets=("data",), **props):
    return {"id": iid, "properties": dict({"datetime": "2026-12-01T09:00:00Z"}, **props),
            "assets": {a: {"href": f"s3://ws/{iid}/{a}.nc"} for a in assets},
            "links": []}


def _fetch(contents):
    return lambda cid: [dict(i) for i in contents.get(cid, [])]


def test_only_this_users_per_version_collections_are_sources():
    src = r.source_collections(COLLECTIONS, "someuser_jpl")
    assert src["mur-mrva"] == [("2.0.9", "someuser_jpl__mur-mrva_1756__2.0.9"),
                               ("2.0.14", "someuser_jpl__mur-mrva_1756__2.0.14")]
    assert "someone__mur-mrva_1__9.9.9" not in str(src)


def test_the_highest_version_wins_numerically_not_as_a_string():
    fetch = _fetch({
        "someuser_jpl__mur-mrva_1756__2.0.9": [_item("mur-l4-20261201-rea", v="old")],
        "someuser_jpl__mur-mrva_1756__2.0.14": [_item("mur-l4-20261201-rea", v="new")],
    })
    out = r.plan("someuser_jpl", None, lambda h: False,
                 collection_ids=COLLECTIONS, fetch=fetch)
    items = out["mur-sst-l4"][0]
    assert [i["properties"]["v"] for i in items] == ["new"]
    via = [l for l in items[0]["links"] if l["rel"] == "via"][0]
    assert via["title"] == "Originally published by mur-mrva 2.0.14"
    assert via["href"].endswith(
        "someuser_jpl__mur-mrva_1756__2.0.14/items/mur-l4-20261201-rea")


def test_ids_already_in_the_team_collection_are_left_alone():
    """Published there by 2.0.23+, which beats any older copy."""
    fetch = _fetch({
        "mur-sst-l4": [_item("mur-l4-20261201-rea")],
        "someuser_jpl__mur-mrva_1756__2.0.14": [_item("mur-l4-20261201-rea"),
                                               _item("mur-l4-20261202-rea")],
    })
    out = r.plan("someuser_jpl", None, lambda h: False,
                 collection_ids=COLLECTIONS + ["mur-sst-l4"], fetch=fetch)
    items, already, _ = out["mur-sst-l4"]
    assert [i["id"] for i in items] == ["mur-l4-20261202-rea"]
    assert already == 1


def test_l4_items_gain_links_to_existing_team_copies_only():
    fetch = _fetch({"someuser_jpl__mur-mrva_1756__2.0.14": [
        _item("mur-l4-20261201-rea", assets=("data", "data25"))]})
    present = {"s3://team/mur/l4/1km/2026/2026120109-JPL-L4_GHRSST-SSTfnd-MUR-GLOB-rea.nc"}
    out = r.plan("someuser_jpl", "s3://team", present.__contains__,
                 collection_ids=COLLECTIONS, fetch=fetch)
    alt = [l["href"] for l in out["mur-sst-l4"][0][0]["links"]
           if l["rel"] == "alternate"]
    assert alt == sorted(present)


def test_browse_items_go_to_the_browse_collection_without_team_links():
    fetch = _fetch({"someuser_jpl__mur-cog_1756__2.0.14": [
        _item("mur-cog-20261201-1km", assets=("sst",))]})
    out = r.plan("someuser_jpl", "s3://team", lambda h: True,
                 collection_ids=COLLECTIONS, fetch=fetch)
    items = out["mur-sst-l4-browse"][0]
    assert [i["id"] for i in items] == ["mur-cog-20261201-1km"]
    assert not [l for l in items[0]["links"] if l["rel"] == "alternate"]

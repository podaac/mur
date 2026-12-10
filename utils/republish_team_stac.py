#!/usr/bin/env python3
"""Republish MUR's existing STAC items into the team collections.

    python utils/republish_team_stac.py --config config.maap.json --dry-run
    python utils/republish_team_stac.py --config config.maap.json

WHY
    Until 2.0.23 every algorithm version published into a collection of its
    own, <user>__mur-<module>_<suffix>__<version>, so the products were spread
    across one collection per release. From 2.0.23 they publish into two
    fixed team collections, mur-sst-l4 and mur-sst-l4-browse
    (mur_maap/stac.py TEAM_COLLECTION). This moves everything published
    before that into them, once, without reprocessing.

WHICH COPY
    For each item id -- a day plus nrt/rea for granules, a day plus a
    resolution for browse rasters -- the copy from the highest algorithm
    version. An id already in the team collection is skipped: it was
    published there by 2.0.23 or later, which beats anything older.

HOW IT PUBLISHES
    Only a DPS job of the user who holds the mur-sst-* grant can publish into
    those collections: MAAP's ingester reads catalog.json from that user's
    dps_output and authorizes by the job's username. So this writes the
    chosen items to the data root as JSON and submits one mur-cog job per
    collection with `republish` pointing at it. The job converts nothing; it
    writes a catalog.json (common/bin/write_stac.py republish()).

    Asset hrefs stay absolute, pointing at the granules where the original
    jobs staged them -- nothing is copied. Each item gains a rel=via link to
    the item it came from, recording which version produced it; MAAP stamps
    maap-dps:* and processing:version afresh, naming the republishing job.
    L4 items also gain rel=alternate links to their team-bucket copies where
    those exist, as 2.0.22+ items already carry.

NEEDS
    A MAAP token (the same as run_mur_maap.py) for the team-bucket checks and
    the submission. Reading the STAC API needs none. Run it after 2.0.23 is
    registered: the republish input exists only from that version.
"""
import argparse
import datetime
import json
import logging
import pathlib
import re
import sys
import urllib.parse
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "common" / "bin"))

import mur_certs                                           # noqa: E402
from mur_maap import paths, stac                           # noqa: E402
import write_stac                                          # noqa: E402

mur_certs.configure()
logger = logging.getLogger("republish_team_stac")

# A per-version collection: <user>__mur-<module><_suffix>__<version>.
SOURCE = re.compile(
    r"^(?P<user>[^_].*?)__(?P<module>mur-(?:mrva|cog))(?:_\d+)?__(?P<version>.+)$")
L4_ITEM = re.compile(r"^mur-l4-(?P<day>\d{8})-(?P<mode>nrt|rea)$")


def _get(url, timeout=60.0):
    with urllib.request.urlopen(url, timeout=timeout) as fh:
        return json.load(fh)


def version_key(version):
    """2.0.9 before 2.0.14, which a string sort gets backwards."""
    return tuple(int(p) for p in re.findall(r"\d+", version))


def list_collections():
    return [str(c.get("id", "")) for c in
            _get(f"{stac.DPS_STAC}/collections?limit=1000").get("collections") or []]


def source_collections(collection_ids, user):
    """{module: [(version, collection_id), ...]} for this user, oldest first."""
    found = {}
    for cid in collection_ids:
        m = SOURCE.match(cid)
        if m and m.group("user").lower() == user.lower():
            found.setdefault(m.group("module"), []).append((m.group("version"), cid))
    for module in found:
        found[module].sort(key=lambda vc: version_key(vc[0]))
    return found


def all_items(collection_id):
    """Every item in a collection, following rel=next."""
    url = (f"{stac.DPS_STAC}/collections/"
           f"{urllib.parse.quote(collection_id)}/items?limit=500")
    items = []
    while url:
        page = _get(url)
        items += page.get("features") or []
        url = next((l["href"] for l in page.get("links") or []
                    if l.get("rel") == "next" and l.get("href")), None)
    return items


def latest_per_id(sources, fetch=all_items):
    """{item_id: (version, collection_id, item)}, the highest version winning."""
    best = {}
    for version, cid in sources:                     # oldest first
        for item in fetch(cid):
            iid = item.get("id")
            if iid and (iid not in best
                        or version_key(version) >= version_key(best[iid][0])):
                best[iid] = (version, cid, item)
    return best


def with_provenance(item, version, collection_id, module):
    """The item plus a rel=via link to where it was originally published."""
    item = json.loads(json.dumps(item))
    item.setdefault("links", []).append({
        "rel": "via",
        "href": stac.dps_item_url(collection_id, item["id"]),
        "type": "application/geo+json",
        "title": f"Originally published by {module} {version}",
    })
    return item


def with_team_links(item, shared_root, exists):
    """Add rel=alternate links to the team-bucket copies of an L4 item's
    granules, where they exist and the item does not already link them.
    2.0.21 items carry them as properties instead; write_stac's republish
    converts those, so they are left alone here."""
    m = L4_ITEM.match(item.get("id", ""))
    props = item.get("properties") or {}
    if not (m and shared_root):
        return item
    if any(str(l.get("href", "")).startswith("s3://")
           for l in item.get("links") or []) or any(
               k in props for k in write_stac.LEGACY_SHARED_PROPERTIES):
        return item
    day = datetime.datetime.strptime(m.group("day"), "%Y%m%d").date()
    shared = {}
    for asset, resolution in (("data", "1km"), ("data25", "25km")):
        if asset in (item.get("assets") or {}):
            href = paths.l4_href(shared_root, day, m.group("mode"), resolution)
            if exists(href):
                shared[asset] = href
    item["links"] = (item.get("links") or []) + write_stac.shared_links(
        shared, item["assets"])
    return item


def plan(user, shared_root, exists, *, collection_ids=None, fetch=all_items):
    """{team_collection: [item, ...]} still to republish."""
    collection_ids = list_collections() if collection_ids is None else collection_ids
    sources = source_collections(collection_ids, user)
    out = {}
    for module, target in stac.TEAM_COLLECTION_FOR.items():
        already = ({i["id"] for i in fetch(target)}
                   if target in collection_ids else set())
        chosen = latest_per_id(sources.get(module, []), fetch)
        items = []
        for iid in sorted(chosen):
            if iid in already:
                continue
            version, cid, item = chosen[iid]
            item = with_provenance(item, version, cid, module)
            if module == "mur-mrva":
                item = with_team_links(item, shared_root, exists)
            items.append(item)
        out[target] = (items, len(already), sources.get(module, []))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(REPO / "config.maap.json"))
    ap.add_argument("--user", help="MAAP username whose collections to read "
                    "(default: from the config or the token)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would be republished; write and submit nothing")
    ap.add_argument("--only", choices=sorted(stac.TEAM_COLLECTION_FOR.values()),
                    help="just one of the team collections")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    import run_mur_maap
    config = json.loads(pathlib.Path(args.config).read_text())
    client = run_mur_maap.build_client(config, argparse.Namespace(
        queue=None, granule_workdir=None, granule_staging=None,
        collection=None, poll_interval=30.0, dedup=False))
    orch = run_mur_maap.MAAPOrchestrator(config, client)
    user = args.user or orch.username
    if not user:
        raise SystemExit("could not tell whose collections to read; pass --user")
    shared_root = orch.shared_root
    logger.info("user %s; team-bucket copies under %s", user,
                shared_root or "(none: no links added)")

    batches = plan(user, shared_root, client.object_exists)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for target, (items, already, sources) in batches.items():
        if args.only and target != args.only:
            continue
        logger.info("\n%s: %d to republish (%d already there) from %s",
                    target, len(items), already,
                    ", ".join(v for v, _ in sources) or "no source collections")
        by_version = {}
        for item in items:
            via = next(l["title"] for l in item["links"] if l["rel"] == "via")
            by_version[via.rsplit(" ", 1)[-1]] = by_version.get(
                via.rsplit(" ", 1)[-1], 0) + 1
        for version in sorted(by_version, key=version_key):
            logger.info("  %4d from %s", by_version[version], version)
        if not items or args.dry_run:
            continue
        href = client.write_manifest(
            f"{paths.MUR_ROOT}/stac/republish/{target}-{stamp}.json",
            {"collection": target, "items": items})
        job = client.submit_job("mur-cog", {"granule": "", "republish": href})
        logger.info("  items: %s\n  submitted mur-cog job %s", href, job)

    if args.dry_run:
        logger.info("\n--dry-run: nothing written or submitted")
    else:
        logger.info("\nMAAP ingests after each job finishes, on its own schedule:\n"
                    "  %s/collections/%s/items", stac.DPS_STAC, stac.TEAM_COLLECTION)
    return 0


if __name__ == "__main__":
    sys.exit(main())

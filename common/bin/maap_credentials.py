#!/usr/bin/env python3
"""Mint temporary DAAC S3 credentials from inside a container.

A DPS worker reads S3 as its own role, which has no DAAC access -- a plain
`aws s3 cp` against PO.DAAC returns 403 Forbidden. MAAP will exchange a MAAP
token for temporary credentials that do work, so a container holding that
token can fetch DAAC data itself, without anything being staged on its behalf.

This is deliberately dependency-free: stdlib only, no maap-py, no boto3. It
runs inside every module image, and those images should not grow a Python
dependency tree to copy a file.

  MAAP_PGT        required. The MAAP token, as run_mur_maap.py passes it into
                  the job's environment.
  MAAP_API_HOST   default api.maap-project.org.

Prints shell-eval'able exports:

    eval "$(maap_credentials.py --endpoint https://archive.podaac...)"
    aws s3 cp s3://podaac-ops-cumulus-protected/... .

Credentials are cached in a file keyed by endpoint and reused until they are
close to expiry, so a sensor-day of several hundred granules costs one
exchange rather than several hundred.

--workspace mints the OTHER kind: credentials for the account's own workspace
and every team (org) bucket MAAP has authorized it for -- what
maap.aws.workspace_bucket_credentials() returns in the ADE. A DPS node's EC2
role has no access to team buckets (MAAP: "the science code is explicit in
retrieving credentials and not relying on platform magic"), so reading
s3://nasa-maap-mur-sst from a job needs these. Their exports go under
--var-prefix so they never collide with the DAAC set, plus

    export <prefix>BUCKETS="bucket-a bucket-b"

listing the buckets they are good for, so the caller uses them only there.
"""
import argparse
import datetime
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

PODAAC_ENDPOINT = "https://archive.podaac.earthdata.nasa.gov/s3credentials"
# Route as published at /api/environment/config, maap_endpoint.
# workspace_bucket_credentials. It is also the cache key.
WORKSPACE_ROUTE = "members/self/awsAccess/workspaceBucket"
DEFAULT_HOST = "api.maap-project.org"

# Re-mint with this much life left, so a copy started now does not expire
# mid-transfer.
REFRESH_MARGIN_SECONDS = 600


def _api_root(host: str) -> str:
    return f"https://{host}/api"


def _get(url: str, headers: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _service_token(host: str) -> str:
    """The non-user API token, published by MAAP's own config endpoint.

    maap-py sends this alongside the user's proxy ticket; requests are
    rejected without it.
    """
    config = _get(f"{_api_root(host)}/environment/config", {"Accept": "application/json"})
    return (config.get("service") or {}).get("maap_token", "")


def endpoint_candidates(endpoint: str):
    """The forms of `{endpoint_uri}` that MAAP's router actually accepts.

    /api/environment/config gives the route as

        members/self/awsAccess/edcCredentials/{endpoint_uri}

    but something in front of the handler decodes the path once before
    routing, so a single percent-encoded URI turns back into slashes and
    splits the path. Probed against the live API with no token, where 404
    means "no such route" and 401 means "route found, authenticate":

        https%3A%2F%2Farchive...%2Fs3credentials    404   <- what this sent
        https://archive.../s3credentials            404
        https%253A%252F%252Farchive...              401
        archive.podaac.earthdata.nasa.gov           401
        podaac                                      401

    Three forms route and the probe cannot tell which one the handler wants,
    because distinguishing them needs a valid ticket. Rather than guess and
    spend another twenty-job run finding out, try them in order and use the
    first that answers. The one that works is logged, so it can be pinned.
    """
    quoted = urllib.parse.quote(endpoint, safe="")
    host = urllib.parse.urlsplit(endpoint).netloc or endpoint
    # Double-encoded first: it carries the whole URI, which is what
    # "{endpoint_uri}" asks for, and survives the router's single decode.
    return [
        urllib.parse.quote(quoted, safe=""),
        host,
        quoted,
    ]


def fetch(endpoint: str, host: str, token: str) -> dict:
    """Temporary AWS credentials for `endpoint`, via MAAP's EDC proxy."""
    headers = {
        "Accept": "application/json",
        "token": _service_token(host),
        "proxy-ticket": token,
    }

    base = f"{_api_root(host)}/members/self/awsAccess/edcCredentials"
    body = None
    tried = []
    for candidate in endpoint_candidates(endpoint):
        url = f"{base}/{candidate}"
        try:
            body = _get(url, headers)
            print(f"maap_credentials: endpoint_uri form {candidate!r} worked",
                  file=sys.stderr)
            break
        except urllib.error.HTTPError as exc:
            tried.append((candidate, exc.code))
            if exc.code == 404:
                continue          # wrong shape for this deployment's router
            raise SystemExit(
                f"MAAP refused the credential request for {endpoint}: "
                f"HTTP {exc.code} {exc.reason}.\n"
                f"  url: {url}\n"
                f"  A 401 here means the proxy-ticket was rejected -- check "
                f"MAAP_PGT is the whole token,\n"
                f"  starting 'jwt:' (a clipped prefix is the usual cause).")

    if body is None:
        raise SystemExit(
            f"No edcCredentials route matched for {endpoint}. Tried:\n"
            + "\n".join(f"  HTTP {code}  {base}/{c}" for c, code in tried)
            + "\n  All 404, so MAAP's route shape has changed. The current "
              "one is published at\n  "
            + f"{_api_root(host)}/environment/config  as maap_endpoint."
              "edc_credentials.")

    return _normalize(body, url)


def _normalize(body: dict, url: str) -> dict:
    creds = body.get("credentials", body)
    out = {
        "access_key": creds.get("accessKeyId") or creds.get("aws_access_key_id"),
        "secret_key": creds.get("secretAccessKey") or creds.get("aws_secret_access_key"),
        "token": creds.get("sessionToken") or creds.get("aws_session_token"),
        "expiration": creds.get("expiration") or creds.get("expires_at"),
    }
    missing = [k for k, v in out.items() if not v and k != "expiration"]
    if missing:
        raise SystemExit(
            f"credentials response from {url} is missing {missing}; "
            f"got keys {sorted(creds)}")
    return out


def fetch_workspace(host: str, token: str) -> dict:
    """Workspace + team-bucket credentials, and the buckets they cover."""
    url = f"{_api_root(host)}/{WORKSPACE_ROUTE}"
    headers = {
        "Accept": "application/json",
        "token": _service_token(host),
        "proxy-ticket": token,
    }
    try:
        body = _get(url, headers)
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"MAAP refused the workspace credential request: "
            f"HTTP {exc.code} {exc.reason}.\n  url: {url}\n"
            f"  A 401/403 here means the proxy-ticket (MAAP_PGT) was rejected.")
    out = _normalize(body, url)
    buckets = []
    for entry in body.get("authorized_s3_paths") or []:
        bucket = entry.get("bucket")
        if not bucket and str(entry.get("uri", "")).startswith("s3://"):
            bucket = entry["uri"][len("s3://"):].split("/", 1)[0]
        if bucket and bucket not in buckets:
            buckets.append(bucket)
    if not buckets:
        raise SystemExit(
            f"workspace credentials from {url} carried no authorized_s3_paths, "
            f"so there is no telling which buckets they are for; got keys "
            f"{sorted(body)}")
    out["buckets"] = buckets
    return out


def _expired(creds: dict) -> bool:
    raw = creds.get("expiration")
    if not raw:
        return True                      # unknown: treat as expired
    try:
        when = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    left = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return left < REFRESH_MARGIN_SECONDS


def cached(endpoint: str, cache_dir: pathlib.Path) -> dict:
    path = cache_dir / (urllib.parse.quote(endpoint, safe="") + ".json")
    if path.is_file():
        try:
            creds = json.loads(path.read_text())
            if not _expired(creds):
                return creds
        except (ValueError, OSError):
            pass
    return {}


def store(endpoint: str, cache_dir: pathlib.Path, creds: dict) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / (urllib.parse.quote(endpoint, safe="") + ".json")
    path.write_text(json.dumps(creds))
    path.chmod(0o600)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--endpoint", default=PODAAC_ENDPOINT,
                        help="DAAC s3credentials endpoint (default: PO.DAAC).")
    parser.add_argument("--cache-dir",
                        default=os.environ.get("MUR_CREDENTIAL_CACHE", "/tmp/.mur-creds"),
                        help="Where to cache credentials between calls.")
    parser.add_argument("--workspace", action="store_true",
                        help="Mint workspace/team-bucket credentials instead "
                             "of DAAC ones (ignores --endpoint).")
    parser.add_argument("--var-prefix", default="",
                        help="Prefix for the exported variable names, e.g. "
                             "MUR_WS_ -> MUR_WS_AWS_ACCESS_KEY_ID.")
    parser.add_argument("--format", choices=("export", "json"), default="export")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args(argv)

    token = os.environ.get("MAAP_PGT", "").strip()
    if not token:
        print(
            "ERROR: MAAP_PGT is not set, so DAAC credentials cannot be obtained.\n"
            "       This bucket needs them -- a worker's own role gets 403 on a\n"
            "       DAAC. The orchestrator passes MAAP_PGT into the job; check\n"
            "       the CWL's EnvVarRequirement if it is missing.",
            file=sys.stderr)
        return 2

    host = os.environ.get("MAAP_API_HOST", DEFAULT_HOST)
    key = WORKSPACE_ROUTE if args.workspace else args.endpoint
    cache_dir = pathlib.Path(args.cache_dir)
    creds = {} if args.no_cache else cached(key, cache_dir)
    if not creds:
        creds = (fetch_workspace(host, token) if args.workspace
                 else fetch(args.endpoint, host, token))
        if not args.no_cache:
            store(key, cache_dir, creds)

    if args.format == "json":
        print(json.dumps(creds))
    else:
        p = args.var_prefix
        print(f"export {p}AWS_ACCESS_KEY_ID={creds['access_key']}")
        print(f"export {p}AWS_SECRET_ACCESS_KEY={creds['secret_key']}")
        print(f"export {p}AWS_SESSION_TOKEN={creds['token']}")
        if creds.get("buckets"):
            print(f'export {p}BUCKETS="{" ".join(creds["buckets"])}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Adopt existing external-dns TXT-owned Cloudflare records into the CRD registry.

external-dns v0.24's `registry: crd` does NOT import existing TXT ownership
records and does NOT delete them. Flipping registry without migrating first
would create duplicate A records and leave ~80 orphan external-dns-a-* TXT
records in Cloudflare.

This script performs the one-time adoption:
  1. List Cloudflare DNS records for the managed zones.
  2. Read TXT ownership records (heritage=external-dns) created by the old owner.
  3. Build one DNSRecord CR per owned endpoint, using the exact deterministic
     object name and owner label expected by external-dns v0.24's CRDRegistry,
     with Ready=True/Programmed so it is treated as current state immediately.
  4. Apply the CRDs and DNSRecord objects (--apply), then delete the old TXT
     ownership records from Cloudflare only once adoption succeeded.

Dry-run by default; pass --apply to mutate cluster and Cloudflare state.
Requires: python3 (stdlib only), kubectl, CF_API_TOKEN (or access to the
cloudflare-token-cedille Secret via kubectl).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

CF_API = "https://api.cloudflare.com/client/v4"
DEFAULT_ZONES = ["etsmtl.club", "cedille.club"]
DEFAULT_OLD_OWNER = "k8s-shared"
NEW_OWNERS = {"etsmtl.club": "k8s-shared-etsmtl", "cedille.club": "k8s-shared-cedille"}
OWNER_LABEL = "externaldns.k8s.io/owner"
READY_REASON = "Programmed"

# toTXTName with txtPrefix="external-dns-" (no %{record_type}): external-dns-<type>-<first label>.<rest>
TXT_NAME_RE = re.compile(
    r"^external-dns-(?P<rt>a|aaaa|cname|txt|mx|ns|ptr|srv|tlsa|dname|naptr)-"
    r"(?P<first>[^.]+)(?P<rest>\..+)$"
)
INVALID_NAME_CHARS = re.compile(r"[^a-z0-9]+")


def run(cmd: list[str], stdin: str | None = None) -> str:
    result = subprocess.run(cmd, input=stdin, text=True, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}):\n{result.stderr.strip()}")
    return result.stdout


def get_cf_token() -> str:
    if os.environ.get("CF_API_TOKEN"):
        return os.environ["CF_API_TOKEN"].strip()
    encoded = run([
        "kubectl", "-n", "external-dns", "get", "secret", "cloudflare-token-cedille",
        "-o", "jsonpath={.data.cloudflare_api_token}",
    ]).strip()
    if not encoded:
        raise RuntimeError("cloudflare-token-cedille has no cloudflare_api_token key")
    return base64.b64decode(encoded).decode().strip()


def cf_get(token: str, path: str) -> list[dict]:
    url = CF_API + path
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.load(resp)
    if not body.get("success"):
        raise RuntimeError(f"Cloudflare API error: {body.get('errors')}")
    return body["result"]


def cf_delete(token: str, zone_id: str, record_id: str) -> None:
    url = f"{CF_API}/zones/{zone_id}/dns_records/{record_id}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="DELETE")
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.load(resp)
    if not body.get("success"):
        raise RuntimeError(f"Cloudflare delete failed: {body.get('errors')}")


def txt_labels(content: str) -> dict[str, str]:
    """Parse heritage=external-dns,... from a TXT record content."""
    raw = content.strip().strip('"')
    labels: dict[str, str] = {}
    for token in raw.split(","):
        key, sep, val = token.partition("=")
        if not sep:
            continue
        if key == "heritage":
            if val != "external-dns":
                return {}
            continue
        if key.startswith("external-dns/"):
            labels[key[len("external-dns/"):]] = val
    return labels if "heritage=external-dns" in raw else {}


def record_object_name(dns_name: str, record_type: str) -> str:
    """Replicate external-dns v0.24 registry/crd.recordObjectName()."""
    dns = dns_name.lower().rstrip(".")
    digest = hashlib.sha256(f"{dns}/{record_type.upper()}/".encode()).digest()[:4].hex()
    suffix = f"-{digest}"
    base = INVALID_NAME_CHARS.sub("-", dns).strip("-")
    max_base = 253 - len(suffix)
    if len(base) > max_base:
        base = base[:max_base].strip("-")
    if not base:
        base = "record"
    return base + suffix


def build_dnsrecord(dns_name: str, record_type: str, targets: list[str], ttl: int,
                    resource: str, owner: str, now: str, namespace: str) -> tuple[dict, dict]:
    name = record_object_name(dns_name, record_type)
    endpoint: dict = {
        "dnsName": dns_name,
        "recordType": record_type,
        "targets": sorted(set(targets)),
        "labels": {"owner": owner},
    }
    if resource:
        endpoint["labels"]["resource"] = resource
    if ttl > 0:
        endpoint["recordTTL"] = ttl
    manifest = {
        "apiVersion": "externaldns.k8s.io/v1alpha1",
        "kind": "DNSRecord",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {OWNER_LABEL: owner},
        },
        "spec": {"endpoint": endpoint},
    }
    status = {
        "apiVersion": "externaldns.k8s.io/v1alpha1",
        "kind": "DNSRecord",
        "metadata": {"name": name, "namespace": namespace},
        "status": {"conditions": [{
            "type": "Ready",
            "status": "True",
            "reason": READY_REASON,
            "message": "Migrated from TXT registry",
            "lastTransitionTime": now,
        }]},
    }
    return manifest, status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply changes to Kubernetes and Cloudflare")
    parser.add_argument("--old-owner", default=DEFAULT_OLD_OWNER, help="Owner ID in existing TXT records")
    parser.add_argument("--owner-etsmtl", default=NEW_OWNERS["etsmtl.club"])
    parser.add_argument("--owner-cedille", default=NEW_OWNERS["cedille.club"])
    parser.add_argument("--namespace", default="external-dns")
    parser.add_argument("--zones", nargs="+", default=DEFAULT_ZONES)
    parser.add_argument("--crds-dir", default="common/external-dns/crds")
    args = parser.parse_args()

    owners = {
        "etsmtl.club": args.owner_etsmtl,
        "cedille.club": args.owner_cedille,
    }
    token = get_cf_token()
    zones = cf_get(token, "/zones?per_page=100")
    zone_by_name = {z["name"]: z["id"] for z in zones}

    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    manifests: list[dict] = []
    statuses: list[dict] = []
    txt_to_delete: list[tuple[str, str, str]] = []
    warnings: list[str] = []

    for zone in args.zones:
        if zone not in zone_by_name:
            raise RuntimeError(f"Zone {zone} not found in Cloudflare account")
        zone_id = zone_by_name[zone]
        records = cf_get(token, f"/zones/{zone_id}/dns_records?per_page=5000")
        owner = owners.get(zone, args.owner_etsmtl)

        # Actual DNS records (non-registry), grouped by (name, type).
        actual: dict[tuple[str, str], dict] = {}
        for r in records:
            rtype = r["type"].upper()
            if rtype == "TXT" and "heritage=external-dns" in r.get("content", ""):
                continue
            key = (r["name"].rstrip(".").lower(), rtype)
            group = actual.setdefault(key, {"targets": [], "ttls": set()})
            group["targets"].append(r["content"])
            group["ttls"].add(r["ttl"])

        migrated = 0
        for r in records:
            if r["type"] != "TXT":
                continue
            raw = r.get("content", "")
            if "heritage=external-dns" not in raw:
                continue
            labels = txt_labels(raw)
            if labels.get("owner") != args.old_owner:
                warnings.append(f"{zone}: skipping TXT {r['name']} owned by {labels.get('owner')!r}")
                continue
            m = TXT_NAME_RE.match(r["name"].rstrip("."))
            if not m:
                warnings.append(f"{zone}: cannot parse registry TXT name {r['name']!r}, leaving it untouched")
                continue
            dns_name = f"{m.group('first')}{m.group('rest')}".lower()
            record_type = m.group("rt").upper()
            key = (dns_name, record_type)
            group = actual.get(key)
            if not group:
                warnings.append(f"{zone}: no Cloudflare {record_type} record for {dns_name}, skipping")
                continue
            ttl = next(iter(group["ttls"])) if len(group["ttls"]) == 1 else 0
            if ttl == 1:  # Cloudflare "automatic" TTL -> unset
                ttl = 0
            manifest, status = build_dnsrecord(
                dns_name, record_type, group["targets"], ttl,
                labels.get("resource", ""), owner, now, args.namespace,
            )
            manifests.append(manifest)
            statuses.append(status)
            txt_to_delete.append((zone_id, r["id"], r["name"]))
            migrated += 1
        print(f"{zone}: {migrated} owned endpoints -> DNSRecord (owner={owner})")

    for w in warnings:
        print(f"WARN: {w}", file=sys.stderr)
    print(f"Total: {len(manifests)} DNSRecord objects, {len(txt_to_delete)} TXT ownership records to delete")

    if not args.apply:
        for manifest in manifests:
            endpoint = manifest["spec"]["endpoint"]
            print(f"  {endpoint['dnsName']} {endpoint['recordType']} -> {','.join(endpoint['targets'])}")
        print("Dry-run: nothing applied. Re-run with --apply to migrate.")
        return

    if not manifests:
        print("No matching TXT ownership records; nothing to migrate.")
        return

    unsafe_warnings = [w for w in warnings if ": skipping TXT " not in w]
    if unsafe_warnings:
        raise RuntimeError("Refusing partial migration because some old-owner TXT records could not be matched")

    # 1. Apply CRDs (Helm/ArgoCD do not upgrade CRDs on release upgrades).
    run(["kubectl", "apply", "-k", args.crds_dir])

    # 2. Create DNSRecord objects and mark them Programmed so the CRD registry
    #    immediately sees them as current state (no duplicate A creation).
    # YAML document separators must start on their own line; otherwise kubectl
    # can silently parse only part of the stream and continue with the deletes.
    def stream(objs: list[dict]) -> str:
        return "\n---\n".join(json.dumps(o, indent=2) for o in objs) + "\n"

    def verify_apply_count(output: str, expected: int, phase: str) -> None:
        applied = sum(line.startswith("dnsrecord.externaldns.k8s.io/") for line in output.splitlines())
        if applied != expected:
            raise RuntimeError(f"{phase}: kubectl processed {applied} DNSRecord objects; expected {expected}")

    applied_specs = run(["kubectl", "-n", args.namespace, "apply", "-f", "-"], stdin=stream(manifests))
    verify_apply_count(applied_specs, len(manifests), "spec apply")
    applied_statuses = run([
        "kubectl", "-n", args.namespace, "apply", "--server-side", "--force-conflicts",
        "--subresource=status", "-f", "-",
    ], stdin=stream(statuses))
    verify_apply_count(applied_statuses, len(statuses), "status apply")

    live_records = json.loads(run([
        "kubectl", "-n", args.namespace, "get", "dnsrecords.externaldns.k8s.io", "-o", "json",
    ]))["items"]
    live_by_name = {record["metadata"]["name"]: record for record in live_records}
    invalid = []
    for manifest in manifests:
        expected_name = manifest["metadata"]["name"]
        expected_owner = manifest["metadata"]["labels"][OWNER_LABEL]
        record = live_by_name.get(expected_name)
        if record is None:
            invalid.append(f"{expected_name}: missing")
            continue
        owner = record.get("metadata", {}).get("labels", {}).get(OWNER_LABEL)
        ready = next((c for c in record.get("status", {}).get("conditions", []) if c.get("type") == "Ready"), {})
        if owner != expected_owner or ready.get("status") != "True" or ready.get("reason") != READY_REASON:
            invalid.append(f"{expected_name}: owner={owner!r}, Ready={ready.get('reason')}/{ready.get('status')}")
    if invalid:
        raise RuntimeError("DNSRecord verification failed; leaving TXT records intact: " + "; ".join(invalid[:10]))

    print(f"Applied and verified {len(manifests)} DNSRecord objects with Ready=True/Programmed")

    # 3. Only now remove the superseded TXT ownership records.
    for zone_id, record_id, name in txt_to_delete:
        cf_delete(token, zone_id, record_id)
        print(f"Deleted TXT ownership record {name}")


if __name__ == "__main__":
    main()

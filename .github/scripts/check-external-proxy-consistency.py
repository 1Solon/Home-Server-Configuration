#!/usr/bin/env python3
"""Check external networking invariants across Envoy, DDNS, and UniFi BGP config."""

from __future__ import annotations

import glob
import os
import re
import sys
import yaml

ENVOY_CONFIG = "kubernetes/networking/envoy-gateway/config/envoy.yaml"
DDNS_RELEASE = "kubernetes/networking/external-dns/cloudflare-ddns/app/release.yaml"
UNIFI_BGP_CONF = "kubernetes/networking/cilium/cilium/config/unifi-bgp.conf"


def has_proxied_routes(root: str) -> bool:
    for path in sorted(glob.glob(f"{root}/**/*.yaml", recursive=True)):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if re.search(
            r'external-dns\.alpha\.kubernetes\.io/cloudflare-proxied:\s*["\']?true["\']?',
            text,
        ):
            return True
    return False


def main() -> int:
    root = sys.argv[1] if len(sys.argv) > 1 else "kubernetes"
    failures: list[str] = []

    proxied_routes = has_proxied_routes(root)

    # 1. When no external route is behind Cloudflare proxy, Envoy faces the internet
    # directly and must not trust client-supplied X-Forwarded-For headers.
    envoy_path = os.path.join(root, os.path.relpath(ENVOY_CONFIG, "kubernetes"))
    if os.path.exists(envoy_path):
        with open(envoy_path, encoding="utf-8") as fh:
            for doc in yaml.safe_load_all(fh):
                if not isinstance(doc, dict) or doc.get("kind") != "ClientTrafficPolicy":
                    continue
                xff = (
                    (doc.get("spec") or {})
                    .get("clientIPDetection", {})
                    .get("xForwardedFor", {})
                )
                hops = xff.get("numTrustedHops")
                if not proxied_routes and isinstance(hops, int) and hops > 0:
                    failures.append(
                        f"{envoy_path}: ClientTrafficPolicy '{doc['metadata']['name']}' sets "
                        f"numTrustedHops={hops} while no external routes are Cloudflare-proxied "
                        "(allows external clients to spoof X-Forwarded-For)."
                    )

    # 2. cloudflare-ddns manages ipv4.<domain> (the CNAME target for direct routes),
    # so PROXIED must stay "false".
    ddns_path = os.path.join(root, os.path.relpath(DDNS_RELEASE, "kubernetes"))
    if os.path.exists(ddns_path):
        with open(ddns_path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        env = (
            doc.get("spec", {})
            .get("values", {})
            .get("controllers", {})
            .get("cloudflareddns", {})
            .get("containers", {})
            .get("app", {})
            .get("env", {})
        )
        if str(env.get("PROXIED", "")).lower() != "false":
            failures.append(
                f"{ddns_path}: cloudflare-ddns PROXIED is {env.get('PROXIED')!r}; "
                "must be 'false' so ipv4.<domain> stays DNS-only for direct routes and QUIC."
            )

    # 3. Reference UniFi BGP config must keep single-path routing (maximum-paths 1)
    # because UCG-Max hardware offload splits ECMP flows across nodes.
    bgp_path = os.path.join(root, os.path.relpath(UNIFI_BGP_CONF, "kubernetes"))
    if os.path.exists(bgp_path):
        with open(bgp_path, encoding="utf-8") as fh:
            bgp_text = fh.read()
        if re.search(r"^\s*bgp\s+bestpath\s+as-path\s+multipath-relax\b", bgp_text, re.M):
            failures.append(
                f"{bgp_path}: multipath-relax must remain disabled to avoid UCG-Max ECMP resets."
            )
        mpaths = re.findall(r"^\s*maximum-paths\s+(\d+)\b", bgp_text, re.M)
        if mpaths != ["1"]:
            failures.append(
                f"{bgp_path}: expected 'maximum-paths 1', found {mpaths or 'none'}."
            )

    if failures:
        for line in failures:
            print(f"::error::{line}", file=sys.stderr)
        return 1

    print("External networking proxy/XFF/DDNS/BGP invariants passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

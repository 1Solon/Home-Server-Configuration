#!/usr/bin/env python3
"""Ensure HelmReleases under Kustomizations with timeout > 5m set spec.timeout."""

from __future__ import annotations

import glob
import os
import re
import sys
import yaml

HELM_DEFAULT_TIMEOUT_S = 300


def parse_duration_seconds(value: object) -> int | None:
    if not value:
        return None
    parts = re.findall(r"(\d+)([hms])", str(value))
    if not parts:
        return None
    units = {"h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in parts)


def main() -> int:
    root = sys.argv[1] if len(sys.argv) > 1 else "kubernetes"
    ks_timeouts: dict[str, tuple[str, str, int]] = {}

    for path in sorted(glob.glob(f"{root}/**/*.yaml", recursive=True)):
        try:
            with open(path, encoding="utf-8") as fh:
                docs = list(yaml.safe_load_all(fh))
        except yaml.YAMLError:
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if doc.get("kind") != "Kustomization" or not str(
                doc.get("apiVersion", "")
            ).startswith("kustomize.toolkit.fluxcd.io/"):
                continue
            spec = doc.get("spec") or {}
            rel_path = spec.get("path")
            timeout = spec.get("timeout")
            seconds = parse_duration_seconds(timeout)
            if rel_path and seconds and seconds > HELM_DEFAULT_TIMEOUT_S:
                norm = os.path.normpath(str(rel_path).lstrip("./"))
                ks_timeouts[norm] = (doc["metadata"]["name"], str(timeout), seconds)

    failures: list[str] = []
    for path in sorted(glob.glob(f"{root}/**/*.yaml", recursive=True)):
        try:
            with open(path, encoding="utf-8") as fh:
                docs = list(yaml.safe_load_all(fh))
        except yaml.YAMLError:
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if doc.get("kind") != "HelmRelease" or not str(
                doc.get("apiVersion", "")
            ).startswith("helm.toolkit.fluxcd.io/"):
                continue
            parent = os.path.normpath(os.path.dirname(path))
            if parent not in ks_timeouts:
                continue
            ks_name, ks_timeout, _ = ks_timeouts[parent]
            hr_timeout = (doc.get("spec") or {}).get("timeout")
            hr_seconds = parse_duration_seconds(hr_timeout)
            if not hr_seconds or hr_seconds <= HELM_DEFAULT_TIMEOUT_S:
                hr_name = doc["metadata"]["name"]
                failures.append(
                    f"{path}: HelmRelease '{hr_name}' uses {hr_timeout or 'Helm default (5m)'}, "
                    f"but Kustomization '{ks_name}' sets timeout {ks_timeout}. "
                    "Set spec.timeout > 5m on the HelmRelease."
                )

    if failures:
        for line in failures:
            print(f"::error::{line}", file=sys.stderr)
        return 1

    print("All HelmReleases under >5m Kustomizations declare spec.timeout > 5m.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Exit 0 iff every rendered workload referencing <image> is hard-pinned to kube5/amd64."""

from __future__ import annotations

import sys
import yaml

AMD64_NODE_SELECTORS = {
    "kubernetes.io/hostname": {"kube5"},
    "kubernetes.io/arch": {"amd64"},
    "feature.node.kubernetes.io/pci-10de.present": {"true"},
}


def contains_scalar(obj: object, target: str) -> bool:
    if isinstance(obj, str):
        return obj == target
    if isinstance(obj, list):
        return any(contains_scalar(item, target) for item in obj)
    if isinstance(obj, dict):
        return any(contains_scalar(v, target) for v in obj.values())
    return False


def pod_spec_of(doc: dict) -> dict:
    spec = doc.get("spec") or {}
    if not isinstance(spec, dict):
        return {}
    if isinstance(spec.get("jobTemplate"), dict):
        return (
            spec["jobTemplate"].get("spec", {}).get("template", {}).get("spec", {})
            or {}
        )
    if isinstance(spec.get("template"), dict):
        return spec["template"].get("spec", {}) or {}
    return spec


def is_pinned_to_amd64(pod_spec: dict) -> bool:
    node_selector = pod_spec.get("nodeSelector") or {}
    if isinstance(node_selector, dict):
        for key, allowed in AMD64_NODE_SELECTORS.items():
            if str(node_selector.get(key, "")) in allowed:
                return True

    affinity = pod_spec.get("affinity") or {}
    node_affinity = (
        affinity.get("nodeAffinity") if isinstance(affinity, dict) else None
    )
    required = (
        node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
        if isinstance(node_affinity, dict)
        else None
    )
    terms = required.get("nodeSelectorTerms") if isinstance(required, dict) else None
    if isinstance(terms, list) and terms:
        # Every term in nodeSelectorTerms is ORed, so every term must require an amd64/kube5 selector.
        all_terms_pinned = True
        for term in terms:
            exprs = term.get("matchExpressions") if isinstance(term, dict) else None
            term_ok = False
            if isinstance(exprs, list):
                for expr in exprs:
                    if not isinstance(expr, dict) or expr.get("operator") != "In":
                        continue
                    key = expr.get("key")
                    values = expr.get("values") or []
                    if (
                        key in AMD64_NODE_SELECTORS
                        and values
                        and all(str(v) in AMD64_NODE_SELECTORS[key] for v in values)
                    ):
                        term_ok = True
                        break
            if not term_ok:
                all_terms_pinned = False
                break
        if all_terms_pinned:
            return True

    return False


def main() -> int:
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <rendered.yaml> <image>", file=sys.stderr)
        return 2

    rendered_path, image = sys.argv[1], sys.argv[2]
    matched = 0

    with open(rendered_path, encoding="utf-8") as fh:
        for doc in yaml.load_all(fh, Loader=yaml.BaseLoader):
            if not isinstance(doc, dict):
                continue
            if not contains_scalar(doc, image):
                continue
            matched += 1
            if not is_pinned_to_amd64(pod_spec_of(doc)):
                return 1

    return 0 if matched > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

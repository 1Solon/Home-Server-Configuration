#!/usr/bin/env bash
# Usage: check-image-platforms.sh <images.json> <rendered.yaml> <report.md>
# Reports images whose index is empty, unreadable, or lacks linux/arm64 on workloads
# not hard-pinned to kube5 (amd64). Exits 0 so the workflow can post the sticky comment
# before failing on a non-empty <report.md>.
set -uo pipefail

images_file=$1
rendered_file=$2
report=$3
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
python_bin=${PYTHON_BIN:-python3}
problems=()

while IFS= read -r image; do
  [[ -z $image ]] && continue
  if ! raw=$(docker buildx imagetools inspect --raw "$image" 2>&1); then
    problems+=("| \`$image\` | couldn't inspect: $(head -n1 <<<"$raw") |")
    continue
  fi

  media_type=$(jq -r '.mediaType // empty' <<<"$raw")
  if jq -e '.manifests' >/dev/null <<<"$raw"; then
    platforms=$(jq -r '[.manifests[]
      | select((.annotations["vnd.docker.reference.type"] // "") != "attestation-manifest")
      | select(.platform.os != "unknown")
      | "\(.platform.os)/\(.platform.architecture)"] | unique | join(", ")' <<<"$raw")
  else
    platforms=$(docker buildx imagetools inspect "$image" --format '{{json .Image}}' 2>/dev/null \
      | jq -r '"\(.os)/\(.architecture)"')
  fi

  if [[ -z $platforms ]]; then
    problems+=("| \`$image\` | index lists no platforms (${media_type:-unknown media type}) |")
  elif [[ ",${platforms// /}," != *",linux/arm64,"* ]]; then
    if [[ ",${platforms// /}," == *",linux/amd64,"* ]] \
      && "$python_bin" "${script_dir}/image-amd64-only.py" "$rendered_file" "$image"; then
      echo "Allowing amd64-only image pinned to kube5: $image"
    else
      problems+=("| \`$image\` | no linux/arm64 build (has: $platforms) |")
    fi
  fi
done < <(jq -r '.[]' "$images_file")

if ((${#problems[@]} == 0)); then
  echo "All changed images match their target node platforms."
  exit 0
fi

{
  echo "### Image platform check"
  echo
  echo "kube1-4 are arm64 and kube5 is amd64. These images are missing a compatible build for their target nodes:"
  echo
  echo "| Image | Problem |"
  echo "| --- | --- |"
  printf '%s\n' "${problems[@]}"
} >"$report"

cat "$report"
for line in "${problems[@]}"; do
  echo "::error title=Image platform check::$(sed -E 's/^\| `([^`]+)` \| (.*) \|$/\1: \2/' <<<"$line")"
done
exit 0

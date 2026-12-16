#!/usr/bin/env bash
# Summarize open Renovate PRs (checks, changed files, platform warnings, Milton review)
# in a single GraphQL request instead of per-PR gh view/diff loops.
# Usage: scripts/renovate-triage.sh [--state OPEN|MERGED] [--limit N]
set -euo pipefail

state="OPEN"
limit=50

while (($# > 0)); do
  case "$1" in
    --state) state=$2; shift 2 ;;
    --limit) limit=$2; shift 2 ;;
    *) echo "Usage: $0 [--state OPEN|MERGED] [--limit N]" >&2; exit 2 ;;
  esac
done

repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
owner=${repo%/*}
name=${repo#*/}

gh api graphql \
  -f owner="$owner" \
  -f name="$name" \
  -f state="$state" \
  -F limit="$limit" \
  -f query='
query($owner: String!, $name: String!, $state: [PullRequestState!], $limit: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: $state, first: $limit, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        isDraft
        mergeable
        mergeStateStatus
        author { login }
        files(first: 20) { nodes { path } }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup {
                contexts(first: 20) {
                  nodes {
                    __typename
                    ... on CheckRun { name conclusion status }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
        comments(first: 20) {
          nodes {
            author { login }
            body
          }
        }
      }
    }
  }
}' | jq -r '
  .data.repository.pullRequests.nodes
  | map(select(.author.login == "renovate"))
  | if length == 0 then
      "No matching Renovate PRs."
    else
      .[] | (
        .commits.nodes[0].commit.statusCheckRollup.contexts.nodes // []
        | map(
            if .__typename == "CheckRun" then
              "\(.name):\(.conclusion // .status)"
            else
              "\(.context):\(.state)"
            end
          )
        | join(", ")
      ) as $checks
      | (.files.nodes | map(.path) | join(", ")) as $files
      | ([.comments.nodes[] | select(.body | contains("Sticky Pull Request Commentimage-platforms")) | .body] | first // "") as $plat
      | ([.comments.nodes[] | select(.body | contains("milton-pr-review:")) | .body] | first // "") as $milton
      | ($milton | split("\n") | map(select(length > 0)) | first // "(no Milton review)") as $verdict
      | [
          "#\(.number) | \(.mergeable)/\(.mergeStateStatus)\(if .isDraft then " [DRAFT]" else "" end) | \($checks)",
          "  title:  \(.title)",
          "  files:  \($files)",
          "  milton: \($verdict)",
          (if $plat != "" then
            "  platform-warning: " + ([$plat | split("\n")[] | select(startswith("| `"))] | join(" ; "))
          else empty end)
        ] | join("\n")
    end
'

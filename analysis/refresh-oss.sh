#!/usr/bin/env bash
set -euo pipefail
export GH_PROMPT_DISABLED=1
printf "repo\tarchived\tlicense\tlast_push_utc\tbranch\tlatest_release\tpublished_utc\turl\n"
for repo in bluenviron/mediamtx pion/webrtc livekit/livekit ossrs/srs OvenMediaLabs/OvenMediaEngine kubernetes-sigs/prometheus-adapter kedacore/keda; do
  gh api "repos/$repo" --jq '[.full_name,.archived,.license.spdx_id,.pushed_at,.default_branch] | @tsv' | tr '\n' '\t'
  gh api "repos/$repo/releases/latest" --jq '[.tag_name,.published_at,.html_url] | @tsv'
done

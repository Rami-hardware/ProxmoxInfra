#!/usr/bin/env bash
# Post-deploy smoke test: does the lab actually work after this deploy?
#   smoke-test.sh <host>...   (deploy.yml host keys that deployed:
#                              gateway monitoring media git_k3s ci_runners host_node)
# Cluster-wide checks always run (every host change can break the cluster's
# routing or DNS); the Prometheus target check covers only the given hosts.
# Pods restart after a deploy, so failing checks are retried for up to
# SMOKE_TIMEOUT seconds (default 360) before the test fails. On staging this is the canary
# verdict; promote.yml only promotes a green staging run, so a failed smoke
# test also blocks the promote.
set -uo pipefail

PROM=${PROMETHEUS_URL:-http://192.168.10.203:9090}
AM=${ALERTMANAGER_URL:-http://192.168.10.203:9093}
LOKI=${LOKI_URL:-http://192.168.10.203:3100}
DNS_SERVERS=${DNS_SERVERS:-"192.168.10.200 192.168.10.203"}
INGRESS_IP=${INGRESS_IP:-192.168.10.210}
# 6 min: longer than one ingress-nginx replica draining (hostPort, so the new
# pod waits for the old one's 300s termination grace) plus its start.
TIMEOUT=${SMOKE_TIMEOUT:-360}
exec 3>&1  # warnings from inside a check's $( ) still reach the log

# deploy.yml host key → Prometheus `instance` label.
declare -A instance=([gateway]=gateway-server [monitoring]=monitoring-server [media]=media-server
                     [git_k3s]=git-k3s-server [host_node]=host-node [ci_runners]='ci-runner-.*')
instances=$(for h in "$@"; do [ -n "${instance[$h]:-}" ] && echo "${instance[$h]}"; done | paste -sd'|' -)

# Each check prints why it failed on stdout and returns non-zero.

check_nodes() {
  kubectl get nodes -o json | jq -r '
    .items[] | .metadata.name as $name
    | ((.status.conditions // []) | map(select(.type == "Ready")) | last) as $ready
    | select(($ready.status // "Unknown") != "True")
    | "node \($name) is \($ready.status // "Unknown")"' | grep . && return 1
  return 0
}

check_workloads() {
  # Deployments/DaemonSets/StatefulSets with fewer ready replicas than wanted,
  # and pods stuck in a crash/pull loop.
  kubectl get deploy,ds,sts -A -o json | jq -r '.items[]
    | select((.status.readyReplicas // .status.numberReady // 0) < (.spec.replicas // .status.desiredNumberScheduled // 0))
    | "\(.kind) \(.metadata.namespace)/\(.metadata.name) not ready"' | grep . && return 1
  kubectl get pods -A -o json | jq -r '.items[] | .metadata as $m
    | (.status.containerStatuses // [])[] | select(.state.waiting.reason // "" | test("CrashLoopBackOff|ImagePullBackOff|ErrImagePull|CreateContainerConfigError"))
    | "pod \($m.namespace)/\($m.name): \(.state.waiting.reason)"' | grep . && return 1
  return 0
}

check_argocd() {
  # Health must be Healthy. OutOfSync is only reported: ArgoCD polls git, so
  # a fresh app push is OutOfSync for a few minutes by design.
  local apps new
  apps=$(kubectl -n argocd get applications -o json)
  # Off main, a new app is skipped: CI applies its Application from any
  # branch, but its path exists only once promoted (apps track main), so on
  # staging it can only be "app path does not exist". On main that fails.
  if [ "${GITHUB_REF_NAME:-}" != main ]; then
    new=$(jq -r '.items[] | select(any((.status.conditions // [])[]; .message | test("app path does not exist"))) | .metadata.name' <<< "$apps")
    for a in $new; do echo "ArgoCD app $a → skipped: path not on main yet (new app)" >&2; done
    apps=$(jq --arg new "$new" '.items |= map(select(.metadata.name as $n | ($new | split("\n") | index($n)) | not))' <<< "$apps")
  fi
  jq -r '.items[] | select(.status.sync.status != "Synced") | "::warning::ArgoCD app \(.metadata.name) is \(.status.sync.status)"' <<< "$apps" >&3
  jq -r '.items[] | select(.status.health.status != "Healthy") | "ArgoCD app \(.metadata.name) is \(.status.health.status)"' <<< "$apps" | grep . && return 1
  # ArgoCD can't read git (e.g. a rejected repo key): apps stay Healthy on
  # their old pods, but nothing syncs and Image Updater can't write back.
  jq -r '.items[] | .metadata.name as $n | (.status.conditions // [])[] | select(.type | test("ComparisonError|InvalidSpecError|SyncError")) | "ArgoCD app \($n): \(.type): \(.message | .[0:160])"' <<< "$apps" | grep . && return 1
  return 0
}

check_ingress() {
  # Every Ingress host, straight at ingress-nginx. 5xx or no answer = down;
  # anything else (200, a login redirect, Tempo's 404 on /) means the route
  # and the backend answer.
  # Off main, a host whose backend Service doesn't exist yet is skipped:
  # nginx_config deploys a new app's Ingress from any branch, but ArgoCD
  # creates its Service only from main, so on staging the new route has no
  # backend yet. On main the Service must exist (ArgoCD polls every 3 min,
  # well inside the retry window), so a missing one fails the check.
  local h ns svc code curl_status bad=0
  while IFS=$'\t' read -r h ns svc; do
    [ -n "$h" ] || continue
    if [ -n "$svc" ] && ! kubectl get service -n "$ns" "$svc" >/dev/null 2>&1; then
      if [ "${GITHUB_REF_NAME:-}" = main ]; then
        echo "https://$h/ → Service $ns/$svc missing"
        bad=1
      else
        echo "https://$h/ → skipped: Service $ns/$svc not deployed yet (ArgoCD syncs main)" >&2
      fi
      continue
    fi
    code=$(curl -sk -o /dev/null --max-time 10 --resolve "$h:443:$INGRESS_IP" -w '%{http_code}' "https://$h/")
    curl_status=$?
    if [ "$curl_status" -ne 0 ]; then
      echo "https://$h/ → curl failed (exit $curl_status)"
      bad=1
    elif [[ ! "$code" =~ ^[0-9]{3}$ ]]; then
      echo "https://$h/ → invalid HTTP status '$code'"
      bad=1
    elif (( 10#$code >= 500 )); then
      echo "https://$h/ → $code"
      bad=1
    fi
  done < <(kubectl get ingress -A -o json | jq -r '.items[] | .metadata.namespace as $ns | .spec.rules[]? | select(.host) | [.host, $ns, (.http.paths[0].backend.service.name // "")] | @tsv' | sort -u)
  return $bad
}

check_dns() {
  local s n ip bad=0
  for s in $DNS_SERVERS; do
    # The trusted LAN name (Let's Encrypt) and the old homelab.lan name.
    for n in grafana.lan.darkestserver.com grafana.homelab.lan; do
      ip=$(dig +short +time=3 +tries=1 @"$s" "$n" | tail -1)
      [ "$ip" = "$INGRESS_IP" ] || { echo "DNS $s: $n → '${ip:-no answer}'"; bad=1; }
    done
    [ -n "$(dig +short +time=3 +tries=1 @"$s" github.com)" ] || { echo "DNS $s: github.com does not resolve"; bad=1; }
  done
  return $bad
}

check_monitoring() {
  local bad=0
  curl -sf --max-time 5 -o /dev/null "$PROM/-/ready" || { echo "Prometheus not ready"; bad=1; }
  curl -sf --max-time 5 -o /dev/null "$AM/-/ready" || { echo "Alertmanager not ready"; bad=1; }
  # The query API, not /ready: /ready only turns 200 after it has been polled
  # for 15s (the pod's readiness probe does that).
  curl -sf --max-time 5 -o /dev/null "$LOKI/loki/api/v1/labels" || { echo "Loki query API not answering"; bad=1; }
  return $bad
}

check_targets() {
  # Scrape targets of the deployed hosts that are down.
  [ -n "$instances" ] || return 0
  curl -sf --max-time 5 "$PROM/api/v1/query" --data-urlencode "query=up{instance=~\"$instances\"} == 0" \
    | jq -r '.data.result[] | "target down: \(.metric.job) on \(.metric.instance)"' | grep . && return 1
  return 0
}

checks=(nodes workloads argocd ingress dns monitoring targets)
declare -A result=()
deadline=$((SECONDS + TIMEOUT))
pending=("${checks[@]}")
while :; do
  still=()
  for c in "${pending[@]}"; do
    if out=$("check_$c" 2>&1); then result[$c]=ok; else result[$c]=$out; still+=("$c"); fi
  done
  pending=("${still[@]}")
  [ "${#pending[@]}" -eq 0 ] || [ "$SECONDS" -ge "$deadline" ] && break
  echo "Waiting on: ${pending[*]} (retry in 5s)"
  sleep 5
done

{
  echo "### Smoke test (${*:-no hosts})"
  for c in "${checks[@]}"; do
    if [ "${result[$c]}" = ok ]; then echo "- ✅ $c"
    else echo "- ❌ $c"; sed 's/^/  - /' <<< "${result[$c]}"; fi
  done
} | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"

if [ "${#pending[@]}" -gt 0 ]; then
  echo "::error::Smoke test failed after ${TIMEOUT}s: ${pending[*]}"
  exit 1
fi
echo "Smoke test passed in ${SECONDS}s."

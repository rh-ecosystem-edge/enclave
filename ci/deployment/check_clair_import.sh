#!/bin/bash
# On the disposable Landing Zone, run the usual plugin playbook and inspect
# only its Clair command result. Ansible's JSON callback retains results even
# when the default callback would print only "changed" for a successful command.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
source "${SCRIPT_DIR}/../lib/output.sh"

working_dir=$1
vars_file=$2
export PATH="$working_dir/bin:$HOME/.local/bin:$PATH"
export KUBECONFIG="$working_dir/ocp-cluster/auth/kubeconfig"

if ! oc -n quay-enterprise rollout status deployment/registry-clair-app --timeout=300s >/dev/null 2>&1; then
    error "Clair deployment did not become ready."
    exit 1
fi

csv=$(oc -n quay-enterprise get subscription quay-operator -o jsonpath='{.status.installedCSV}' 2>/dev/null) || csv=
if [[ "$csv" =~ ^quay-operator\.v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    info "Installed Quay CSV: $csv"
else
    info "Installed Quay CSV unavailable."
fi

if images=$(oc -n quay-enterprise get pods -l quay-component=clair-app -o json 2>/dev/null |
    jq -r '.items[].status.containerStatuses[]?
        | select(.ready and (.image | test("(^|/)clair(-rhel[0-9]+)?[:@]")))
        | .imageID' 2>/dev/null); then
    while IFS= read -r image; do
        if [[ "$image" =~ (sha256:[a-f0-9]{64})$ ]]; then
            info "Running Clair image digest: ${BASH_REMATCH[1]}"
        fi
    done <<< "$images"
fi

# Keep the callback document out of the console and the deployment artifacts.
umask 077
capture=$(mktemp)
trap 'rm -f -- "$capture"' EXIT

playbook_rc=0
ANSIBLE_STDOUT_CALLBACK=ansible.posix.json ANSIBLE_CALLBACKS_ENABLED=ansible.posix.json ANSIBLE_LOG_PATH=/dev/null \
    ansible-playbook playbooks/deploy-plugin.yaml -e "@$vars_file" -e plugin_name=clair-import >"$capture" 2>/dev/null ||
    playbook_rc=$?

# ClairCore logs "update imported" after the DB write succeeds. Ansible
# captures Clair's JSON records alongside curl's text on stderr. Require a
# positive record count so a fingerprint skip or empty archive cannot pass.
# The preceding export uses argv and reports an array, unlike the shell import.
# https://github.com/quay/claircore/blob/v1.5.50/libvuln/updates.go
outcome=$(jq -er '
    [.plays[].tasks[]
        | select(.task.path | test("(^|/)plugins/clair-import/tasks/deploy\\.yaml:[0-9]+$"))
        | .hosts.localhost
        | select(.cmd? | strings | contains("/usr/bin/clairctl --config /clair/config.yaml import-updaters "))
    ] as $results
    | if ($results | length) != 1 or $results[0].rc != 0
         or $results[0].skipped == true or $results[0].failed == true then
          "missing-success"
      elif any($results[0].stderr_lines[]? | fromjson? | objects;
          .msg == "update imported"
          and ([.vuln_count, .enrichment_count]
               | all(type == "number" and . >= 0 and floor == .) and add > 0)) then
          "imported"
      else
          "no-update"
      end
' "$capture" 2>/dev/null) || outcome=unavailable

if [[ "$outcome" != imported ]] || (( playbook_rc != 0 )); then
    error "Clair verification failed: $outcome (playbook exit $playbook_rc)."
    exit 1
fi
success "Clair import-updaters returned zero and confirmed a nonempty update."

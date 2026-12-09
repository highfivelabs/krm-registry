#!/usr/bin/env bash
# What terraform_kinds.py reads of the upstream operators, at the pins the
# extension repositories record: Config Connector's checkout (--kcc), and the
# CRDs of ACK's controllers and ASO (--crds). Everything fetched is public.
# Needs git and curl.
#
#   hack/fetch-upstream-crds.sh <folder holding the repositories> <output folder>
set -euo pipefail
repos="$1" out="$2"
kcc_ref="${KCC_REF:-v1.160.0}"
mkdir -p "$out/crds/aso"

[ -d "$out/kcc" ] || git clone -q --depth 1 --branch "$kcc_ref" https://github.com/GoogleCloudPlatform/k8s-config-connector.git "$out/kcc"

# at url ref into: a sparse checkout of helm/crds.
at() {
  git init -q "$3"
  git -C "$3" remote add origin "$1"
  git -C "$3" sparse-checkout set helm/crds
  git -C "$3" fetch -q --depth 1 --filter=blob:none origin "$2" || return 1
  git -C "$3" checkout -q FETCH_HEAD
}
sources() { git -C "$repos/$1" show origin/main:docs/coverage/sources.yaml; }

# sources.yaml lists each controller's commit, then its release, then its repo.
sources ack-extensions |
  awk '$1 == "-" && $2 == "commit:" { c = $3 } $1 == "release:" { r = $2 }
    $1 == "repo:" && $2 ~ /-controller$/ { print $2, c, r }' |
  while read -r repo commit release; do
    [ -d "$out/crds/$repo" ] && continue
    url="https://github.com/aws-controllers-k8s/$repo.git"
    # A pinned commit its repository no longer holds: the release it was.
    at "$url" "$commit" "$out/crds/$repo" </dev/null 2>/dev/null ||
      { rm -rf "${out:?}/crds/$repo" && at "$url" "refs/tags/$release" "$out/crds/$repo" </dev/null; }
  done

aso="$(sources aso-extensions | awk '$1 == "nearestRelease:" { print $2; exit }')"
curl -fsSL "https://github.com/Azure/azure-service-operator/releases/download/$aso/azureserviceoperator_customresourcedefinitions_$aso.yaml" \
  >"$out/crds/aso/crds.yaml"

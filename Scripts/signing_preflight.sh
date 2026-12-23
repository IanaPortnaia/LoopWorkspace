#!/bin/bash
# Keep preflight identities out of the replay tests and release lane. Fastlane
# setup_ci still manages Match's read-only mode and its own temporary keychain.
set -eo pipefail

export FL_SETUP_CI_SET_DEFAULT_KEYCHAIN=false
export FL_SETUP_CI_KEYCHAIN_NAME="loop_preflight_${GITHUB_RUN_ID:?}_${GITHUB_RUN_ATTEMPT:?}"
keychain="$HOME/Library/Keychains/$FL_SETUP_CI_KEYCHAIN_NAME"
if [[ -e "$keychain" || -e "$keychain-db" || -n "${MATCH_KEYCHAIN_NAME+x}" ]]; then
  echo "::error::Expected a fresh Fastlane preflight keychain."
  exit 1
fi

discard_identity() {
  if [[ -f "$keychain-db" ]]; then
    security delete-keychain "$keychain-db"
  elif [[ -f "$keychain" ]]; then
    security delete-keychain "$keychain"
  fi
}
trap discard_identity EXIT

bash Scripts/validate_fastlane_secrets.sh
discard_identity
bash Scripts/check_certificates.sh --renew-if-authorized
discard_identity
trap - EXIT

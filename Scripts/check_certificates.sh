#!/bin/bash
# Match can fail when a certificate has expired. Never infer renewal from that
# failure: only a fresh Apple status check and the repository policy can allow it.
set -eo pipefail

enabled=false
forced=false
[[ "${ENABLE_NUKE_CERTS:-}" == [Tt][Rr][Uu][Ee] ]] && enabled=true
[[ "${FORCE_NUKE_CERTS:-}" == [Tt][Rr][Uu][Ee] ]] && forced=true
status_file=fastlane/new_certificate_needed.txt
if [[ -e "$status_file" || -L "$status_file" ]]; then
  echo "::error::Unexpected pre-existing certificate status file."
  exit 1
fi

match_failed=false
bundle exec fastlane certs || match_failed=true
bundle exec fastlane check_and_renew_certificates
if [[ ! -f "$status_file" || -L "$status_file" ]]; then
  echo "::error::Fastlane did not write a certificate status."
  exit 1
fi
status=$(cat "$status_file")
if [[ "$status" != true && "$status" != false ]]; then
  echo "::error::Invalid certificate status. Refusing to proceed."
  exit 1
fi
if [[ "$status" == true && "$enabled" != true ]]; then
  echo "::error::A new certificate is needed but renewal is disabled."
  exit 1
fi
if [[ "$forced" == true ]]; then
  echo "::warning::Certificate revocation was explicitly forced by FORCE_NUKE_CERTS."
elif [[ "$status" == false && "$match_failed" == true ]]; then
  echo "::error::Match failed but another valid certificate exists. Check Match-Secrets. No renewal authorized."
  exit 1
fi
# The standalone maintenance workflow uses a separate renewal job. Only the
# single-runner build requests inline renewal, under the same policy.
if [[ "${1:-}" == --renew-if-authorized ]]; then
  if [[ ("$status" == true && "$enabled" == true) || "$forced" == true ]]; then
    bundle exec fastlane nuke_certs
    bundle exec fastlane certs
    echo "::warning::Distribution certificates and TestFlight profiles were revoked and recreated. Check other apps using this team."
  fi
else
  echo "new_certificate_needed=$status" >> "$GITHUB_OUTPUT"
fi

#!/bin/bash
# Called by both Validate Secrets and the single-Mac build.
set -eo pipefail

# Validate TEAMID
if [ -z "$TEAMID" ]; then
  failed=true
  echo "::error::The TEAMID secret is unset or empty. Set it and try again."
elif [ ${#TEAMID} -ne 10 ]; then
  failed=true
  echo "::error::The TEAMID secret is set but has wrong length. Verify that it is set correctly and try again."
elif ! [[ $TEAMID =~ ^[A-Z0-9]+$ ]]; then
  failed=true
  echo "::error::The TEAMID secret is set but invalid. Verify that it is set correctly (only uppercase letters and numbers) and try again."
fi

# Validate MATCH_PASSWORD
if [ -z "$MATCH_PASSWORD" ]; then
  failed=true
  echo "::error::The MATCH_PASSWORD secret is unset or empty. Set it and try again."
fi

# Validate FASTLANE_ISSUER_ID, FASTLANE_KEY_ID, and FASTLANE_KEY
FASTLANE_KEY_ID_PATTERN='^[A-Z0-9]+$'
FASTLANE_ISSUER_ID_PATTERN='^\{?[A-F0-9a-f]{8}-[A-F0-9a-f]{4}-[A-F0-9a-f]{4}-[A-F0-9a-f]{4}-[A-F0-9a-f]{12}\}?$'

if [ -z "$FASTLANE_ISSUER_ID" ] || [ -z "$FASTLANE_KEY_ID" ] || [ -z "$FASTLANE_KEY" ]; then
  failed=true
  [ -z "$FASTLANE_ISSUER_ID" ] && echo "::error::The FASTLANE_ISSUER_ID secret is unset or empty. Set it and try again."
  [ -z "$FASTLANE_KEY_ID"    ] && echo "::error::The FASTLANE_KEY_ID secret is unset or empty. Set it and try again."
  [ -z "$FASTLANE_KEY"       ] && echo "::error::The FASTLANE_KEY secret is unset or empty. Set it and try again."
elif [ ${#FASTLANE_KEY_ID} -ne 10 ]; then
  failed=true
  echo "::error::The FASTLANE_KEY_ID secret is set but has wrong length. Verify that you copied it correctly from the 'Keys' tab at https://appstoreconnect.apple.com/access/integrations/api and try again."
elif ! [[ $FASTLANE_KEY_ID =~ $FASTLANE_KEY_ID_PATTERN ]]; then
  failed=true
  echo "::error::The FASTLANE_KEY_ID secret is set but invalid. Verify that you copied it correctly from the 'Keys' tab at https://appstoreconnect.apple.com/access/integrations/api and try again."
elif ! [[ $FASTLANE_ISSUER_ID =~ $FASTLANE_ISSUER_ID_PATTERN ]]; then
  failed=true
  echo "::error::The FASTLANE_ISSUER_ID secret is set but invalid. Verify that you copied it correctly from the 'Keys' tab at https://appstoreconnect.apple.com/access/integrations/api and try again."
elif ! printf '%s\n' "$FASTLANE_KEY" | openssl pkcs8 -nocrypt >/dev/null; then
  failed=true
  echo "::error::The FASTLANE_KEY secret is set but invalid. Verify that you copied it correctly from the API Key file (*.p8) you downloaded and try again."
fi

if [[ -n "${failed:-}" ]]; then
  exit 2
fi

log=$(mktemp)
trap 'rm -f "$log"' EXIT
if ! bundle exec fastlane validate_secrets 2>&1 | tee "$log"; then
  if grep -q "Couldn't decrypt the repo" "$log"; then
    echo "::error::Unable to decrypt Match-Secrets. Verify MATCH_PASSWORD."
  elif grep -q -e "required agreement" -e "license agreement" "$log"; then
    echo "::error::Check the developer license agreement at https://developer.apple.com/account."
  elif grep -q -e "Your certificate .* is not valid" -e "No code signing identity found and cannot create a new one because you enabled" "$log"; then
    # Match runs read-only in this lane. Only certificate setup may resolve this.
    echo "::notice::Missing or expired signing identity. Certificate setup is required."
    exit 0
  else
    echo "::error::Unexpected Fastlane validation failure. Not proceeding to certificate setup."
  fi
  exit 2
fi

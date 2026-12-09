#!/bin/bash
# Keep asking Oracle for a free ARM server (VM.Standard.A1.Flex) until one is free, then print its IP.
#
#   bash deploy/oci-retry.sh
#
# Runs on your Mac with the OCI CLI set up (see "If Oracle says out of capacity" in deploy/ORACLE.md).
# It keeps the Mac awake while it runs (caffeinate), tries every 2-3 minutes (random spacing, so Oracle
# doesn't rate-limit it), backs off further if Oracle still says "too many requests", and stops as soon as
# the server launches. Press Ctrl+C to stop it yourself.
#
# It asks for 1 OCPU / 6 GB by default: smaller requests fit into free capacity more often, and you can
# resize to 2 OCPU / 12 GB later from the console (stop the server, Edit shape). It only ever asks for an
# Always Free shape (A1.Flex, at most 2 OCPUs and 12 GB, 50 GB boot disk), and it refuses to run if you already have an A1 server, so it can't take you past the free allowance.
#
# Settings (all optional; it finds the rest itself):
#   SSH_KEY=~/.ssh/oracle.pub   the public key to put on the server
#   SUBNET_ID=ocid1.subnet...   which subnet, if you have more than one
#   OCPUS=1 MEMORY_GB=6         size (default 1/6; can't go above the free limit of 2/12)
#   WAIT_S=150                  average seconds between tries (each wait is WAIT_S +/- 30s)

set -u

OCI="${OCI_BIN:-oci}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/oracle.pub}"
OCPUS="${OCPUS:-1}"
MEMORY_GB="${MEMORY_GB:-6}"
WAIT_S="${WAIT_S:-150}"
NAME="${NAME:-llm-gateway}"
SHAPE="VM.Standard.A1.Flex"
BOOT_GB=50

say() { printf '%s  %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }

# Keep the Mac awake for as long as this runs (re-run ourselves under caffeinate once).
if [ "$(uname)" = "Darwin" ] && [ -z "${UNDER_CAFFEINATE:-}" ] && command -v caffeinate >/dev/null; then
  UNDER_CAFFEINATE=1 exec caffeinate -ims /bin/bash "$0" "$@"
fi

# ---------- guardrails: never ask for anything outside Always Free ----------
case "$OCPUS$MEMORY_GB$WAIT_S" in *[!0-9]*) die "OCPUS, MEMORY_GB and WAIT_S must be whole numbers" ;; esac
[ "$OCPUS" -ge 1 ] && [ "$OCPUS" -le 2 ] || die "OCPUS must be 1 or 2 (the Always Free limit is 2)"
[ "$MEMORY_GB" -ge 1 ] && [ "$MEMORY_GB" -le 12 ] || die "MEMORY_GB must be 1-12 (the Always Free limit is 12)"
[ "$WAIT_S" -ge 60 ] || die "WAIT_S must be at least 60, or Oracle starts saying too many requests"

command -v "$OCI" >/dev/null || die "the OCI CLI isn't installed. Run: brew install oci-cli"
[ -f "$SSH_KEY" ] || die "no SSH public key at $SSH_KEY. Make one with: ssh-keygen -t ed25519 -f ~/.ssh/oracle -N \"\""
case "$SSH_KEY" in *.pub) ;; *) die "SSH_KEY must be the PUBLIC key (the file ending in .pub)" ;; esac

CONFIG="${OCI_CLI_CONFIG_FILE:-$HOME/.oci/config}"
[ -f "$CONFIG" ] || die "no OCI config at $CONFIG. Follow the API key steps in deploy/ORACLE.md first."
TENANCY=$(sed -n 's/^tenancy *= *//p' "$CONFIG" | head -1 | tr -d '[:space:]')
[ -n "$TENANCY" ] || die "couldn't read tenancy= from $CONFIG"

say "Checking that the OCI CLI can sign in..."
"$OCI" iam availability-domain list --compartment-id "$TENANCY" >/dev/null 2>/tmp/oci-retry.err \
  || die "the OCI CLI can't sign in: $(head -c 400 /tmp/oci-retry.err)"

# Every availability domain in the region; tries rotate through them (Toronto has just one).
ADS=$("$OCI" iam availability-domain list --compartment-id "$TENANCY" --query 'data[].name' --raw-output \
  | grep -o '[A-Za-z0-9]*:[A-Z0-9-]*-AD-[0-9]*')
AD_COUNT=$(printf '%s\n' "$ADS" | grep -c .)
[ "$AD_COUNT" -ge 1 ] || die "couldn't find an availability domain"

# Sleep WAIT_S give or take 30 seconds, so tries don't land on a fixed beat.
pause() { sleep $(( $1 - 30 + RANDOM % 61 )); }

# The id of any A1 server that isn't terminated, or nothing.
find_a1() {
  "$OCI" compute instance list --compartment-id "$TENANCY" --all \
    --query "data[?shape=='$SHAPE' && \"lifecycle-state\"!='TERMINATED' && \"lifecycle-state\"!='TERMINATING'] | [0].id" \
    --raw-output 2>/dev/null | grep -o 'ocid1\.instance[^" ]*' | head -1
}

success() {
  instance="$1"
  "$OCI" compute instance get --instance-id "$instance" --wait-for-state RUNNING --max-wait-seconds 900 >/dev/null 2>&1
  ip=$("$OCI" compute instance list-vnics --instance-id "$instance" --query 'data[0]."public-ip"' --raw-output)
  printf '\n'
  say "Got it after $attempt tries."
  printf '\n  Public IP: %s\n\n  Log in with:  ssh -i %s ubuntu@%s\n\n' "$ip" "${SSH_KEY%.pub}" "$ip"
  printf '  Next: deploy/ORACLE.md step 3 (open ports 80 and 443).\n\n'
  command -v osascript >/dev/null && osascript -e "display notification \"Public IP $ip\" with title \"Oracle server is ready\"" 2>/dev/null
  exit 0
}

[ -z "$(find_a1)" ] || die "you already have an A1 server. Look under Compute > Instances; a second one could go past the free limit."

if [ -z "${SUBNET_ID:-}" ]; then
  subnets=$("$OCI" network subnet list --compartment-id "$TENANCY" --all \
    --query 'data[?"lifecycle-state"==`AVAILABLE`].id' --raw-output | tr -d '[]", ' | grep -v '^$')
  count=$(printf '%s\n' "$subnets" | grep -c .)
  [ "$count" -ge 1 ] || die "no subnet found. Create the network once in the console (deploy/ORACLE.md step 2)."
  [ "$count" -eq 1 ] || die "you have $count subnets; pick one: SUBNET_ID=<ocid> bash deploy/oci-retry.sh
$subnets"
  SUBNET_ID="$subnets"
fi

IMAGE_ID=$("$OCI" compute image list --compartment-id "$TENANCY" --all \
  --operating-system "Canonical Ubuntu" --operating-system-version "24.04" --shape "$SHAPE" \
  --sort-by TIMECREATED --sort-order DESC \
  --query 'data[?!contains("display-name", `Minimal`)] | [0].id' --raw-output)
[ -n "$IMAGE_ID" ] && [ "$IMAGE_ID" != "null" ] || die "couldn't find the Ubuntu 24.04 ARM image"

say "Asking for $SHAPE ($OCPUS OCPU, $MEMORY_GB GB, ${BOOT_GB} GB disk) in: $(printf '%s ' $ADS)"
say "Subnet $SUBNET_ID"
say "Image  $IMAGE_ID"
say "Trying every ~$((WAIT_S / 60))-$(((WAIT_S + 59) / 60)) min. Leave this window open and the charger in. Ctrl+C stops it."

attempt=0
backoff=300   # wait after a "too many requests": doubles each time (up to 20 min), halves after other answers
while :; do
  attempt=$((attempt + 1))
  AD=$(printf '%s\n' "$ADS" | sed -n "$(( (attempt - 1) % AD_COUNT + 1 ))p")
  # If an earlier try created the server after all (say the wait timed out), don't make a second one.
  if [ $attempt -gt 1 ] && found=$(find_a1) && [ -n "$found" ]; then
    success "$found"
  fi
  out=$("$OCI" compute instance launch \
    --compartment-id "$TENANCY" \
    --availability-domain "$AD" \
    --display-name "$NAME" \
    --shape "$SHAPE" \
    --shape-config "{\"ocpus\": $OCPUS, \"memoryInGBs\": $MEMORY_GB}" \
    --image-id "$IMAGE_ID" \
    --boot-volume-size-in-gbs "$BOOT_GB" \
    --subnet-id "$SUBNET_ID" \
    --assign-public-ip true \
    --ssh-authorized-keys-file "$SSH_KEY" \
    --wait-for-state RUNNING --max-wait-seconds 900 \
    --query 'data.id' --raw-output 2>&1)
  status=$?

  if [ $status -eq 0 ] && printf '%s' "$out" | grep -q 'ocid1.instance'; then
    success "$(printf '%s\n' "$out" | grep -o 'ocid1\.instance[^" ]*' | head -1)"
  fi
  # Anything that might have created a server goes back through find_a1 at the top of the loop.

  case "$out" in
    *"ut of host capacity"* | *"ut of capacity"* | *OutOfCapacity*)
      backoff=$(( backoff / 2 < 300 ? 300 : backoff / 2 ))
      say "Try $attempt: Oracle is out of ARM capacity in ${AD##*:}. Trying again in ~$((WAIT_S / 60)) min." ; pause "$WAIT_S" ;;
    *TooManyRequests* | *'"status": 429'*)
      say "Try $attempt: Oracle says too many requests. Waiting $((backoff / 60)) minutes." ; pause "$backoff"
      backoff=$(( backoff * 2 > 1200 ? 1200 : backoff * 2 )) ;;
    *LimitExceeded* | *QuotaExceeded*)
      die "Oracle says this would go past your limits, so nothing was created: $(printf '%s' "$out" | head -c 400)" ;;
    *InternalError* | *"status\": 5"* | *"timed out"* | *"Connection"*)
      say "Try $attempt: temporary Oracle or network error. Trying again in ~$((WAIT_S / 60)) min." ; pause "$WAIT_S" ;;
    *)
      die "unexpected answer from Oracle, so I stopped instead of guessing:
$(printf '%s' "$out" | head -c 1200)" ;;
  esac
done

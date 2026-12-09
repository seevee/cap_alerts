#!/usr/bin/env bash
# Copy the integration to a Home Assistant running on another machine and
# restart it, for trying a change against a live instance.
#
# Env:  HA_DEV_SSH          ssh target, e.g. user@host
#       HA_DEV_CONFIG       Home Assistant's config directory on that host
#       HA_DEV_RSYNC_PATH   optional, rsync on the far side, e.g.
#                           "sudo -n rsync" when the directory is root-owned
#       HA_DEV_RESTART_CMD  optional, run on that host afterwards, e.g.
#                           "sudo -n docker restart <container>". Unset: the
#                           files are copied and the restart is yours
#       RSYNC_RSH           optional, read by rsync itself and reused here for
#                           the restart: the ssh command, e.g.
#                           "ssh -i ~/.ssh/some_key"
#
# --delete is scoped to custom_components/cap_alerts/ on the far side, so a
# file removed here is removed there and nothing else is touched.
set -euo pipefail

: "${HA_DEV_SSH:?set HA_DEV_SSH to the ssh target, e.g. user@host}"
: "${HA_DEV_CONFIG:?set HA_DEV_CONFIG to the config directory on that host}"

cd "$(dirname "$0")/.."

rsync -a --delete --exclude=__pycache__ \
  ${HA_DEV_RSYNC_PATH:+--rsync-path="$HA_DEV_RSYNC_PATH"} \
  custom_components/cap_alerts/ \
  "$HA_DEV_SSH:$HA_DEV_CONFIG/custom_components/cap_alerts/"
echo "deployed to $HA_DEV_SSH:$HA_DEV_CONFIG/custom_components/cap_alerts/"

if [[ -n "${HA_DEV_RESTART_CMD:-}" ]]; then
  # shellcheck disable=SC2086  # RSYNC_RSH is a command line, split on purpose
  ${RSYNC_RSH:-ssh} "$HA_DEV_SSH" "$HA_DEV_RESTART_CMD"
else
  echo "HA_DEV_RESTART_CMD is unset: restart Home Assistant to load the change"
fi

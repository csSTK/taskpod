#!/usr/bin/env bash
# Stands in for beads (`bd`) in the wavework pipeline tests. Records every call.
echo "bd $*" >> /out/bd-calls
case "$1" in
  bootstrap) [ "${FAKE_BD_BOOTSTRAP:-ok}" = ok ] || exit 1; echo "Synced database" ;;
  show)      [ -f /tmp/fake-epic ] && [ "$2" = "$(cat /tmp/fake-epic)" ] || exit 1
             status="$(cat /tmp/fake-epic-status 2>/dev/null || echo open)"
             jq -cn --arg id "$2" --arg s "$status" '[{id:$id,status:$s,issue_type:"epic"}]' ;;
  dolt)      [ "$2" = push ] && echo "Push complete." ;;
esac

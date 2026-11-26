#!/usr/bin/env bash
# Stands in for beads (`bd`) in the wavework pipeline tests. Records every call.
echo "bd $*" >> /out/bd-calls
case "$1" in
  bootstrap) [ "${FAKE_BD_BOOTSTRAP:-ok}" = ok ] || exit 1; echo "Synced database" ;;
  show)      [ -f /tmp/fake-epic ] && [ "$2" = "$(cat /tmp/fake-epic)" ] || exit 1
             status="$(cat /tmp/fake-epic-status 2>/dev/null || echo open)"
             jq -cn --arg id "$2" --arg s "$status" '[{id:$id,title:"Discount epic",status:$s,issue_type:"epic"}]' ;;
  # `list --parent <epic> --all --brief --limit 0 --json`, shaped like beads 1.3.4's output.
  list)      cat /tmp/fake-beads.json 2>/dev/null || echo '[]' ;;
  dolt)      [ "$2" = push ] && echo "Push complete." ;;
esac

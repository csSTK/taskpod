#!/usr/bin/env bash
# Stands in for beads (`bd`) in the wavework pipeline tests. Records every call.
#
# Two modes. With /tmp/fake-bd/ (one <id>.json per bead, with `parent`, `issue_type`, `status`
# and `dependencies` as `bd show` prints them), show, list --parent and close work on that store.
# Without it, the older single-epic fake: /tmp/fake-epic, /tmp/fake-epic-status, /tmp/fake-beads.json.
echo "bd $*" >> /out/bd-calls
store=/tmp/fake-bd
case "$1" in
  bootstrap) [ "${FAKE_BD_BOOTSTRAP:-ok}" = ok ] || exit 1; echo "Synced database" ;;
  # FAKE_BD_SHOW=skew: the tracker was migrated by a newer beads version.
  show)      [ "${FAKE_BD_SHOW:-}" != skew ] || { echo "Error: schema version mismatch: database is at v74, binary knows up to v66" >&2; echo "Hint: upgrade bd" >&2; exit 1; }
             if [ -d "$store" ]; then
               [ -f "$store/$2.json" ] || exit 1
               jq -c '[.]' "$store/$2.json"; exit 0
             fi
             [ -f /tmp/fake-epic ] && [ "$2" = "$(cat /tmp/fake-epic)" ] || exit 1
             status="$(cat /tmp/fake-epic-status 2>/dev/null || echo open)"
             jq -cn --arg id "$2" --arg s "$status" '[{id:$id,title:"Discount epic",status:$s,issue_type:"epic"}]' ;;
  # `list --parent <epic> --all --brief --limit 0 --json`, shaped like the output of beads 1.4.2.
  # FAKE_BD_LIST=fail-later: fails once a next-task session has run.
  list)      [ "${FAKE_BD_LIST:-}" != fail-later ] || [ ! -f /out/nt-open-kids ] || { echo "database is locked" >&2; exit 1; }
             if [ -d "$store" ]; then
               parent=""; shift
               while [ $# -gt 0 ]; do [ "$1" = --parent ] && parent="$2"; shift; done
               # bd list prints dependencies as {depends_on_id, type}, bd show as {id, dependency_type}.
               jq -s -c --arg p "$parent" '[.[] | select(.parent == $p)
                 | .dependencies |= map({depends_on_id: .id, type: .dependency_type})]' "$store"/*.json
               exit 0
             fi
             cat /tmp/fake-beads.json 2>/dev/null || echo '[]' ;;
  close)     [ -f "$store/$2.json" ] || exit 1
             # Like the real one: refuses while a bead it depends on is open.
             for dep in $(jq -r '.dependencies[]? | select(.dependency_type == "blocks") | .id' "$store/$2.json"); do
               [ "$(jq -r .status "$store/$dep.json" 2>/dev/null || echo closed)" = closed ] || exit 1
             done
             jq -c '.status = "closed"' "$store/$2.json" > "$store/$2.next" && mv "$store/$2.next" "$store/$2.json" ;;
  # For beads-sync.mjs: no bead differs; a merge with BEADS_DIR set is its rehearsal on a copy.
  diff)      echo "[]" ;;
  where)     jq -cn --arg p "${BEADS_DIR:-$PWD/.beads}" '{path: $p}' ;;
  export)    : > "${!#}" ;;
  vc)        [ -n "${BEADS_DIR:-}" ] || touch /out/bd-merged ;;
  dolt)      [ "${FAKE_BD_PUSH:-}" != hang ] || { touch /out/claude-started; sleep 600; }
             # FAKE_BD_PUSH=behind: someone else pushed first, so a pull has to come before the push.
             # FAKE_BD_PUSH=conflict: and that pull conflicts until the published side was merged.
             case "$2:${FAKE_BD_PUSH:-}" in
               push:behind|push:conflict) [ -f /out/bd-pulled ] || { echo "hint: 'dolt pull ...') before pushing again."; exit 1; } ;;
               pull:conflict) [ -f /out/bd-merged ] || { echo "Error: merge conflicts in issues require operator resolution"; exit 1; } ;;
             esac
             [ "$2" != pull ] || touch /out/bd-pulled
             echo "$2 complete." ;;
esac

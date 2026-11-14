# Maps Claude Code stream-json output to a Taskpod result code (BUILD_SPEC 10.3).
# Usage: jq -nR -r -f result.jq < claude.jsonl
# Prints: <code>\t<summary>. Decided from the final result event, never from the exit code.
#
# Confirmed against real CLI output (runner/tests/fixtures): ok, max_turns, token_rejected.
# plan_limit is provisional until a real limit hit is captured; see DECISIONS.md.

[inputs | fromjson? | select(type == "object")] as $events
| ($events | map(select(.type == "result")) | last) as $r
| ($events | map(select(.type == "rate_limit_event")) | last | .rate_limit_info.status // null) as $limit
| ($r.result // "" | if type == "string" then . else tostring end) as $text
| (if $r == null then "error"
   elif $r.subtype == "error_max_turns" or $r.terminal_reason == "max_turns" then "max_turns"
   elif $r.is_error != true then "ok"
   elif $r.api_error_status == 401 or $r.api_error_status == 403 then "token_rejected"
   elif $r.api_error_status == 429 or $limit == "rejected"
        or ($text | test("usage limit|limit reached"; "i")) then "plan_limit"
   else "error" end) as $code
| "\($code)\t\($text | gsub("[\t\r]"; " "))"

# Maps Claude Code stream-json output to a Taskpod result code (BUILD_SPEC 10.3).
# Usage: jq -nR -r -f result.jq < claude.jsonl
# Prints the code on the first line and the summary (last assistant text) after it.
# Decided from the final events, never from the exit code.
#
# Primary signal: the `error` field the CLI sets on its API error message
# (`is_api_error_message: true`). Its values come from a fixed set in the CLI
# (authentication_failed, oauth_org_not_allowed, account_on_hold, billing_error,
# rate_limit, overloaded, ...). HTTP status and text are fallbacks.
#
# Confirmed with real runs (runner/tests/fixtures): ok, max_turns, token_rejected.
# plan_limit: confirmed from the CLI 2.1.311 source, not yet from a real limit hit (DECISIONS.md).

def transient: (.apiErrorIsTransient // .api_error_is_transient // false) == true;

[inputs | fromjson? | select(type == "object")] as $events
| ($events | map(select(.type == "result")) | last) as $r
| ($events | map(select(.type == "assistant" and .is_api_error_message == true)) | last) as $api
| ($api.error // null) as $kind
| ($events | map(select(.type == "rate_limit_event")) | last | .rate_limit_info.status // null) as $limit
| ($r.result // "" | if type == "string" then . else tostring end) as $text
| (if $r == null then "error"
   elif $r.subtype == "error_max_turns" or $r.terminal_reason == "max_turns" then "max_turns"
   elif $r.is_error != true then "ok"
   elif $kind == "authentication_failed" or $kind == "oauth_org_not_allowed" or $kind == "account_on_hold"
        then "token_rejected"
   elif ($kind == "rate_limit" or $kind == "billing_error") and ($api | transient | not) then "plan_limit"
   elif $kind != null then "error"
   elif $r.api_error_status == 401 or $r.api_error_status == 403 then "token_rejected"
   elif $limit == "rejected" or ($text | test("usage limit reached|weekly usage limit|usage credit limit"; "i"))
        then "plan_limit"
   else "error" end) as $code
| "\($code)\n\($text | gsub("\r"; ""))"

# When a rejected plan limit resets, from Claude Code stream-json output (BUILD_SPEC 10.3).
# Usage: jq -nR -f resets.jq < claude.jsonl
# Prints unix epoch seconds, or nothing when the output does not say.
#
# Sources, in order:
# - `resetsAt` (epoch seconds, optional) of the last rejected `rate_limit_event`. Confirmed in the
#   CLI 2.1.332 source (SDK rate_limit_info schema), not yet from a real limit hit (DECISIONS.md).
# - the latest `resetsAt` among that event's rejected `unifiedWindows`.
# - the older "Claude AI usage limit reached|<epoch>" result text.
# "resets 6pm" text alone gives no date or time zone and is not used.

[inputs | fromjson? | select(type == "object")] as $events
| ($events | map(select(.type == "rate_limit_event") | .rate_limit_info | objects
                 | select(.status == "rejected"))) as $rejected
| ($events | map(select(.type == "result")) | last | .result // "" | tostring) as $text
| ( ($rejected | last | .resetsAt? | numbers)
    // ([$rejected[] | .unifiedWindows? | objects | .[] | objects
         | select(.status == "rejected") | .resetsAt | numbers] | max)
    // ($text | capture("usage limit reached\\|(?<t>[0-9]{9,11})"; "i") | .t | tonumber)
  )
| numbers | floor

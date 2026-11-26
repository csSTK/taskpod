# Usage figures of one Claude Code session (BUILD_SPEC 10.3), from its stream-json output.
# Usage: jq -nR -c -f usage.jq < claude.jsonl
# Prints one compact object; entrypoint.sh adds up the sessions of an attempt (sum_usage).
#
# From the final `result` event (fields checked in the CLI source, DECISIONS.md "Usage figures"):
#   num_turns, duration_ms, total_cost_usd (Claude Code's estimate at API list prices, not a bill)
#   and modelUsage: per model inputTokens, outputTokens, cacheReadInputTokens,
#   cacheCreationInputTokens. modelUsage covers the main loop, sub-agents (Agent tool) and internal
#   calls; the result's own `usage` covers the main loop only, so it is not used.
# A session without them (stopped at the time limit, SIGTERM, crash) is estimated from its
# assistant messages, each message id counted once: tokens of the calls that finished (sub-agents
# included), turns of the main loop, and a cost only when a result event without modelUsage
# carried one. It is marked `partial`.

def n: if type == "number" then . else 0 end;
def sum(f): [.[] | f | n] | add // 0;

reduce (inputs | fromjson? | select(type == "object" and (.type == "result" or .type == "assistant"))) as $e
  ({result: null, msgs: {}};
   if $e.type == "result" then .result = $e
   elif ($e.message.usage | type) == "object" and ($e.message.id | type) == "string"
        and $e.is_api_error_message != true then
     .msgs[$e.message.id] = {main: ($e.parent_tool_use_id == null), model: $e.message.model, u: $e.message.usage}
   else . end)
| .result as $r
| if ($r | type) == "object" and ($r.modelUsage | type) == "object" then
    [$r.modelUsage | to_entries[] | .value + {model: .key}] as $m
    | {sessions: 1,
       turns: ($r.num_turns | n),
       peak_turns: ($r.num_turns | n),
       input_tokens: ($m | sum(.inputTokens)),
       output_tokens: ($m | sum(.outputTokens)),
       cache_read_tokens: ($m | sum(.cacheReadInputTokens)),
       cache_creation_tokens: ($m | sum(.cacheCreationInputTokens)),
       cost_usd: (if ($r.total_cost_usd | type) == "number" then $r.total_cost_usd else null end),
       models: [$m[].model],
       claude_ms: ($r.duration_ms | n)}
  else
    [.msgs[]] as $msgs
    | (if ($r.num_turns | type) == "number" then $r.num_turns else [$msgs[] | select(.main)] | length end) as $turns
    | {sessions: 1,
       turns: $turns,
       peak_turns: $turns,
       input_tokens: ($msgs | sum(.u.input_tokens)),
       output_tokens: ($msgs | sum(.u.output_tokens)),
       cache_read_tokens: ($msgs | sum(.u.cache_read_input_tokens)),
       cache_creation_tokens: ($msgs | sum(.u.cache_creation_input_tokens)),
       cost_usd: (if ($r.total_cost_usd | type) == "number" then $r.total_cost_usd else null end),
       models: ([$msgs[].model | select(type == "string" and . != "<synthetic>")] | unique),
       claude_ms: ($r.duration_ms | n),
       partial: true}
  end

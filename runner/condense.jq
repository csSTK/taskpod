# Turns Claude Code stream-json into short human-readable log lines for the live log.
# The full JSON stays in /work/claude.jsonl. Usage: jq -R -r --unbuffered -L <dir> -f condense.jq
# Also writes wavework's progress lines (waves.jq) while TASKPOD_WAVE_EPIC is set.

include "waves";

def clip(n): if length > n then .[:n] + "…" else . end;
def oneline: gsub("\\s+"; " ");

fromjson? // empty
| if .type == "system" and .subtype == "init" then
    "claude: session started (model \(.model // "?"))"
  elif .type == "system" and .subtype == "api_retry" then
    "claude: API retry \(.attempt)/\(.max_retries) (\(.error // .error_status))"
  elif .type == "assistant" then
    (.message.content // [])[]
    | if .type == "text" then "claude: " + (.text | oneline | clip(400))
      elif .type == "tool_use" then
        "tool: \(.name) " + ((.input.description // .input.command // .input.file_path // .input.pattern // "")
                              | tostring | oneline | clip(200))
      else empty end
  elif .type == "result" then
    "claude: finished (\(.subtype), turns \(.num_turns // "?"), \(.terminal_reason // "-"))"
  else empty end,
  wave_progress

# Wave and sub-agent progress of a wavework `next-task` session (BUILD_SPEC 10.5 and 10.6).
# Included by condense.jq. Active only while TASKPOD_WAVE_EPIC names the epic (wavework.sh sets it
# for next-task). Turns the top-level session's events into compact `TASKPOD_WAVEWORK <json>`
# lines; the orchestrator derives waves, bead states and durations from them (taskpod/wavework.py).
#
#   {"k":"agent","id":<tool_use_id>,"desc","type","model","role":"implement|review|other","bead"}
#       an Agent (or older Task) call: next-task hands each child to an implementer this way
#   {"k":"agent_end","id":<tool_use_id>,"agent":<agentId>,"status":"done|blocked|failed|stopped|running"}
#       the call's result (`running`: launched in the background), or a task notification
#   {"k":"resume","id":<tool_use_id>,"agent":<agentId>}   SendMessage to an agent (review round)
#   {"k":"commit","beads":[ids]}    `git commit -m "<child title> (<child-id>)"` (next-task step 6)
#   {"k":"bead_status","beads":[ids],"status":"closed|blocked"}   `bd close`, `bd update --status blocked`
#   {"k":"push"}                    `git push` (next-task-finish step 6, to the local origin)
#
# Formats verified against Claude Code 2.1.332 (DECISIONS.md "Wavework progress"). Only the
# top-level session counts (`parent_tool_use_id` null): sub-agents' own tool calls are not progress.

def wv_line: "TASKPOD_WAVEWORK " + tojson;

def wv_text:
  if type == "string" then .
  elif type == "array" then map(if type == "object" then (.text // "") elif type == "string" then . else "" end) | join("\n")
  else "" end;

# Child ids of the epic in a string: `<epic>.<n>`, also `<epic>.<n>.<m>`.
def wv_ids($epic):
  [scan("(?<![A-Za-z0-9_.-])" + ($epic | gsub("\\."; "\\.")) + "(?:\\.[0-9]+)+(?![0-9])")] | unique;

def wv_end_status($err; $text):
  if $err == true then "failed"
  elif ($text | test("Result:\\s*BLOCKED")) then "blocked"
  else "done" end;

# One shell segment per `&&`, `||`, `;` or line, for the bd commands.
def wv_segments: [splits("&&|\\|\\||;|\\n")];
# The ids a bd command names before its first quoted argument (`bd close <id> "<reason>"`).
def wv_bd_ids($epic): (split("\"")[0] | split("'")[0]) | wv_ids($epic);

def wv_tool_use($epic):
  if .name == "Agent" or .name == "Task" then
    (.input.description // "" | tostring) as $d
    | (.input.prompt // "" | tostring | .[:400]) as $p
    | {k: "agent", id, desc: ($d | .[:160]), type: (.input.subagent_type // null), model: (.input.model // null),
       role: (if ($p | test("^\\s*Implement bead\\b")) or ($d | test("^Implement\\b")) then "implement"
              elif (($d + " " + $p) | test("review"; "i")) then "review" else "other" end),
       bead: ((($d + "\n" + $p) | wv_ids($epic)) | first // null)}
    | wv_line
  elif .name == "SendMessage" then
    {k: "resume", id, agent: (.input.to // "" | tostring)} | wv_line
  elif .name == "Bash" then
    (.input.command // "" | tostring) as $c
    | (if ($c | test("\\bgit\\s+commit\\b")) then
         [$c | scan("\\((" + ($epic | gsub("\\."; "\\.")) + "(?:\\.[0-9]+)+)\\)") | .[0]] | unique
         | select(length > 0) | {k: "commit", beads: .} | wv_line
       else empty end),
      ([$c | wv_segments[] | select(test("^\\s*bd\\s+(close|done)\\s")) | wv_bd_ids($epic)[]] | unique
       | select(length > 0) | {k: "bead_status", beads: ., status: "closed"} | wv_line),
      ([$c | wv_segments[] | select(test("^\\s*bd\\s+update\\s") and test("--status[= ]+[\"']?blocked\\b")) | wv_bd_ids($epic)[]]
       | unique | select(length > 0) | {k: "bead_status", beads: ., status: "blocked"} | wv_line),
      (if ($c | test("\\bgit\\s+push\\b")) then {k: "push"} | wv_line else empty end)
  else empty end;

# A tool result is an Agent result when it carries an agent id: `tool_use_result.agentId`, or the
# `agentId: <id>` line Claude Code appends to the report.
def wv_tool_result($r):
  (.content | wv_text) as $t
  | ($r | if type == "object" then . else {} end) as $meta
  | ($meta.agentId // ($t | capture("agentId: (?<a>[A-Za-z0-9_-]+)").a) // null) as $agent
  | select($agent != null)
  | {k: "agent_end", id: .tool_use_id, agent: $agent,
     status: (if $meta.status == "async_launched" or ($t | test("^Async agent launched")) then "running"
              else wv_end_status(.is_error; $t) end)}
  | wv_line;

def wv_notification_status($status; $text):
  if $status == "completed" then wv_end_status(false; $text)
  elif $status == "failed" then "failed"
  else "stopped" end;

# Never fails: an error here would end the log follower.
def wave_progress: try (
  ($ENV.TASKPOD_WAVE_EPIC // "") as $epic
  | if $epic == "" or type != "object" or .parent_tool_use_id != null then empty
    elif .type == "assistant" then (.message.content // [])[] | select(type == "object" and .type == "tool_use") | wv_tool_use($epic)
    elif .type == "user" then
      .tool_use_result as $r
      | (.message.content // []) as $c
      | if ($c | type) == "string" then
          # A background agent's completion, as a <task-notification> user message.
          ($c | capture("<tool-use-id>(?<id>[^<]+)</tool-use-id>")?) as $m
          | select($m != null)
          | {k: "agent_end", id: $m.id, agent: (($c | capture("<task-id>(?<a>[^<]+)</task-id>") | .a) // null),
             status: wv_notification_status((($c | capture("<status>(?<s>[^<]+)</status>") | .s) // ""); $c)}
          | wv_line
        else $c[] | select(type == "object" and .type == "tool_result") | wv_tool_result($r) end
    elif .type == "system" and .subtype == "task_notification" and (.tool_use_id // null) != null then
      {k: "agent_end", id: .tool_use_id, agent: (.task_id // null),
       status: wv_notification_status(.status; ((.summary // "" | tostring) + "\n" + ((.result.content? // []) | wv_text)))}
      | wv_line
    else empty end) catch empty;

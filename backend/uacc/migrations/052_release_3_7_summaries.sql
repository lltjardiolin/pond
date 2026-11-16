-- Release 3.7 final fix (owner decision): an outside agent (any webhook agent) tagged in an agent
-- session is a summarizer, not a round participant: the company agents run the rounds without it, and after the last
-- round (or the early "nothing to add" end) it gets one card asking for a summary of every round's replies; the orchestrator
-- then wraps up with its summary in its context. When the owner told them to wait for it (the Chat box's "Wait for <agent>"
-- toggle, or "wait for <name>" in the topic), or fewer than two company agents were tagged, it takes the rounds too
-- (wait_outside) and still summarizes at the end.
alter table chat_sessions add column wait_outside boolean not null default false;
-- the summary step: 'open' while the session (still 'running') waits for the summary cards and replies, then 'done'
-- (at least one summary came in) or 'skipped' (none: refused, not approved in time, no reply, or Stop)
alter table chat_sessions add column summary_state text check (summary_state in ('open', 'done', 'skipped'));
alter table chat_sessions add column summary_at timestamptz;  -- when the summary cards were made
alter table chat_sessions add column summary_end text;  -- the end reason the session takes when the step closes
-- A summary task is tasks.request_kind 'session_summary' with session_round null (the session's rounds are 1-3); like a
-- round 2-3 task it stays off the board, the sweep, the notices and the scorecard, and counts toward the daily cap.

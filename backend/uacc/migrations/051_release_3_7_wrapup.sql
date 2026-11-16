-- Release 3.7 Task 7 (spec Part 2): the orchestrator wraps up an agent session. When a session with at least one reply ends,
-- wrapup_state is 'due'; the app asks the orchestrator (the replies preloaded, never read by tools) and marks it 'writing' while
-- the orchestrator's turn runs, then 'done' (or 'failed'). The orchestrator busy or capped: 'waiting', retried by the 60-second tick for up to
-- 30 minutes after the end, then a session note and 'failed'. A Plan session's wrap-up ends with a machine-readable
-- step list (STEP | owner | text) the app parses into wrapup_steps; each step can become one agent_message card.
alter table chat_sessions drop constraint chat_sessions_wrapup_state_check;
alter table chat_sessions add constraint chat_sessions_wrapup_state_check
    check (wrapup_state in ('due', 'waiting', 'writing', 'done', 'failed'));
-- when the app last asked the orchestrator (a 'writing' wrap-up whose process restarted is retried after WRAPUP_STALE)
alter table chat_sessions add column wrapup_at timestamptz;
alter table chat_sessions add column wrapup_thread_id uuid references orchestrator_threads(id) on delete set null;
-- Plan mode: [{n, agent, integration_id, profile_key, text, card_id}] (card_id set once a card was made from it)
alter table chat_sessions add column wrapup_steps jsonb;

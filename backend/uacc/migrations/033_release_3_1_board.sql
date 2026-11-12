-- Release 3.1 Task 4: the "What's happening" board, who said so (`by`), the owner's Confirm done (spec 15.2-15.4).
-- done_by: who set tracker_state 'done' (or, with stuck, 'not done'): 'agent' = derived from an agent's reply
-- (mark_instruction, AGENT-REPORTED), 'owner' = the owner's Confirm done / Not done tap (the board route only; no tool can
-- write it), 'app' = the worker from its own message_commands record. confirmed_at: when the owner tapped Confirm done.
alter table tasks add column done_by text check (done_by in ('agent', 'owner', 'app'));
alter table tasks add column confirmed_at timestamptz;
-- stuck_reason: the reason the tracker sweep (or the owner's Not done) recorded when the item went stuck.
alter table tasks add column stuck_reason text check (length(stuck_reason) <= 200);
-- owner_ask: a status check the owner asked for from the board (Ask for status). It is a nudge of the instruction
-- (nudge_of), and unlike the sweep's automatic check it counts toward agent_tools.DAILY_AGENT_CAP.
alter table tasks add column owner_ask boolean not null default false;
-- Plan items gain `by` and `at` (jsonb, no schema change): [{"n", "text", "status", "by": "agent" | "owner" | null,
-- "at": iso time the status was set, "confirmed_at": iso time the owner confirmed}].

-- delivered_at: when the worker handed the message to the agent (state 'sent'); the board's "delivered 07:04".
alter table message_commands add column delivered_at timestamptz;
-- Older commands the worker already handed over: their delivery time is best known from their last update.
update message_commands set delivered_at = updated_at where state in ('sent', 'acknowledged') and delivered_at is null;
-- agent_tools.sent_today (the per-agent daily cap count) runs on every gate, Decisions row and board refresh.
create index tasks_agent_created on tasks (integration_id, profile_key, created_at);

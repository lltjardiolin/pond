-- A status check the tracker sends about an unanswered instruction points at that instruction, so the agent's
-- reply to the check also answers the original, and the check itself is never swept or counted toward the cap.
alter table tasks add column nudge_of uuid references tasks(id);
create index tasks_nudge_of on tasks (nudge_of) where nudge_of is not null;

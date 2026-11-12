-- Release 3.1 Task 6 fix round 1: the owner's Confirm done / Not done keeps what the agent reported (spec 15.3: the
-- four stages are kept apart). For an instruction the agent's state and its time are copied here before done_by
-- becomes 'owner'; plan items keep theirs inside the items jsonb (reported_status, reported_at).
alter table tasks add column if not exists reported_state text
  check (reported_state in ('done', 'replied', 'stuck', 'blocked'));
alter table tasks add column if not exists reported_at timestamptz;

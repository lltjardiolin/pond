-- Release 3.6 Task 2: when the owner stopped an orchestrator turn (POST /orchestrator/runs/{turn_id}/stop). A stopped turn also has
-- error = 'Stopped. ...'; a turn a restart interrupted has the interrupted error and no stopped_at. The table-level
-- grants on orchestrator_turns (014) cover the new column.
alter table orchestrator_turns add column stopped_at timestamptz;

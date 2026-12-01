-- Release 3.10 Task 12 fix round 1: a failed save's code (drive_save._failure), so a failure a retry cannot fix
-- (the file changed since it was made, or it is gone) offers no "Save it again". Additive and nullable.
alter table pond_deliveries add column if not exists error_code text check (char_length(error_code) <= 40);

-- Step-up: a recent user-verified passkey assertion opens a short "verified" window on the session (server-side).
alter table web_sessions add column verified_until timestamptz;
-- New passkeys cannot approve dispatches until this time (24 h after being added from a signed-in device).
alter table devices add column approve_after timestamptz;
alter table webauthn_challenges drop constraint webauthn_challenges_purpose_check;
alter table webauthn_challenges add constraint webauthn_challenges_purpose_check
    check (purpose in ('register', 'login', 'approve', 'stepup'));
alter table notifications drop constraint notifications_kind_check;
alter table notifications add constraint notifications_kind_check
    check (kind in ('completion_reported', 'review_required', 'failure', 'send_uncertain', 'connectivity_lost',
                    'security'));

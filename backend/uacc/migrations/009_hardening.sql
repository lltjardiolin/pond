-- Security hardening (audit 2026-10-14): audit log cannot be truncated either.
create trigger audit_log_no_truncate before truncate on audit_log
    for each statement execute function audit_log_immutable();

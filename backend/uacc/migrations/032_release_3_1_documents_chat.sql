-- Release 3.1 Task 3: Save to Documents from a Chat attachment stores the document with source 'chat' (always
-- untrusted; "Written by me" still clears the flag).
alter table documents drop constraint documents_source_check;
alter table documents add constraint documents_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other', 'chat'));
alter table document_versions drop constraint document_versions_source_check;
alter table document_versions add constraint document_versions_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other', 'chat'));

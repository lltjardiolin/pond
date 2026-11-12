"""Mail provider presets (spec 14.5). Every preset is TLS only: IMAPS on 993, and SMTPS on 465 or STARTTLS on 587.

A host may contain "{domain}": the domain of the account's address (Bluehost serves mail.<your domain>).
"""

MICROSOFT_NOTE = ("Most Microsoft 365 and Outlook accounts refuse app passwords for IMAP and SMTP. If Test connection "
                  "is refused, the account needs an admin change (allow app passwords or basic sign-in for IMAP and "
                  "SMTP), not an app change.")

PRESETS: dict[str, dict] = {
    "gmail": {"label": "Gmail", "imap_host": "imap.gmail.com", "imap_port": 993,
              "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl", "note": None},
    "google_workspace": {"label": "Google Workspace", "imap_host": "imap.gmail.com", "imap_port": 993,
                         "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl", "note": None},
    "hostinger": {"label": "Hostinger", "imap_host": "imap.hostinger.com", "imap_port": 993,
                  "smtp_host": "smtp.hostinger.com", "smtp_port": 465, "smtp_security": "ssl", "note": None},
    "bluehost": {"label": "Bluehost", "imap_host": "mail.{domain}", "imap_port": 993,
                 "smtp_host": "mail.{domain}", "smtp_port": 465, "smtp_security": "ssl", "note": None},
    "microsoft": {"label": "Microsoft 365 / Outlook", "imap_host": "outlook.office365.com", "imap_port": 993,
                  "smtp_host": "smtp.office365.com", "smtp_port": 587, "smtp_security": "starttls",
                  "note": MICROSOFT_NOTE},
    "other": {"label": "Other", "imap_host": None, "imap_port": 993, "smtp_host": None, "smtp_port": 465,
              "smtp_security": "ssl", "note": None},
}

# Google shows app passwords as four groups of four letters; the spaces are not part of the password.
STRIP_SPACES = {"gmail", "google_workspace"}


def smtp_security_for(port: int) -> str:
    """587 (and 25/2525) speak STARTTLS; everything else is implicit TLS. Never plaintext."""
    return "starttls" if port in (25, 587, 2525) else "ssl"


def resolve(provider: str, address: str, *, imap_host: str | None = None, imap_port: int | None = None,
            smtp_host: str | None = None, smtp_port: int | None = None,
            smtp_security: str | None = None) -> dict:
    """Server settings for an account: the preset's, with any given value overriding (Other needs both hosts).
    ValueError for an unknown provider or missing hosts."""
    if provider not in PRESETS:
        raise ValueError(f"unknown provider {provider!r}")
    p = PRESETS[provider]
    domain = address.rsplit("@", 1)[-1].lower()
    out = {
        "imap_host": imap_host or (p["imap_host"] or "").replace("{domain}", domain),
        "imap_port": imap_port or p["imap_port"],
        "smtp_host": smtp_host or (p["smtp_host"] or "").replace("{domain}", domain),
        "smtp_port": smtp_port or p["smtp_port"],
    }
    if not out["imap_host"] or not out["smtp_host"]:
        raise ValueError("IMAP and SMTP hosts are required for this provider")
    if smtp_security is None:
        smtp_security = p["smtp_security"] if not smtp_port else smtp_security_for(out["smtp_port"])
    if smtp_security not in ("ssl", "starttls"):
        raise ValueError("smtp_security must be ssl or starttls")
    out["smtp_security"] = smtp_security
    return out


def public() -> list[dict]:
    """The presets as the Settings screen shows them."""
    return [{"provider": k, **v} for k, v in PRESETS.items()]

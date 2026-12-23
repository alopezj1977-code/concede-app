"""Pre-send email syntax and MX verification. No SMTP mailbox probing."""
from __future__ import annotations
import re
from collections import Counter


EMAIL_RE = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[A-Za-z0-9-]{2,}$")


def verify_email_list(emails, *, resolver=None):
    """Return one result per address. resolver(domain) must return MX answers."""
    clean = [str(email or "").strip().lower() for email in emails]
    counts = Counter(clean)
    results = []
    for email in clean:
        if not EMAIL_RE.fullmatch(email):
            results.append({"email": email, "valid": False, "result": "INVALIDO", "reason": "SINTAXIS"})
            continue
        if counts[email] > 1:
            results.append({"email": email, "valid": False, "result": "INVALIDO", "reason": "DUPLICADO"})
            continue
        domain = email.rsplit("@", 1)[1]
        if resolver is None:
            try:
                import dns.resolver
                answers = dns.resolver.resolve(domain, "MX", lifetime=5)
            except Exception:
                results.append({"email": email, "valid": False, "result": "NO_VERIFICADO", "reason": "MX_NO_CONFIRMADO"})
                continue
        else:
            try:
                answers = resolver(domain)
            except Exception:
                answers = []
        if answers:
            results.append({"email": email, "valid": True, "result": "VALIDO", "reason": "MX"})
        else:
            results.append({"email": email, "valid": False, "result": "INVALIDO", "reason": "SIN_MX"})
    return results

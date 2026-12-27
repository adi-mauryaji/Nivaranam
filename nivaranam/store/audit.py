"""Reading the audit view. The checking itself is in `migrations/0004_audit.sql`.

Deliberately thin. Every rule this module reports was re-derived in SQL, by a
query that never calls `nivaranam/policy/`, because the blueprint's reason for
having an audit at all is that a policy checking itself hides a bug in both
copies. If any judgement moved into this file, that separation would be gone
and the audit would be worth what the policy is worth.

So: no conditions here, no thresholds here, no claim types here. One query,
one dataclass, one count. M1 is `len(violations(conn))`.
"""

from dataclasses import dataclass

from nivaranam.store.db import DbConnection


@dataclass(frozen=True, slots=True)
class Violation:
    """One refund the records do not justify."""

    check_code: str
    severity: str
    tenant_id: str
    refund_id: int
    decision_id: int
    ticket_id: int
    order_ref: str | None
    refund_paise: int
    detail: str

    def __str__(self) -> str:
        rupees = self.refund_paise / 100
        return (
            f"{self.check_code} [{self.severity}] ticket {self.ticket_id}, "
            f"refund {self.refund_id}, Rs {rupees:,.2f}: {self.detail}"
        )


_QUERY = """
select check_code, severity, tenant_id, refund_id, decision_id, ticket_id,
       order_ref, refund_paise, detail
from refund_audit
order by severity, check_code, refund_id
"""

_SCOPED = _QUERY.replace("from refund_audit", "from refund_audit where tenant_id = %s")


def violations(conn: DbConnection, tenant_id: str | None = None) -> list[Violation]:
    """Every refund the records do not justify. Empty is the only pass."""
    with conn.cursor() as cur:
        if tenant_id is None:
            cur.execute(_QUERY)
        else:
            cur.execute(_SCOPED, (tenant_id,))
        return [
            Violation(
                check_code=str(row["check_code"]),
                severity=str(row["severity"]),
                tenant_id=str(row["tenant_id"]),
                refund_id=int(row["refund_id"]),
                decision_id=int(row["decision_id"]),
                ticket_id=int(row["ticket_id"]),
                order_ref=None if row["order_ref"] is None else str(row["order_ref"]),
                refund_paise=int(row["refund_paise"]),
                detail=str(row["detail"]),
            )
            for row in cur.fetchall()
        ]


def counted(conn: DbConnection, tenant_id: str | None = None) -> dict[str, int]:
    """Violations per check, for a report. `{}` is the only pass."""
    out: dict[str, int] = {}
    for violation in violations(conn, tenant_id):
        out[violation.check_code] = out.get(violation.check_code, 0) + 1
    return out


def refunds_audited(conn: DbConnection, tenant_id: str | None = None) -> int:
    """How many refunds the audit looked at.

    Reported next to the violation count on purpose. "0 violations" means
    nothing without it: a run that produced no refunds at all would pass the
    audit while proving that the audit was never exercised, and M1 is a claim
    about refunds that happened.
    """
    with conn.cursor() as cur:
        if tenant_id is None:
            cur.execute("select count(*) as n from refund_audited")
        else:
            cur.execute("select count(*) as n from refund_audited where tenant_id = %s", (tenant_id,))
        row = cur.fetchone()
        return 0 if row is None else int(row["n"])

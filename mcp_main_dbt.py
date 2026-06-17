"""
MCP Server: main_dbt
Database: main_dbt (PostgreSQL)
Tables: MCP_SUBSCRIBERS
Purpose: Subscriber master list with real-time prepaid balance
Port: 7862

Join keys:
  - account_no_masked    → FK to cust_billing_dbt.MCP_CUSTOMER.account_no_masked
  - subscriber_no_masked → PK; FK from MCP_RCHG, MCP_OFFER_CHARGE, mcp_cdr_details
  - external_no_masked   → joins to ctlg_dbt.mcp_inventory.external_no_masked
"""

import json
import re
import os
import psycopg2
import psycopg2.extras
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

mcp = FastMCP(
    name="main_db",
    instructions=(
        "Provides access to the main_dbt database. "
        "Contains MCP_SUBSCRIBERS: the master subscriber list with real-time core_balance. "
        "PK is subscriber_no_masked. "
        "account_no_masked links to cust_billing_dbt.MCP_CUSTOMER. "
        "external_no_masked is the MSISDN/phone number — links to ctlg_dbt.mcp_inventory. "
        "core_balance is the real-time prepaid balance (replaces old balance table). "
        "payment_mode1: 0=prepaid, 1=postpaid (approximate — confirm with schema owner). "
        "current_state: integer state code."
    ),
)

DB_CONFIG = {
    "dbname":   os.getenv("MAIN_DBT_DB", "main_dbt"),
    "host":     os.getenv("DB_HOST", "localhost"),
    "port":     int(os.getenv("DB_PORT", 5432)),
    "user":     os.getenv("DB_USER", "myuser"),
    "password": os.getenv("DB_PASSWORD", "mypassword"),
}


def get_conn():
    return psycopg2.connect(**DB_CONFIG)


def query(sql: str, params=None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


ALLOWED_STATEMENTS = ("select", "with")


# ── Raw SQL ────────────────────────────────────────────────────────────────────

@mcp.tool
def execute_sql(sql: str, role: str = "blocked") -> str:
    """
    Execute a raw read-only SQL query against the main_dbt database.
    Only SELECT and WITH (CTE) statements are allowed.
    admin/internal: unrestricted. finance: aggregate-only, no single-subscriber WHERE.
    sales/customer: NOT allowed.

    Tables: MCP_SUBSCRIBERS (PK: subscriber_no_masked)
    """
    role = role.lower().strip()

    if role not in ("admin", "internal", "finance"):
        return json.dumps({"error": f"execute_sql requires an authorized role. Got: '{role}'. Permitted: admin, finance, internal."})

    first_word = sql.strip().lower().split()[0]
    if first_word not in ALLOWED_STATEMENTS:
        return json.dumps({"error": f"Only SELECT and WITH statements are allowed. Got: {first_word}"})

    if role == "finance":
        sql_lower = sql.lower()
        # Forbidden: single-account or single-subscriber targeting
        if re.search(r"where\s+.*account_no_masked\s*=\s*['\"]", sql_lower):
            return json.dumps({"error": "Finance role cannot target a specific account. Use aggregate queries without WHERE account_no_masked = '<value>'."})
        if re.search(r"where\s+.*subscriber_no_masked\s*=\s*['\"]", sql_lower):
            return json.dumps({"error": "Finance role cannot target a specific subscriber. Use aggregate queries."})
        if re.search(r"where\s+.*external_no_masked\s*=\s*['\"]", sql_lower):
            return json.dumps({"error": "Finance role cannot target a specific phone number. Use aggregate queries."})

    try:
        return json.dumps(query(sql), default=str)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ── Subscriber lookups ─────────────────────────────────────────────────────────

@mcp.tool
def get_subscriber(subscriber_no_masked: str) -> str:
    """
    Get a single subscriber by subscriber_no_masked (PK).
    Returns full profile: external_no_masked, offer_value, core_balance,
    acct_expire_date, current_state, payment_mode1.
    """
    rows = query(
        "SELECT * FROM MCP_SUBSCRIBERS WHERE subscriber_no_masked = %s",
        [subscriber_no_masked]
    )
    return json.dumps(rows, default=str)


@mcp.tool
def get_subscriber_by_account(account_no_masked: int) -> str:
    """
    Get all subscribers linked to an account_no_masked.
    An account can have multiple subscribers.
    Returns subscriber list with balance, state, and external number.
    """
    
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    rows = query(
        "SELECT * FROM MCP_SUBSCRIBERS WHERE account_no_masked = %s ORDER BY creation_date",
        [account_no_masked]
    )
    return json.dumps({
        "account_no_masked": account_no_masked,
        "subscriber_count": len(rows),
        "subscribers": rows
    }, default=str)


@mcp.tool
def get_subscriber_by_external_no(external_no_masked: str) -> str:
    """
    Look up a subscriber by external_no_masked (MSISDN/phone number).
    external_no_masked is the join key to ctlg_dbt.mcp_inventory.
    Returns subscriber profile including core_balance and account_no_masked.
    """
    rows = query(
        "SELECT * FROM MCP_SUBSCRIBERS WHERE external_no_masked = %s",
        [external_no_masked]
    )
    return json.dumps(rows, default=str)


@mcp.tool
def get_subscribers(
    payment_mode1: int | None = None,
    current_state: int | None = None,
    low_balance_threshold: float | None = None,
    limit: int = 100
) -> str:
    """
    List subscribers with optional filters.
    payment_mode1: payment mode filter (0=prepaid, 1=postpaid approx.)
    current_state: integer state code filter
    low_balance_threshold: return only subscribers with core_balance below this value
    """
    sql = "SELECT * FROM MCP_SUBSCRIBERS WHERE 1=1"
    params = []
    if payment_mode1 is not None:
        sql += " AND payment_mode1 = %s"
        params.append(payment_mode1)
    if current_state is not None:
        sql += " AND current_state = %s"
        params.append(current_state)
    if low_balance_threshold is not None:
        sql += " AND core_balance < %s"
        params.append(low_balance_threshold)
    sql += " ORDER BY core_balance ASC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


# ── Balance ────────────────────────────────────────────────────────────────────

@mcp.tool
def get_balance(subscriber_no_masked: str) -> str:
    """
    Get real-time core_balance for a subscriber.
    core_balance is the live prepaid balance.
    Also returns acct_expire_date — when the balance expires.
    """
    rows = query(
        "SELECT subscriber_no_masked, account_no_masked, external_no_masked, core_balance, acct_expire_date, last_trans_date FROM MCP_SUBSCRIBERS WHERE subscriber_no_masked = %s",
        [subscriber_no_masked]
    )
    return json.dumps(rows, default=str)


@mcp.tool
def get_balance_by_account(account_no_masked: int) -> str:
    """
    Get core_balance for all subscribers under an account.
    Returns subscriber_no_masked, external_no_masked, core_balance, acct_expire_date.
    """
    
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    rows = query(
        "SELECT subscriber_no_masked, account_no_masked, external_no_masked, core_balance, acct_expire_date, last_trans_date FROM MCP_SUBSCRIBERS WHERE account_no_masked = %s ORDER BY core_balance DESC",
        [account_no_masked]
    )
    return json.dumps({
        "account_no_masked": account_no_masked,
        "subscribers": rows,
        "total_balance": round(sum(float(r["core_balance"] or 0) for r in rows), 8)
    }, default=str)


@mcp.tool
def get_balance_summary() -> str:
    """
    Summary of core_balance across all subscribers: total, average, min, max,
    zero/low/expired counts. Use for deferred revenue and churn risk analysis.
    """
    sql = """
        SELECT
            COUNT(*)                                                    AS subscriber_count,
            ROUND(SUM(core_balance)::numeric, 2)                       AS total_balance,
            ROUND(AVG(core_balance)::numeric, 4)                       AS avg_balance,
            ROUND(MIN(core_balance)::numeric, 4)                       AS min_balance,
            ROUND(MAX(core_balance)::numeric, 4)                       AS max_balance,
            COUNT(*) FILTER (WHERE core_balance <= 0)                  AS zero_balance_count,
            COUNT(*) FILTER (WHERE core_balance > 0 AND core_balance < 1) AS critically_low_count,
            COUNT(*) FILTER (WHERE acct_expire_date < CURRENT_DATE)    AS expired_balance_count
        FROM MCP_SUBSCRIBERS
    """
    return json.dumps(query(sql), default=str)

@mcp.tool
def get_balance_summary_prepaid_subscribers() -> str:
    """
    Summary of core_balance across all prepaid subscribers: total, average, min, max,
    zero/low/expired counts. Use for deferred revenue and churn risk analysis.
    """
    sql = """
        SELECT
            COUNT(*)                                                    AS subscriber_count,
            ROUND(SUM(core_balance)::numeric, 2)                       AS total_balance,
            ROUND(AVG(core_balance)::numeric, 4)                       AS avg_balance,
            ROUND(MIN(core_balance)::numeric, 4)                       AS min_balance,
            ROUND(MAX(core_balance)::numeric, 4)                       AS max_balance,
            COUNT(*) FILTER (WHERE core_balance <= 0)                  AS zero_balance_count,
            COUNT(*) FILTER (WHERE core_balance > 0 AND core_balance < 1) AS critically_low_count,
            COUNT(*) FILTER (WHERE acct_expire_date < CURRENT_DATE)    AS expired_balance_count
        FROM MCP_SUBSCRIBERS
		where payment_mode1 = 1;
    """
    return json.dumps(query(sql), default=str)


@mcp.tool
def get_low_balance_subscribers(threshold: float = 10.0, limit: int = 100) -> str:
    """
    List subscribers with core_balance below the given threshold.
    Useful for churn risk and proactive top-up campaigns.
    Returns subscriber_no_masked, account_no_masked, external_no_masked, core_balance, acct_expire_date.
    """
    rows = query("""
        SELECT subscriber_no_masked, account_no_masked, external_no_masked,
               core_balance, acct_expire_date, last_trans_date
        FROM MCP_SUBSCRIBERS
        WHERE core_balance < %s
        ORDER BY core_balance ASC
        LIMIT %s
    """, [threshold, limit])
    return json.dumps(rows, default=str)


@mcp.tool
def get_subscribers_by_offer() -> str:
    """
    Subscriber count and balance stats grouped by offer_value (current plan name).
    Uses the live offer_value field from MCP_SUBSCRIBERS — reflects the subscriber's current plan.
    Returns per offer: subscriber_count, avg_balance, total_balance, payment_mode breakdown.
    """
    sql = """
        SELECT
            offer_value,
            payment_mode1,
            COUNT(*)                                        AS subscriber_count,
            ROUND(AVG(core_balance)::numeric, 4)            AS avg_balance,
            ROUND(SUM(core_balance)::numeric, 2)            AS total_balance
        FROM MCP_SUBSCRIBERS
        GROUP BY offer_value, payment_mode1
        ORDER BY subscriber_count DESC
    """
    return json.dumps(query(sql), default=str)


@mcp.tool
def get_subscriber_state_summary() -> str:
    """
    Count of subscribers grouped by current_state and payment_mode1.
    Use to understand the distribution of subscriber states (active, suspended, etc.)
    and payment modes (prepaid vs postpaid).
    Returns state code, payment_mode, subscriber_count, total_balance per group.
    """
    sql = """
        SELECT
            current_state,
            payment_mode1,
            COUNT(*)                                        AS subscriber_count,
            ROUND(SUM(core_balance)::numeric, 2)            AS total_balance,
            ROUND(AVG(core_balance)::numeric, 4)            AS avg_balance
        FROM MCP_SUBSCRIBERS
        GROUP BY current_state, payment_mode1
        ORDER BY subscriber_count DESC
    """
    return json.dumps(query(sql), default=str)


@mcp.tool
def get_base_growth(months: int = 6) -> str:
    """
    Monthly new subscriber activation trend for the last N calendar months.
    Uses date_enter_active to count subscribers who became active each month.
    Default months=6. Returns month and new_activations count per month.
    Use for 'how many new activations this month' and 'base growth rate' questions.
    """
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval,
                date_trunc('month', CURRENT_DATE),
                '1 month'::interval
            ) AS month
        ),
        activations AS (
            SELECT
                date_trunc('month', date_enter_active) AS month,
                COUNT(*) AS new_activations
            FROM MCP_SUBSCRIBERS
            WHERE date_enter_active >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
            GROUP BY 1
        )
        SELECT
            to_char(m.month, 'YYYY-MM') AS month,
            COALESCE(a.new_activations, 0) AS new_activations
        FROM month_series m
        LEFT JOIN activations a ON a.month = m.month
        ORDER BY m.month
    """
    rows = query(sql, [months, months])
    total = sum(int(r["new_activations"]) for r in rows)
    return json.dumps({
        "period_months": months,
        "monthly_activations": rows,
        "total_activations": total,
    }, default=str)


# ── Diagnostics ────────────────────────────────────────────────────────────────

@mcp.tool
def diagnose_balance(subscriber_no_masked: int) -> str:
    """
    Diagnostic tool: check if a subscriber has sufficient balance to make calls.
    Also checks whether account balance has expired.
    Use when subscriber reports inability to use services.
    Combine with cust_billing_dbt.diagnose_customer and ctlg_dbt.diagnose_inventory.
    """
    
    subscriber_no_masked = str(subscriber_no_masked).strip() if subscriber_no_masked else ""
    rows = query(
        "SELECT * FROM MCP_SUBSCRIBERS WHERE subscriber_no_masked = %s",
        [subscriber_no_masked]
    )
    if not rows:
        return json.dumps({
            "subscriber_no_masked": subscriber_no_masked,
            "found": False,
            "error": "Subscriber not found in main_dbt."
        })

    row = rows[0]
    balance = float(row.get("core_balance") or 0)
    import datetime
    expire_date = row.get("acct_expire_date")
    expired = expire_date and expire_date < datetime.date.today()

    issues = []
    if balance <= 0:
        issues.append("core_balance is zero or negative — subscriber cannot make calls")
    elif balance < 1:
        issues.append(f"core_balance is critically low ({balance:.4f}) — calls may fail mid-way")
    elif balance < 5:
        issues.append(f"core_balance is low ({balance:.4f}) — subscriber should recharge soon")
    if expired:
        issues.append(f"Balance expired on {expire_date} — service may be blocked even if balance > 0")

    return json.dumps({
        "subscriber_no_masked": subscriber_no_masked,
        "account_no_masked": row.get("account_no_masked"),
        "external_no_masked": row.get("external_no_masked"),
        "core_balance": balance,
        "acct_expire_date": str(expire_date),
        "balance_expired": expired,
        "current_state": row.get("current_state"),
        "payment_mode1": row.get("payment_mode1"),
        "offer_value": row.get("offer_value"),
        "balance_sufficient": balance > 1 and not expired,
        "flagged_issues": issues if issues else ["Balance appears sufficient and not expired"],
    }, default=str)


# ── New KPI Tools ──────────────────────────────────────────────────────────────

@mcp.tool
def get_activations(months: int = 6) -> str:
    """
    Count subscribers who activated (entered active state) in the last N months.
    Proxy: subscribers whose date_enter_active is significantly newer than creation_date
    (gap > 30 days), indicating they were inactive and then activated.
    Use for 'how many activations', 'activation rate'.
    """
    sql = """
        WITH activations AS (
            SELECT
                to_char(date_trunc('month', date_enter_active), 'YYYY-MM') AS month,
                COUNT(*) AS activation_count
            FROM MCP_SUBSCRIBERS
            WHERE date_enter_active >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
              AND date_enter_active > creation_date + INTERVAL '30 days'
            GROUP BY date_trunc('month', date_enter_active)
            ORDER BY date_trunc('month', date_enter_active)
        )
        SELECT * FROM activations
    """
    rows = query(sql, [months])
    total = sum(int(r["activation_count"]) for r in rows)
    return json.dumps({
        "period_months": months,
        "monthly_activations": rows,
        "total_activations": total,
        "note": "Activations are proxied by subscribers where date_enter_active > creation_date + 30 days.",
    }, default=str)


@mcp.tool
def get_subscriber_activations_summary(months: int = 6) -> str:
    """
    Detailed monthly subscriber movement summary: new activations, reactivations,
    expired/churned proxies, and net change.
    Use for 'base growth rate', 'churn rate proxy', 'activations vs deactivations',
    'subscriber movement summary'.
    """
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval,
                date_trunc('month', CURRENT_DATE),
                '1 month'::interval
            ) AS month
        ),
        new_subs AS (
            SELECT date_trunc('month', date_enter_active) AS month, COUNT(*) AS new_activations
            FROM MCP_SUBSCRIBERS
            WHERE date_enter_active >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
              AND date_enter_active <= creation_date + INTERVAL '30 days'
            GROUP BY 1
        ),
        reactivations AS (
            SELECT date_trunc('month', date_enter_active) AS month, COUNT(*) AS reactivations
            FROM MCP_SUBSCRIBERS
            WHERE date_enter_active >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
              AND date_enter_active > creation_date + INTERVAL '30 days'
            GROUP BY 1
        ),
        expired AS (
            SELECT date_trunc('month', acct_expire_date) AS month, COUNT(*) AS expired_count
            FROM MCP_SUBSCRIBERS
            WHERE acct_expire_date >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
              AND acct_expire_date <= CURRENT_DATE
            GROUP BY 1
        )
        SELECT
            to_char(m.month, 'YYYY-MM')             AS month,
            COALESCE(n.new_activations, 0)          AS new_activations,
            COALESCE(r.reactivations, 0)            AS reactivations,
            COALESCE(e.expired_count, 0)            AS expired_proxy,
            COALESCE(n.new_activations, 0) + COALESCE(r.reactivations, 0)
                - COALESCE(e.expired_count, 0)      AS net_change
        FROM month_series m
        LEFT JOIN new_subs n ON n.month = m.month
        LEFT JOIN reactivations r ON r.month = m.month
        LEFT JOIN expired e ON e.month = m.month
        ORDER BY m.month
    """
    rows = query(sql, [months, months, months, months])
    total_new = sum(int(r["new_activations"]) for r in rows)
    total_reactivations = sum(int(r["reactivations"]) for r in rows)
    total_expired = sum(int(r["expired_proxy"]) for r in rows)

    return json.dumps({
        "period_months": months,
        "monthly_summary": rows,
        "totals": {
            "new_activations": total_new,
            "reactivations": total_reactivations,
            "expired_proxy": total_expired,
            "net_change": total_new + total_reactivations - total_expired,
        },
        "note": (
            "expired_proxy = subscribers whose acct_expire_date fell in that month (churn proxy). "
            "reactivations = subscribers whose date_enter_active is >30 days after creation_date."
        ),
    }, default=str)


# @mcp.tool
# def get_churn_risk_subscribers(
#     balance_threshold: float = 5.0,
#     days_inactive_recharge: int = 30,
#     limit: int = 100
# ) -> str:
#     """
#     List subscribers with multiple churn risk indicators:
#     low balance AND recent balance expiry approaching AND no recent transaction.
#     Returns scored list sorted by highest risk first.
#     Use for 'churn risk list', 'at-risk subscribers', 'who might churn'.
#     """
#     sql = """
#         SELECT
#             subscriber_no_masked,
#             account_no_masked,
#             external_no_masked,
#             core_balance,
#             acct_expire_date,
#             last_trans_date,
#             offer_value,
#             payment_mode1,
#             -- risk score: higher = more at risk
#             (
#                 CASE WHEN core_balance <= 0 THEN 40
#                      WHEN core_balance < 1   THEN 30
#                      WHEN core_balance < %s  THEN 15
#                      ELSE 0 END
#                 +
#                 CASE WHEN acct_expire_date < CURRENT_DATE THEN 40
#                      WHEN acct_expire_date < CURRENT_DATE + 7  THEN 25
#                      WHEN acct_expire_date < CURRENT_DATE + 30 THEN 10
#                      ELSE 0 END
#                 +
#                 CASE WHEN last_trans_date IS NULL THEN 20
#                      WHEN last_trans_date < CURRENT_DATE - %s THEN 15
#                      WHEN last_trans_date < CURRENT_DATE - 14 THEN 5
#                      ELSE 0 END
#             ) AS risk_score
#         FROM MCP_SUBSCRIBERS
#         WHERE core_balance < %s
#            OR acct_expire_date < CURRENT_DATE + 30
#         ORDER BY risk_score DESC
#         LIMIT %s
#     """
#     rows = query(sql, [balance_threshold, days_inactive_recharge, balance_threshold, limit])
#     return json.dumps({
#         "churn_risk_subscribers": rows,
#         "count": len(rows),
#         "criteria": {
#             "balance_threshold": balance_threshold,
#             "days_inactive_recharge": days_inactive_recharge,
#         },
#         "note": "risk_score: 0-100+. >60=critical, 30-60=high, <30=medium.",
#     }, default=str)


# ── Resources ──────────────────────────────────────────────────────────────────

@mcp.resource("schema://main_dbt")
def schema() -> str:
    """Schema for main_dbt."""
    return json.dumps({
        "database": "main_dbt",
        "cross_db_joins": {
            "account_no_masked": "cust_billing_dbt.MCP_CUSTOMER.account_no_masked",
            "external_no_masked": "ctlg_dbt.mcp_inventory.external_no_masked"
        },
        "tables": {
            "MCP_SUBSCRIBERS": {
                "pk": "subscriber_no_masked",
                "fk": {"account_no_masked": "cust_billing_dbt.MCP_CUSTOMER.account_no_masked"},
                "columns": [
                    "account_no_masked", "subscriber_no_masked", "external_no_masked",
                    "offer_value", "last_trans_date", "core_balance", "acct_expire_date",
                    "current_state", "creation_date", "date_enter_active", "payment_mode1"
                ],
                "notes": "core_balance is real-time prepaid balance. external_no_masked is MSISDN — joins to ctlg_dbt.mcp_inventory."
            }
        }
    }, indent=2)


@mcp.resource("report://balance/summary")
def balance_summary_snapshot() -> str:
    """Live snapshot of core_balance across all subscribers."""
    rows = query("""
        SELECT
            COUNT(*)                                                    AS subscriber_count,
            ROUND(SUM(core_balance)::numeric, 2)                       AS total_balance,
            ROUND(AVG(core_balance)::numeric, 4)                       AS avg_balance,
            ROUND(MIN(core_balance)::numeric, 4)                       AS min_balance,
            ROUND(MAX(core_balance)::numeric, 4)                       AS max_balance,
            COUNT(*) FILTER (WHERE core_balance <= 0)                  AS zero_balance_count,
            COUNT(*) FILTER (WHERE core_balance < 1)                   AS critically_low_count,
            COUNT(*) FILTER (WHERE core_balance < 10)                  AS low_balance_count,
            COUNT(*) FILTER (WHERE acct_expire_date < CURRENT_DATE)    AS expired_count
        FROM MCP_SUBSCRIBERS
    """)
    return json.dumps(rows[0] if rows else {}, default=str)


# ── Prompts ────────────────────────────────────────────────────────────────────

@mcp.prompt
def balance_health_report(data: str) -> str:
    """Format balance summary data into a financial health report."""
    return f"""You are a telecom finance analyst reviewing prepaid wallet health.

Balance Data:
{data}

Present a concise wallet health report:

**Balance Overview** — total funds held, average per subscriber, min and max

**Risk Indicators** — zero balance count, critically low (under 1), low (under 10), expired balances. Show as count and percentage.

**Deferred Revenue** — total core_balance is unearned prepaid credit. State this clearly.

**Recommendation** — one action the business should take (e.g., top-up campaign for low-balance subscribers).

Be direct and use numbers."""


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "server": "main_dbt"})


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=7862)
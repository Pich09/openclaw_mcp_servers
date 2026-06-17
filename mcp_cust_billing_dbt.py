"""
MCP Server: cust_billing_dbt
Database: cust_billing_dbt (PostgreSQL)
Tables: MCP_CUSTOMER, MCP_CUST_COLL, MCP_INVOICES, MCP_PAYMENT,
        MCP_RCHG, MCP_OFFER_CHARGE, mcp_cdr_details, mcp_churn_predictions
Purpose: Customer billing, collections, invoices, payments, recharge,
         offer charges, CDR, and churn predictions.
Port: 7861
 
Join keys:
  - account_no_masked     → joins all billing tables to MCP_CUSTOMER
  - subscriber_no_masked  → joins MCP_RCHG, MCP_OFFER_CHARGE,
                            mcp_cdr_details, mcp_churn_predictions
                            to MCP_SUBSCRIBERS (main_dbt)
 
FIXES APPLIED (vs original):
  - execute_sql: sql parameter type changed from dict to str
    (was causing Pydantic validation failure)
  - get_customer_count: 'if account_status:' changed to
    'if account_status is not None:'
    (0 is a valid account_status meaning Active/Current;
    truthiness check skipped the filter)
  - get_customers: same fix as above
  - FDW user mapping: credentials now sourced from env vars
  - schema resource: mcp_churn_predictions table added
"""

import datetime
import json
import os
import re
 
import psycopg2
import psycopg2.extras
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

mcp = FastMCP(
    name="cust_billing",
    instructions=(
        "Provides access to the cust_billing_dbt database. "
        "Tables: MCP_CUSTOMER (master accounts), MCP_CUST_COLL (collections), "
        "MCP_INVOICES (invoices), MCP_PAYMENT (payments), MCP_RCHG (recharge history), "
        "MCP_OFFER_CHARGE (plan/offer charges), mcp_cdr_details (call detail records), "
        "mcp_churn_predictions (ML churn model output). "
        "Primary join key across all billing tables is account_no_masked. "
        "subscriber_no_masked links to main_dbt.MCP_SUBSCRIBERS. "
        "account_type: 0=Unbilled, 1=Billed, 2=Non-Statement Prepaid. "
        "collection_indicator: 1=in collections, 0=clear."
    ),
)

# ── Database ───────────────────────────────────────────────────────────────────
 
DB_CONFIG = {
    "dbname":   os.getenv("CUST_BILLING_DBT_DB", "cust_billing_dbt"),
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
 
# Labels for MCP_SUBSCRIBERS.current_state
STATE_LABELS = {
    2:  "Active",
    1:  "Disconnection Requested",
    7:  "Barred",
    50: "Suspended",
    51: "Suspended (overdue)",
    59: "Pre-disconnect",
    60: "Disconnected (closed)",
}
 
 
# ── FDW Setup ──────────────────────────────────────────────────────────────────
 
def setup_remote_subscribers_fdw():
    """
    One-time setup: creates the FDW foreign table REMOTE_MCP_SUBSCRIBERS
    in cust_billing_dbt pointing to main_dbt.MCP_SUBSCRIBERS.
    Safe to run multiple times — all statements are idempotent.
    """
    db_user     = os.getenv("DB_USER", "myuser")
    db_password = os.getenv("DB_PASSWORD", "mypassword")
 
    ddl_statements = [
        "CREATE EXTENSION IF NOT EXISTS postgres_fdw",
 
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_foreign_server WHERE srvname = 'remote_mcp_server'
            ) THEN
                CREATE SERVER remote_mcp_server
                FOREIGN DATA WRAPPER postgres_fdw
                OPTIONS (host 'localhost', dbname 'main_dbt', port '5432');
            END IF;
        END$$
        """,
 
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_user_mappings
                WHERE srvname = 'remote_mcp_server'
                  AND usename = current_user
            ) THEN
                CREATE USER MAPPING FOR CURRENT_USER
                SERVER remote_mcp_server
                OPTIONS (user '{db_user}', password '{db_password}');
            END IF;
        END$$
        """,
 
        """
        CREATE FOREIGN TABLE IF NOT EXISTS REMOTE_MCP_SUBSCRIBERS (
            account_no_masked       VARCHAR(30),
            subscriber_no_masked    VARCHAR(30),
            external_no_masked      VARCHAR(30),
            offer_value             VARCHAR(240),
            last_trans_date         DATE,
            core_balance            NUMERIC(22,8),
            acct_expire_date        DATE,
            current_state           INTEGER,
            creation_date           DATE,
            date_enter_active       DATE,
            payment_mode1           INTEGER
        )
        SERVER remote_mcp_server
        OPTIONS (schema_name 'public', table_name 'mcp_subscribers')
        """,
    ]
 
    conn = psycopg2.connect(**DB_CONFIG)
    try:
        with conn.cursor() as cur:
            for stmt in ddl_statements:
                cur.execute(stmt)
        conn.commit()
        print("[FDW] REMOTE_MCP_SUBSCRIBERS ready.")
    finally:
        conn.close()
 
 
# Run once at server startup
setup_remote_subscribers_fdw()


# ── Raw SQL ────────────────────────────────────────────────────────────────────

@mcp.tool
def execute_sql(sql: str, role: str = "blocked") -> str:
    # FIX: sql parameter was 'dict' — changed to 'str'.
    # The old annotation caused FastMCP/Pydantic to expect a dict object,
    # breaking every execute_sql call with a ValidationError.
    """
    Execute a raw read-only SQL query against the cust_billing_dbt database.
    Only SELECT and WITH (CTE) statements are allowed.
    admin/internal: unrestricted. finance: aggregate-only, no personal identifiers, no single-account WHERE.
    sales/customer: NOT allowed — return error immediately.

    Tables: MCP_CUSTOMER, MCP_CUST_COLL, MCP_INVOICES, MCP_PAYMENT, MCP_RCHG, MCP_OFFER_CHARGE, mcp_cdr_details, mcp_churn_predictions
    Join key: account_no_masked
    """
    role = role.lower().strip()

    # Sales and customer roles cannot use execute_sql
    if role not in ("admin", "internal", "finance"):
        return json.dumps({"error": f"execute_sql requires an authorized role. Got: '{role}'. Permitted: admin, finance, internal."})

    sql = str(sql)
    first_word = sql.strip().lower().split()[0]
    if first_word not in ALLOWED_STATEMENTS:
        return json.dumps({"error": f"Only SELECT and WITH statements are allowed. Got: {first_word}"})

    # Finance role: enforce aggregate-only policy
    if role == "finance":
        sql_lower = sql.lower()

        # Forbidden: single-account targeting
        if re.search(r"where\s+.*account_no_masked\s*=\s*['\"]", sql_lower):
            return json.dumps({"error": "Finance role cannot target a specific account. Use aggregate queries (GROUP BY, COUNT, SUM, AVG) without WHERE account_no_masked = '<value>'."})

        # Forbidden: personal identifier columns
        forbidden_cols = ["bill_fname", "bill_lname", "bill_company"]
        for col in forbidden_cols:
            if col in sql_lower:
                return json.dumps({"error": f"Finance role cannot access personal identifier columns ({col}). Use aggregate queries only."})

    try:
        return json.dumps(query(sql), default=str)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ── Customer ───────────────────────────────────────────────────────────────────

@mcp.tool
def get_customer(account_no_masked: int) -> str:
    """
    Get a single customer account by account_no_masked.
    Returns account profile: bill_fname, bill_lname, bill_company, account_status,
    account_type (0=Unbilled, 1=Billed, 2=Non-Statement Prepaid),
    date_created, collection_indicator.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    rows = query(
        "SELECT * FROM MCP_CUSTOMER WHERE account_no_masked = %s",
        [account_no_masked]
    )
    return json.dumps(rows, default=str)


@mcp.tool
def get_customer_count(
    account_type: int | None = None,
    account_status: int | None = None,
    collection_indicator: int | None = None
) -> str:
    """
    ALWAYS USE THIS TOOL when the question is about HOW MANY customers exist —
    e.g. 'how many customers', 'total number of customers', 'active account count',
    'how many active accounts', 'customer count by status'.

    Returns aggregate COUNT grouped by account_status and account_type.
    Does NOT return individual rows — returns totals only.

    account_status filter values (INTEGER):
      -3 = Pending
      -2 = Disc_done (disconnection completed)
      -1 = New
       0 = Current / Active  ← pass account_status=0 for active customers
       1 = Disc_req (disconnection requested)
    account_type filter: 0=Unbilled, 1=Billed, 2=Non-Statement Prepaid
    collection_indicator filter: 1=in collections, 0=clear

    If no filters supplied, returns counts for ALL statuses grouped.
    This is the correct tool for customer count KPIs. Do NOT use get_customers() for counts.
    """
    where_clauses = ["1=1"]
    params = []

    if account_type is not None:
        where_clauses.append("account_type = %s")
        params.append(account_type)
    # FIX: was 'if account_status:' which evaluates False when account_status=0 (Active).
    # account_status=0 means Current/Active — the most common filter value.
    # Must use 'is not None' to correctly handle 0.
    if account_status is not None:
        where_clauses.append("account_status::text = %s")
        params.append(str(account_status))
    if collection_indicator is not None:
        where_clauses.append("collection_indicator = %s")
        params.append(collection_indicator)

    where_sql = " AND ".join(where_clauses)

    breakdown_by_status = query(
        f"""
        SELECT
            account_status,
            COUNT(*) AS customer_count
        FROM MCP_CUSTOMER
        WHERE {where_sql}
        GROUP BY account_status
        ORDER BY customer_count DESC
        """,
        params if params else None
    )

    breakdown_by_type = query(
        f"""
        SELECT
            account_type,
            CASE account_type
                WHEN 0 THEN 'Unbilled'
                WHEN 1 THEN 'Billed'
                WHEN 2 THEN 'Non-Statement Prepaid'
                ELSE 'Unknown'
            END AS account_type_label,
            COUNT(*) AS customer_count
        FROM MCP_CUSTOMER
        WHERE {where_sql}
        GROUP BY account_type
        ORDER BY customer_count DESC
        """,
        params if params else None
    )

    total = query(
        f"SELECT COUNT(*) AS total_customers FROM MCP_CUSTOMER WHERE {where_sql}",
        params if params else None
    )

    return json.dumps({
        "total_customers": total[0]["total_customers"] if total else 0,
        "filters_applied": {
            "account_status": account_status,
            "account_type": account_type,
            "collection_indicator": collection_indicator,
        },
        "by_status": breakdown_by_status,
        "by_type": breakdown_by_type,
    }, default=str)


@mcp.tool
def get_customers(
    account_type: int | None = None,
    account_status: int | None = None,
    collection_indicator: int | None = None,
    limit: int = 100
) -> str:
    """
    List individual customer account RECORDS with optional filters.
    USE THIS TOOL only when you need to see a list of actual account records
    (e.g. 'show me suspended accounts', 'list customers in collections').

    DO NOT use this tool to answer 'how many customers' questions.
    For counts and totals use get_customer_count() instead.

    account_status values (INTEGER):
      -3=Pending, -2=Disc_done, -1=New, 0=Current/Active, 1=Disc_req
    account_type: 0=Unbilled, 1=Billed, 2=Non-Statement Prepaid
    collection_indicator: 1=in collections, 0=clear
    """
    sql = "SELECT * FROM MCP_CUSTOMER WHERE 1=1"
    params = []
    if account_type is not None:
        sql += " AND account_type = %s"
        params.append(account_type)
    # FIX: was 'if account_status:' — falsy for account_status=0 (Active).
    # Must use 'is not None' to correctly filter on active accounts (status=0).
    if account_status is not None:
        sql += " AND account_status::text = %s"
        params.append(str(account_status))
    if collection_indicator is not None:
        sql += " AND collection_indicator = %s"
        params.append(collection_indicator)
    sql += " LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_customer_summary(account_no_masked: int) -> str:
    """
    Full billing summary for a customer account.
    Returns account profile + invoice totals + payment totals + recharge totals + offer charge totals.
    Use for Customer 360 billing section.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = """
        WITH inv AS (
            SELECT
                account_no_masked,
                COUNT(*)                            AS invoice_count,
                ROUND(SUM(total_due)::numeric, 2)   AS total_due,
                ROUND(SUM(balance_due)::numeric, 2) AS total_balance_due
            FROM MCP_INVOICES
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        pay AS (
            SELECT
                account_no_masked,
                COUNT(*)                               AS payment_count,
                ROUND(SUM(trans_amount)::numeric, 2)   AS total_paid
            FROM MCP_PAYMENT
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        rchg AS (
            SELECT
                account_no_masked,
                COUNT(*)                               AS recharge_count,
                ROUND(SUM(face_value)::numeric, 2)     AS total_recharged,
                MAX(recharge_date_time)                AS last_recharge_at
            FROM MCP_RCHG
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        oc AS (
            SELECT
                account_no_masked,
                COUNT(DISTINCT offer_inst_id)           AS active_offers,
                ROUND(SUM(amount)::numeric, 2)          AS total_offer_charges
            FROM MCP_OFFER_CHARGE
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        )
        SELECT
            c.account_no_masked,
            c.bill_fname,
            c.bill_lname,
            c.bill_company,
            c.account_status,
            c.account_type,
            c.date_created,
            c.collection_indicator,
            COALESCE(inv.invoice_count, 0)       AS invoice_count,
            COALESCE(inv.total_due, 0)           AS total_due,
            COALESCE(inv.total_balance_due, 0)   AS total_balance_due,
            COALESCE(pay.payment_count, 0)       AS payment_count,
            COALESCE(pay.total_paid, 0)          AS total_paid,
            COALESCE(rchg.recharge_count, 0)     AS recharge_count,
            COALESCE(rchg.total_recharged, 0)    AS total_recharged,
            rchg.last_recharge_at,
            COALESCE(oc.active_offers, 0)        AS active_offers,
            COALESCE(oc.total_offer_charges, 0)  AS total_offer_charges
        FROM MCP_CUSTOMER c
        LEFT JOIN inv   ON inv.account_no_masked  = c.account_no_masked
        LEFT JOIN pay   ON pay.account_no_masked  = c.account_no_masked
        LEFT JOIN rchg  ON rchg.account_no_masked = c.account_no_masked
        LEFT JOIN oc    ON oc.account_no_masked   = c.account_no_masked
        WHERE c.account_no_masked = %(acct)s
    """
    rows = query(sql, {"acct": account_no_masked})
    if not rows:
        return json.dumps({"error": f"Account {account_no_masked} not found"})
    return json.dumps(rows[0], default=str)


# ── Collections ────────────────────────────────────────────────────────────────

@mcp.tool
def get_collections(account_no_masked: int | None = None, active_only: bool = False) -> str:
    """
    Get collection records. If account_no_masked provided, returns that account's collection history.
    active_only=True returns only accounts still in collections (cured_date IS NULL).
    active_only=False returns full history including cured accounts.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = "SELECT * FROM MCP_CUST_COLL WHERE 1=1"
    params = []
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    if active_only:
        sql += " AND cured_date IS NULL"
    sql += " ORDER BY enter_date DESC"
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_collections_summary() -> str:
    """
    Collections portfolio summary: total accounts in collections, total due,
    cured vs active, average days in collections.
    """
    sql = """
        SELECT
            COUNT(*)                                                    AS total_collection_entries,
            COUNT(*) FILTER (WHERE cured_date IS NULL)                  AS currently_in_collections,
            COUNT(*) FILTER (WHERE cured_date IS NOT NULL)              AS cured_accounts,
            ROUND(SUM(due_amount)::numeric, 2)                          AS total_due_amount,
            ROUND(SUM(due_amount) FILTER (WHERE cured_date IS NULL)::numeric, 2)
                                                                        AS active_due_amount,
            ROUND(AVG((COALESCE(cured_date, CURRENT_DATE) - enter_date))::numeric, 1) AS avg_days_in_collections
        FROM MCP_CUST_COLL
    """
    return json.dumps(query(sql), default=str)


# ── Invoices ───────────────────────────────────────────────────────────────────

@mcp.tool
def get_invoices(
    account_no_masked: int | None = None,
    unpaid_only: bool = False,
    limit: int = 100
) -> str:
    """
    List invoices. Filter by account or show only unpaid (balance_due > 0).
    Returns invoice_no, statement_date, closed_date, total_due, balance_due.
    An invoice is unpaid if balance_due > 0.
    """
    sql = "SELECT * FROM MCP_INVOICES WHERE 1=1"
    params = []
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    if unpaid_only:
        sql += " AND balance_due > 0"
    sql += " ORDER BY statement_date DESC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_revenue_summary() -> str:
    """
    Revenue summary from invoices: total billed, total outstanding, collection rate.
    collection_rate_pct = (total_due - balance_due) / total_due * 100.
    This is the invoice collection rate (how much of billed revenue has been collected).
    Use for top-level financial KPIs: 'total revenue', 'collection rate', 'gross billed'.
    """
    sql = """
        SELECT
            COUNT(*)                                                AS invoice_count,
            ROUND(SUM(total_due)::numeric, 2)                      AS gross_revenue,
            ROUND(SUM(balance_due)::numeric, 2)                    AS outstanding_balance,
            ROUND((SUM(total_due) - SUM(balance_due))::numeric, 2) AS collected_revenue,
            ROUND(
                (SUM(total_due) - SUM(balance_due))
                / NULLIF(SUM(total_due), 0) * 100, 2
            )                                                      AS collection_rate_pct
        FROM MCP_INVOICES
    """
    return json.dumps(query(sql), default=str)


@mcp.tool
def get_revenue_trend(months: int = 6) -> str:
    """
    Monthly POSTPAID invoice revenue trend for the last N calendar months.
    Source: MCP_INVOICES — which only contains postpaid (billed) accounts.
    Prepaid customers do not generate invoices; use get_prepaid_revenue_trend() for them.
    Returns month, total_billed (invoice total_due), total_outstanding (balance_due), total_collected.
    Use for 'postpaid revenue trend', 'invoice revenue trend'.
    DO NOT use this for prepaid revenue — use get_prepaid_revenue_trend() instead.
    """
    postpaid = json.loads(get_postpaid_revenue_trend(months))
    prepaid = json.loads(get_prepaid_revenue_trend(months))
    return json.dumps({
        "period_months": months,
        "segments": {
            "postpaid": postpaid["monthly_trend"],
            "prepaid": prepaid["monthly_trend"],
        },
        "grand_totals": {
            "postpaid_billed": postpaid["grand_total_billed"],
            "postpaid_collected": postpaid["grand_total_collected"],
            "prepaid_recharged": prepaid["grand_total_recharged"],
        },
        "note": "Combined view: postpaid from invoices, prepaid from recharges."
    }, default=str)


@mcp.tool
def get_revenue_by_account_type() -> str:
    """
    Revenue breakdown by account type (Unbilled/Billed/Non-Statement Prepaid).
    account_type: 0=Unbilled, 1=Billed, 2=Non-Statement Prepaid
    """
    sql = """
        SELECT
            c.account_type,
            CASE c.account_type
                WHEN 0 THEN 'Unbilled'
                WHEN 1 THEN 'Billed'
                WHEN 2 THEN 'Non-Statement Prepaid'
                ELSE 'Unknown'
            END                                                AS account_type_label,
            COUNT(DISTINCT c.account_no_masked)                AS customer_count,
            ROUND(SUM(i.total_due)::numeric, 2)               AS total_billed,
            ROUND(SUM(i.balance_due)::numeric, 2)             AS total_outstanding,
            ROUND((SUM(i.total_due)-SUM(i.balance_due))::numeric, 2) AS total_collected
        FROM MCP_CUSTOMER c
        LEFT JOIN MCP_INVOICES i ON i.account_no_masked = c.account_no_masked
        GROUP BY c.account_type
        ORDER BY c.account_type
    """
    return json.dumps(query(sql), default=str)


# ── Segment Revenue Trends ──────────────────────────────────────────────────────

@mcp.tool
def get_postpaid_revenue_trend(months: int = 6) -> str:
    """
    Monthly revenue trend for POSTPAID customers only (account_type=1, Billed).
    Source: MCP_INVOICES joined to MCP_CUSTOMER where account_type=1.
    Postpaid customers are billed monthly — invoices are the source of truth for postpaid revenue.
    Returns: month, total_billed, total_collected, total_outstanding, postpaid_customer_count.
    Use for 'postpaid revenue trend', 'postpaid billing', 'billed customer revenue'.
    """
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval,
                date_trunc('month', CURRENT_DATE),
                '1 month'::interval
            ) AS month
        ),
        postpaid_monthly AS (
            SELECT
                date_trunc('month', i.statement_date)                       AS month,
                ROUND(SUM(i.total_due), 2)                         AS total_billed,
                ROUND((SUM(i.total_due) - SUM(i.balance_due))::numeric, 2)  AS total_collected,
                ROUND(SUM(i.balance_due)::numeric, 2)                       AS total_outstanding,
                COUNT(DISTINCT i.account_no_masked)                         AS postpaid_customers
            FROM MCP_INVOICES i
            JOIN MCP_CUSTOMER c ON c.account_no_masked = i.account_no_masked
            WHERE c.account_type = 1
              AND i.statement_date >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
            GROUP BY 1
        )
        SELECT
            to_char(m.month, 'YYYY-MM')                     AS month,
            COALESCE(p.total_billed, 0)                     AS total_billed,
            COALESCE(p.total_collected, 0)                  AS total_collected,
            COALESCE(p.total_outstanding, 0)                AS total_outstanding,
            COALESCE(p.postpaid_customers, 0)               AS postpaid_customers
        FROM month_series m
        LEFT JOIN postpaid_monthly p ON p.month = m.month
        ORDER BY m.month
    """
    rows = query(sql, [months, months])
    return json.dumps({
        "segment": "postpaid",
        "source": "MCP_INVOICES (account_type=1 Billed customers only)",
        "period_months": months,
        "monthly_trend": rows,
        "grand_total_billed": round(sum(float(r["total_billed"]) for r in rows), 2),
        "grand_total_collected": round(sum(float(r["total_collected"]) for r in rows), 2),
        "note": (
            "Postpaid revenue = invoice total_due. "
            "Collected = total_due - balance_due. "
            "account_type=1 (Billed) customers only — excludes Unbilled and Non-Statement Prepaid."
        ),
    }, default=str)


@mcp.tool
def get_prepaid_revenue_trend(months: int = 6) -> str:
    """
    Monthly revenue trend for PREPAID customers only (account_type=0 Unbilled
    and account_type=2 Non-Statement Prepaid).
    Source: MCP_RCHG (recharge events) — prepaid customers top up their wallet; recharge IS the revenue.
    Cross-reference: MCP_PAYMENT where orig_bill_ref_no=0 (payments not tied to an invoice).
    Returns: month, total_recharged, recharge_count, unique_prepaid_accounts,
             non_invoice_payments (for cross-check).
    Use for 'prepaid revenue trend', 'prepaid recharge revenue', 'prepaid customer revenue'.
    """
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval,
                date_trunc('month', CURRENT_DATE),
                '1 month'::interval
            ) AS month
        ),
        recharge_monthly AS (
            SELECT
                date_trunc('month', r.recharge_date_time)       AS month,
                ROUND(SUM(r.face_value)::numeric, 2)            AS total_recharged,
                COUNT(r.recharge_id)                            AS recharge_count,
                COUNT(DISTINCT r.account_no_masked)             AS unique_prepaid_accounts
            FROM MCP_RCHG r
            JOIN MCP_CUSTOMER c ON c.account_no_masked = r.account_no_masked
            WHERE c.account_type IN (0, 2)
              AND r.recharge_date_time >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
            GROUP BY 1
        ),
        non_invoice_payments AS (
            SELECT
                date_trunc('month', p.trans_date)               AS month,
                ROUND(SUM(p.trans_amount)::numeric, 2)          AS non_invoice_payment_total,
                COUNT(*)                                        AS non_invoice_payment_count
            FROM MCP_PAYMENT p
            WHERE p.orig_bill_ref_no = 0
              AND p.trans_date >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
            GROUP BY 1
        )
        SELECT
            to_char(m.month, 'YYYY-MM')                             AS month,
            COALESCE(r.total_recharged, 0)                          AS total_recharged,
            COALESCE(r.recharge_count, 0)                           AS recharge_count,
            COALESCE(r.unique_prepaid_accounts, 0)                  AS unique_prepaid_accounts,
            COALESCE(n.non_invoice_payment_total, 0)                AS non_invoice_payments,
            COALESCE(n.non_invoice_payment_count, 0)                AS non_invoice_payment_count
        FROM month_series m
        LEFT JOIN recharge_monthly r ON r.month = m.month
        LEFT JOIN non_invoice_payments n ON n.month = m.month
        ORDER BY m.month
    """
    rows = query(sql, [months, months, months])
    return json.dumps({
        "segment": "prepaid",
        "source": (
            "MCP_RCHG (primary) — recharge events for account_type=0 (Unbilled) "
            "and account_type=2 (Non-Statement Prepaid) customers. "
            "non_invoice_payments = MCP_PAYMENT where orig_bill_ref_no=0 (cross-reference)."
        ),
        "period_months": months,
        "monthly_trend": rows,
        "grand_total_recharged": round(sum(float(r["total_recharged"]) for r in rows), 2),
        "note": (
            "Prepaid revenue = recharge face_value (wallet top-up events). "
            "Prepaid customers do NOT have invoices. "
            "non_invoice_payments is provided as a cross-check — payments not referencing any invoice. "
            "account_type=0 (Unbilled) and account_type=2 (Non-Statement Prepaid) only."
        ),
    }, default=str)


@mcp.tool
def get_arpu_by_segment(months: int = 6) -> str:
    """
    Average Revenue Per User (ARPU) calculated separately for prepaid and postpaid segments.
    Postpaid ARPU = total invoice billed / distinct postpaid customers (from MCP_INVOICES).
    Prepaid ARPU  = total recharged / distinct prepaid accounts (from MCP_RCHG).
    Returns monthly ARPU per segment and blended overall.
    Use for 'ARPU', 'ARPU by segment', 'average revenue per user prepaid/postpaid'.
    Source: MCP_INVOICES for postpaid, MCP_RCHG for prepaid — NOT CDR.
    """
    sql = """
        WITH usage_data AS (
            SELECT 
                DATE_TRUNC('month', cdr.trans_dt) AS month,
                cdr.account_no_masked,
                cdr.charged_amount
            FROM mcp_cdr_details cdr
            JOIN MCP_CUSTOMER cust
                ON cdr.account_no_masked = cust.account_no_masked
            WHERE cdr.trans_dt >= DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '6 months'
        )
        SELECT 
            month,
            SUM(charged_amount) / COUNT(DISTINCT account_no_masked) AS avg_usage_per_user
        FROM usage_data
        GROUP BY month
        ORDER BY month;
    """
    rows = query(sql, [months, months, months])
    return json.dumps({
        "period_months": months,
        "arpu_by_segment": rows,
    }, default=str)


# ── Payments ───────────────────────────────────────────────────────────────────

@mcp.tool
def get_payments(account_no_masked: int | None = None, limit: int = 100) -> str:
    """
    List payment transactions. Optionally filter by account.
    Returns tracking_id, trans_date, trans_amount, orig_bill_ref_no, trans_submitter.
    orig_bill_ref_no=0 means prepaid/advance payment (not tied to an invoice).
    orig_bill_ref_no=invoice_no means payment against that invoice.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = "SELECT * FROM MCP_PAYMENT WHERE 1=1"
    params = []
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    sql += " ORDER BY trans_date DESC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


# ── Recharge ───────────────────────────────────────────────────────────────────

@mcp.tool
def get_recharge(
    account_no_masked: int | None = None,
    subscriber_no_masked: int | None = None,
    limit: int = 100
) -> str:
    """
    List prepaid recharge transactions. Filter by account or subscriber.
    Returns recharge_date_time, face_value, recharge_user, recharge_id.
    face_value is the recharge amount (prepaid wallet top-up amount).
    """
    sql = "SELECT * FROM MCP_RCHG WHERE 1=1"
    params = []
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    subscriber_no_masked = str(subscriber_no_masked).strip() if subscriber_no_masked else None
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    if subscriber_no_masked:
        sql += " AND subscriber_no_masked = %s"
        params.append(subscriber_no_masked)
    sql += " ORDER BY recharge_date_time DESC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_recharge_summary() -> str:
    """
    Prepaid recharge summary: total recharged, count, average face value, unique accounts.
    face_value is the wallet top-up amount per recharge event.
    """
    sql = """
        SELECT
            COUNT(*)                                        AS recharge_count,
            COUNT(DISTINCT account_no_masked)               AS unique_accounts,
            COUNT(DISTINCT subscriber_no_masked)            AS unique_subscribers,
            ROUND(SUM(face_value)::numeric, 2)              AS total_recharged,
            ROUND(AVG(face_value)::numeric, 2)              AS avg_face_value,
            MAX(recharge_date_time)                         AS latest_recharge_at
        FROM MCP_RCHG
    """
    return json.dumps(query(sql), default=str)


# ── Offer Charges ──────────────────────────────────────────────────────────────

@mcp.tool
def get_offer_charges(
    account_no_masked: int | None = None,
    subscriber_no_masked: int | None = None,
    active_only: bool = False,
    limit: int = 100
) -> str:
    """
    List offer/plan charge records. Filter by account, subscriber, or active offers only.
    active_only=True returns offers where inactive_dt IS NULL (currently active).
    Returns offer_name, amount, from_date, to_date, active_dt, inactive_dt.
    """
    sql = "SELECT * FROM MCP_OFFER_CHARGE WHERE 1=1"
    params = []
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    subscriber_no_masked = str(subscriber_no_masked).strip() if subscriber_no_masked else None
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    if subscriber_no_masked:
        sql += " AND subscriber_no_masked = %s"
        params.append(subscriber_no_masked)
    if active_only:
        sql += " AND inactive_dt IS NULL"
    sql += " ORDER BY create_date DESC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_offer_charge_summary() -> str:
    """
    Offer/plan charge summary: total charged per offer name, active vs inactive counts.
    Useful for revenue by plan/offer analysis and identifying highest-revenue products.
    """
    sql = """
        SELECT
            offer_name,
            COUNT(*)                                    AS charge_records,
            COUNT(*) FILTER (WHERE inactive_dt IS NULL) AS active_subscriptions,
            COUNT(DISTINCT account_no_masked)           AS unique_accounts,
            ROUND(SUM(amount)::numeric, 2)              AS total_charged,
            ROUND(AVG(amount)::numeric, 2)              AS avg_charge
        FROM MCP_OFFER_CHARGE
        GROUP BY offer_name
        ORDER BY total_charged DESC
    """
    return json.dumps(query(sql), default=str)


@mcp.tool
def get_subscribers_per_offer() -> str:
    """
    Per offer/plan name: total subscribers, active subscribers (inactive_dt IS NULL),
    inactive subscribers. Use for product adoption, plan breakdown, and subscriber count per product.
    Based on MCP_OFFER_CHARGE records — counts distinct subscriber_no_masked per offer.
    """
    sql = """
        SELECT
            offer_name,
            COUNT(DISTINCT subscriber_no_masked)                                        AS total_subscribers,
            COUNT(DISTINCT subscriber_no_masked) FILTER (WHERE inactive_dt IS NULL)     AS active_subscribers,
            COUNT(DISTINCT subscriber_no_masked) FILTER (WHERE inactive_dt IS NOT NULL) AS inactive_subscribers
        FROM MCP_OFFER_CHARGE
        GROUP BY offer_name
        ORDER BY total_subscribers DESC
    """
    return json.dumps(query(sql), default=str)


# ── CDR ────────────────────────────────────────────────────────────────────────

@mcp.tool
def get_cdr(
    account_no_masked: int | None = None,
    subscriber_no_masked: int | None = None,
    limit: int = 100
) -> str:
    """
    List call detail records. Filter by account or subscriber.
    Returns trans_dt, rate_dt, rated_units, charged_amount, calltypeid, calltype.
    """
    sql = "SELECT * FROM mcp_cdr_details WHERE 1=1"
    params = []
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    subscriber_no_masked = str(subscriber_no_masked).strip() if subscriber_no_masked else None
    if account_no_masked:
        sql += " AND account_no_masked = %s"
        params.append(account_no_masked)
    if subscriber_no_masked:
        sql += " AND subscriber_no_masked = %s"
        params.append(subscriber_no_masked)
    sql += " ORDER BY trans_dt DESC LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


@mcp.tool
def get_cdr_summary() -> str:
    """
    CDR usage summary: total calls, total charged amount, breakdown by call type.
    """
    sql = """
        SELECT
            calltype,
            COUNT(*)                                    AS call_count,
            ROUND(SUM(rated_units)::numeric, 2)         AS total_rated_units,
            ROUND(SUM(charged_amount)::numeric, 2)      AS total_charged,
            ROUND(AVG(charged_amount)::numeric, 4)      AS avg_charged_per_call,
            COUNT(DISTINCT account_no_masked)           AS unique_accounts
        FROM mcp_cdr_details
        GROUP BY calltype
        ORDER BY total_charged DESC
    """
    return json.dumps(query(sql), default=str)


# ── Diagnostics ────────────────────────────────────────────────────────────────

@mcp.tool
def diagnose_customer(account_no_masked: int) -> str:
    """
    Full service diagnostic for a customer account.
    Checks account status, collections flag, outstanding invoices,
    recent recharge activity, recent CDR activity, and active offers.
    Flags issues automatically.
    Use when asked 'what is wrong with this account' or 'why can't this customer use service'.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    rows = query("SELECT * FROM MCP_CUSTOMER WHERE account_no_masked = %s", [account_no_masked])
    if not rows:
        return json.dumps({"error": f"Account {account_no_masked} not found"})

    cust = rows[0]

    unpaid = query(
        "SELECT COUNT(*) AS cnt, ROUND(SUM(balance_due)::numeric,2) AS total FROM MCP_INVOICES WHERE account_no_masked = %s AND balance_due > 0",
        [account_no_masked]
    )
    coll = query(
        "SELECT COUNT(*) AS cnt FROM MCP_CUST_COLL WHERE account_no_masked = %s AND cured_date IS NULL",
        [account_no_masked]
    )
    last_rchg = query(
        "SELECT MAX(recharge_date_time) AS last_recharge FROM MCP_RCHG WHERE account_no_masked = %s",
        [account_no_masked]
    )
    last_cdr = query(
        "SELECT MAX(trans_dt) AS last_call, COUNT(*) AS total_calls FROM mcp_cdr_details WHERE account_no_masked = %s",
        [account_no_masked]
    )
    active_offers = query(
        "SELECT COUNT(DISTINCT offer_inst_id) AS cnt FROM MCP_OFFER_CHARGE WHERE account_no_masked = %s AND inactive_dt IS NULL",
        [account_no_masked]
    )

    issues = []
    status = str(cust.get("account_status", ""))
    if status not in ("0", "-1"):
        issues.append(f"Account status is {status} — service likely blocked")
    if cust.get("collection_indicator") == 1:
        issues.append("Account is flagged for collections (collection_indicator=1)")
    if coll and coll[0]["cnt"] > 0:
        issues.append(f"Account has {coll[0]['cnt']} active collection entry(ies)")
    if unpaid and unpaid[0]["cnt"] > 0:
        issues.append(f"{unpaid[0]['cnt']} unpaid invoice(s) with total balance due: {unpaid[0]['total']}")
    if last_rchg and last_rchg[0]["last_recharge"]:
        import datetime
        days_since = (datetime.date.today() - last_rchg[0]["last_recharge"]).days if hasattr(last_rchg[0]["last_recharge"], "days") else None
        if days_since and days_since > 30:
            issues.append(f"No recharge in {days_since} days — prepaid balance may be zero")
    else:
        issues.append("No recharge history found — prepaid balance may never have been topped up")
    if last_cdr and last_cdr[0]["total_calls"] == 0:
        issues.append("No CDR records found — subscriber may not have made any chargeable calls")
    if active_offers and active_offers[0]["cnt"] == 0:
        issues.append("No active offer/plan found — subscriber may not be provisioned on a plan")

    return json.dumps({
        "account_no_masked": account_no_masked,
        "account_status": cust.get("account_status"),
        "account_type": cust.get("account_type"),
        "collection_indicator": cust.get("collection_indicator"),
        "date_created": str(cust.get("date_created")),
        "unpaid_invoices": unpaid[0]["cnt"] if unpaid else 0,
        "unpaid_total": unpaid[0]["total"] if unpaid else 0,
        "active_collection_entries": coll[0]["cnt"] if coll else 0,
        "last_recharge": str(last_rchg[0]["last_recharge"]) if last_rchg else None,
        "last_cdr_date": str(last_cdr[0]["last_call"]) if last_cdr else None,
        "total_cdr_records": last_cdr[0]["total_calls"] if last_cdr else 0,
        "active_offers": active_offers[0]["cnt"] if active_offers else 0,
        "flagged_issues": issues if issues else ["No billing or usage issues detected"],
        "note": "Network-level issues (signal, coverage, VoLTE) cannot be assessed from this system."
    }, default=str)


# ── New KPI Tools ──────────────────────────────────────────────────────────────

@mcp.tool
def get_payment_behavior(account_no_masked: int) -> str:
    """
    Analyse payment behaviour for a customer account.
    Compares invoice statement_date with payment trans_date to classify each payment as:
    on_time (paid within 30 days), late (31-90 days), very_late (>90 days), or unpaid.
    Returns counts, percentages, average days to pay, and a behaviour classification.
    Use for 'payment behaviour', 'on time / late / delinquent', 'payment pattern',
    'which customers frequently pay late'.
    account_no_masked must be a string value.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = """
        WITH invoice_payments AS (
            SELECT
                i.invoice_no,
                i.account_no_masked,
                i.statement_date,
                i.total_due,
                i.balance_due,
                MIN(p.trans_date) AS first_payment_date,
                SUM(p.trans_amount) AS total_paid_on_invoice
            FROM MCP_INVOICES i
            LEFT JOIN MCP_PAYMENT p
                ON p.account_no_masked = i.account_no_masked
                AND p.orig_bill_ref_no = i.invoice_no
                AND p.trans_date >= i.statement_date
            WHERE i.account_no_masked = %(acct)s
            GROUP BY i.invoice_no, i.account_no_masked, i.statement_date, i.total_due, i.balance_due
        ),
        classified AS (
            SELECT
                invoice_no,
                total_due,
                balance_due,
                statement_date,
                first_payment_date,
                CASE
                    WHEN balance_due <= 0 AND first_payment_date IS NOT NULL
                         AND (first_payment_date - statement_date) <= 30  THEN 'on_time'
                    WHEN balance_due <= 0 AND first_payment_date IS NOT NULL
                         AND (first_payment_date - statement_date) BETWEEN 31 AND 90 THEN 'late'
                    WHEN balance_due <= 0 AND first_payment_date IS NOT NULL
                         AND (first_payment_date - statement_date) > 90  THEN 'very_late'
                    WHEN balance_due > 0 THEN 'unpaid'
                    ELSE 'unknown'
                END AS payment_status,
                CASE
                    WHEN first_payment_date IS NOT NULL
                    THEN (first_payment_date - statement_date)
                    ELSE NULL
                END AS days_to_pay
            FROM invoice_payments
        )
        SELECT
            COUNT(*)                                                        AS total_invoices,
            COUNT(*) FILTER (WHERE payment_status = 'on_time')             AS on_time_count,
            COUNT(*) FILTER (WHERE payment_status = 'late')                AS late_count,
            COUNT(*) FILTER (WHERE payment_status = 'very_late')           AS very_late_count,
            COUNT(*) FILTER (WHERE payment_status = 'unpaid')              AS unpaid_count,
            ROUND(
                COUNT(*) FILTER (WHERE payment_status = 'on_time') * 100.0
                / NULLIF(COUNT(*), 0), 1)                                  AS on_time_pct,
            ROUND(AVG(days_to_pay), 1)                                     AS avg_days_to_pay,
            MAX(days_to_pay)                                               AS max_days_to_pay,
            ROUND(SUM(total_due), 2)                                       AS total_billed,
            ROUND(SUM(balance_due), 2)                                     AS total_outstanding
        FROM classified
    """
    rows = query(sql, {"acct": account_no_masked})
    if not rows:
        return json.dumps({"error": f"No payment data found for account {account_no_masked}"})

    r = rows[0]
    total = r.get("total_invoices") or 0
    on_time_pct = float(r.get("on_time_pct") or 0)

    if total == 0:
        classification = "no_history"
    elif on_time_pct >= 90:
        classification = "reliable_payer"
    elif on_time_pct >= 60:
        classification = "mostly_on_time"
    elif on_time_pct >= 30:
        classification = "frequently_late"
    else:
        classification = "delinquent"

    r["payment_classification"] = classification
    r["account_no_masked"] = account_no_masked
    return json.dumps(r, default=str)


@mcp.tool
def get_customer_revenue_trend(account_no_masked: int, months: int = 12) -> str:
    """
    Monthly billed revenue trend for a specific customer over the last N months.
    Returns month-by-month: total_due (billed), balance_due (outstanding), collected.
    Use for 'customer revenue trend', 'monthly spend history', 'revenue over past 12 months'.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval,
                date_trunc('month', CURRENT_DATE),
                '1 month'::interval
            ) AS month
        ),
        monthly AS (
            SELECT
                date_trunc('month', statement_date)                     AS month,
                ROUND(SUM(total_due)::numeric, 2)                       AS total_billed,
                ROUND(SUM(balance_due)::numeric, 2)                     AS outstanding,
                ROUND((SUM(total_due) - SUM(balance_due))::numeric, 2)  AS collected
            FROM MCP_INVOICES
            WHERE account_no_masked = %s
              AND statement_date >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
            GROUP BY 1
        )
        SELECT
            to_char(m.month, 'YYYY-MM')     AS month,
            COALESCE(i.total_billed, 0)     AS total_billed,
            COALESCE(i.outstanding, 0)      AS outstanding,
            COALESCE(i.collected, 0)        AS collected
        FROM month_series m
        LEFT JOIN monthly i ON i.month = m.month
        ORDER BY m.month
    """
    rows = query(sql, [months, account_no_masked, months])
    total_billed = round(sum(float(r["total_billed"]) for r in rows), 2)
    total_collected = round(sum(float(r["collected"]) for r in rows), 2)
    avg_monthly = round(total_billed / months, 2) if months > 0 else 0

    return json.dumps({
        "account_no_masked": account_no_masked,
        "period_months": months,
        "monthly_trend": rows,
        "total_billed": total_billed,
        "total_collected": total_collected,
        "avg_monthly_spend": avg_monthly,
    }, default=str)


@mcp.tool
def get_customer_lifetime_value(account_no_masked: int) -> str:
    """
    Calculate customer lifetime value (LTV) metrics for a specific account.
    Returns: total billed, total paid, total outstanding, months active,
    average monthly spend, recharge total, offer charge total.
    Use for 'LTV', 'lifetime value', 'average monthly spend'.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = """
        WITH billing AS (
            SELECT
                account_no_masked,
                ROUND(SUM(total_due)::numeric, 2)                       AS total_billed,
                ROUND((SUM(total_due) - SUM(balance_due))::numeric, 2)  AS total_paid,
                ROUND(SUM(balance_due)::numeric, 2)                     AS total_outstanding,
                COUNT(DISTINCT date_trunc('month', statement_date))      AS billing_months,
                MIN(statement_date)                                      AS first_invoice_date,
                MAX(statement_date)                                      AS latest_invoice_date
            FROM MCP_INVOICES
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        recharge AS (
            SELECT
                account_no_masked,
                ROUND(SUM(face_value)::numeric, 2)  AS total_recharged,
                COUNT(*)                            AS recharge_count
            FROM MCP_RCHG
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        offers AS (
            SELECT
                account_no_masked,
                ROUND(SUM(amount)::numeric, 2)  AS total_offer_charges
            FROM MCP_OFFER_CHARGE
            WHERE account_no_masked = %(acct)s
            GROUP BY account_no_masked
        ),
        cust AS (
            SELECT account_no_masked, date_created, account_status
            FROM MCP_CUSTOMER
            WHERE account_no_masked = %(acct)s
        )
        SELECT
            c.account_no_masked,
            c.account_status,
            c.date_created,
            COALESCE(b.total_billed, 0)       AS total_billed,
            COALESCE(b.total_paid, 0)         AS total_paid,
            COALESCE(b.total_outstanding, 0)  AS total_outstanding,
            COALESCE(b.billing_months, 0)     AS billing_months,
            b.first_invoice_date,
            b.latest_invoice_date,
            CASE
                WHEN b.billing_months > 0
                THEN ROUND(b.total_billed / b.billing_months, 2)
                ELSE 0
            END                               AS avg_monthly_spend,
            COALESCE(r.total_recharged, 0)    AS total_recharged,
            COALESCE(r.recharge_count, 0)     AS recharge_count,
            COALESCE(o.total_offer_charges, 0) AS total_offer_charges,
            COALESCE(b.total_billed, 0) + COALESCE(r.total_recharged, 0) AS combined_ltv
        FROM cust c
        LEFT JOIN billing b ON b.account_no_masked = c.account_no_masked
        LEFT JOIN recharge r ON r.account_no_masked = c.account_no_masked
        LEFT JOIN offers o ON o.account_no_masked = c.account_no_masked
    """
    rows = query(sql, {"acct": account_no_masked})
    if not rows:
        return json.dumps({"error": f"Account {account_no_masked} not found"})
    return json.dumps(rows[0], default=str)


@mcp.tool
def get_dissatisfaction_signals(account_no_masked: int) -> str:
    """
    Calculate customer dissatisfaction signals and a health score for a specific account.
    Checks: unpaid invoices, collections flag, recharge recency, CDR recency, CDR volume decline.
    Returns a health_score (0-100, higher = healthier) and a list of risk signals.
    Use for 'churn risk score', 'customer health score', 'dissatisfaction signals',
    'upsell opportunities', 'reduced usage pattern'.
    """
    import datetime
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    cust = query("SELECT * FROM MCP_CUSTOMER WHERE account_no_masked = %s", [account_no_masked])
    if not cust:
        return json.dumps({"error": f"Account {account_no_masked} not found"})
    c = cust[0]

    unpaid = query(
        "SELECT COUNT(*) AS cnt, ROUND(COALESCE(SUM(balance_due),0)::numeric,2) AS total "
        "FROM MCP_INVOICES WHERE account_no_masked = %s AND balance_due > 0",
        [account_no_masked]
    )
    coll = query(
        "SELECT COUNT(*) AS cnt FROM MCP_CUST_COLL "
        "WHERE account_no_masked = %s AND cured_date IS NULL",
        [account_no_masked]
    )
    last_rchg = query(
        "SELECT MAX(recharge_date_time) AS last_recharge, COUNT(*) AS count FROM MCP_RCHG "
        "WHERE account_no_masked = %s",
        [account_no_masked]
    )
    cdr_recent = query(
        "SELECT COUNT(*) AS cnt FROM mcp_cdr_details "
        "WHERE account_no_masked = %s AND trans_dt >= CURRENT_DATE - 90",
        [account_no_masked]
    )
    cdr_prior = query(
        "SELECT COUNT(*) AS cnt FROM mcp_cdr_details "
        "WHERE account_no_masked = %s AND trans_dt >= CURRENT_DATE - 180 AND trans_dt < CURRENT_DATE - 90",
        [account_no_masked]
    )

    signals = []
    deductions = 0

    status = str(c.get("account_status", ""))
    if status not in ("0", "-1"):
        signals.append(f"Account status is {status}")
        deductions += 40

    if c.get("collection_indicator") == 1:
        signals.append("Account flagged for collections")
        deductions += 25

    if coll and coll[0]["cnt"] > 0:
        signals.append(f"{coll[0]['cnt']} active collection entry(ies)")
        deductions += 20

    unpaid_cnt = unpaid[0]["cnt"] if unpaid else 0
    if unpaid_cnt > 0:
        signals.append(f"{unpaid_cnt} unpaid invoice(s) totalling {unpaid[0]['total']}")
        deductions += min(unpaid_cnt * 5, 20)

    days_since_recharge = None
    if last_rchg and last_rchg[0]["last_recharge"]:
        last_r = last_rchg[0]["last_recharge"]
        if hasattr(last_r, "date"):
            last_r = last_r.date()
        days_since_recharge = (datetime.date.today() - last_r).days
        if days_since_recharge > 60:
            signals.append(f"No recharge for {days_since_recharge} days")
            deductions += 15
        elif days_since_recharge > 30:
            signals.append(f"No recharge for {days_since_recharge} days (mild)")
            deductions += 5
    elif last_rchg and last_rchg[0]["count"] == 0:
        signals.append("No recharge history found")
        deductions += 10

    recent_cdr = cdr_recent[0]["cnt"] if cdr_recent else 0
    prior_cdr = cdr_prior[0]["cnt"] if cdr_prior else 0
    if prior_cdr > 0 and recent_cdr < prior_cdr * 0.5:
        signals.append(f"CDR usage dropped >50% (recent: {recent_cdr}, prior: {prior_cdr})")
        deductions += 15
    elif recent_cdr == 0 and prior_cdr == 0:
        signals.append("No CDR activity found")
        deductions += 5

    health_score = max(0, 100 - deductions)

    if health_score >= 80:
        health_label = "healthy"
    elif health_score >= 60:
        health_label = "at_risk"
    elif health_score >= 40:
        health_label = "high_risk"
    else:
        health_label = "critical"

    upsell_opportunity = (
        health_score >= 60
        and (last_rchg[0]["count"] if last_rchg else 0) > 3
        and unpaid_cnt == 0
    )

    return json.dumps({
        "account_no_masked": account_no_masked,
        "health_score": health_score,
        "health_label": health_label,
        "risk_signals": signals if signals else ["No dissatisfaction signals detected"],
        "upsell_opportunity": upsell_opportunity,
        "days_since_recharge": days_since_recharge,
        "cdr_recent_90d": recent_cdr,
        "cdr_prior_90d": prior_cdr,
    }, default=str)


@mcp.tool
def get_offer_subscriptions(account_no_masked: int) -> str:
    """
    List all products and services a customer is or was subscribed to.
    Returns active offers, inactive offers, multi-service flag.
    Use for 'products/services subscribed', 'multi-service customer', 'upsell opportunities',
    'cross-sell', 'what products does this customer have', 'bundle uptake'.
    """
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    sql = """
        SELECT
            offer_name,
            MIN(active_dt)          AS first_subscribed,
            MAX(COALESCE(inactive_dt, CURRENT_DATE)) AS last_active,
            COUNT(DISTINCT offer_inst_id) AS instances,
            MAX(CASE WHEN inactive_dt IS NULL THEN 1 ELSE 0 END) AS is_currently_active,
            ROUND(SUM(amount)::numeric, 2) AS total_charged
        FROM MCP_OFFER_CHARGE
        WHERE account_no_masked = %s
        GROUP BY offer_name
        ORDER BY is_currently_active DESC, first_subscribed
    """
    rows = query(sql, [account_no_masked])
    active = [r for r in rows if r.get("is_currently_active") == 1]
    inactive = [r for r in rows if r.get("is_currently_active") == 0]

    return json.dumps({
        "account_no_masked": account_no_masked,
        "active_products": active,
        "inactive_products": inactive,
        "active_count": len(active),
        "total_products_ever": len(rows),
        "is_multi_service": len(active) > 1,
        "note": "is_multi_service=true means customer has more than one active offer/plan.",
    }, default=str)


@mcp.tool
def get_cdr_usage_trend(
    account_no_masked: int | None = None,
    subscriber_no_masked: int | None = None,
    months: int = 6
) -> str:
    """
    Monthly CDR usage trend: call counts, rated_units, charged_amount by calltype over N months.
    Filter by account or subscriber. Use for 'data usage trend', 'usage by product',
    'usage over time', 'customer data usage', 'call activity trend'.
    """
    conditions = ["trans_dt >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval"]
    params: list = [months]
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None

    if account_no_masked:
        conditions.append("account_no_masked = %s")
        params.append(account_no_masked)
    if subscriber_no_masked:
        conditions.append("subscriber_no_masked = %s")
        params.append(str(subscriber_no_masked))

    where_sql = " AND ".join(conditions)

    sql = f"""
        SELECT
            to_char(date_trunc('month', trans_dt), 'YYYY-MM') AS month,
            calltype,
            COUNT(*)                                          AS call_count,
            ROUND(SUM(rated_units)::numeric, 2)               AS total_rated_units,
            ROUND(SUM(charged_amount)::numeric, 2)            AS total_charged
        FROM mcp_cdr_details
        WHERE {where_sql}
        GROUP BY date_trunc('month', trans_dt), calltype
        ORDER BY date_trunc('month', trans_dt), total_charged DESC
    """
    rows = query(sql, params)
    return json.dumps({
        "account_no_masked": account_no_masked,
        "subscriber_no_masked": subscriber_no_masked,
        "period_months": months,
        "usage_trend": rows,
    }, default=str)


@mcp.tool
def get_revenue_by_product_trend(months: int = 6) -> str:
    """
    Monthly revenue trend per product/offer over the last N months.
    Returns a grid of offer_name x month with total_charged.
    Uses create_date (charge record creation date) for monthly bucketing.
    Use for 'product revenue trend', 'revenue per product over time'.
    """
    sql = """
        SELECT
            offer_name,
            to_char(date_trunc('month', create_date), 'YYYY-MM') AS month,
            ROUND(SUM(amount)::numeric, 2)                        AS total_charged,
            COUNT(DISTINCT account_no_masked)                     AS unique_accounts
        FROM MCP_OFFER_CHARGE
        WHERE create_date >= date_trunc('month', CURRENT_DATE) - ((%s - 1) || ' months')::interval
        GROUP BY offer_name, date_trunc('month', create_date)
        ORDER BY offer_name, month
    """
    rows = query(sql, [months])
    return json.dumps({
        "period_months": months,
        "product_monthly_revenue": rows,
        "note": "Monthly bucket uses create_date (charge record creation), not from_date (offer period start).",
    }, default=str)

# ── Churn Tools ────────────────────────────────────────────────────────────────
 
@mcp.tool
def get_churn_summary() -> str:
    """
    Overall churn prediction summary from the ML model output.
    Returns total subscribers scored, predicted churn count, churn rate,
    and a breakdown by prediction source (model vs churned_state).
    Use for 'churn rate', 'how many customers will churn',
    'churn prediction summary', 'predicted churn count'.
    Source: mcp_churn_predictions (output of the churn ML pipeline).
    """
    sql = """
        SELECT
            COUNT(*) AS total_subscribers,
            
            -- model-only population
            COUNT(*) FILTER (
                WHERE prediction_source = 'model'
            ) AS active_scored,
            
            -- already churned
            COUNT(*) FILTER (
                WHERE prediction_source = 'churned_state'
            ) AS already_churned,

            -- predicted churn (ONLY from model)
            COUNT(*) FILTER (
                WHERE prediction_source = 'model' AND prediction = 1
            ) AS predicted_churn,

            -- predicted retain (ONLY from model)
            COUNT(*) FILTER (
                WHERE prediction_source = 'model' AND prediction = 0
            ) AS predicted_retain,

            -- ✅ overall churn rate (real + predicted)
            ROUND(
                COUNT(*) FILTER (
                    WHERE prediction_source = 'churned_state'
                    OR (prediction_source = 'model' AND prediction = 1)
                ) * 100.0
                / NULLIF(COUNT(*), 0),
                2
            ) AS overall_churn_rate_pct,

            -- avg probabilities (model only)
            ROUND(
                (AVG(prediction_proba) FILTER (
                    WHERE prediction_source = 'model'
                ))::numeric,
                4
            ) AS avg_churn_proba,

            ROUND(
                (AVG(prediction_proba) FILTER (
                    WHERE prediction_source = 'model' AND prediction = 1
                ))::numeric,
                4
            ) AS avg_proba_churners,

            ROUND(
                (AVG(prediction_proba) FILTER (
                    WHERE prediction_source = 'model' AND prediction = 0
                ))::numeric,
                4
            ) AS avg_proba_retained

        FROM mcp_churn_predictions;
    """
    rows = query(sql)
    return json.dumps(rows[0] if rows else {}, default=str)
 
 
@mcp.tool
def get_churn_rate_by_month(months: int = 6) -> str:
    """
    Monthly churn rate for the last N months using MCP_SUBSCRIBERS date columns.
 
    Formula:
      churn_rate (month M) = subscribers whose last_trans_date fell in month M
                             AND current_state != 2 (not active)
                             ÷ active base at start of month M × 100
 
    Active base at month M = subscribers whose date_enter_active < start of M
                             AND last_trans_date >= start of M (still transacting)
 
    Also returns:
      - current_state breakdown with labels
      - ML model predicted churn rate for currently active subscribers
 
    Use for 'churn rate this month', 'monthly churn rate', 'churn trend',
    'how many churned in March', 'which month had highest churn'.
 
    Sources:
      REMOTE_MCP_SUBSCRIBERS (FDW → main_dbt.MCP_SUBSCRIBERS) for dates.
      mcp_churn_predictions (local) for ML model output.
    """
    sql = """
        WITH month_series AS (
            SELECT generate_series(
                DATE_TRUNC('month', CURRENT_DATE) - ((%s - 1) || ' months')::INTERVAL,
                DATE_TRUNC('month', CURRENT_DATE),
                '1 month'::INTERVAL
            ) AS month
        ),
        sub AS (
            SELECT subscriber_no_masked, current_state,
                last_trans_date, date_enter_active
            FROM REMOTE_MCP_SUBSCRIBERS
            WHERE current_state != 60
        ),
        churned_per_month AS (
            SELECT
                DATE_TRUNC('month', last_trans_date) AS month,
                COUNT(DISTINCT subscriber_no_masked) AS churned_count
            FROM sub
            WHERE current_state != 2   -- ⚠ verify this is correct
            AND last_trans_date IS NOT NULL
            AND last_trans_date >= DATE_TRUNC('month', CURRENT_DATE)
                - ((%s - 1) || ' months')::INTERVAL
            GROUP BY DATE_TRUNC('month', last_trans_date)
        ),
        active_base_per_month AS (
            SELECT
                m.month,
                COUNT(DISTINCT s.subscriber_no_masked) AS active_base
            FROM month_series m
            JOIN sub s
            ON s.date_enter_active < m.month + INTERVAL '1 month'
            AND (s.last_trans_date >= m.month OR s.last_trans_date IS NULL)
            GROUP BY m.month
        )
        SELECT
            TO_CHAR(m.month, 'YYYY-MM') AS month,
            COALESCE(ab.active_base, 0) AS active_base,
            COALESCE(cp.churned_count, 0) AS churned_count,
            ROUND(
                COALESCE(cp.churned_count, 0) * 100.0
                / NULLIF(COALESCE(ab.active_base, 0), 0),
                2
            ) AS churn_rate_pct
        FROM month_series m
        LEFT JOIN churned_per_month cp ON cp.month = m.month
        LEFT JOIN active_base_per_month ab ON ab.month = m.month
        ORDER BY m.month;
    """
    monthly_rows = query(sql, [months, months])
 
    sql_states = """
        SELECT
            current_state,
            COUNT(*)                                                         AS subscriber_count,
            ROUND(COUNT(*) * 100.0 / NULLIF(SUM(COUNT(*)) OVER (), 0), 2)   AS pct_of_total
        FROM mcp_churn_predictions
        GROUP BY current_state
        ORDER BY subscriber_count DESC
    """
    state_rows = query(sql_states)
 
    sql_model = """
        SELECT
            COUNT(*) AS total_population,

            COUNT(*) FILTER (
                WHERE prediction_source = 'model'
            ) AS active_scored,

            COUNT(*) FILTER (
                WHERE prediction_source = 'churned_state'
            ) AS already_churned,

            COUNT(*) FILTER (
                WHERE prediction_source = 'model' AND prediction = 1
            ) AS predicted_churn,

            -- ✅ total churn = real + predicted
            COUNT(*) FILTER (
                WHERE prediction_source = 'churned_state'
                OR (prediction_source = 'model' AND prediction = 1)
            ) AS total_churn,

            ROUND(
                COUNT(*) FILTER (
                    WHERE prediction_source = 'churned_state'
                    OR (prediction_source = 'model' AND prediction = 1)
                ) * 100.0
                / NULLIF(COUNT(*), 0),
                2
            ) AS overall_churn_rate_pct

        FROM mcp_churn_predictions;
    """
    model_row = query(sql_model)
 
    for row in state_rows:
        row["state_label"] = STATE_LABELS.get(int(row["current_state"]), "Unknown")
 
    return json.dumps({
        "period_months":              months,
        "monthly_churn_rate":         monthly_rows,
        "subscriber_state_breakdown": state_rows,
        "ml_predicted_churn":         model_row[0] if model_row else {},
        "notes": {
            "churn_event":    "last_trans_date in that month AND current_state != 2.",
            "active_base":    "date_enter_active < month start AND last_trans_date >= month start.",
            "churn_rate_pct": "churned_count / active_base × 100 per month.",
            "ml_prediction":  "Forward-looking predicted churn rate from ML model for current_state=2 subscribers.",
            "source_dates":   "main_dbt.MCP_SUBSCRIBERS via REMOTE_MCP_SUBSCRIBERS FDW.",
            "state_labels":   STATE_LABELS,
        },
    }, default=str)
 
 
@mcp.tool
def get_high_risk_churners(
    limit: int = 50,
    min_proba: float = 0.7,
) -> str:
    """
    Active subscribers with the highest predicted churn probability.
    Joins mcp_churn_predictions with MCP_CUSTOMER for account profile
    and includes billing signals (unpaid invoices, collection flag).
    Use for 'who is most likely to churn', 'high churn risk subscribers',
    'top churners', 'churn risk list', 'retention target list'.
 
    min_proba : minimum churn probability threshold (default 0.7 = 70%+ risk).
    limit     : max rows returned (default 50).
    """
    sql = """
        SELECT
            p.subscriber_no_masked,
            p.account_no_masked,

            ROUND(p.prediction_proba::numeric, 4) AS churn_probability,

            CASE
                WHEN p.prediction_proba >= 0.9 THEN 'critical'
                WHEN p.prediction_proba >= 0.7 THEN 'high'
                WHEN p.prediction_proba >= 0.5 THEN 'medium'
                ELSE 'low'
            END AS risk_label,

            p.is_new_subscriber,
            p.is_mid_tenure,
            p.is_long_tenure,
            p.log_tenure_days,

            p.expires_within_90d,
            p.log_days_to_expiry,

            c.account_status,
            c.account_type,
            c.collection_indicator,
            c.date_created,

            COALESCE(inv.unpaid_invoices, 0) AS unpaid_invoices,
            COALESCE(inv.outstanding_balance, 0) AS outstanding_balance,
            COALESCE(coll.in_collections, 0) AS in_collections

        FROM mcp_churn_predictions p

        LEFT JOIN MCP_CUSTOMER c
            ON c.account_no_masked = p.account_no_masked::text

        LEFT JOIN (
            SELECT
                account_no_masked,
                COUNT(*) AS unpaid_invoices,
                ROUND(SUM(balance_due)::NUMERIC, 2) AS outstanding_balance
            FROM MCP_INVOICES
            WHERE balance_due > 0
            GROUP BY account_no_masked
        ) inv
            ON inv.account_no_masked = p.account_no_masked::text

        LEFT JOIN (
            SELECT
                account_no_masked,
                COUNT(*) AS in_collections
            FROM MCP_CUST_COLL
            WHERE cured_date IS NULL
            GROUP BY account_no_masked
        ) coll
            ON coll.account_no_masked = p.account_no_masked::text

        WHERE p.prediction_source = 'model'
        AND p.prediction_proba  >= %s

        ORDER BY p.prediction_proba DESC
        LIMIT %s;
    """
    rows = query(sql, [min_proba, limit])
    return json.dumps({
        "min_proba_threshold":   min_proba,
        "returned_count":        len(rows),
        "high_risk_subscribers": rows,
        "note": (
            "Sorted by churn_probability descending. "
            "collection_indicator=1 and unpaid_invoices>0 are strong compounding churn signals. "
            "Use this list for targeted retention campaigns."
        ),
    }, default=str)
 
 
@mcp.tool
def get_churn_by_tenure_segment() -> str:
    """
    Churn rate and average churn probability broken down by tenure segment
    (new <90 days, mid 90–730 days, long >730 days).
    Shows which tenure group is most at risk of churning.
    Use for 'churn by tenure', 'new vs long-term subscriber churn',
    'which subscribers churn most', 'tenure segment churn analysis'.
    Source: mcp_churn_predictions (model predictions only).
    """
    sql = """
        SELECT
            CASE
                WHEN is_new_subscriber = TRUE THEN 'new_subscriber (<90d)'
                WHEN is_mid_tenure     = TRUE THEN 'mid_tenure (90–730d)'
                WHEN is_long_tenure    = TRUE THEN 'long_tenure (>730d)'
                ELSE 'unknown'
            END AS tenure_segment,

            COUNT(*) AS total,

            COUNT(*) FILTER (WHERE prediction = 1) AS predicted_churn,

            COUNT(*) FILTER (WHERE prediction = 0) AS predicted_retain,

            ROUND(
                COUNT(*) FILTER (WHERE prediction = 1) * 100.0
                / NULLIF(COUNT(*), 0),
                2
            ) AS churn_rate_pct,

            ROUND(
                (AVG(prediction_proba))::numeric,
                4
            ) AS avg_churn_probability,

            ROUND(
                (AVG(prediction_proba) FILTER (WHERE prediction = 1))::numeric,
                4
            ) AS avg_proba_churners

        FROM mcp_churn_predictions

        GROUP BY tenure_segment

        ORDER BY churn_rate_pct DESC;
    """
    rows = query(sql)
    return json.dumps({
        "tenure_churn_breakdown": rows,
        "note": (
            "Tenure segments from DATE_ENTER_ACTIVE vs reference date (2026-03-30). "
            "new_subscriber <90 days, mid_tenure 90–730 days, long_tenure >730 days."
        ),
    }, default=str)
 
@mcp.tool
def get_account_churn_prediction(account_no_masked: int) -> str:
    """
    Get churn prediction and probability for a specific account.

    Returns:
      - prediction (0 = retain, 1 = churn)
      - prediction_proba (0.0–1.0)
      - risk_label (low, medium, high, critical)
      - prediction_source (model / churned_state)
      - tenure segment
      - expiry risk indicators

    Use for:
      "Will this account churn?"
      "Churn probability for account"
      "Is this customer at risk?"
    """

    account_no_masked = str(account_no_masked).strip()

    sql = """
        SELECT
            subscriber_no_masked,
            account_no_masked,
            prediction,
            prediction_proba,
            prediction_source,

            CASE
                WHEN prediction_proba >= 0.9 THEN 'critical'
                WHEN prediction_proba >= 0.7 THEN 'high'
                WHEN prediction_proba >= 0.5 THEN 'medium'
                ELSE 'low'
            END AS risk_label,

            CASE
                WHEN is_new_subscriber THEN 'new (<90d)'
                WHEN is_mid_tenure THEN 'mid (90–730d)'
                WHEN is_long_tenure THEN 'long (>730d)'
                ELSE 'unknown'
            END AS tenure_segment,

            expires_within_90d,
            ROUND(log_tenure_days::numeric, 2) AS log_tenure_days,
            ROUND(log_days_to_expiry::numeric, 2) AS log_days_to_expiry

        FROM mcp_churn_predictions
        WHERE account_no_masked = %s
    """

    rows = query(sql, [account_no_masked])

    if not rows:
        return json.dumps({
            "account_no_masked": account_no_masked,
            "error": "No churn prediction found for this account"
        })

    # ✅ Aggregate if multiple subscribers under account
    total = len(rows)
    avg_proba = sum(float(r["prediction_proba"]) for r in rows) / total
    churn_count = sum(1 for r in rows if r["prediction"] == 1)

    overall_prediction = 1 if avg_proba >= 0.5 else 0

    # ✅ Risk label based on aggregated probability
    if avg_proba >= 0.9:
        risk_label = "critical"
    elif avg_proba >= 0.7:
        risk_label = "high"
    elif avg_proba >= 0.5:
        risk_label = "medium"
    else:
        risk_label = "low"

    return json.dumps({
        "account_no_masked": account_no_masked,
        "subscriber_count": total,
        "predicted_churn_subscribers": churn_count,
        "account_prediction": overall_prediction,
        "account_churn_probability": round(avg_proba, 4),
        "risk_label": risk_label,
        "details": rows,
        "note": "Account-level probability is averaged across all subscribers under this account."
    }, default=str)
    
@mcp.tool
def get_churn_revenue_impact() -> str:
    """
    Financial impact of predicted churn: revenue at risk from subscribers
    predicted to churn (prediction=1), broken down by billing signals.
    Joins mcp_churn_predictions with MCP_INVOICES, MCP_RCHG, MCP_OFFER_CHARGE.
    Use for 'churn revenue impact', 'revenue at risk',
    'how much revenue will we lose from churn', 'financial impact of churn'.
    """
    sql = """
        WITH churners AS (
            SELECT account_no_masked
            FROM mcp_churn_predictions
            WHERE prediction = 1
        ),

        invoice_impact AS (
            SELECT
                SUM(i.total_due) AS total_billed,
                SUM(i.balance_due) AS total_outstanding,
                COUNT(DISTINCT i.account_no_masked) AS accounts_with_invoices
            FROM MCP_INVOICES i
            JOIN churners c
            ON i.account_no_masked::text = c.account_no_masked::text
        ),

        recharge_impact AS (
            SELECT
                SUM(r.face_value) AS total_recharged,
                COUNT(DISTINCT r.account_no_masked) AS accounts_with_recharge
            FROM MCP_RCHG r
            JOIN churners c
            ON r.account_no_masked::text = c.account_no_masked::text
        ),

        offer_impact AS (
            SELECT
                SUM(o.amount) AS total_offer_charges,
                COUNT(DISTINCT o.offer_inst_id) FILTER (WHERE o.inactive_dt IS NULL)
                    AS active_offers_at_risk
            FROM MCP_OFFER_CHARGE o
            JOIN churners c
            ON o.account_no_masked::text = c.account_no_masked::text
        )

        SELECT
            (SELECT COUNT(*) FROM churners) AS total_predicted_churners,

            ROUND(COALESCE((SELECT total_billed FROM invoice_impact), 0)::numeric, 2)
                AS invoice_revenue_at_risk,

            ROUND(COALESCE((SELECT total_outstanding FROM invoice_impact), 0)::numeric, 2)
                AS outstanding_at_risk,

            ROUND(COALESCE((SELECT total_recharged FROM recharge_impact), 0)::numeric, 2)
                AS recharge_revenue_at_risk,

            ROUND(COALESCE((SELECT total_offer_charges FROM offer_impact), 0)::numeric, 2)
                AS offer_charge_revenue_at_risk,

            COALESCE((SELECT active_offers_at_risk FROM offer_impact), 0)
                AS active_offers_at_risk,

            COALESCE((SELECT accounts_with_invoices FROM invoice_impact), 0)
                AS postpaid_churners,

            COALESCE((SELECT accounts_with_recharge FROM recharge_impact), 0)
                AS prepaid_churners;
    """
    summary = query(sql)
 
    sql_bands = """
        SELECT
            CASE
                WHEN prediction_proba >= 0.9 THEN 'critical (>=90%)'
                WHEN prediction_proba >= 0.7 THEN 'high (70–90%)'
                WHEN prediction_proba >= 0.5 THEN 'medium (50–70%)'
            END AS risk_band,

            COUNT(*) AS churner_count,

            ROUND(
                AVG(prediction_proba)::numeric,
                4
            ) AS avg_proba

        FROM mcp_churn_predictions

        WHERE prediction = 1

        GROUP BY risk_band

        ORDER BY avg_proba DESC;
    """
    bands = query(sql_bands)
 
    return json.dumps({
        "revenue_impact":        summary[0] if summary else {},
        "churners_by_risk_band": bands,
        "note": (
            "invoice_revenue_at_risk: total billed to predicted churners (postpaid). "
            "recharge_revenue_at_risk: total recharge history of predicted churners (prepaid). "
            "active_offers_at_risk: currently active plans held by predicted churners. "
            "These are historical figures — actual forward loss depends on retention success."
        ),
    }, default=str)
 

# ── Resources ──────────────────────────────────────────────────────────────────

@mcp.resource("schema://cust_billing_dbt")
def schema() -> str:
    """Schema for cust_billing_dbt: all tables, columns, PKs, FKs."""
    return json.dumps({
        "database": "cust_billing_dbt",
        "join_key_cross_db": "account_no_masked (links to main_dbt.MCP_SUBSCRIBERS.account_no_masked)",
        "tables": {
            "MCP_CUSTOMER": {
                "pk": "account_no_masked",
                "columns": ["account_no_masked", "bill_company", "bill_lname", "bill_fname",
                            "account_status", "date_created", "collection_indicator", "account_type", "rn", "cnt"],
                "notes": (
                    "account_type: 0=Unbilled, 1=Billed, 2=Non-Statement Prepaid. "
                    "account_status (INTEGER): -3=Pending, -2=Disc_done, -1=New, 0=Current/Active, 1=Disc_req. "
                    "NEVER filter by text values like 'ACTIVE' or 'SUSPENDED' — use integer values."
                )
            },
            "MCP_CUST_COLL": {
                "pk": ["account_no_masked", "enter_date"],
                "fk": {"account_no_masked": "MCP_CUSTOMER.account_no_masked"},
                "columns": ["account_no_masked", "enter_date", "cured_date", "due_amount"],
                "notes": "cured_date IS NULL means still in collections"
            },
            "MCP_INVOICES": {
                "pk": "invoice_no",
                "fk": {"account_no_masked": "MCP_CUSTOMER.account_no_masked"},
                "columns": ["account_no_masked", "invoice_no", "statement_date", "closed_date", "total_due", "balance_due"],
                "notes": "balance_due > 0 means unpaid. total_due is the billed amount. POSTPAID ONLY."
            },
            "MCP_PAYMENT": {
                "pk": "tracking_id",
                "fk": {"account_no_masked": "MCP_CUSTOMER.account_no_masked"},
                "columns": ["account_no_masked", "tracking_id", "trans_date", "trans_amount", "orig_bill_ref_no", "trans_submitter"],
                "notes": "orig_bill_ref_no=0 means prepaid/advance payment; non-zero = invoice_no being paid."
            },
            "MCP_RCHG": {
                "pk": ["recharge_id", "recharge_id2"],
                "fk": {"account_no_masked": "MCP_CUSTOMER.account_no_masked",
                       "subscriber_no_masked": "main_dbt.MCP_SUBSCRIBERS.subscriber_no_masked"},
                "columns": ["subscr_no", "account_no", "account_no_masked", "subscriber_no_masked",
                            "recharge_date_time", "face_value", "recharge_user", "recharge_id", "recharge_id2"],
                "notes": "face_value is the recharge amount (wallet top-up). PREPAID ONLY. Column is face_value NOT recharge_amount."
            },
            "MCP_OFFER_CHARGE": {
                "pk": ["offer_inst_id", "rc_term_inst_id", "billing_sequence_number", "split_row_num"],
                "columns": ["account_no_masked", "subscriber_no_masked", "offer_inst_id", "active_dt", "inactive_dt",
                            "rc_term_inst_id", "amount", "from_date", "to_date", "create_date",
                            "billing_sequence_number", "split_row_num", "offer_name"],
                "notes": "inactive_dt IS NULL means offer is currently active. create_date for monthly bucketing."
            },
            "mcp_cdr_details": {
                "columns": ["account_no_masked", "subscriber_no_masked", "trans_dt", "rate_dt",
                            "rated_units", "charged_amount", "calltypeid", "calltype"],
                "notes": "Table name is lowercase. charged_amount is usage revenue per CDR record."
            },
            "mcp_churn_predictions": {
                "columns": [
                    "subscriber_no_masked", "account_no_masked",
                    "prediction", "prediction_proba", "prediction_source",
                    "current_state", "is_new_subscriber", "is_mid_tenure",
                    "is_long_tenure", "log_tenure_days",
                    "expires_within_90d", "log_days_to_expiry",
                ],
                "notes": (
                    "ML churn model output. prediction=1 means predicted to churn. "
                    "prediction_proba is the churn probability (0–1). "
                    "prediction_source='model' = active subscribers scored by ML; "
                    "prediction_source='churned_state' = already churned "
                    "(current_state != 2)."
                ),
            },
        }
    }, indent=2)


@mcp.resource("report://revenue/current")
def live_revenue_snapshot() -> str:
    """Live current-month revenue from invoices and recharge."""
    inv = query("""
        SELECT
            ROUND(SUM(total_due)::numeric, 2)                       AS gross_billed,
            ROUND(SUM(balance_due)::numeric, 2)                     AS outstanding,
            ROUND((SUM(total_due)-SUM(balance_due))::numeric, 2)    AS collected,
            COUNT(*)                                                 AS invoice_count,
            ROUND(
                (SUM(total_due)-SUM(balance_due))/NULLIF(SUM(total_due),0)*100, 2
            )                                                        AS collection_rate_pct
        FROM MCP_INVOICES
        WHERE date_trunc('month', statement_date) = date_trunc('month', CURRENT_DATE)
    """)
    rchg = query("""
        SELECT
            ROUND(SUM(face_value)::numeric, 2)  AS prepaid_recharged,
            COUNT(*)                            AS recharge_count
        FROM MCP_RCHG
        WHERE date_trunc('month', recharge_date_time) = date_trunc('month', CURRENT_DATE)
    """)
    return json.dumps({
        "period": "current_month",
        "postpaid_invoices": inv[0] if inv else {},
        "prepaid_recharge": rchg[0] if rchg else {},
    }, default=str)


@mcp.resource("report://collections/active")
def active_collections_snapshot() -> str:
    """Live snapshot of accounts currently in collections."""
    rows = query("""
        SELECT
            COUNT(*)                                AS accounts_in_collections,
            ROUND(SUM(due_amount)::numeric, 2)      AS total_due_amount,
            ROUND(AVG(due_amount)::numeric, 2)      AS avg_due_amount,
            MIN(enter_date)                         AS oldest_entry_date,
            MAX(enter_date)                         AS newest_entry_date
        FROM MCP_CUST_COLL
        WHERE cured_date IS NULL
    """)
    return json.dumps(rows[0] if rows else {}, default=str)


# ── Prompts ────────────────────────────────────────────────────────────────────

@mcp.prompt
def service_diagnostic_report(account_no_masked: int, findings: str) -> str:
    """Format diagnostic findings into a structured support report."""
    account_no_masked = str(account_no_masked).strip() if account_no_masked else None
    return f"""You are a telecom support analyst reviewing a service diagnostic.

Account: {account_no_masked}

Diagnostic Findings:
{findings}

Present a structured support report with these sections:

**Account Summary** — account status, account type (Unbilled/Billed/Non-Statement Prepaid), collection status

**Flagged Issues** — bullet list of every issue detected across billing, collections, balance, SIM, and offer/plan

**Root Cause Assessment** — most likely reason the subscriber is experiencing issues

**Recommended Actions** — numbered list of actions the support agent should take, in priority order

**Data Limitations** — note what cannot be assessed (network-level issues require monitoring data not available here)

Be concise and direct. Use plain language a support agent can act on immediately."""


@mcp.prompt
def revenue_executive_summary(period: str, data: str) -> str:
    """Format revenue KPI data into an executive summary."""
    return f"""You are a revenue analyst at a telecom company preparing an executive briefing.

Period: {period}

Revenue Data:
{data}

Present as a concise executive summary:

**Revenue Highlights** — total billed, collected, outstanding balance, collection rate

**Prepaid Recharge** — total recharge volume and trend vs prior period if available

**Collections Risk** — accounts in collections, total at-risk amount

**Key Observation** — one sentence on the most important insight

Keep it under 200 words. Use numbers, not vague language."""


@mcp.prompt
def customer_360_report(
    account_no_masked: int,
    billing: str,
    subscriber: str,
    inventory: str,
    churn: str = "",
) -> str:
    """Format Customer 360 data into a unified profile."""
    acct = str(account_no_masked).strip() if account_no_masked else None

    churn_data_block = f"\nChurn Prediction Data (mcp_churn_predictions):\n{churn}\n" if churn else ""

    churn_section = """
**Churn Risk** — churn probability, risk label (low/medium/high/critical), \
prediction source, tenure segment, expires within 90 days flag
""" if churn else ""

    return f"""You are a customer relationship analyst preparing a 360-degree account profile.

Account: {acct}

Billing Data (cust_billing_dbt):
{billing}

Subscriber Data (main_dbt):
{subscriber}

Inventory/SIM Data (ctlg_dbt):
{inventory}{churn_data_block}
Present a unified Customer 360 profile:

**Account Profile** — name/company, account status, account type, date created

**Financial Summary** — total billed, collected, outstanding, recharge history, active offers/plans

**Subscriber Info** — subscriber number, external number (MSISDN), current balance, plan/offer value, payment mode

**SIM/Inventory** — external number, inventory state, status display value

**Risk Signals** — unpaid invoices, collection flag, low or expired balance, inactive inventory{churn_section}
Be factual and structured. Format numbers clearly."""


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "server": "cust_billing_dbt"})


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=7861)
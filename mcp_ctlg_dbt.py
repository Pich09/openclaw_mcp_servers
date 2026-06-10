"""
MCP Server: ctlg_dbt
Database: ctlg_dbt (PostgreSQL)
Tables: mcp_inventory, mcp_inventory_status
Purpose: SIM/inventory tracking and status lookup
Port: 7863

Join keys:
  - external_no_masked → joins to main_dbt.MCP_SUBSCRIBERS.external_no_masked (MSISDN link)
  - status_id          → FK to mcp_inventory_status.status_id (status display lookup)
  - (inventory_id + inventory_id_resets) → PK of mcp_inventory
"""

import json
import os
import psycopg2
import psycopg2.extras
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

mcp = FastMCP(
    name="ctlg_db",
    instructions=(
        "Provides access to the ctlg_dbt database. "
        "Tables: mcp_inventory (SIM/number inventory tracking) and mcp_inventory_status (status lookup). "
        "PK of mcp_inventory: inventory_id + inventory_id_resets (composite). "
        "external_no_masked is the phone number / MSISDN — links to main_dbt.MCP_SUBSCRIBERS.external_no_masked. "
        "status_id FK to mcp_inventory_status — always JOIN for human-readable status. "
        "state: 0=Assigned, 1=Pending. "
        "external_id_type: type of number (MSISDN, PW number, Telephone number, etc)."
    ),
)

DB_CONFIG = {
    "dbname":   os.getenv("CTLG_DBT_DB", "ctlg_dbt"),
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

# Default language_code for status display (English)
DEFAULT_LANG = 1


# ── Raw SQL ────────────────────────────────────────────────────────────────────

@mcp.tool
def execute_sql(sql: str, role: str = "blocked") -> str:
    """
    Execute a raw read-only SQL query against the ctlg_dbt database.
    Only SELECT and WITH (CTE) statements are allowed.
    admin/internal: unrestricted. finance/sales/customer: NOT allowed.

    Tables: mcp_inventory, mcp_inventory_status
    Always JOIN mcp_inventory_status ON status_id AND language_code=1 for readable labels.
    """
    role = role.lower().strip()

    # Only admin and internal can use execute_sql on ctlg_dbt
    if role not in ("admin", "internal"):
        return json.dumps({"error": f"execute_sql on the inventory database is restricted to admin and internal roles. Role '{role}' cannot use this tool."})

    first_word = sql.strip().lower().split()[0]
    if first_word not in ALLOWED_STATEMENTS:
        return json.dumps({"error": f"Only SELECT and WITH statements are allowed. Got: {first_word}"})

    try:
        return json.dumps(query(sql), default=str)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ── Inventory lookups ──────────────────────────────────────────────────────────

@mcp.tool
def get_inventory_by_external_no(external_no_masked: int) -> str:
    """
    Look up inventory records by external_no_masked (MSISDN/phone number).
    external_no_masked is the cross-DB join key to main_dbt.MCP_SUBSCRIBERS.
    Returns inventory item with human-readable status via mcp_inventory_status join.
    """
    
    external_no_masked = str(external_no_masked).strip() if external_no_masked else ""
    rows = query("""
        SELECT
            i.inventory_id,
            i.inventory_id_resets,
            i.external_no_masked,
            i.external_id_type,
            i.state,
            i.status_id,
            s.short_display    AS status_short,
            s.display_value    AS status_display
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        WHERE i.external_no_masked = %s
        ORDER BY i.inventory_id, i.inventory_id_resets
    """, [DEFAULT_LANG, external_no_masked])
    return json.dumps(rows, default=str)


@mcp.tool
def get_inventory_by_id(inventory_id: int, inventory_id_resets: int = 0) -> str:
    """
    Get a single inventory record by its composite PK (inventory_id + inventory_id_resets).
    Returns item with human-readable status.
    """
    rows = query("""
        SELECT
            i.inventory_id,
            i.inventory_id_resets,
            i.external_no_masked,
            i.external_id_type,
            i.state,
            i.status_id,
            s.short_display    AS status_short,
            s.display_value    AS status_display
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        WHERE i.inventory_id = %s AND i.inventory_id_resets = %s
    """, [DEFAULT_LANG, inventory_id, inventory_id_resets])
    return json.dumps(rows, default=str)


@mcp.tool
def get_inventory_summary() -> str:
    """
    Inventory summary: count by status, count by state (Assigned/Pending),
    count by external_id_type.
    """
    by_status = query("""
        SELECT
            s.display_value                AS status,
            s.short_display                AS status_short,
            COUNT(i.inventory_id)          AS count
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        GROUP BY s.display_value, s.short_display
        ORDER BY count DESC
    """, [DEFAULT_LANG])

    by_state = query("""
        SELECT
            state,
            CASE state WHEN 0 THEN 'Assigned' WHEN 1 THEN 'Pending' ELSE 'Unknown' END AS state_label,
            COUNT(*) AS count
        FROM mcp_inventory
        GROUP BY state
        ORDER BY state
    """)

    total = query("SELECT COUNT(*) AS total FROM mcp_inventory")

    return json.dumps({
        "total_inventory": total[0]["total"] if total else 0,
        "by_status": by_status,
        "by_state": by_state,
    }, default=str)


@mcp.tool
def get_inventory_status_catalog() -> str:
    """
    List all known inventory status codes with their display labels.
    Use to understand what status values mean before filtering.
    """
    rows = query("""
        SELECT status_id, language_code, short_display, display_value
        FROM mcp_inventory_status
        WHERE language_code = %s
        ORDER BY status_id
    """, [DEFAULT_LANG])
    return json.dumps(rows, default=str)


@mcp.tool
def get_inventory(
    state: int | None = None,
    status_id: int | None = None,
    external_id_type: int | None = None,
    limit: int = 100
) -> str:
    """
    List inventory items with optional filters.
    state: 0=Assigned, 1=Pending
    status_id: numeric status code (use get_inventory_status_catalog to see options)
    external_id_type: type of number (MSISDN, PW number, etc.)
    Returns items with human-readable status labels.
    """
    sql = """
        SELECT
            i.inventory_id,
            i.inventory_id_resets,
            i.external_no_masked,
            i.external_id_type,
            i.state,
            CASE i.state WHEN 0 THEN 'Assigned' WHEN 1 THEN 'Pending' ELSE 'Unknown' END AS state_label,
            i.status_id,
            s.short_display  AS status_short,
            s.display_value  AS status_display
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        WHERE 1=1
    """
    params = [DEFAULT_LANG]
    if state is not None:
        sql += " AND i.state = %s"
        params.append(state)
    if status_id is not None:
        sql += " AND i.status_id = %s"
        params.append(status_id)
    if external_id_type is not None:
        sql += " AND i.external_id_type = %s"
        params.append(external_id_type)
    sql += " ORDER BY i.inventory_id LIMIT %s"
    params.append(limit)
    return json.dumps(query(sql, params), default=str)


# ── Diagnostics ────────────────────────────────────────────────────────────────

@mcp.tool
def diagnose_inventory(external_no_masked: int) -> str:
    """
    Diagnostic tool: check inventory/SIM status for a given external_no_masked (MSISDN).
    external_no_masked is the cross-DB join key from main_dbt.MCP_SUBSCRIBERS.
    Flags issues like pending state, bad status, or no inventory record found.
    Combine with cust_billing_dbt.diagnose_customer and main_dbt.diagnose_balance
    for a full service diagnostic.
    """
    external_no_masked = str(external_no_masked).strip() if external_no_masked else ""
    rows = query("""
        SELECT
            i.inventory_id,
            i.inventory_id_resets,
            i.external_no_masked,
            i.external_id_type,
            i.state,
            i.status_id,
            s.short_display  AS status_short,
            s.display_value  AS status_display
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        WHERE i.external_no_masked = %s
    """, [DEFAULT_LANG, external_no_masked])

    issues = []
    if not rows:
        issues.append(f"No inventory record found for external_no_masked={external_no_masked} — number may not be provisioned")
    else:
        for r in rows:
            if r.get("state") == 1:
                issues.append(f"Inventory item {r['inventory_id']} is in PENDING state — not yet assigned/activated")
            status_label = str(r.get("status_display") or r.get("status_short") or "").lower()
            if status_label and status_label not in ("active", "activated", "in use", "assigned"):
                issues.append(f"Inventory status is '{r.get('status_display')}' (status_id={r.get('status_id')}) — may not be serviceable")

    return json.dumps({
        "external_no_masked": external_no_masked,
        "inventory_records": rows,
        "inventory_count": len(rows),
        "flagged_issues": issues if issues else ["Inventory appears active and assigned"],
        "note": "Network-level issues (signal, VoLTE, coverage) cannot be assessed from inventory data alone."
    }, default=str)


# ── Resources ──────────────────────────────────────────────────────────────────

@mcp.resource("schema://ctlg_dbt")
def schema() -> str:
    """Schema for ctlg_dbt."""
    return json.dumps({
        "database": "ctlg_dbt",
        "cross_db_joins": {
            "external_no_masked": "main_dbt.MCP_SUBSCRIBERS.external_no_masked (MSISDN/phone number)"
        },
        "tables": {
            "mcp_inventory": {
                "pk": ["inventory_id", "inventory_id_resets"],
                "fk": {"status_id": "mcp_inventory_status.status_id"},
                "columns": ["inventory_id", "inventory_id_resets", "external_no_masked",
                            "external_id_type", "state", "status_id"],
                "notes": "state: 0=Assigned, 1=Pending. Always JOIN mcp_inventory_status for readable status labels."
            },
            "mcp_inventory_status": {
                "pk": ["status_id", "language_code"],
                "columns": ["status_id", "language_code", "short_display", "display_value"],
                "notes": "Use language_code=1 for English. display_value: e.g. Active, Reserved, Deactivated"
            }
        }
    }, indent=2)


@mcp.resource("report://inventory/summary")
def inventory_snapshot() -> str:
    """Live inventory snapshot by status and state."""
    by_status = query("""
        SELECT
            COALESCE(s.display_value, 'Unknown') AS status,
            COUNT(i.inventory_id)                AS count
        FROM mcp_inventory i
        LEFT JOIN mcp_inventory_status s
            ON s.status_id = i.status_id AND s.language_code = %s
        GROUP BY s.display_value
        ORDER BY count DESC
    """, [DEFAULT_LANG])

    by_state = query("""
        SELECT
            CASE state WHEN 0 THEN 'Assigned' WHEN 1 THEN 'Pending' ELSE 'Unknown' END AS state,
            COUNT(*) AS count
        FROM mcp_inventory
        GROUP BY state ORDER BY state
    """)

    total = query("SELECT COUNT(*) AS total FROM mcp_inventory")

    return json.dumps({
        "total": total[0]["total"] if total else 0,
        "by_status": by_status,
        "by_state": by_state,
    }, default=str)


# ── Prompts ────────────────────────────────────────────────────────────────────

@mcp.prompt
def inventory_diagnostic_report(external_no_masked: str, inventory_data: str) -> str:
    """Format inventory diagnostic data into a provisioning report."""
    return f"""You are a telecom provisioning analyst reviewing inventory status.

External Number (MSISDN): {external_no_masked}

Inventory Data:
{inventory_data}

Present a structured provisioning report:

**Inventory Summary** — how many records for this number, their states and statuses

**Provisioning Status** — is the inventory active and assigned? Any pending or deactivated items?

**Issues Detected** — list problems (no record found, pending state, bad status)

**Recommended Action** — what the provisioning team should do

Note that network-level signal issues cannot be assessed from inventory data alone."""


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "server": "ctlg_dbt"})


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=7863)

"""
mcp_auth_gateway.py
FastMCP auth gateway for OpenClaw with dmPolicy=open.

Since dmPolicy=open, everyone can message the bot.
This gateway is the ONLY access control layer.
check_access blocks unregistered/unapproved users on every message.
/start shows registration instructions via get_registration_instructions.

Port: 7870
Run: python mcp_auth_gateway.py
"""

import os
import json
import psycopg2
import psycopg2.extras
import httpx
import requests
from datetime import datetime
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

REG_BOT_USERNAME = os.getenv("REG_BOT_USERNAME", "@your_reg_bot_username")

mcp = FastMCP(
    name="auth_gateway",
    instructions=(
        "This server handles ONLY access control. It does NOT serve data.\n"
        "RULE 1: On /start — call get_registration_instructions(), output message field verbatim, stop.\n"
        "RULE 2: On EVERY other message — call check_access(telegram_id) FIRST. Every message. Every time.\n"
        "RULE 3: If check_access returns allowed=false — output the message field verbatim, stop, add nothing.\n"
        "RULE 4: If check_access returns allowed=true — READ role, customer_id, allowed_tools_flat, data_scope, scope_note.\n"
        "        Then go DIRECTLY to the correct DB server for data. DO NOT call data tools on this server (7870).\n"
        "        Customer billing/invoices/payments/CDR/recharge/collections → http://localhost:7861/mcp\n"
        "        Subscriber records/balance/plans/growth → http://localhost:7862/mcp\n"
        "        SIM/inventory → http://localhost:7863/mcp\n"
        "RULE 5: Before calling any tool on 7861/7862/7863 — verify it is in allowed_tools_flat. If not → refuse.\n"
        "RULE 6: For customer role — every tool call on 7861/7862/7863 MUST include account_no_masked=<customer_id>.\n"
        "        customer_id from check_access IS the account_no_masked. Always inject it automatically.\n"
        "NEVER invent registration instructions. NEVER paraphrase tool responses."
    ),
)

AUTH_DB = {
    "dbname":   os.getenv("AUTH_DB_NAME", "auth_db"),
    "host":     os.getenv("DB_HOST", "localhost"),
    "port":     int(os.getenv("DB_PORT", 5432)),
    "user":     os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", "123"),
}

SERVER_URLS = {
    "cust_billing": os.getenv("CUST_BILLING_URL", "http://localhost:7861/mcp"),
    "main_db":      os.getenv("MAIN_DB_URL",      "http://localhost:7862/mcp"),
    "ctlg_db":      os.getenv("CTLG_DB_URL",      "http://localhost:7863/mcp"),
}

TELEGRAM_TOKEN = os.getenv("TELEGRAM_REG_BOT_TOKEN", "")


def get_conn():
    return psycopg2.connect(**AUTH_DB)


def query(sql, params=None):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def execute(sql, params=None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()


def customer_exists_in_billing(account_no_masked: str) -> bool:
    """
    Verify that an account_no_masked still exists in cust_billing_dbt.MCP_CUSTOMER.
    Called during check_access to auto-suspend stale customer accounts.
    Falls back to True (allow) if the billing DB is unreachable, to avoid
    blocking all customers during DB outages.
    """
    billing_db_config = {
        "dbname":   os.getenv("CUST_BILLING_DBT_DB", "cust_billing_dbt"),
        "host":     os.getenv("DB_HOST", "localhost"),
        "port":     int(os.getenv("DB_PORT", 5432)),
        "user":     os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", "123"),
    }
    try:
        with psycopg2.connect(**billing_db_config) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM MCP_CUSTOMER WHERE account_no_masked = %s LIMIT 1",
                    [account_no_masked]
                )
                return cur.fetchone() is not None
    except Exception:
        # If billing DB is unreachable, fail open (don't suspend)
        return True


def build_flat_tools(permissions: dict) -> list:
    """
    Build a flat list of 'server:tool_name' strings from the permissions dict.
    If any server has ['*'] in its tools, return ['*'] for full wildcard access.
    """
    for server, tools in permissions.items():
        if "*" in tools:
            return ["*"]
    flat = []
    for server, tools in permissions.items():
        for tool in tools:
            flat.append(f"{server}:{tool}")
    return flat


def get_user(telegram_id):
    rows = query("""
        SELECT u.user_id, u.telegram_id, u.status, u.full_name,
               u.phone_number, u.customer_id, r.name AS role,
               EXTRACT(EPOCH FROM COALESCE(u.approved_at, u.created_at))::bigint AS role_version
        FROM users u
        LEFT JOIN roles r ON r.role_id = u.role_id
        WHERE u.telegram_id = %s
    """, [telegram_id])
    if not rows:
        return None
    user = rows[0]
    perm_rows = query("""
        SELECT rp.mcp_server, rp.tool_name
        FROM role_permissions rp
        JOIN roles r ON r.role_id = rp.role_id
        WHERE r.name = %s AND rp.allowed = true
    """, [user["role"]] if user["role"] else ["__none__"])
    permissions = {}
    for p in perm_rows:
        s, t = p["mcp_server"], p["tool_name"]
        permissions.setdefault(s, []).append(t)
    user["permissions"] = permissions
    return user


def is_allowed(user, server, tool):
    perms = user.get("permissions", {})
    if "*" in perms and "*" in perms.get("*", []):
        return True
    server_perms = perms.get(server, [])
    return "*" in server_perms or tool in server_perms


def send_telegram(telegram_id, text):
    if not TELEGRAM_TOKEN:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": telegram_id, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
        return r.json().get("ok", False)
    except Exception:
        return False


@mcp.tool
def get_registration_instructions() -> str:
    """
    Call this on /start to show the user how to register.
    No parameters needed. Returns a ready-to-display message.
    """
    return json.dumps({
        "message": (
            f"👋 Welcome to *OpenClaw Telecom Assistant*!\n\n"
            f"You need to register before you can chat.\n\n"
            f"📋 *How to register:*\n\n"
            f"1\u20e3 Open {REG_BOT_USERNAME} and send /start\n"
            f"2\u20e3 Share your phone number when asked\n"
            f"3\u20e3 Send /register to that bot\n"
            f"4\u20e3 Wait for admin approval — you will be notified there\n\n"
            f"Once approved, come back here and start chatting! \U0001f99e"
        )
    })


@mcp.tool
def check_access(telegram_id: int) -> str:
    """
    Call this before responding to any message except /start.
    Returns allowed=true/false, role, customer_id, and allowed_tools.
    allowed_tools is a dict of {server: [tool_name, ...]} showing exactly
    which tools this user may call on each server.
    If allowed=false, output the message field exactly as returned and stop.
    Never proceed with any data query if allowed=false.
    """
    user = get_user(telegram_id)

    if not user:
        return json.dumps({
            "allowed": False,
            "status": "unregistered",
            "message": (
                f"\U0001f512 You don't have access yet.\n\n"
                f"To register, open {REG_BOT_USERNAME} and send /start.\n"
                f"Share your phone number, send /register, and wait for admin approval.\n"
                f"You will be notified once your account is active."
            ),
        })

    status_messages = {
        "pending": (
            "\u23f3 Your registration is *pending admin approval*.\n\n"
            "You will be notified once your account is activated."
        ),
        "rejected": (
            "\u274c Your registration was *rejected*.\n\n"
            "Please contact support for assistance."
        ),
        "suspended": (
            "\U0001f6ab Your account has been *suspended*.\n\n"
            "Please contact an administrator."
        ),
    }

    status = user["status"]
    if status in status_messages:
        return json.dumps({
            "allowed": False,
            "status": status,
            "message": status_messages[status],
        })

    if status == "active":
        # Auto-suspend if linked customer no longer exists in cust_billing
        if user.get("customer_id") and not customer_exists_in_billing(user["customer_id"]):
            execute(
                "UPDATE users SET status='suspended' WHERE telegram_id=%s",
                [telegram_id]
            )
            return json.dumps({
                "allowed": False,
                "status": "suspended",
                "message": (
                    "\U0001f6ab Your account has been suspended.\n\n"
                    "Please contact an administrator."
                ),
            })

        perms = user.get("permissions", {})
        flat_tools = build_flat_tools(perms)

        # Determine data scope based on role — agent uses this to immediately know what's allowed
        role_name = user["role"] or ""
        if role_name in ("admin", "internal"):
            data_scope = "full_system"
            scope_note = "All tools and all data are accessible."
        elif role_name == "finance":
            data_scope = "aggregate_financial"
            scope_note = "Aggregate financial data only. No individual account data. No ctlg_db."
        elif role_name == "sales":
            data_scope = "customer_and_revenue_aggregates"
            scope_note = "Customer profiles and revenue aggregates. No execute_sql. No balance details."
        elif role_name == "customer":
            data_scope = "own_account_only"
            scope_note = (
                "STRICT: Only data scoped to this customer's own account_no_masked. "
                "Company-wide revenue, subscriber counts, balance summaries, collections portfolio "
                "are ALL forbidden. Only tools in allowed_tools_flat may be called, "
                "and every call must include the customer's account_no_masked."
            )
        else:
            data_scope = "unknown"
            scope_note = "Check allowed_tools_flat for permitted tools."

        return json.dumps({
            "allowed": True,
            "status": "active",
            "role": user["role"],
            "role_version": user.get("role_version"),
            "full_name": user.get("full_name"),
            "customer_id": user.get("customer_id"),
            "phone_number": user.get("phone_number"),
            "allowed_tools": perms,
            "allowed_tools_flat": flat_tools,
            "data_scope": data_scope,
            "scope_note": scope_note,
        })

    return json.dumps({
        "allowed": False,
        "status": status,
        "message": f"Account status: {status}. Contact support.",
    })


@mcp.tool
def get_role_permissions(telegram_id: int) -> str:
    """
    Returns the exact list of tools this user is allowed to call, grouped by server.
    Call this when you need to verify whether a specific tool is permitted for this user
    before calling it. This reflects the live state of role_permissions in auth_db.
    Do NOT cache this result — always call fresh.
    Returns: role, allowed_tools (dict by server), allowed_tools_flat (list of server:tool strings).
    """
    user = get_user(telegram_id)
    if not user:
        return json.dumps({"error": "User not found", "allowed": False})
    if user["status"] != "active":
        return json.dumps({"error": f"User status is {user['status']}", "allowed": False})

    perms = user.get("permissions", {})
    flat_tools = build_flat_tools(perms)

    return json.dumps({
        "role": user["role"],
        "customer_id": user.get("customer_id"),
        "allowed_tools": perms,
        "allowed_tools_flat": flat_tools,
    })


@mcp.tool
def notify_user(telegram_id: int, message: str) -> str:
    """Send a Telegram message to a user via the registration bot."""
    ok = send_telegram(telegram_id, message)
    return json.dumps({"success": ok, "telegram_id": telegram_id})


@mcp.tool
def get_pending_registrations() -> str:
    """List all pending registration requests. Admin only."""
    rows = query("""
        SELECT rr.request_id, rr.telegram_id, rr.telegram_username,
               rr.phone_number, rr.pairing_code, rr.requested_at,
               u.full_name, u.customer_id
        FROM registration_requests rr
        LEFT JOIN users u ON u.phone_number = rr.phone_number
        WHERE rr.status = 'pending'
        ORDER BY rr.requested_at DESC
    """)
    return json.dumps({"count": len(rows), "requests": rows}, default=str)


@mcp.tool
def approve_user(request_id: int, role: str, notify: bool = True) -> str:
    """
    Approve a registration request and assign a role.
    Notifies user on the registration bot.
    Roles: admin, customer, sales, finance, internal
    """
    reqs = query(
        "SELECT * FROM registration_requests WHERE request_id = %s AND status = 'pending'",
        [request_id],
    )
    if not reqs:
        return json.dumps({"success": False, "error": "Request not found"})
    req = reqs[0]

    role_rows = query("SELECT role_id FROM roles WHERE name = %s", [role])
    if not role_rows:
        return json.dumps({"success": False, "error": f"Invalid role: {role}"})

    now = datetime.now()
    execute(
        "UPDATE users SET status='active', role_id=%s, approved_at=%s WHERE phone_number=%s",
        [role_rows[0]["role_id"], now, req["phone_number"]],
    )
    execute(
        "UPDATE registration_requests SET status='approved', reviewed_at=%s WHERE request_id=%s",
        [now, request_id],
    )

    notified = False
    if notify and req.get("telegram_id"):
        notified = send_telegram(
            req["telegram_id"],
            f"\u2705 *Your account has been approved!*\n\n"
            f"Role: *{role.upper()}*\n\n"
            f"You can now use the OpenClaw assistant. Start chatting! \U0001f99e",
        )

    return json.dumps({
        "success": True,
        "role": role,
        "telegram_id": req["telegram_id"],
        "notified": notified,
    })


@mcp.tool
def reject_user(request_id: int, reason: str = "", notify: bool = True) -> str:
    """Reject a registration request and notify the user."""
    reqs = query(
        "SELECT * FROM registration_requests WHERE request_id = %s AND status = 'pending'",
        [request_id],
    )
    if not reqs:
        return json.dumps({"success": False, "error": "Request not found"})
    req = reqs[0]
    now = datetime.now()

    execute("UPDATE users SET status='rejected' WHERE phone_number=%s", [req["phone_number"]])
    execute(
        "UPDATE registration_requests SET status='rejected', reviewed_at=%s, notes=%s WHERE request_id=%s",
        [now, reason, request_id],
    )

    notified = False
    if notify and req.get("telegram_id"):
        notified = send_telegram(
            req["telegram_id"],
            f"\u274c *Your registration was not approved.*\n\n"
            f"{('Reason: ' + reason + chr(10)) if reason else ''}"
            f"Contact support if you think this is a mistake.",
        )

    return json.dumps({"success": True, "notified": notified})


@mcp.tool
def change_user_role(telegram_id: int, new_role: str, reason: str = "", notify: bool = True) -> str:
    """
    Change an existing active user's role. Admin only.
    Updates approved_at so role_version changes — the agent will detect this
    and invalidate its cached role on the user's next message.
    Notifies the user via Telegram about the role change.
    Roles: admin, customer, sales, finance, internal
    """
    role_rows = query("SELECT role_id FROM roles WHERE name = %s", [new_role])
    if not role_rows:
        return json.dumps({"success": False, "error": f"Invalid role: {new_role}"})

    user_rows = query(
        "SELECT user_id, status, phone_number FROM users WHERE telegram_id = %s",
        [telegram_id]
    )
    if not user_rows:
        return json.dumps({"success": False, "error": "User not found"})

    user = user_rows[0]
    if user["status"] != "active":
        return json.dumps({"success": False, "error": f"User is not active (status: {user['status']})"})

    now = datetime.now()
    execute(
        "UPDATE users SET role_id=%s, approved_at=%s WHERE telegram_id=%s",
        [role_rows[0]["role_id"], now, telegram_id]
    )

    notified = False
    if notify:
        msg = (
            f"\U0001f504 *Your role has been updated.*\n\n"
            f"New role: *{new_role.upper()}*\n"
        )
        if reason:
            msg += f"Reason: {reason}\n"
        msg += f"\nYour new permissions take effect immediately."
        notified = send_telegram(telegram_id, msg)

    return json.dumps({
        "success": True,
        "telegram_id": telegram_id,
        "new_role": new_role,
        "notified": notified,
    })


# ── Bug A fix: only inject account_no_masked for tools that actually accept it ──
# diagnose_balance needs subscriber_no_masked — NOT auto-injected
# get_inventory_by_external_no and diagnose_inventory need external_no_masked — NOT auto-injected
# The agent must call get_subscriber_by_account first to get those values.
ACCOUNT_SCOPED_TOOLS = {
    "cust_billing": [
        "get_customer",
        "get_customer_summary",
        "get_invoices",
        "get_payments",
        "get_recharge",
        "get_offer_charges",
        "get_cdr",
        "diagnose_customer",
    ],
    "main_db": [
        "get_subscriber_by_account",
        "get_balance_by_account",
    ],
    # ctlg_db tools use external_no_masked, not account_no_masked — never auto-inject
}


@mcp.tool
async def call_tool(telegram_id: int, server: str, tool: str, arguments: str = "{}") -> str:
    """
    Role-aware proxy. Validates permissions then calls the tool on the target MCP server.
    Only call after check_access confirms allowed=true.

    IMPORTANT: This proxy exists as a fallback only. The agent should call DB servers
    directly via mcporter whenever possible:
      cust_billing → http://localhost:7861/mcp
      main_db      → http://localhost:7862/mcp
      ctlg_db      → http://localhost:7863/mcp

    For customer role: account_no_masked is auto-injected ONLY for tools that accept it.
    Tools needing subscriber_no_masked or external_no_masked are NOT auto-injected.
    """
    user = get_user(telegram_id)
    if not user or user["status"] != "active":
        return json.dumps({"error": "Access denied"})
    if server not in SERVER_URLS:
        return json.dumps({
            "error": f"Unknown server: '{server}'. Valid servers: cust_billing, main_db, ctlg_db. "
                     f"Do NOT call this proxy for auth_gateway tools — call them directly."
        })
    if not is_allowed(user, server, tool):
        return json.dumps({"error": f"Role '{user['role']}' cannot call '{tool}' on '{server}'"})

    args = json.loads(arguments)

    # ── Bug A fix + Bug B fix: inject account_no_masked as STRING for correct tools only ──
    if user["role"] == "customer" and user.get("customer_id"):
        # Bug B fix: always coerce customer_id to str — DB may return it as int
        account_no_masked = str(user["customer_id"])
        scoped_tools = ACCOUNT_SCOPED_TOOLS.get(server, [])

        if tool in scoped_tools:
            # Always override with authenticated customer's account_no_masked (as string)
            args["account_no_masked"] = account_no_masked
        elif "account_no_masked" in args and str(args["account_no_masked"]) != account_no_masked:
            # Prevent customer from targeting another account on any tool
            return json.dumps({"error": "You can only access your own account data."})
        elif "account_no_masked" in args:
            # Coerce to string even if customer supplied it themselves
            args["account_no_masked"] = str(args["account_no_masked"])

    url = SERVER_URLS[server]
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            init = await client.post(url, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "auth-gateway", "version": "1.0"}},
            }, headers={"Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"})
            sid = init.headers.get("mcp-session-id", "")
            resp = await client.post(url, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }, headers={"Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        "mcp-session-id": sid})
            for line in resp.text.split("\n"):
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    content = data.get("result", {}).get("content", [])
                    if content and content[0].get("type") == "text":
                        return content[0]["text"]
            return json.dumps({"error": "No result"})
    except Exception as e:
        return json.dumps({"error": str(e)})


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=7870)
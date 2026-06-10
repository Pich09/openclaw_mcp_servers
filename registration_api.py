"""
registration_api.py
FastAPI backend for OpenClaw Telegram bot registration and role management.
Run: uvicorn registration_api:app --host 0.0.0.0 --port 8000
"""

import os
import json
import psycopg2
import psycopg2.extras
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="OpenClaw Auth API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── DB Config ──────────────────────────────────────────────────────────────────

AUTH_DB = {
    "dbname": os.getenv("AUTH_DB_NAME", "auth_db"),
    "host":   os.getenv("DB_HOST", "localhost"),
    "port":   int(os.getenv("DB_PORT", 5432)),
    "user":   os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", "123"),
}

ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "openclaw-admin-secret")


def get_auth_conn():
    return psycopg2.connect(**AUTH_DB)


def query_auth(sql: str, params=None) -> list[dict]:
    with get_auth_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def execute_auth(sql: str, params=None):
    with get_auth_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()


def verify_admin(x_api_key: str = Header(...)):
    if x_api_key != ADMIN_API_KEY:
        raise HTTPException(status_code=403, detail="Invalid API key")
    return x_api_key


# ── Models ─────────────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    telegram_id: int
    telegram_username: Optional[str] = None
    phone_number: str
    pairing_code: Optional[str] = None


class ApproveRequest(BaseModel):
    role: str    # admin, customer, sales, finance, internal
    notes: Optional[str] = None


class RejectRequest(BaseModel):
    notes: Optional[str] = None


class UpdateRoleRequest(BaseModel):
    role: str


# ── Helpers ────────────────────────────────────────────────────────────────────

def phone_exists_in_billing(phone: str) -> Optional[dict]:
    """
    Check if phone number (MSISDN) exists in ctlg_dbt mcp_inventory AND is linked
    to a subscriber in main_dbt MCP_SUBSCRIBERS. Returns account_no_masked if found.

    Real schema:
      ctlg_dbt.mcp_inventory: external_no_masked (MSISDN), state (0=Assigned), status_id
      main_dbt.MCP_SUBSCRIBERS: external_no_masked → account_no_masked
    """
    try:
        # Step 1: Verify the phone number exists as an active assigned SIM in ctlg_dbt
        with psycopg2.connect(
            dbname=os.getenv("CTLG_DBT_DB", "ctlg_dbt"),
            host=AUTH_DB["host"],
            port=AUTH_DB["port"],
            user=AUTH_DB["user"],
            password=AUTH_DB["password"],
        ) as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT i.external_no_masked, i.state, s.display_value AS status_display
                    FROM mcp_inventory i
                    LEFT JOIN mcp_inventory_status s
                        ON s.status_id = i.status_id AND s.language_code = 1
                    WHERE i.external_no_masked = %s AND i.state = 0
                    LIMIT 1
                    """,
                    [phone]
                )
                inv_row = cur.fetchone()
                if not inv_row:
                    return None

        # Step 2: Find the account_no_masked for this phone number from main_dbt
        with psycopg2.connect(
            dbname=os.getenv("MAIN_DBT_DB", "main_dbt"),
            host=AUTH_DB["host"],
            port=AUTH_DB["port"],
            user=AUTH_DB["user"],
            password=AUTH_DB["password"],
        ) as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT account_no_masked, subscriber_no_masked, external_no_masked,
                           offer_value, current_state
                    FROM MCP_SUBSCRIBERS
                    WHERE external_no_masked = %s
                    LIMIT 1
                    """,
                    [phone]
                )
                sub_row = cur.fetchone()
                if not sub_row:
                    return None
                return dict(sub_row)

    except Exception:
        return None


def get_customer_info(account_no_masked: str) -> Optional[dict]:
    """
    Get customer name from cust_billing_dbt MCP_CUSTOMER using account_no_masked.
    Real schema: MCP_CUSTOMER has bill_fname, bill_lname, bill_company (not 'name').
    Returns a display name combining first+last or company name.
    """
    try:
        with psycopg2.connect(
            dbname=os.getenv("CUST_BILLING_DBT_DB", "cust_billing_dbt"),
            host=AUTH_DB["host"],
            port=AUTH_DB["port"],
            user=AUTH_DB["user"],
            password=AUTH_DB["password"],
        ) as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT account_no_masked, bill_fname, bill_lname, bill_company,
                           account_status, account_type
                    FROM MCP_CUSTOMER
                    WHERE account_no_masked = %s
                    LIMIT 1
                    """,
                    [account_no_masked]
                )
                row = cur.fetchone()
                if not row:
                    return None
                row = dict(row)
                # Build display name: prefer company name for business accounts, else first+last
                if row.get("bill_company"):
                    row["full_name"] = row["bill_company"]
                else:
                    parts = [row.get("bill_fname") or "", row.get("bill_lname") or ""]
                    row["full_name"] = " ".join(p for p in parts if p).strip() or None
                return row
    except Exception:
        return None


def get_role_id(role_name: str) -> Optional[int]:
    rows = query_auth("SELECT role_id FROM roles WHERE name = %s", [role_name])
    return rows[0]["role_id"] if rows else None


def get_allowed_tools(role_name: str) -> dict:
    """Return dict of server -> [tools] the role can call."""
    rows = query_auth("""
        SELECT rp.mcp_server, rp.tool_name
        FROM role_permissions rp
        JOIN roles r ON r.role_id = rp.role_id
        WHERE r.name = %s AND rp.allowed = true
    """, [role_name])

    result = {}
    for row in rows:
        server = row["mcp_server"]
        tool = row["tool_name"]
        if server not in result:
            result[server] = []
        result[server].append(tool)
    return result


def log_action(user_id: int, action: str, target_id: int = None, details: dict = None):
    execute_auth(
        "INSERT INTO audit_log (user_id, action, target_id, details) VALUES (%s, %s, %s, %s)",
        [user_id, action, target_id, json.dumps(details) if details else None]
    )


# ── Public Endpoints ───────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "service": "openclaw-auth-api"}


@app.post("/register")
def register(req: RegisterRequest):
    """
    Called by Telegram bot when user sends /register.
    1. Check phone number exists in ctlg_dbt.mcp_inventory (state=0 = Assigned SIM)
    2. Find account_no_masked from main_dbt.MCP_SUBSCRIBERS via external_no_masked
    3. Get customer name from cust_billing_dbt.MCP_CUSTOMER
    4. Check phone not already registered
    5. Create pending registration request in auth_db
    customer_id in auth_db stores account_no_masked (string) — the real account identifier.
    """
    phone = req.phone_number.strip().replace("+", "").replace(" ", "")

    # 1. Verify phone exists in billing system (ctlg_dbt + main_dbt)
    sim = phone_exists_in_billing(phone)
    if not sim:
        raise HTTPException(
            status_code=404,
            detail={
                "success": False,
                "message": f"Phone number {phone} is not registered in our system. Please contact support.",
                "code": "PHONE_NOT_FOUND"
            }
        )

    # account_no_masked is the real customer identifier in the new schema
    account_no_masked = sim.get("account_no_masked")

    # 2. Check not already registered
    existing = query_auth(
        "SELECT user_id, status FROM users WHERE phone_number = %s OR telegram_id = %s",
        [phone, req.telegram_id]
    )
    if existing:
        user = existing[0]
        if user["status"] == "active":
            raise HTTPException(
                status_code=409,
                detail={
                    "success": False,
                    "message": "This account is already registered and active.",
                    "code": "ALREADY_REGISTERED"
                }
            )
        elif user["status"] == "pending":
            raise HTTPException(
                status_code=409,
                detail={
                    "success": False,
                    "message": "Your registration is pending admin approval. Please wait.",
                    "code": "PENDING_APPROVAL"
                }
            )
        elif user["status"] == "rejected":
            raise HTTPException(
                status_code=403,
                detail={
                    "success": False,
                    "message": "Your registration was rejected. Please contact support.",
                    "code": "REJECTED"
                }
            )

    # 3. Get customer info (name) from cust_billing_dbt using account_no_masked
    customer = get_customer_info(account_no_masked) if account_no_masked else None
    full_name = customer["full_name"] if customer else None

    # 4. Create user (pending) and registration request
    # customer_id in auth_db stores account_no_masked (string) — the real account identifier
    execute_auth("""
        INSERT INTO users (telegram_id, telegram_username, phone_number, full_name, customer_id, status)
        VALUES (%s, %s, %s, %s, %s, 'pending')
        ON CONFLICT (telegram_id) DO NOTHING
    """, [req.telegram_id, req.telegram_username, phone, full_name, account_no_masked])

    execute_auth("""
        INSERT INTO registration_requests (telegram_id, telegram_username, phone_number)
        VALUES (%s, %s, %s)
    """, [req.telegram_id, req.telegram_username, phone])

    return {
        "success": True,
        "message": "Registration request submitted. An admin will review and approve your account shortly.",
        "phone_number": phone,
        "customer_name": full_name,
        "status": "pending"
    }


@app.get("/user/{telegram_id}")
def get_user(telegram_id: int):
    """Get user status and role by Telegram ID. Called by bot to check access."""
    rows = query_auth("""
        SELECT u.user_id, u.telegram_id, u.phone_number, u.full_name,
               u.customer_id, u.status, r.name AS role
        FROM users u
        LEFT JOIN roles r ON r.role_id = u.role_id
        WHERE u.telegram_id = %s
    """, [telegram_id])

    if not rows:
        raise HTTPException(status_code=404, detail={"success": False, "message": "User not found"})

    user = rows[0]
    tools = get_allowed_tools(user["role"]) if user["role"] else {}

    return {
        "success": True,
        "user": dict(user),
        "allowed_tools": tools
    }


# ── Admin Endpoints ────────────────────────────────────────────────────────────

@app.get("/admin/registrations", dependencies=[Depends(verify_admin)])
def list_registrations(status: str = "pending"):
    """List registration requests filtered by status."""
    rows = query_auth("""
        SELECT rr.*, u.customer_id, u.full_name
        FROM registration_requests rr
        LEFT JOIN users u ON u.phone_number = rr.phone_number
        WHERE rr.status = %s
        ORDER BY rr.requested_at DESC
    """, [status])
    return {"success": True, "requests": rows}


@app.get("/admin/users", dependencies=[Depends(verify_admin)])
def list_users(status: str = None):
    """List all users optionally filtered by status."""
    if status:
        rows = query_auth("""
            SELECT u.*, r.name AS role_name
            FROM users u LEFT JOIN roles r ON r.role_id = u.role_id
            WHERE u.status = %s ORDER BY u.created_at DESC
        """, [status])
    else:
        rows = query_auth("""
            SELECT u.*, r.name AS role_name
            FROM users u LEFT JOIN roles r ON r.role_id = u.role_id
            ORDER BY u.created_at DESC
        """)
    return {"success": True, "users": rows}


@app.post("/admin/registrations/{request_id}/approve", dependencies=[Depends(verify_admin)])
def approve_registration(request_id: int, body: ApproveRequest, x_api_key: str = Header(...)):
    """Approve a registration request and assign a role."""
    # Get the request
    reqs = query_auth(
        "SELECT * FROM registration_requests WHERE request_id = %s AND status = 'pending'",
        [request_id]
    )
    if not reqs:
        raise HTTPException(status_code=404, detail="Request not found or already processed")

    req = reqs[0]
    role_id = get_role_id(body.role)
    if not role_id:
        raise HTTPException(status_code=400, detail=f"Invalid role: {body.role}")

    now = datetime.now()

    # Activate user
    execute_auth("""
        UPDATE users
        SET status = 'active', role_id = %s, approved_at = %s
        WHERE phone_number = %s
    """, [role_id, now, req["phone_number"]])

    # Update request
    execute_auth("""
        UPDATE registration_requests
        SET status = 'approved', reviewed_at = %s, notes = %s
        WHERE request_id = %s
    """, [now, body.notes, request_id])

    # Audit
    user_rows = query_auth("SELECT user_id FROM users WHERE phone_number = %s", [req["phone_number"]])
    if user_rows:
        log_action(user_rows[0]["user_id"], "approved", user_rows[0]["user_id"],
                   {"role": body.role, "notes": body.notes})

    return {
        "success": True,
        "message": f"User approved with role '{body.role}'",
        "telegram_id": req["telegram_id"],
        "phone_number": req["phone_number"],
        "role": body.role
    }


@app.post("/admin/registrations/{request_id}/reject", dependencies=[Depends(verify_admin)])
def reject_registration(request_id: int, body: RejectRequest, x_api_key: str = Header(...)):
    """Reject a registration request."""
    reqs = query_auth(
        "SELECT * FROM registration_requests WHERE request_id = %s AND status = 'pending'",
        [request_id]
    )
    if not reqs:
        raise HTTPException(status_code=404, detail="Request not found or already processed")

    req = reqs[0]
    now = datetime.now()

    execute_auth("""
        UPDATE users SET status = 'rejected'
        WHERE phone_number = %s
    """, [req["phone_number"]])

    execute_auth("""
        UPDATE registration_requests
        SET status = 'rejected', reviewed_at = %s, notes = %s
        WHERE request_id = %s
    """, [now, body.notes, request_id])

    return {
        "success": True,
        "message": "Registration rejected",
        "telegram_id": req["telegram_id"]
    }


@app.patch("/admin/users/{user_id}/role", dependencies=[Depends(verify_admin)])
def update_role(user_id: int, body: UpdateRoleRequest):
    """Change a user's role."""
    role_id = get_role_id(body.role)
    if not role_id:
        raise HTTPException(status_code=400, detail=f"Invalid role: {body.role}")

    execute_auth(
        "UPDATE users SET role_id = %s WHERE user_id = %s",
        [role_id, user_id]
    )
    log_action(user_id, "role_changed", user_id, {"new_role": body.role})

    return {"success": True, "message": f"Role updated to '{body.role}'"}


@app.patch("/admin/users/{user_id}/suspend", dependencies=[Depends(verify_admin)])
def suspend_user(user_id: int):
    execute_auth("UPDATE users SET status = 'suspended' WHERE user_id = %s", [user_id])
    log_action(user_id, "suspended", user_id)
    return {"success": True, "message": "User suspended"}


@app.patch("/admin/users/{user_id}/activate", dependencies=[Depends(verify_admin)])
def activate_user(user_id: int):
    execute_auth("UPDATE users SET status = 'active' WHERE user_id = %s", [user_id])
    log_action(user_id, "activated", user_id)
    return {"success": True, "message": "User activated"}


@app.get("/admin/roles", dependencies=[Depends(verify_admin)])
def list_roles():
    rows = query_auth("SELECT * FROM roles ORDER BY role_id")
    return {"success": True, "roles": rows}


@app.get("/admin/audit", dependencies=[Depends(verify_admin)])
def audit_log(limit: int = 100):
    rows = query_auth(
        "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT %s",
        [limit]
    )
    return {"success": True, "logs": rows}
"""
admin_ui.py — Streamlit admin dashboard
Run: streamlit run admin_ui.py
"""
import os, json, requests
import streamlit as st
import pandas as pd

BACKEND_URL   = os.getenv("BACKEND_URL", "http://localhost:8000")
GATEWAY_URL   = os.getenv("GATEWAY_URL", "http://localhost:7870/mcp")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "openclaw-admin-secret")

st.set_page_config(page_title="OpenClaw Admin", page_icon="🦞", layout="wide")

st.markdown("""
<style>
[data-testid="stSidebar"] { background:#0f1117; }
[data-testid="stSidebar"] * { color:#e0e0e0 !important; }
.metric-card { background:#1e2130; border-radius:12px; padding:20px;
               border:1px solid #2d3250; text-align:center; margin-bottom:8px; }
.metric-number { font-size:2.2rem; font-weight:700; color:#7c83fd; }
.metric-label  { font-size:0.85rem; color:#8b9cb6; margin-top:4px; }
</style>
""", unsafe_allow_html=True)

HEADERS = {"x-api-key": ADMIN_API_KEY}
ROLES   = ["admin","customer","sales","finance","internal"]
ROLE_DESC = {
    "admin":    "Full access + user management",
    "customer": "Own data only (360, invoices, balance)",
    "sales":    "Customer data + revenue by segment",
    "finance":  "All revenue KPIs and financial reports",
    "internal": "All tools, no restrictions",
}

def api(method, path, **kw):
    try:
        r = getattr(requests, method)(f"{BACKEND_URL}{path}",
                                      headers=HEADERS, timeout=10, **kw)
        return r.json()
    except Exception as e:
        return {"success": False, "error": str(e)}


def call_gateway_tool(tool, **arguments):
    """Call a tool on the auth gateway MCP server via JSON-RPC."""
    try:
        # Initialize session
        init = requests.post(GATEWAY_URL, json={
            "jsonrpc":"2.0","id":1,"method":"initialize",
            "params":{"protocolVersion":"2024-11-05","capabilities":{},
                      "clientInfo":{"name":"admin-ui","version":"1.0"}}
        }, headers={"Content-Type":"application/json",
                    "Accept":"application/json, text/event-stream"}, timeout=10)
        sid = init.headers.get("mcp-session-id","")

        resp = requests.post(GATEWAY_URL, json={
            "jsonrpc":"2.0","id":2,"method":"tools/call",
            "params":{"name": tool, "arguments": arguments}
        }, headers={"Content-Type":"application/json",
                    "Accept":"application/json, text/event-stream",
                    "mcp-session-id": sid}, timeout=10)

        for line in resp.text.split("\n"):
            if line.startswith("data:"):
                data = json.loads(line[5:].strip())
                content = data.get("result",{}).get("content",[])
                if content and content[0].get("type")=="text":
                    return json.loads(content[0]["text"])
        return {"success": False, "error": "No response"}
    except Exception as e:
        return {"success": False, "error": str(e)}


# Sidebar
with st.sidebar:
    st.markdown("## 🦞 OpenClaw Admin")
    st.markdown("---")
    page = st.radio("Navigation", [
        "📋 Pending Registrations",
        "👥 User Management",
        "📊 Dashboard",
        "📜 Audit Log"
    ], label_visibility="collapsed")
    st.markdown("---")
    if st.button("🔄 Refresh", use_container_width=True):
        st.rerun()


# ── Dashboard ──────────────────────────────────────────────────────────────────
if page == "📊 Dashboard":
    st.title("📊 Dashboard")
    users = api("get", "/admin/users").get("users", [])
    c1,c2,c3,c4 = st.columns(4)
    for col, label, filt, color in [
        (c1, "Active",    "active",    "#7c83fd"),
        (c2, "Pending",   "pending",   "#fbbf24"),
        (c3, "Rejected",  "rejected",  "#f87171"),
        (c4, "Suspended", "suspended", "#9ca3af"),
    ]:
        n = sum(1 for u in users if u["status"]==filt)
        col.markdown(f"""<div class="metric-card">
            <div class="metric-number" style="color:{color}">{n}</div>
            <div class="metric-label">{label}</div></div>""", unsafe_allow_html=True)

    if users:
        st.subheader("Users by Role")
        rc = {}
        for u in users:
            r = u.get("role_name","unassigned")
            rc[r] = rc.get(r,0)+1
        st.bar_chart(pd.DataFrame(list(rc.items()), columns=["Role","Count"]).set_index("Role"))


# ── Pending Registrations ──────────────────────────────────────────────────────
elif page == "📋 Pending Registrations":
    st.title("📋 Pending Registrations")
    reqs = api("get", "/admin/registrations?status=pending").get("requests", [])

    if not reqs:
        st.success("✅ No pending registrations.")
    else:
        st.info(f"**{len(reqs)}** request(s) awaiting approval")
        for req in reqs:
            with st.expander(
                f"📱 {req['phone_number']} — @{req.get('telegram_username') or 'N/A'} — {str(req['requested_at'])[:19]}",
                expanded=True
            ):
                col_info, col_action = st.columns([2,1])
                with col_info:
                    st.markdown(f"**Telegram ID:** `{req['telegram_id']}`")
                    st.markdown(f"**Phone:** `{req['phone_number']}`")
                    st.markdown(f"**Customer Name:** {req.get('full_name') or '—'}")
                    st.markdown(f"**Customer ID:** {req.get('customer_id') or '—'}")
                    st.markdown(f"**Pairing Code:** `{req['pairing_code']}`")

                with col_action:
                    role = st.selectbox("Assign Role", ROLES,
                                        index=1, key=f"role_{req['request_id']}")
                    st.caption(ROLE_DESC.get(role,""))
                    notes = st.text_input("Notes", key=f"notes_{req['request_id']}")

                    ca, cr = st.columns(2)
                    with ca:
                        if st.button("✅ Approve", key=f"app_{req['request_id']}",
                                     use_container_width=True, type="primary"):
                            # Use gateway tool — it approves AND notifies Telegram
                            res = call_gateway_tool("approve_user",
                                                    request_id=req["request_id"],
                                                    role=role, notify=True)
                            if res.get("success"):
                                notified = "✅ User notified on Telegram" if res.get("notified") else "⚠️ Could not notify user"
                                st.success(f"Approved as {role}. {notified}")
                                st.rerun()
                            else:
                                st.error(str(res))
                    with cr:
                        if st.button("❌ Reject", key=f"rej_{req['request_id']}",
                                     use_container_width=True):
                            res = call_gateway_tool("reject_user",
                                                    request_id=req["request_id"],
                                                    reason=notes, notify=True)
                            if res.get("success"):
                                st.warning("Rejected. User notified." if res.get("notified") else "Rejected.")
                                st.rerun()
                            else:
                                st.error(str(res))


# ── User Management ────────────────────────────────────────────────────────────
elif page == "👥 User Management":
    st.title("👥 User Management")
    filt = st.selectbox("Filter", ["All","active","pending","rejected","suspended"])
    users = api("get", f"/admin/users{'?status='+filt if filt!='All' else ''}").get("users",[])

    if not users:
        st.info("No users found.")
    for u in users:
        role = u.get("role_name","unassigned")
        with st.expander(f"{u.get('full_name') or 'Unknown'} — {u['phone_number']} — {role.upper()} — {u['status'].upper()}"):
            ci, ca = st.columns([2,1])
            with ci:
                st.markdown(f"**Telegram ID:** `{u.get('telegram_id') or '—'}`")
                st.markdown(f"**Phone:** `{u['phone_number']}`")
                st.markdown(f"**Customer ID:** {u.get('customer_id') or '—'}")
                st.markdown(f"**Status:** {u['status']} | **Role:** {role}")

            with ca:
                new_role = st.selectbox("Change Role", ROLES,
                    index=ROLES.index(role) if role in ROLES else 1,
                    key=f"nr_{u['user_id']}")
                if st.button("💾 Update", key=f"ur_{u['user_id']}", use_container_width=True):
                    res = api("patch", f"/admin/users/{u['user_id']}/role", json={"role": new_role})
                    if res.get("success"):
                        st.success("Updated")
                        st.rerun()

                if u["status"] == "active":
                    if st.button("🚫 Suspend", key=f"sus_{u['user_id']}", use_container_width=True):
                        api("patch", f"/admin/users/{u['user_id']}/suspend")
                        st.rerun()
                elif u["status"] in ("suspended","rejected"):
                    if st.button("✅ Activate", key=f"act_{u['user_id']}", use_container_width=True, type="primary"):
                        api("patch", f"/admin/users/{u['user_id']}/activate")
                        st.rerun()


# ── Audit Log ──────────────────────────────────────────────────────────────────
elif page == "📜 Audit Log":
    st.title("📜 Audit Log")
    logs = api("get", "/admin/audit").get("logs",[])
    if not logs:
        st.info("No audit entries.")
    else:
        df = pd.DataFrame(logs)
        if "details" in df.columns:
            df["details"] = df["details"].apply(lambda x: json.dumps(x) if isinstance(x,dict) else str(x or ""))
        cols = [c for c in ["log_id","action","user_id","target_id","details","created_at"] if c in df.columns]
        st.dataframe(df[cols], use_container_width=True, hide_index=True)
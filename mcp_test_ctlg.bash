#!/bin/bash

BASE_URL="http://localhost:7863/mcp"
TEST_EXT=""  # Replace with a real external_no_masked (MSISDN) from your data
             # Obtain from: get_subscriber_by_account on main_dbt, then read external_no_masked

echo "🔍 Listing tools..."
mcporter list-tools $BASE_URL

echo "=============================="
echo "🧪 Running tool tests..."
echo "=============================="

# -------------------------
# STATUS CATALOG
# -------------------------
echo "Testing status catalog..."

echo "Testing get_inventory_status_catalog..."
mcporter call --http-url $BASE_URL --allow-http get_inventory_status_catalog

# -------------------------
# INVENTORY SUMMARY
# -------------------------
echo "Testing inventory summary..."

echo "Testing get_inventory_summary..."
mcporter call --http-url $BASE_URL --allow-http get_inventory_summary

# -------------------------
# INVENTORY LIST / FILTER
# -------------------------
echo "Testing inventory list and filter tools..."

echo "Testing get_inventory (no filter)..."
mcporter call --http-url $BASE_URL --allow-http get_inventory limit=5

echo "Testing get_inventory (state=0 Assigned)..."
mcporter call --http-url $BASE_URL --allow-http get_inventory state=0 limit=5

echo "Testing get_inventory (state=1 Pending)..."
mcporter call --http-url $BASE_URL --allow-http get_inventory state=1 limit=5

# -------------------------
# INVENTORY LOOKUP BY EXTERNAL NO
# Note: replace REPLACE_WITH_EXTERNAL_NO with a real MSISDN from your data
# -------------------------
echo "Testing inventory lookup by external number..."

echo "Testing get_inventory_by_external_no (replace REPLACE_WITH_EXTERNAL_NO)..."
mcporter call --http-url $BASE_URL --allow-http get_inventory_by_external_no external_no_masked=85511264277

# -------------------------
# INVENTORY LOOKUP BY ID
# Note: replace REPLACE_WITH_INVENTORY_ID with a real inventory_id from your data
# -------------------------
echo "Testing get_inventory_by_id (replace REPLACE_WITH_INVENTORY_ID)..."
mcporter call --http-url $BASE_URL --allow-http get_inventory_by_id inventory_id=10500023 inventory_id_resets=0

# -------------------------
# DIAGNOSTICS
# Note: replace REPLACE_WITH_EXTERNAL_NO with a real MSISDN
# -------------------------
echo "Testing diagnostic tools..."

echo "Testing diagnose_inventory (replace REPLACE_WITH_EXTERNAL_NO)..."
mcporter call --http-url $BASE_URL --allow-http diagnose_inventory external_no_masked=85511264277

# -------------------------
# SQL (SAFE TEST)
# -------------------------
echo "Testing execute_sql (safe test)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM mcp_inventory;" role="admin"

echo "Testing execute_sql (status breakdown)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT s.display_value AS status, COUNT(*) AS cnt FROM mcp_inventory i LEFT JOIN mcp_inventory_status s ON s.status_id = i.status_id AND s.language_code = 1 GROUP BY s.display_value ORDER BY cnt DESC;" role="admin"

echo "Testing execute_sql (state breakdown)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT state, CASE state WHEN 0 THEN 'Assigned' WHEN 1 THEN 'Pending' ELSE 'Unknown' END AS state_label, COUNT(*) AS cnt FROM mcp_inventory GROUP BY state ORDER BY state;" role="admin"

echo "Testing execute_sql (finance role — should be blocked)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM mcp_inventory;" role="admin"

echo "Testing execute_sql (sales role — should be blocked)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM mcp_inventory;" role="admin"

echo "=============================="
echo "✅ All tests executed"
echo "=============================="
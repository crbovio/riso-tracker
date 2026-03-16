import os
import json
import functions_framework
from datetime import datetime
from google.oauth2 import service_account
from googleapiclient.discovery import build
from flask import jsonify
from dotenv import load_dotenv

load_dotenv()

SHEET_ID = os.environ.get("SHEET_ID")
API_TOKEN = os.environ.get("API_TOKEN")
PRICE_PER_SHEET = 0.02
PRICE_PER_MASTER = 0.10
FREE_SHEETS = 20


def get_sheets_service():
    import google.auth
    credentials, project = google.auth.default(
        scopes=['https://www.googleapis.com/auth/spreadsheets']
    )
    return build('sheets', 'v4', credentials=credentials)

service = get_sheets_service()


def read_sheet(tab_name):
    result = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=tab_name
    ).execute()
    values = result.get("values", [])
    if not values: return []
    headers = values[0]
    return [dict(zip(headers, row)) for row in values[1:]]

def write_sheet(tab_name, rows, headers=None):
    if not rows: values = [headers or []]
    else:
        if headers is None: headers = list(rows[0].keys())
        values = [headers] + [[str(r.get(h, "")) for h in headers] for r in rows]
    service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID, range=tab_name,
        valueInputOption="RAW", body={"values": values}
    ).execute()

def append_sheet(tab_name, row_dict):
    values = list(row_dict.values()) 
    service.spreadsheets().values().append(
        spreadsheetId=SHEET_ID, range=tab_name,
        valueInputOption="RAW", insertDataOption="INSERT_ROWS",
        body={"values": [values]}
    ).execute()

def parse_money(val):
    if isinstance(val, (int, float)): return float(val)
    return float(str(val).replace("$", "").strip() or 0.0)

def calculate_cost(start_counts, current_counts):
    sheets = int(current_counts.get("total", 0)) - int(start_counts.get("total", 0))
    masters = int(current_counts.get("master", 0)) - int(start_counts.get("master", 0))
    billable = max(0, sheets - FREE_SHEETS)
    cost = (billable * PRICE_PER_SHEET) + (masters * PRICE_PER_MASTER)
    return sheets, masters, cost

@functions_framework.http
def riso_cloud_entry(request):
    if request.headers.get("X-API-Key") != API_TOKEN:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        req_data = request.get_json(silent=True)
        if not req_data:
            return jsonify({"error": "Invalid JSON"}), 400
    except Exception:
        return jsonify({"error": "Bad Request"}), 400

    action = req_data.get("action")
    payload = req_data.get("payload", {})

    if action == "status":
        return handle_status(payload)
    elif action == "start":
        return handle_start(payload)
    elif action == "end":
        return handle_end(payload)
    else:
        return jsonify({"error": "Unknown action"}), 400

def handle_status(payload):
    sessions_rows = read_sheet("sessions")
    
    HEADERS = ["riso", "active", "username", "start_time", "start_total", "start_master", "balance"]
    
    sheet_needs_update = False

    sessions = {}
    for row in sessions_rows:
        riso_name = row.get("riso")
        active = row.get("active") == "True"
        start_info = {
            "time": row.get("start_time"),
            "total": int(row.get("start_total") or 0),
            "master": int(row.get("start_master") or 0)
        }
        
        current_balance_str = row.get("balance", "$0.00")
        
        current_counts = payload.get(riso_name)
        
        if active and current_counts:
            _, _, cost = calculate_cost(start_info, current_counts)
            new_balance_str = f"${cost:0.2f}"
            
            if current_balance_str != new_balance_str:
                row["balance"] = new_balance_str
                sheet_needs_update = True
                print(f"Updating {riso_name} balance: {current_balance_str} -> {new_balance_str}")
            
            balance = cost
        else:
            balance = parse_money(current_balance_str)
        
        sessions[riso_name] = {
            "active": active,
            "username": row.get("username"),
            "start": start_info,
            "balance": balance
        }
        
    if sheet_needs_update:
        write_sheet("sessions", sessions_rows, headers=HEADERS)

    return jsonify({"sessions": sessions})

def handle_start(payload):
    riso = payload.get("riso")
    username = payload.get("username")
    counts = payload.get("counts")
    
    sessions_rows = read_sheet("sessions")
    updated_rows = []
    found = False
    for row in sessions_rows:
        if row.get("riso") == riso:
            if row.get("active") == "True":
                return jsonify({"error": "Already active"}), 400
            # Start new session
            row["active"] = "True"
            row["username"] = username
            row["start_time"] = datetime.now().isoformat()
            row["start_total"] = counts.get("total")
            row["start_master"] = counts.get("master")
            row["balance"] = "$0.00"
            found = True
        updated_rows.append(row)
    
    if not found:
        updated_rows.append({
            "riso": riso, "active": "True", "username": username,
            "start_time": datetime.now().isoformat(),
            "start_total": counts.get("total"),
            "start_master": counts.get("master"),
            "balance": "$0.00"
        })

    write_sheet("sessions", updated_rows)
    return jsonify({"success": True})

def handle_end(payload):
    riso = payload.get("riso")
    end_counts = payload.get("counts")
    
    sessions_rows = read_sheet("sessions")
    target_row = None
    
    for row in sessions_rows:
        if row.get("riso") == riso and row.get("active") == "True":
            target_row = row
            break
            
    if not target_row:
        return jsonify({"error": "No active session"}), 400
        
    start_counts = {
        "total": int(target_row.get("start_total") or 0),
        "master": int(target_row.get("start_master") or 0)
    }
    
    sheets_used, masters_used, cost = calculate_cost(start_counts, end_counts)
    
    log_entry = {
        "username": target_row.get("username"),
        "riso": riso,
        "start_time": target_row.get("start_time"),
        "end_time": datetime.now().isoformat(),
        "sheets_used": sheets_used,
        "masters_used": masters_used,
        "cost": f"${cost:0.2f}"
    }

    append_sheet("log", log_entry)
    
    target_row["active"] = "False"
    target_row["balance"] = "$0.00"
    write_sheet("sessions", sessions_rows)
    
    return jsonify({
        "sheets_used": sheets_used,
        "masters_used": masters_used,
        "cost": cost
    })
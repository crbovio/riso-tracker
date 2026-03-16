"""
Proxy for RISO management. Handles client requests, computes balances,
and updates Google Sheets. Auth via X-API-Key and macOS Keychain.
"""

import json
import requests
import urllib3
from datetime import datetime
from flask import Flask, request, jsonify
import keyring
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

RISO_URLS = {
    "left": "https://x.x.x.x/UI/IE/NewUIpage/Page/RC_GetConsumeInfo.cgi",
    "right": "https://x.x.x.x/UI/IE/NewUIpage/Page/RC_GetConsumeInfo.cgi"
}

PRICE_PER_SHEET = 0.02
PRICE_PER_MASTER = 0.10
FREE_SHEETS = 20

SHEET_ID = keyring.get_password("RISO_GOOGLE_SHEET", "sheet_id")
GOOGLE_KEYCHAIN_SERVICE = "RISO_GOOGLE_CREDS"
GOOGLE_KEYCHAIN_USER = "service_account"

API_TOKEN = keyring.get_password("RISO_PROXY", "shared_token")

app = Flask(__name__)

class Color:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    MAGENTA = "\033[95m"
    DIM = "\033[2m"

def get_sheets_service():
    raw_json = keyring.get_password(GOOGLE_KEYCHAIN_SERVICE, GOOGLE_KEYCHAIN_USER)
    creds_dict = json.loads(raw_json)
    creds = Credentials.from_service_account_info(
        creds_dict,
        scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    return build("sheets", "v4", credentials=creds)

service = get_sheets_service()

def read_sheet(tab_name):
    result = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range=tab_name
    ).execute()
    values = result.get("values", [])
    if not values:
        return []
    headers = values[0]
    rows = []
    for row in values[1:]:
        row_dict = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        rows.append(row_dict)
    return rows

def write_sheet(tab_name, rows, headers=None):
    if not rows:
        values = [headers or []]
    else:
        if headers is None:
            headers = list(rows[0].keys())
        values = [headers]
        for r in rows:
            row = [str(r.get(h, "")) for h in headers]
            values.append(row)
    service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=tab_name,
        valueInputOption="RAW",
        body={"values": values}
    ).execute()

def append_sheet(tab_name, row):
    headers = list(row.keys())
    curr = read_sheet(tab_name)
    if not curr:
        write_sheet(tab_name, [], headers=headers)
    service.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range=tab_name,
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [[str(row[h]) for h in headers]]}
    ).execute()

def get_counts(which_riso):
    url = RISO_URLS.get(which_riso)
    if not url:
        return None
    try:
        resp = requests.post(f"{url}?randnum=0.123456", verify=False, timeout=5)
        data = resp.json()
        counter = data.get("counterData", {})
        return {
            "total": int(counter.get("totalcounter", 0)),
            "master": int(counter.get("mastercounter", 0)),
        }
    except Exception:
        return None

def parse_money(val):
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        return float(val.replace("$", "").strip() or 0.0)
    return 0.0

def calculate_cost(start_counts, current_counts):
    sheets_used = current_counts["total"] - start_counts["total"]
    masters_used = current_counts["master"] - start_counts["master"]
    billable_sheets = max(0, sheets_used - FREE_SHEETS)
    cost = (billable_sheets * PRICE_PER_SHEET) + (masters_used * PRICE_PER_MASTER)
    return sheets_used, masters_used, cost

def load_sessions_google():
    rows = read_sheet("sessions")
    sessions = {}
    for row in rows:
        sessions[row.get("riso")] = {
            "active": row.get("active", "False") == "True",
            "username": row.get("username", ""),
            "start": {
                "time": row.get("start_time", ""),
                "total": int(row.get("start_total", 0) or 0),
                "master": int(row.get("start_master", 0) or 0),
            },
            "balance": parse_money(row.get("balance", "0"))
        }
    return sessions

def save_sessions_google(sessions):
    rows = []
    for riso, data in sessions.items():
        start = data.get("start", {})
        rows.append({
            "riso": riso,
            "active": str(data.get("active", False)),
            "username": data.get("username", ""),
            "start_time": start.get("time", ""),
            "start_total": start.get("total", 0),
            "start_master": start.get("master", 0),
            "balance": f"${parse_money(data.get('balance', 0)):0.2f}"
        })
    write_sheet("sessions", rows, headers=["riso","active","username","start_time","start_total","start_master","balance"])

def append_log(username, which_riso, start, end, sheets_used, masters_used, cost):
    row = {
        "username": username,
        "riso": which_riso,
        "start_time": start["time"],
        "end_time": end["time"],
        "sheets_used": sheets_used,
        "masters_used": masters_used,
        "cost": f"${cost:0.2f}"
    }
    append_sheet("log", row)

from functools import wraps
from flask import abort

def require_token(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-API-Key")
        if token != API_TOKEN:
            return jsonify({"error": "Invalid API key"}), 401
        return f(*args, **kwargs)
    return wrapper

@app.route("/status", methods=["GET"])
@require_token
def status():
    sessions = load_sessions_google()
    # Compute live balances
    for riso, s in sessions.items():
        if s.get("active"):
            counts = get_counts(riso)
            if counts:
                _, _, cost = calculate_cost(s["start"], counts)
                s["balance"] = cost
    return jsonify({"sessions": sessions})

@app.route("/start", methods=["POST"])
@require_token
def start():
    data = request.get_json()
    username = data.get("username")
    riso = data.get("riso")
    if not username or not riso or riso not in RISO_URLS:
        return jsonify({"error": "Invalid parameters"}), 400
    sessions = load_sessions_google()
    r = sessions.get(riso, {})
    if r.get("active"):
        return jsonify({"error": f"Session already active on {riso}"}), 400
    counts = get_counts(riso)
    if not counts:
        # allow manual start with zero?
        counts = {"total": 0, "master": 0}
    sessions[riso] = {
        "active": True,
        "username": username,
        "start": {"time": datetime.now().isoformat(timespec="seconds"),
                  "total": counts["total"],
                  "master": counts["master"]},
        "balance": 0.0
    }
    save_sessions_google(sessions)
    return jsonify({"success": True})

@app.route("/end", methods=["POST"])
@require_token
def end():
    data = request.get_json()
    riso = data.get("riso")
    manual_total = data.get("manual_total")
    manual_master = data.get("manual_master")
    username = data.get("username")  # optional verification

    if not riso or riso not in RISO_URLS:
        return jsonify({"error": "Invalid RISO"}), 400
    sessions = load_sessions_google()
    s = sessions.get(riso)
    if not s or not s.get("active"):
        return jsonify({"error": "No active session"}), 400
    if username and username != s.get("username"):
        return jsonify({"error": f"Session belongs to {s.get('username')}"}), 400

    counts = get_counts(riso)
    if not counts and (manual_total is None or manual_master is None):
        return jsonify({"error": "Could not fetch counts, manual required"}), 502
    if counts is None:
        counts = {"total": manual_total, "master": manual_master}

    sheets_used, masters_used, cost = calculate_cost(s["start"], counts)
    end_data = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "total": counts["total"],
        "master": counts["master"]
    }
    append_log(s.get("username"), riso, s["start"], end_data, sheets_used, masters_used, cost)

    s["active"] = False
    s["balance"] = 0.0
    save_sessions_google(sessions)

    return jsonify({
        "sheets_used": sheets_used,
        "masters_used": masters_used,
        "cost": round(cost, 2)
    })

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5055)
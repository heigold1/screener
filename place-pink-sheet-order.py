# ==========================================================
# SMART ORDER ROUTER: INTERACTIVE BROKERS → E*TRADE FALLBACK
# 2-TIER PRICE LADDER ON INTERACTIVE BROKERS (84.5% / 94.5% drop),
# 1-TIER FOR E*TRADE (84.5% drop)
# Every order is logged to SQLite via order_log.py (pink_orders.db)
# ==========================================================

from flask import Flask, request, jsonify
from flask_cors import CORS

from ib_insync import IB, LimitOrder, Stock, util

import threading
import queue
import time
import random
import string
import hmac
import hashlib
import base64
import urllib.parse
import requests
import configparser
import xml.etree.ElementTree as ET
import math
import re

import order_log   # SQLite order logging (order_log.py in the same folder)


# ==========================================================
# FLASK SETUP
# ==========================================================

app = Flask(__name__)
CORS(app)

# ==========================================================
# INTERACTIVE BROKERS SETUP
# ==========================================================

ib = IB()
task_queue = queue.Queue()

IB_HOST = '127.0.0.1'
IB_PORT = 7496
IB_CLIENT_ID = 2

# ==========================================================
# E*TRADE SETUP
# ==========================================================


import os





# ==========================================================
# E*TRADE HELPERS
# ==========================================================

def build_oauth_header(url, method, consumer_key, consumer_secret, access_token, access_token_secret):
    """
    Build OAuth 1.0 header for E*TRADE requests (cross-platform safe).
    """
    # Remove any leading/trailing whitespace
    consumer_key = consumer_key.strip()
    consumer_secret = consumer_secret.strip()
    access_token = access_token.strip()
    access_token_secret = access_token_secret.strip()

    oauth_nonce = ''.join(random.choices(string.ascii_letters + string.digits, k=32))
    oauth_timestamp = str(int(time.time()))

    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": oauth_nonce,
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": oauth_timestamp,
        "oauth_token": access_token,
        "oauth_version": "1.0"
    }

    # Build parameter string (sorted by key)
    param_string = "&".join(
        f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(v), safe='')}"
        for k, v in sorted(oauth_params.items())
    )

    # Build signature base string
    base_elems = [
        method.upper(),
        urllib.parse.quote(url, safe=''),
        urllib.parse.quote(param_string, safe='')
    ]
    base_string = "&".join(base_elems)

    # Signing key
    signing_key = f"{urllib.parse.quote(consumer_secret, safe='')}&{urllib.parse.quote(access_token_secret, safe='')}"

    # HMAC-SHA1 signature
    signature = base64.b64encode(
        hmac.new(signing_key.encode('utf-8'), base_string.encode('utf-8'), hashlib.sha1).digest()
    ).decode()

    oauth_params["oauth_signature"] = signature

    # Build header string
    header = "OAuth " + ", ".join(
        f'{urllib.parse.quote(k, safe="")}="{urllib.parse.quote(v, safe="")}"'
        for k, v in oauth_params.items()
    )

    return header


def generate_client_order_id():
    return (str(int(time.time())) +
            ''.join(random.choices(string.ascii_uppercase + string.digits, k=6)))[:20]


def dict_to_xml(tag, data):
    root = ET.Element(tag)
    _fill_xml(root, data)
    return root

def _fill_xml(elem, data):
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        child = ET.SubElement(elem, k)
                        _fill_xml(child, item)
                    else:
                        child = ET.SubElement(elem, k)
                        child.text = str(item)
            elif isinstance(v, dict):
                child = ET.SubElement(elem, k)
                _fill_xml(child, v)
            else:
                child = ET.SubElement(elem, k)
                child.text = str(v)

    elif isinstance(data, list):
        for item in data:
            _fill_xml(elem, item)


def clean_token(token):
    # Remove non-printable characters, BOM, whitespace, and quotes
    return "".join(c for c in token if c.isprintable()).strip().replace('\ufeff', '').strip('"')


def extract_etrade_order_id(etrade_result):
    """Pull <orderId> out of the E*TRADE place response (for logging). Returns None if not found."""
    try:
        if isinstance(etrade_result, list):
            for r in etrade_result:
                m = re.search(r"<orderId>\s*(\d+)\s*</orderId>", str(r.get("place", "")))
                if m:
                    return m.group(1)
    except Exception:
        pass
    return None

# ==========================================================
# E*TRADE ORDER
# ==========================================================

def place_etrade_order(symbol, shares, target_price, max_retries=3, retry_delay=3):
    """
    Place an order with E*TRADE, retrying on temporary 503 Service Unavailable errors.
    """
    try:
        # --- Load credentials from INI file ---
        config_path = r"C:\xampp\htdocs\newslookup\etrade.ini"
        config = configparser.ConfigParser()
        config.read(config_path)

        consumer_key = clean_token(config["OAuth"]["oauth_consumer_key"])
        consumer_secret = clean_token(config["OAuth"]["consumer_secret"])
        access_token = clean_token(config["OAuth"]["oauth_token"])
        access_token_secret = clean_token(config["OAuth"]["oauth_token_secret"])

        ETRADE_ACCOUNT_ID = "S11DfWByF1AJIO-pGBEw-g"

        prices = [round(target_price, 4)]
        results = []
        any_success = False

        for price in prices:
            attempt = 0
            while attempt < max_retries and not any_success:
                attempt += 1
                print(f">>> E*TRADE attempting {symbol} @ {price} (Attempt {attempt}/{max_retries})")
                client_order_id = generate_client_order_id()

                # ---------- PREVIEW ----------
                preview_url = f"https://api.etrade.com/v1/accounts/{ETRADE_ACCOUNT_ID}/orders/preview"
                preview_payload = {
                    "PreviewOrderRequest": {
                        "orderType": "EQ",
                        "clientOrderId": client_order_id,
                        "Order": [{
                            "allOrNone": "false",
                            "priceType": "LIMIT",
                            "orderTerm": "GOOD_FOR_DAY",
                            "marketSession": "REGULAR",
                            "stopPrice": "",
                            "limitPrice": price,
                            "Instrument": [{
                                "Product": {"securityType": "EQ", "symbol": symbol},
                                "orderAction": "BUY",
                                "quantityType": "QUANTITY",
                                "quantity": shares
                            }]
                        }]
                    }
                }

                headers = {
                    "Authorization": build_oauth_header(preview_url, "POST", consumer_key, consumer_secret, access_token, access_token_secret),
                    "Content-Type": "application/json"
                }

                preview_response = requests.post(preview_url, headers=headers, json=preview_payload)
                print("=== PREVIEW STATUS ===", preview_response.status_code)
                print(preview_response.text)

                if preview_response.status_code != 200:
                    results.append({
                        "price": price,
                        "stage": "preview_http_error",
                        "response": preview_response.text
                    })
                    if preview_response.status_code == 503:
                        print(f"503 Service Unavailable during preview, retrying in {retry_delay}s...")
                        time.sleep(retry_delay)
                        continue
                    break

                root = ET.fromstring(preview_response.text)
                preview_id_node = root.find(".//previewId")
                if preview_id_node is None:
                    results.append({
                        "price": price,
                        "stage": "preview_parse_error",
                        "response": preview_response.text
                    })
                    break

                preview_id = preview_id_node.text.strip()

                # ---------- PLACE ----------
                place_url = f"https://api.etrade.com/v1/accounts/{ETRADE_ACCOUNT_ID}/orders/place"
                place_payload = {
                    "orderType": "EQ",
                    "clientOrderId": client_order_id,
                    "PreviewIds": {"previewId": preview_id},
                    "Order": preview_payload["PreviewOrderRequest"]["Order"]
                }

                xml_body = dict_to_xml("PlaceOrderRequest", place_payload)
                xml_string = ET.tostring(xml_body, encoding="utf-8", xml_declaration=True)
                headers = {
                    "Authorization": build_oauth_header(place_url, "POST", consumer_key, consumer_secret, access_token, access_token_secret),
                    "Content-Type": "application/xml",
                    "Accept": "application/xml"
                }

                place_response = requests.post(place_url, headers=headers, data=xml_string)
                print("=== PLACE STATUS ===", place_response.status_code)
                print(place_response.text)

                if place_response.status_code == 503 or "Service Unavailable" in place_response.text:
                    print(f"503 Service Unavailable during place, retrying in {retry_delay}s...")
                    time.sleep(retry_delay)
                    continue  # retry

                success = place_response.status_code == 200 and "<orderId>" in place_response.text
                results.append({
                    "price": price,
                    "success": success,
                    "preview": preview_response.text,
                    "place": place_response.text
                })

                if success:
                    any_success = True
                    break  # exit retry loop if successful

        return any_success, results

    except Exception as e:
        print(">>> E*TRADE ERROR:", e)
        return False, str(e)

# ==========================================================
# IB WORKER THREAD
# ==========================================================

def ib_worker():
    util.startLoop()
    print(">>> IB worker starting...")
    ib.connect(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=5)
    print(">>> IB connected")

    while True:
        task = task_queue.get()
        if task is None:
            break

        symbol, action, ib_tiers, result_holder, done_event = task   # 👈 now 5 items

        try:
            contract = Stock(symbol=symbol, exchange='SMART', currency='USD')
            qualified = ib.qualifyContracts(contract)
            if not qualified:
                raise Exception(f"{symbol} not tradable")

            contract = qualified[0]
            orders = []
            any_accepted = False
            errors = []

            for price, shares in ib_tiers:
                try:
                    order = LimitOrder(action, shares, price)
                    order.tif = 'DAY'
                    order.outsideRth = True

                    trade = ib.placeOrder(contract, order)

                    # Wait up to ~5s for IB to actually acknowledge (or reject) the order
                    GOOD = ("PreSubmitted", "Submitted", "Filled")
                    BAD  = ("Cancelled", "ApiCancelled", "Inactive")
                    for _ in range(10):
                        ib.sleep(0.5)
                        if trade.orderStatus.status in GOOD + BAD:
                            break

                    status = trade.orderStatus.status
                    trade_errors = [f"{e.errorCode}: {e.message}"
                                    for e in trade.log if e.errorCode]

                    orders.append({
                        "price": price,
                        "shares": shares,
                        "orderId": trade.order.orderId,
                        "status": status,
                        "errors": trade_errors
                    })
                    errors.extend(trade_errors)

                    if status in GOOD:
                        any_accepted = True
                    else:
                        # Still PendingSubmit/ApiPending after 5s, or rejected:
                        # IB did not take it -> cancel and fall through to E*TRADE
                        try:
                            ib.cancelOrder(trade.order)
                        except Exception:
                            pass
                        break

                except Exception as tier_err:
                    orders.append({
                        "price": price,
                        "shares": shares,
                        "orderId": None,
                        "status": "error",
                        "errors": [str(tier_err)]
                    })
                    errors.append(str(tier_err))
                    break   # broker/symbol failure — abort remaining tiers → E*TRADE

            result_holder["orders"] = orders
            result_holder["any_accepted"] = any_accepted
            result_holder["errors"] = errors

        except Exception as e:
            result_holder["error"] = str(e)

        finally:
            done_event.set()          # 👈 ALWAYS signal completion, even on exception
            task_queue.task_done()

# ==========================================================
# START IB WORKER
# ==========================================================

threading.Thread(target=ib_worker, daemon=True).start()

# ==========================================================
# FLASK ROUTE
# ==========================================================

@app.route('/api/pink-sheet-order', methods=['POST'])
def place_order():
    try:
        data = request.get_json(force=True)

        symbol = data['symbol'].upper()
        action = data['action'].upper()
        last_close = float(data['lastClose'])

        ORDER_DOLLARS = 100

        # 84.5% / 94.5% drop off previous close
        tier_prices = [
            round(last_close * 0.155, 4),
            round(last_close * 0.055, 4)
        ]

        ib_tiers = []
        for price in tier_prices:
            raw_shares = math.floor(ORDER_DOLLARS / price)
            if raw_shares >= 1000:
                round_to = 100
            elif raw_shares >= 10:
                round_to = 10
            else:
                round_to = 1
            shares = math.floor(raw_shares / round_to) * round_to
            if shares < 1:
                shares = 1
            ib_tiers.append((price, shares))

        result_holder = {}
        done_event = threading.Event()          # 👈 worker signals completion
        task_queue.put((symbol, action, ib_tiers, result_holder, done_event))

        IB_TIMEOUT_SECONDS = 15                  # tune to taste (2 tiers × ~1s each + overhead)
        finished = done_event.wait(timeout=IB_TIMEOUT_SECONDS)

        if not finished:
            # IB worker did not respond in time — treat as IB failure, fall back to E*TRADE
            print(f">>> IB TIMEOUT after {IB_TIMEOUT_SECONDS}s for {symbol} — routing to E*TRADE")
            result_holder["error"] = f"IB timeout after {IB_TIMEOUT_SECONDS}s"
            # fall through to the E*TRADE fallback below (any_accepted is absent/falsy)

        if result_holder.get("any_accepted"):
            # ---- LOG: one row per IB tier ----
            for tier_num, o in enumerate(result_holder.get("orders", []), start=1):
                order_log.log_order(
                    symbol=symbol, action=action, last_close=last_close,
                    route="IB", broker="IBKR", tier=tier_num,
                    order_price=o["price"], shares=o["shares"],
                    status=o["status"], order_id=o.get("orderId"),
                    error="; ".join(o.get("errors") or []) or None
                )

            orders = [
                {
                    "broker": "IBKR",
                    "price": o["price"],
                    "shares": o["shares"],
                    "status": o["status"]
                }
                for o in result_holder.get("orders", [])
            ]
            return jsonify({
                "success": True,
                "route": "IB",
                "symbol": symbol,
                "orders": orders,
                "ib_result": result_holder
            })

        # IB rejected everything — fall back to E*TRADE at tier 1 (84.5% drop) only
        print(">>> SMART ROUTER: IB rejected → routing to E*TRADE")
        etrade_price, etrade_shares = ib_tiers[0]
        etrade_success, etrade_result = place_etrade_order(symbol, etrade_shares, etrade_price)

        # ---- LOG: the E*TRADE fallback order (with why IB failed) ----
        ib_reason = result_holder.get("error") or "; ".join(result_holder.get("errors") or []) or "IB rejected"
        order_log.log_order(
            symbol=symbol, action=action, last_close=last_close,
            route="E*TRADE" if etrade_success else "NONE", broker="ETRADE", tier=1,
            order_price=etrade_price, shares=etrade_shares,
            status="accepted" if etrade_success else "failed",
            order_id=extract_etrade_order_id(etrade_result) if etrade_success else None,
            error=("IB: " + ib_reason) if etrade_success
                  else ("IB: " + ib_reason + " | E*TRADE: " + str(etrade_result)[:500])
        )

        orders = [{
            "broker": "ETRADE",
            "price": etrade_price,
            "shares": etrade_shares,
            "status": "accepted" if etrade_success else "failed"
        }]

        return jsonify({
            "success": etrade_success,
            "route": "E*TRADE" if etrade_success else "NONE",
            "symbol": symbol,
            "orders": orders,
            "result": {"etrade": etrade_result} if etrade_success else {"etrade_error": etrade_result}
        })

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

# ==========================================================
# START SERVER
# ==========================================================

if __name__ == '__main__':
    order_log.init_db()   # create pink_orders.db / table if missing
    app.run(
        host='0.0.0.0',
        port=5000,
        debug=True,
        threaded=True,
        use_reloader=False
    )
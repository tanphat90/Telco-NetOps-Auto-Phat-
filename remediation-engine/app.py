import os
import time
import datetime
import requests
import docker
import smtplib
import ssl
from email.message import EmailMessage
from requests.auth import HTTPBasicAuth

# =================== CONFIG ===================
PROMETHEUS_URL = os.getenv("PROM_URL", "http://net-monitor-core:9090/api/v1/alerts")

EMAIL_SENDER = os.getenv("EMAIL_SENDER", "")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")
EMAIL_RECEIVER = os.getenv("EMAIL_RECEIVER", "")

SPEEDSMS_ACCESS_TOKEN = os.getenv("SPEEDSMS_ACCESS_TOKEN", "")
SPEEDSMS_PHONE = os.getenv("SPEEDSMS_PHONE", "")
SPEEDSMS_BRANDNAME = os.getenv("SPEEDSMS_BRANDNAME", "")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

TARGET_NODE = "cdn-edge-sgn-01"
SCAN_INTERVAL = 3
PROM_TIMEOUT = 5
HTTP_RETRY = 2
# =============================================

client = docker.from_env()
active_incidents = set()
last_status = "INIT"

def sys_log(level, msg):
    t = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{t}] [{level}] {msg}", flush=True)

def send_email_alert(node_id, alert_msg):
    if not (EMAIL_SENDER and EMAIL_PASSWORD and EMAIL_RECEIVER):
        sys_log("WARN", "Email config missing; skip email.")
        return False
    try:
        msg = EmailMessage()
        msg["Subject"] = f"[NetOps] Alert on {node_id}"
        msg["From"] = EMAIL_SENDER
        msg["To"] = EMAIL_RECEIVER
        msg.set_content(f"{alert_msg}\nTime: {datetime.datetime.now().isoformat()}")

        context = ssl.create_default_context()
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls(context=context)
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.send_message(msg)
        sys_log("INFO", "Email sent successfully.")
        return True
    except Exception as e:
        sys_log("ERROR", f"Email send failed: {e}")
        return False

def send_sms_speedsms(phone, content):
    if not (SPEEDSMS_ACCESS_TOKEN and phone):
        sys_log("WARN", "SpeedSMS config missing; skip SMS.")
        return False

    url = "https://api.speedsms.vn/index.php/sms/send"
    headers = {"Content-Type": "application/json"}

    prefer_type = os.getenv("SPEEDSMS_TYPE", "").strip()
    brandname = os.getenv("SPEEDSMS_BRANDNAME", "").strip()

    trials = []
    if prefer_type.isdigit():
        trials.append(int(prefer_type))
    trials.extend([1, 4])  # 1: gateway, 4: otp
    if brandname:
        trials.append(2)

    tried = set()
    for sms_type in trials:
        if sms_type in tried:
            continue
        tried.add(sms_type)

        payload = {
            "to": [phone],
            "content": content,
            "sms_type": sms_type
        }
        if sms_type == 2 and brandname:
            payload["brandname"] = brandname

        try:
            r = requests.post(
                url, json=payload, headers=headers,
                auth=HTTPBasicAuth(SPEEDSMS_ACCESS_TOKEN, ""),
                timeout=10
            )
            sys_log("INFO", f"SpeedSMS Try type={sms_type} resp[{r.status_code}]: {r.text[:200]}")
            if r.status_code == 200 and "success" in r.text.lower():
                return True
            if "sender not found" in r.text.lower():
                continue
        except Exception as e:
            sys_log("WARN", f"SpeedSMS error on type={sms_type}: {e}")
        time.sleep(1)

    return False

def send_telegram_alert(text):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        sys_log("WARN", "Telegram config missing; skip Telegram.")
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text}
        r = requests.post(url, json=payload, timeout=10)
        sys_log("INFO", f"Telegram resp[{r.status_code}]: {r.text[:200]}")
        return r.status_code == 200
    except Exception as e:
        sys_log("WARN", f"Telegram error: {e}")
        return False

def fetch_prom_alerts():
    for attempt in range(HTTP_RETRY + 1):
        try:
            r = requests.get(PROMETHEUS_URL, timeout=PROM_TIMEOUT)
            if r.status_code == 200:
                data = r.json()
                if data.get("status") == "success":
                    return data.get("data", {}).get("alerts", [])
                else:
                    sys_log("WARN", f"Prometheus API status: {data.get('status')}")
            else:
                sys_log("WARN", f"Prometheus HTTP {r.status_code}: {r.text[:200]}")
        except Exception as e:
            sys_log("WARN", f"Prometheus fetch error: {e}")
        time.sleep(1)
    return None

def restart_container(name):
    try:
        c = client.containers.get(name)
        c.restart()
        sys_log("INFO", f"Restarted container {name}")
        return True
    except Exception as e:
        sys_log("ERROR", f"Restart failed for {name}: {e}")
        return False

def restore_health_page(name):
    try:
        c = client.containers.get(name)
        cmd = 'sh -lc "cp /usr/share/nginx/html/health_template.html /usr/share/nginx/html/health.html"'
        exit_code, out = c.exec_run(cmd)
        sys_log("INFO", f"Restore health.html from template exit={exit_code}")
        return exit_code == 0
    except Exception as e:
        sys_log("ERROR", f"Restore health page failed: {e}")
        return False

def main_loop():
    global last_status
    sys_log("SYSTEM", f"Monitoring start. PROM_URL={PROMETHEUS_URL}")
    if SPEEDSMS_PHONE:
        sys_log("SYSTEM", f"SMS to: ****{SPEEDSMS_PHONE[-3:]}")
    else:
        sys_log("SYSTEM", "SMS disabled (no phone/token).")
    if EMAIL_RECEIVER:
        sys_log("SYSTEM", f"Email to: {EMAIL_RECEIVER}")
    else:
        sys_log("SYSTEM", "Email disabled (missing config).")
    if TELEGRAM_CHAT_ID:
        sys_log("SYSTEM", f"Telegram chat: ****{str(TELEGRAM_CHAT_ID)[-4:]}")
    else:
        sys_log("SYSTEM", "Telegram disabled (missing token/chat_id).")

    while True:
        try:
            alerts = fetch_prom_alerts()
            if alerts is None:
                if last_status != "DEGRADED":
                    sys_log("WARN", "Cannot reach Prometheus API (degraded).")
                    last_status = "DEGRADED"
                time.sleep(SCAN_INTERVAL)
                continue

            current_keys = set()
            any_p1_seen = False

            for a in alerts:
                state = a.get("state")
                labels = a.get("labels", {})
                alertname = labels.get("alertname", "")
                if state != "firing":
                    continue

                # 1) Telemetry down (notify-only or optional auto-heal exporter)
                if alertname == "TelemetryTargetDown":
                    key = f"{alertname}|telemetry-agent-01"
                    current_keys.add(key)
                    if key not in active_incidents:
                        active_incidents.add(key)
                        sys_log("DETECTED", "⚠️ Telemetry down detected (cAdvisor). Monitoring is blind.")
                        msg = "Telemetry path (cAdvisor) is DOWN. Monitoring data may be unreliable."
                        send_email_alert(TARGET_NODE, msg)
                        sms_ok = send_sms_speedsms(SPEEDSMS_PHONE, f"[NetOps] {msg}")
                        if not sms_ok:
                            send_telegram_alert(f"⚠️ {msg}")

                        # Optional auto-heal exporter if rule label requests it
                        action = labels.get("action_required", "")
                        if action == "restart_telemetry":
                            sys_log("ACTION", "🛠 Restarting telemetry-agent-01 ...")
                            restart_container("telemetry-agent-01")
                    continue

                # 2) P1: Down / Tamper / 404 (auto-remediation)
                if alertname in ("Critical_Connectivity_Loss", "Service_HTTP_Down",
                                 "Web_Content_Tamper", "Web_Endpoint_NotFound"):
                    any_p1_seen = True
                    key = f"{alertname}|{TARGET_NODE}"
                    current_keys.add(key)
                    if key not in active_incidents:
                        active_incidents.add(key)
                        sys_log("DETECTED", f"🔥 NEW FAULT CONFIRMED: {alertname} on {TARGET_NODE}")

                        msg = f"{alertname} detected on {TARGET_NODE}. Auto-remediation will be applied."
                        send_email_alert(TARGET_NODE, msg)
                        sms_ok = send_sms_speedsms(SPEEDSMS_PHONE, f"[NetOps] {msg}")
                        if not sms_ok:
                            send_telegram_alert(f"🚨 {msg}")

                        if alertname in ("Web_Content_Tamper", "Web_Endpoint_NotFound"):
                            sys_log("ACTION", f"🛠 Restoring /health.html on {TARGET_NODE} ...")
                            restore_health_page(TARGET_NODE)
                        else:
                            sys_log("ACTION", f"🛠 Restarting {TARGET_NODE} ...")
                            restart_container(TARGET_NODE)

            # Xác định RESOLVED cho tất cả incidents đã không còn firing
            resolved = [k for k in list(active_incidents) if k not in current_keys]
            for k in resolved:
                active_incidents.remove(k)
                sys_log("RESOLVED", f"💚 {k} cleared. He thong da phuc hoi {TARGET_NODE}.")

            # Hiển thị trạng thái tổng quát
            if any_p1_seen or active_incidents:
                if last_status != "ALERTING":
                    sys_log("SCAN", "Active incident(s) present.")
                    last_status = "ALERTING"
            else:
                if last_status != "GREEN":
                    sys_log("SCAN", "All Systems GREEN (No Alerts).")
                    last_status = "GREEN"

        except Exception as loop_err:
            sys_log("ERROR", f"Main loop error: {loop_err}")

        time.sleep(SCAN_INTERVAL)

if __name__ == "__main__":
    main_loop()

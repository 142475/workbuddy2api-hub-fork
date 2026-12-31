#!/bin/bash
# 401 认证失败即时告警（每分钟扫两个实例的活动流水）
#
# 口径（2026-12-30 用户拍板）：
#   - 任何任务的 401 失败都通知（checkin / daily_chat / cat / ...）
#   - 首次出现立即发；同实例+同账号+同任务「同一自然日（UTC+8）」只发一封
#     （原来按 24 小时滚动窗口去重，每天 09:0x 固定失败的号间隔只有 23.5 小时，
#      会被永久压掉——2026-12-31 因此一条通知都没发出去）
#   - 只看增量（按文件 offset），超过 48 小时的旧 401 不补发
#
# 用法：
#   . /etc/wb-checkin-alert.env
#   ./checkin_401_alert.sh                 # 真发
#   DRY_RUN=1 ./checkin_401_alert.sh       # 只打印，不发送也不写状态
#
# crontab（root）：
#   * * * * * . /etc/wb-checkin-alert.env && /root/sofaware/wb-checkin-alert/checkin_401_alert.sh >> /var/log/wb-401-alert.log 2>&1

set -u

PUSH_URL="${WB_ALERT_PUSH_URL:-}"
PUSH_PASSWORD="${WB_ALERT_PUSH_PASSWORD:-}"
if [ -z "$PUSH_URL" ] || [ -z "$PUSH_PASSWORD" ]; then
    echo "缺少 WB_ALERT_PUSH_URL / WB_ALERT_PUSH_PASSWORD，请先 source 凭据文件" >&2
    exit 2
fi

PYTHONIOENCODING=utf-8 python3 - "$PUSH_URL" "$PUSH_PASSWORD" <<'PY'
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

PUSH_URL, PUSH_PASSWORD = sys.argv[1], sys.argv[2]
STATE = os.environ.get("WB_401_STATE", "/var/lib/wb-401-alert/state.json")
DRY = os.environ.get("DRY_RUN") == "1"
INSTANCES = (("8788 国内版", "/docker/wb-proxy"), ("8789 国际版", "/docker/wb-proxy2"))
CLEAN_AFTER = 7 * 86400     # 去重记录保留 7 天
MAX_AGE = 48 * 3600         # 超过 48 小时的旧 401 不补发


def is_401(msg):
    return re.search(r"\b401\b", str(msg or "")) is not None


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict):
            st.setdefault("offsets", {})
            st.setdefault("notified", {})
            return st
    except Exception:
        pass
    return {"offsets": {}, "notified": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False)
    os.replace(tmp, STATE)


def parse_ts(ts):
    s = str(ts or "")
    try:
        if s.endswith("Z"):
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        if len(s) >= 25 and s[-6] in "+-" and s[-3] == ":":
            base = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
            off = int(s[-5:-3]) * 3600 + int(s[-2:]) * 60
            if s[-6] == "-":
                off = -off
            return base.replace(tzinfo=timezone.utc).timestamp() - off
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except Exception:
        return None


def main():
    st = load_state()
    now = time.time()
    hits = []
    for label, base in INSTANCES:
        path = os.path.join(base, "usage", "activity_history.jsonl")
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        off = int(st["offsets"].get(path, 0))
        if off > size:
            off = 0
        try:
            with open(path, "rb") as fh:
                fh.seek(off)
                chunk = fh.read()
        except OSError:
            continue
        end = chunk.rfind(b"\n")
        if end < 0:
            continue
        chunk = chunk[: end + 1]
        st["offsets"][path] = off + len(chunk)
        for line in chunk.decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("ok") or not is_401(row.get("message")):
                continue
            epoch = parse_ts(row.get("ts"))
            if epoch is None:
                epoch = now
            if now - epoch > MAX_AGE:
                continue
            day = (datetime.utcfromtimestamp(epoch) + timedelta(hours=8)).strftime("%Y-%m-%d")
            key = "%s|%s|%s|%s" % (label, row.get("uid"), row.get("task"), day)
            if key in st["notified"]:
                continue
            st["notified"][key] = now
            hits.append((label, row))

    st["notified"] = {k: v for k, v in st["notified"].items() if now - float(v) < CLEAN_AFTER}
    if not hits:
        if not DRY:
            save_state(st)
        print("no new 401")
        return

    lines = []
    for label, row in hits:
        lines.append("[%s] %s (%s) %s · %s · %s\n  %s" % (
            label,
            row.get("nickname") or "?",
            str(row.get("uid") or "")[:8],
            row.get("task"),
            row.get("trigger"),
            row.get("ts"),
            str(row.get("message") or "")[:200],
        ))
    title = "401 认证失败 %d 条" % len(hits)
    body = ("检测到新的 401 认证失败（可能该账号 token 已过期，需要重新登录）：\n\n"
            + "\n".join(lines))
    if DRY:
        print("[DRY]", title)
        print(body)
        return
    params = {"password": PUSH_PASSWORD, "App": "监控告警", "title": title, "message": body}
    url = PUSH_URL + "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=25) as resp:
            print(resp.status, resp.read().decode("utf-8", "replace")[:200])
    except Exception as exc:
        print("send failed, state not saved:", exc)
        return
    save_state(st)


main()
PY

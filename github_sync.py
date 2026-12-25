#!/usr/bin/env python3
"""
运行在国内家用 NAS 上的轻量拉取脚本（支持多 Discord 频道）：
1. 定时直连国内 Gitee API 读取 messages.json（无需翻墙、无需公网 IP）。
2. 按消息 ID 集合精准去重，支持同时监控多个 Discord 频道不漏推、不重推。
3. 通过 OneBot v11 HTTP 接口推送到本地 SnowLuma 机器人对应的 QQ 群。
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GITEE_API = "https://gitee.com/api/v5"
USER_AGENT = "NAS-DC-To-QQ-Pusher/1.1"
MAX_TRACKED_IDS = 300


def require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        print(f"[ERROR] 缺少必填环境变量: {name}", file=sys.stderr, flush=True)
        sys.exit(1)
    return val


def http_json(url: str, method: str = "GET", headers: dict = None, body: dict = None, timeout: int = 30):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return e.code, {"error": err_body}


def load_local_state(state_path: Path) -> dict:
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                pushed_ids = [str(x) for x in (data.get("pushed_ids") or []) if x]
                last_id = data.get("last_pushed_id")
                if last_id and str(last_id) not in pushed_ids:
                    pushed_ids.append(str(last_id))
                return {
                    "initialized": True,
                    "last_pushed_id": str(last_id) if last_id else None,
                    "pushed_ids": pushed_ids[-MAX_TRACKED_IDS:],
                }
        except Exception as exc:
            print(f"[WARN] 读取本地状态失败，将重新初始化: {exc}", flush=True)
    return {"initialized": False, "last_pushed_id": None, "pushed_ids": []}


def save_local_state(state_path: Path, state: dict):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    to_save = {
        "initialized": True,
        "last_pushed_id": state.get("last_pushed_id"),
        "pushed_ids": list(dict.fromkeys(str(x) for x in state.get("pushed_ids", [])))[-MAX_TRACKED_IDS:],
    }
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def fetch_gitee_messages(owner: str, repo: str, path: str, token: str, last_sha: str | None):
    q = urllib.parse.urlencode({"access_token": token})
    url = f"{GITEE_API}/repos/{owner}/{repo}/contents/{path}?{q}"
    status, data = http_json(url)
    if status == 404 or not data or not isinstance(data, dict) or "content" not in data:
        return None, last_sha
    if status != 200:
        raise RuntimeError(f"拉取 Gitee 失败 ({status}): {data}")

    sha = data.get("sha")
    if last_sha and sha == last_sha:
        return "UNCHANGED", sha

    decoded = base64.b64decode(data["content"]).decode("utf-8")
    return json.loads(decoded), sha


def send_to_snowluma(snowluma_url: str, snowluma_token: str, group_id: int, msg: dict, prefix: str):
    """按 OneBot v11 标准消息段格式推送到 SnowLuma。"""
    base = snowluma_url.rstrip("/")
    endpoint = f"{base}/send_group_msg"
    headers = {}
    if snowluma_token:
        headers["Authorization"] = f"Bearer {snowluma_token}"

    segments = []
    channel_name = (msg.get("channel_name") or "").strip()
    if prefix and channel_name:
        header_line = f"{prefix} #{channel_name}\n"
    elif prefix:
        header_line = f"{prefix}\n"
    elif channel_name:
        header_line = f"#{channel_name}\n"
    else:
        header_line = ""

    author = msg.get("author") or "Discord"
    text_body = (msg.get("text") or "").strip()
    full_text = f"{header_line}来自: {author}\n{text_body}".strip()
    if full_text:
        segments.append({"type": "text", "data": {"text": full_text}})

    for b64_img in msg.get("images_b64") or []:
        segments.append({"type": "image", "data": {"file": f"base64://{b64_img}"}})

    payload = {
        "group_id": group_id,
        "message": segments,
    }
    status, resp = http_json(endpoint, method="POST", headers=headers, body=payload, timeout=30)
    if status != 200 or (isinstance(resp, dict) and resp.get("retcode", 0) != 0):
        raise RuntimeError(f"SnowLuma 发送群 {group_id} 失败 (HTTP {status}): {resp}")


def main():
    gitee_token = require_env("GITEE_TOKEN")
    gitee_owner = require_env("GITEE_OWNER")
    gitee_repo = require_env("GITEE_REPO")
    gitee_file = os.getenv("GITEE_FILE_PATH", "messages.json").strip() or "messages.json"

    snowluma_url = require_env("SNOWLUMA_HTTP_URL")
    snowluma_token = os.getenv("SNOWLUMA_ACCESS_TOKEN", "").strip()
    raw_groups = require_env("QQ_GROUP_IDS")
    group_ids = [int(g.strip()) for g in raw_groups.split(",") if g.strip()]
    if not group_ids:
        print("[ERROR] QQ_GROUP_IDS 不能为空", file=sys.stderr, flush=True)
        sys.exit(1)

    poll_interval = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
    msg_prefix = os.getenv("MESSAGE_PREFIX", "【DC频道更新】").strip()
    push_on_first_run = os.getenv("PUSH_ON_FIRST_RUN", "true").lower() == "true"
    state_path = Path(os.getenv("STATE_FILE", "/app/state/pushed_state.json"))

    local_state = load_local_state(state_path)
    last_sha = None

    print(
        f"[START] NAS 拉取服务已启动 (多频道版) | Gitee={gitee_owner}/{gitee_repo}/{gitee_file} | "
        f"SnowLuma={snowluma_url} | 群={group_ids} | 轮询间隔={poll_interval}s",
        flush=True,
    )

    while True:
        try:
            data, new_sha = fetch_gitee_messages(gitee_owner, gitee_repo, gitee_file, gitee_token, last_sha)
            if data is None:
                print("[INFO] Gitee 中转文件尚未生成，等待 GitHub Actions 首次运行...", flush=True)
            elif data == "UNCHANGED":
                pass
            else:
                last_sha = new_sha
                messages = data.get("messages") or []
                messages.sort(key=lambda m: int(m["id"]))
                pushed_set = set(local_state.get("pushed_ids") or [])

                if not local_state.get("initialized"):
                    if push_on_first_run and messages:
                        # 首次启动：仅推送最新 1 条，将其余历史标记为已处理
                        for old_m in messages[:-1]:
                            pushed_set.add(str(old_m["id"]))
                        local_state["pushed_ids"] = list(pushed_set)
                        pending = [messages[-1]]
                    else:
                        pending = []
                        for old_m in messages:
                            pushed_set.add(str(old_m["id"]))
                        local_state["initialized"] = True
                        local_state["pushed_ids"] = list(pushed_set)
                        if messages:
                            local_state["last_pushed_id"] = str(messages[-1]["id"])
                        save_local_state(state_path, local_state)
                        print(f"[INIT] 首次启动跳过历史，已记录 {len(messages)} 条历史消息", flush=True)
                else:
                    # 按消息 ID 集合去重，同时兼容旧版单频道遗留的早期历史消息
                    legacy_last = local_state.get("last_pushed_id")
                    pending = []
                    for m in messages:
                        mid = str(m["id"])
                        if mid in pushed_set:
                            continue
                        if not m.get("channel_id") and legacy_last and int(mid) <= int(legacy_last):
                            pushed_set.add(mid)
                            continue
                        pending.append(m)

                for msg in pending:
                    msg_id = str(msg["id"])
                    for gid in group_ids:
                        send_to_snowluma(snowluma_url, snowluma_token, gid, msg, msg_prefix)
                        print(f"[OK] 已推送消息 {msg_id} (#{msg.get('channel_name') or '-'}) 到 QQ 群 {gid}", flush=True)
                        time.sleep(1.5)
                    pushed_set.add(msg_id)
                    local_state["initialized"] = True
                    local_state["last_pushed_id"] = msg_id
                    local_state["pushed_ids"] = list(pushed_set)
                    save_local_state(state_path, local_state)

        except Exception as exc:
            print(f"[ERROR] 本轮拉取/推送异常: {exc}", file=sys.stderr, flush=True)

        time.sleep(poll_interval)


if __name__ == "__main__":
    main()

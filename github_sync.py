#!/usr/bin/env python3
"""
运行在 GitHub Actions 上的脚本：
1. 从 Gitee 私有仓库读取中转文件 messages.json，获取上次同步的 last_discord_id。
2. 通过 Discord Bot API 拉取自己频道的新消息（支持正文、Embed 卡片、图片转 Base64）。
3. 将新消息追加到滚动队列，写回 Gitee 私有仓库，供国内 NAS 主动拉取。
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DISCORD_API = "https://discord.com/api/v10"
GITEE_API = "https://gitee.com/api/v5"
USER_AGENT = "DiscordBot (https://github.com/dc-to-qq-relay, 1.0)"

MAX_QUEUE_SIZE = int(os.getenv("MAX_QUEUE_SIZE", "20"))
MAX_IMAGES_PER_MSG = int(os.getenv("MAX_IMAGES_PER_MSG", "3"))
MAX_IMAGE_BYTES = int(os.getenv("MAX_IMAGE_BYTES", str(2 * 1024 * 1024)))  # 单图上限 2MB
INITIAL_SEND_LATEST = os.getenv("INITIAL_SEND_LATEST", "true").lower() == "true"


def require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        print(f"[ERROR] 缺少必填环境变量: {name}", file=sys.stderr)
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


def download_image_b64(url: str) -> str | None:
    """在 GitHub Actions 海外环境下载图片并转为 Base64，解决国内 NAS 无法访问 Discord CDN 的问题。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            content_len = resp.headers.get("Content-Length")
            if content_len and int(content_len) > MAX_IMAGE_BYTES:
                print(f"[WARN] 图片超过大小限制 ({content_len} bytes)，跳过转码: {url}")
                return None
            raw = resp.read(MAX_IMAGE_BYTES + 1)
            if len(raw) > MAX_IMAGE_BYTES:
                print(f"[WARN] 图片超过大小限制，跳过转码: {url}")
                return None
            return base64.b64encode(raw).decode("ascii")
    except Exception as exc:
        print(f"[WARN] 下载图片失败: {url} -> {exc}")
        return None


def gitee_read_file(owner: str, repo: str, path: str, token: str):
    """读取 Gitee 仓库文件，返回 (json_data, sha)。若文件不存在返回 (None, None)。"""
    q = urllib.parse.urlencode({"access_token": token})
    url = f"{GITEE_API}/repos/{owner}/{repo}/contents/{path}?{q}"
    status, data = http_json(url)
    if status == 404 or not data or not isinstance(data, dict) or "content" not in data:
        return None, None
    if status != 200:
        raise RuntimeError(f"读取 Gitee 文件失败 ({status}): {data}")
    decoded = base64.b64decode(data["content"]).decode("utf-8")
    return json.loads(decoded), data.get("sha")


def gitee_write_file(owner: str, repo: str, path: str, token: str, payload: dict, sha: str | None):
    """创建或更新 Gitee 仓库中的中转 JSON 文件。"""
    url = f"{GITEE_API}/repos/{owner}/{repo}/contents/{path}"
    content_str = json.dumps(payload, ensure_ascii=False, indent=2)
    content_b64 = base64.b64encode(content_str.encode("utf-8")).decode("ascii")
    body = {
        "access_token": token,
        "content": content_b64,
        "message": f"sync discord messages at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
    }
    if sha:
        body["sha"] = sha
        status, resp = http_json(url, method="PUT", body=body)
    else:
        status, resp = http_json(url, method="POST", body=body)

    if status not in (200, 201):
        raise RuntimeError(f"写入 Gitee 文件失败 ({status}): {resp}")
    print(f"[OK] 已成功更新 Gitee 文件 {owner}/{repo}/{path}")


def discord_fetch_messages(channel_id: str, bot_token: str, after_id: str | None, limit: int = 20):
    params = {"limit": str(limit)}
    if after_id:
        params["after"] = after_id
    url = f"{DISCORD_API}/channels/{channel_id}/messages?{urllib.parse.urlencode(params)}"
    status, data = http_json(url, headers={"Authorization": f"Bot {bot_token}"})
    if status != 200:
        raise RuntimeError(f"拉取 Discord 消息失败 ({status}): {data}")
    if not isinstance(data, list):
        return []
    # Discord API 默认倒序（最新在前），按消息雪花 ID 升序排列保证发送顺序正确
    data.sort(key=lambda m: int(m["id"]))
    return data


def format_discord_message(msg: dict) -> dict:
    """提取 Discord 消息正文、Embeds 卡片与图片附件。"""
    author_obj = msg.get("author") or {}
    author = author_obj.get("global_name") or author_obj.get("username") or "Discord"

    parts = []
    content = (msg.get("content") or "").strip()
    if content:
        parts.append(content)

    image_urls = []

    # 1. 处理附件（图片或普通文件）
    for att in msg.get("attachments") or []:
        url = att.get("url")
        if not url:
            continue
        ctype = (att.get("content_type") or "").lower()
        fname = (att.get("filename") or "").lower()
        is_image = ctype.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))
        if is_image:
            image_urls.append(url)
        else:
            parts.append(f"[附件] {att.get('filename', 'file')}: {url}")

    # 2. 处理 Embeds（关注频道转发的公告经常在 embeds 里）
    for emb in msg.get("embeds") or []:
        emb_lines = []
        if emb.get("title"):
            emb_lines.append(f"【{emb['title']}】")
        if emb.get("description"):
            emb_lines.append(emb["description"].strip())
        for field in emb.get("fields") or []:
            name = (field.get("name") or "").strip()
            value = (field.get("value") or "").strip()
            if name or value:
                emb_lines.append(f"{name}: {value}" if name else value)
        if emb.get("url"):
            emb_lines.append(f"链接: {emb['url']}")
        if emb_lines:
            parts.append("\n".join(emb_lines))

        if isinstance(emb.get("image"), dict) and emb["image"].get("url"):
            image_urls.append(emb["image"]["url"])
        elif isinstance(emb.get("thumbnail"), dict) and emb["thumbnail"].get("url"):
            image_urls.append(emb["thumbnail"]["url"])

    # 去重并下载图片转 Base64
    seen_urls = set()
    images_b64 = []
    for url in image_urls:
        if url in seen_urls or len(images_b64) >= MAX_IMAGES_PER_MSG:
            continue
        seen_urls.add(url)
        b64 = download_image_b64(url)
        if b64:
            images_b64.append(b64)

    text = "\n\n".join(parts).strip()
    if not text and not images_b64:
        text = "[收到一条空消息或暂不支持的特殊组件]"

    return {
        "id": str(msg["id"]),
        "author": author,
        "timestamp": msg.get("timestamp", ""),
        "text": text,
        "images_b64": images_b64,
    }


def main():
    discord_token = require_env("DISCORD_BOT_TOKEN")
    channel_id = require_env("DISCORD_CHANNEL_ID")
    gitee_token = require_env("GITEE_TOKEN")
    gitee_owner = require_env("GITEE_OWNER")
    gitee_repo = require_env("GITEE_REPO")
    gitee_file = os.getenv("GITEE_FILE_PATH", "messages.json").strip() or "messages.json"

    state, sha = gitee_read_file(gitee_owner, gitee_repo, gitee_file, gitee_token)
    if state is None:
        print("[INFO] Gitee 中转文件尚不存在，执行首次初始化...")
        latest = discord_fetch_messages(channel_id, discord_token, after_id=None, limit=1)
        if not latest:
            print("[INFO] Discord 频道暂无消息，跳过。")
            return
        last_id = str(latest[-1]["id"])
        init_messages = [format_discord_message(latest[-1])] if INITIAL_SEND_LATEST else []
        payload = {
            "last_discord_id": last_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "messages": init_messages,
        }
        gitee_write_file(gitee_owner, gitee_repo, gitee_file, gitee_token, payload, sha=None)
        print(f"[OK] 初始化完成，起点消息 ID: {last_id}（已写入 {len(init_messages)} 条测试消息）")
        return

    last_id = state.get("last_discord_id")
    existing_msgs = state.get("messages") or []
    print(f"[INFO] 上次同步消息 ID: {last_id}")

    new_raw_msgs = discord_fetch_messages(channel_id, discord_token, after_id=last_id, limit=20)
    if not new_raw_msgs:
        print("[INFO] 没有新消息，无需更新 Gitee。")
        return

    formatted = [format_discord_message(m) for m in new_raw_msgs]
    merged = (existing_msgs + formatted)[-MAX_QUEUE_SIZE:]
    new_last_id = str(new_raw_msgs[-1]["id"])

    payload = {
        "last_discord_id": new_last_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "messages": merged,
    }
    gitee_write_file(gitee_owner, gitee_repo, gitee_file, gitee_token, payload, sha=sha)
    print(f"[OK] 本次同步 {len(formatted)} 条新消息，最新 ID: {new_last_id}")


if __name__ == "__main__":
    main()

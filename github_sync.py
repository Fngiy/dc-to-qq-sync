#!/usr/bin/env python3
"""
运行在 GitHub Actions 上的多频道同步脚本：
1. 从 Gitee 私有仓库读取中转文件 messages.json，获取各频道上次同步的 last_discord_ids。
2. 通过 Discord Bot API 依次拉取多个频道的新消息（支持正文、Embed 卡片、图片转 Base64）。
3. 将新消息合并到滚动队列，写回 Gitee 私有仓库，供国内 NAS 主动拉取。
"""

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DISCORD_API = "https://discord.com/api/v10"
GITEE_API = "https://gitee.com/api/v5"
GOOGLE_TRANSLATE_API = "https://translate.googleapis.com/translate_a/single"
USER_AGENT = "DiscordBot (https://github.com/dc-to-qq-relay, 1.0)"

MAX_QUEUE_SIZE = int(os.getenv("MAX_QUEUE_SIZE", "30"))
MAX_IMAGES_PER_MSG = int(os.getenv("MAX_IMAGES_PER_MSG", "3"))
MAX_IMAGE_BYTES = int(os.getenv("MAX_IMAGE_BYTES", str(2 * 1024 * 1024)))  # 单图上限 2MB
INITIAL_SEND_LATEST = os.getenv("INITIAL_SEND_LATEST", "true").lower() == "true"
ENABLE_TRANSLATE = os.getenv("ENABLE_TRANSLATE", "true").lower() == "true"


def require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        print(f"[ERROR] 缺少必填环境变量: {name}", file=sys.stderr)
        sys.exit(1)
    return val


def parse_channel_ids(raw: str) -> list[str]:
    cleaned = raw.replace("，", ",").replace("\n", ",").replace(" ", ",")
    ids = []
    for part in cleaned.split(","):
        part = part.strip()
        if part and part not in ids:
            ids.append(part)
    if not ids:
        print("[ERROR] DISCORD_CHANNEL_ID 未解析出有效频道 ID", file=sys.stderr)
        sys.exit(1)
    return ids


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


def discord_fetch_channel_name(channel_id: str, bot_token: str) -> str:
    url = f"{DISCORD_API}/channels/{channel_id}"
    status, data = http_json(url, headers={"Authorization": f"Bot {bot_token}"})
    if status == 200 and isinstance(data, dict):
        return str(data.get("name") or "").strip()
    return ""


def discord_fetch_messages(channel_id: str, bot_token: str, after_id: str | None, limit: int = 20):
    params = {"limit": str(limit)}
    if after_id:
        params["after"] = after_id
    url = f"{DISCORD_API}/channels/{channel_id}/messages?{urllib.parse.urlencode(params)}"
    status, data = http_json(url, headers={"Authorization": f"Bot {bot_token}"})
    if status != 200:
        raise RuntimeError(f"拉取 Discord 频道 {channel_id} 失败 ({status}): {data}")
    if not isinstance(data, list):
        return []
    data.sort(key=lambda m: int(m["id"]))
    return data


def _needs_zh_translation(text: str) -> bool:
    if not text or not text.strip():
        return False
    # 去掉 URL、Discord 提及标签与标点后统计字母与汉字
    cleaned = re.sub(r"https?://\S+", "", text)
    cleaned = re.sub(r"<[@#!&a-zA-Z0-9:_]+>", "", cleaned)
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", cleaned))
    latin_count = len(re.findall(r"[A-Za-zÀ-ÿ]", cleaned))
    if latin_count < 6:
        return False
    if cjk_count > 0 and cjk_count >= latin_count * 0.45:
        return False
    return True


def _translate_chunk_zh(chunk: str) -> str:
    params = urllib.parse.urlencode({
        "client": "gtx",
        "sl": "auto",
        "tl": "zh-CN",
        "dt": "t",
        "q": chunk,
    })
    url = f"{GOOGLE_TRANSLATE_API}?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; DC2QQTranslator/1.0)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, list) and data and isinstance(data[0], list):
        return "".join(part[0] for part in data[0] if isinstance(part, list) and part and part[0])
    return ""


def translate_to_zh(text: str) -> str:
    """在 GitHub Actions 海外环境调用免费 Google Translate 接口自动翻译为简体中文。"""
    if not ENABLE_TRANSLATE or not _needs_zh_translation(text):
        return ""
    try:
        # 按段落分片（单次 <= 1600 字符），保留换行结构
        paragraphs = text.split("\n")
        chunks = []
        buf = []
        buf_len = 0
        for line in paragraphs:
            if buf and buf_len + len(line) + 1 > 1600:
                chunks.append("\n".join(buf))
                buf = [line]
                buf_len = len(line)
            else:
                buf.append(line)
                buf_len += len(line) + 1
        if buf:
            chunks.append("\n".join(buf))

        translated_parts = []
        for chunk in chunks:
            if not chunk.strip():
                translated_parts.append(chunk)
                continue
            translated = _translate_chunk_zh(chunk)
            translated_parts.append(translated or chunk)

        result = "\n".join(translated_parts).strip()
        if result and result != text.strip():
            return result
    except Exception as exc:
        print(f"[WARN] 自动中文翻译失败（将保留原文）: {exc}")
    return ""


def format_discord_message(msg: dict, channel_id: str, channel_name: str = "") -> dict:
    """提取 Discord 消息正文、Embeds 卡片与图片附件。"""
    author_obj = msg.get("author") or {}
    author = author_obj.get("global_name") or author_obj.get("username") or "Discord"

    parts = []
    content = (msg.get("content") or "").strip()
    if content:
        parts.append(content)

    image_urls = []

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

    text_zh = translate_to_zh(text) if text and not text.startswith("[收到一条空消息") else ""

    return {
        "id": str(msg["id"]),
        "channel_id": str(channel_id),
        "channel_name": channel_name,
        "author": author,
        "timestamp": msg.get("timestamp", ""),
        "text": text,
        "text_zh": text_zh,
        "images_b64": images_b64,
    }


def main():
    discord_token = require_env("DISCORD_BOT_TOKEN")
    channel_ids = parse_channel_ids(require_env("DISCORD_CHANNEL_ID"))
    gitee_token = require_env("GITEE_TOKEN")
    gitee_owner = require_env("GITEE_OWNER")
    gitee_repo = require_env("GITEE_REPO")
    gitee_file = os.getenv("GITEE_FILE_PATH", "messages.json").strip() or "messages.json"

    print(f"[INFO] 当前监控 Discord 频道列表 ({len(channel_ids)} 个): {channel_ids}")
    state, sha = gitee_read_file(gitee_owner, gitee_repo, gitee_file, gitee_token)

    existing_msgs = []
    last_ids = {}
    if isinstance(state, dict):
        existing_msgs = state.get("messages") or []
        if isinstance(state.get("last_discord_ids"), dict):
            last_ids = {str(k): str(v) for k, v in state["last_discord_ids"].items() if v}
        elif state.get("last_discord_id"):
            # 向后兼容旧版单频道游标：自动绑定到第一个频道
            last_ids[channel_ids[0]] = str(state["last_discord_id"])

    new_formatted = []
    state_changed = False
    ok_channels = 0

    for cid in channel_ids:
        try:
            cname = discord_fetch_channel_name(cid, discord_token)
            last_id = last_ids.get(cid)
            if not last_id:
                print(f"[INFO] 频道 {cid} (#{cname or 'unknown'}) 首次初始化...")
                latest = discord_fetch_messages(cid, discord_token, after_id=None, limit=1)
                ok_channels += 1
                if not latest:
                    print(f"[INFO] 频道 {cid} 暂无消息，跳过。")
                    continue
                newest = latest[-1]
                last_ids[cid] = str(newest["id"])
                state_changed = True
                if INITIAL_SEND_LATEST:
                    new_formatted.append(format_discord_message(newest, cid, cname))
                print(f"[OK] 频道 {cid} 初始化完成，起点 ID: {last_ids[cid]}")
            else:
                new_raw = discord_fetch_messages(cid, discord_token, after_id=last_id, limit=20)
                ok_channels += 1
                if not new_raw:
                    print(f"[INFO] 频道 {cid} (#{cname or 'unknown'}) 没有新消息。")
                    continue
                for m in new_raw:
                    new_formatted.append(format_discord_message(m, cid, cname))
                last_ids[cid] = str(new_raw[-1]["id"])
                state_changed = True
                print(f"[OK] 频道 {cid} (#{cname or 'unknown'}) 同步 {len(new_raw)} 条新消息，最新 ID: {last_ids[cid]}")
        except Exception as exc:
            print(f"[WARN] 频道 {cid} 处理失败: {exc}", file=sys.stderr)

    if ok_channels == 0:
        raise RuntimeError("所有配置的 Discord 频道均拉取失败，请检查 Bot 权限和频道 ID")

    if not state_changed and not new_formatted:
        print("[INFO] 所有频道均无新消息，无需更新 Gitee。")
        return

    # 按消息 ID 去重并按雪花 ID 升序保留最近 MAX_QUEUE_SIZE 条
    by_id = {}
    for m in existing_msgs + new_formatted:
        by_id[str(m["id"])] = m
    merged = sorted(by_id.values(), key=lambda m: int(m["id"]))[-MAX_QUEUE_SIZE:]
    max_id = str(merged[-1]["id"]) if merged else (max(last_ids.values(), key=int) if last_ids else "")

    payload = {
        "last_discord_id": max_id,
        "last_discord_ids": last_ids,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "messages": merged,
    }
    gitee_write_file(gitee_owner, gitee_repo, gitee_file, gitee_token, payload, sha=sha)
    print(f"[OK] 本次共写入 {len(new_formatted)} 条新消息，当前队列 {len(merged)} 条")


if __name__ == "__main__":
    main()

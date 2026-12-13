#!/usr/bin/env python3
"""
晚霞预测 — 微信推送入口

预测一个或多个位置的晚霞质量，并推送到微信。
个人微信没有官方机器人接口，默认通过 Server酱 转发；也支持 PushPlus、企业微信群机器人。

渠道自动检测顺序: Server酱 > PushPlus > 企业微信群机器人

用法:
    python scripts/push-sunset.py --location 广州塔 --dry-run
    SERVERCHAN_SENDKEY=... python scripts/push-sunset.py --location 广州塔
    WECOM_WEBHOOK_URL=... python scripts/push-sunset.py --channel wecom

环境变量:
    SERVERCHAN_SENDKEY   — Server酱 SendKey（推送到个人微信，免费额度优先）
    PUSHPLUS_TOKEN       — PushPlus token（备选）
    WECOM_WEBHOOK_URL    — 企业微信群机器人 Webhook（备选）
    SUNSET_LOCATIONS     — 默认位置，多个用逗号分隔（可选，默认 "广州塔"）
    SUNSET_DATE          — 预测日期 YYYY-MM-DD（可选，默认今天）
    SUNSETHUE_API_KEY    — Sunsethue API key（可选，透传给预测引擎）
    GITHUB_STEP_SUMMARY  — GitHub Actions 自动设置，用于写入运行摘要
"""

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREDICT_SCRIPT = ROOT / "scripts" / "predict-sunset.py"
PUSHPLUS_API = "https://www.pushplus.plus/send"
SERVERCHAN_API = "https://sctapi.ftqq.com/{sendkey}.send"
WECOM_CONTENT_LIMIT = 3800
DEFAULT_LOCATION = "广州塔"


def load_predict_module():
    """加载带连字符文件名的预测脚本。"""
    spec = importlib.util.spec_from_file_location("sunset_predict", PREDICT_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载预测脚本: {PREDICT_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_locations(raw_values):
    """展开可重复参数和逗号分隔的位置列表，并保持顺序去重。"""
    locations = []
    for raw in raw_values:
        for name in raw.replace("，", ",").split(","):
            name = name.strip()
            if name and name not in locations:
                locations.append(name)
    return locations


def split_message_bytes(text, limit=WECOM_CONTENT_LIMIT):
    """按 UTF-8 字节数切分消息，避免超过企业微信 markdown 的 4096 字节限制。"""
    chunks = []
    current = ""
    current_bytes = 0

    for line in text.splitlines():
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > limit:
            if current:
                chunks.append(current)
                current = ""
                current_bytes = 0
            buffer = ""
            buffer_bytes = 0
            for char in line:
                char_bytes = len(char.encode("utf-8"))
                if buffer_bytes + char_bytes > limit:
                    chunks.append(buffer)
                    buffer = ""
                    buffer_bytes = 0
                buffer += char
                buffer_bytes += char_bytes
            if buffer:
                current = buffer
                current_bytes = buffer_bytes
            continue

        separator_bytes = 1 if current else 0
        if current_bytes + separator_bytes + line_bytes > limit:
            chunks.append(current)
            current = line
            current_bytes = line_bytes
            continue

        if current:
            current += "\n"
            current_bytes += 1
        current += line
        current_bytes += line_bytes

    if current:
        chunks.append(current)
    return chunks


def format_for_wechat(report):
    """Server酱的微信渲染会折叠单个换行，用空行分隔每一行。"""
    lines = []
    for line in report.splitlines():
        line = line.strip()
        if not line or set(line) == {"━"}:
            continue
        lines.append(line)
    return "\n\n".join(lines)


def post_body(url, body, content_type, max_retries=3):
    """发送 POST 请求并解析 JSON 响应。"""
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "User-Agent": "sunset-prediction/2.0",
        },
    )

    for attempt in range(1, max_retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt < max_retries:
                retry_after = 2.0
                try:
                    retry_after = float(json.loads(raw).get("retry_after", retry_after))
                except (ValueError, TypeError, json.JSONDecodeError):
                    pass
                time.sleep(min(retry_after, 10.0))
                continue
            raise RuntimeError(f"推送接口返回 {exc.code}: {raw[:300]}") from exc
        except urllib.error.URLError as exc:
            if attempt < max_retries:
                time.sleep(attempt * 2)
                continue
            raise RuntimeError(f"无法连接推送接口: {exc.reason}") from exc

    raise RuntimeError("推送接口请求失败")


def post_json(url, payload, max_retries=3):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return post_body(
        url, body, "application/json; charset=utf-8", max_retries=max_retries
    )


def post_form(url, payload, max_retries=3):
    body = urllib.parse.urlencode(payload).encode("utf-8")
    return post_body(
        url,
        body,
        "application/x-www-form-urlencoded; charset=utf-8",
        max_retries=max_retries,
    )


def send_serverchan(sendkey, title, content):
    """通过 Server酱发送到个人微信。"""
    response = post_form(SERVERCHAN_API.format(sendkey=sendkey), {
        "title": title[:32],
        "desp": content,
    })
    if response.get("code") != 0:
        raise RuntimeError(
            f"Server酱返回错误: {response.get('code')} {response.get('message', '')}"
        )
    data = response.get("data")
    if isinstance(data, dict) and data.get("errno", 0) != 0:
        raise RuntimeError(
            f"Server酱返回错误: {data.get('errno')} {data.get('error', '')}"
        )


def send_pushplus(token, title, content):
    """通过 PushPlus 发送到个人微信。"""
    response = post_json(PUSHPLUS_API, {
        "token": token,
        "title": title[:100],
        "content": content,
        "template": "markdown",
    })
    if response.get("code") != 200:
        raise RuntimeError(
            f"PushPlus 返回错误: {response.get('code')} {response.get('msg', '')}"
        )


def send_wecom(webhook_url, content):
    """通过企业微信群机器人发送 markdown 消息。"""
    response = post_json(webhook_url, {
        "msgtype": "markdown",
        "markdown": {"content": content},
    })
    if response.get("errcode", 0) != 0:
        raise RuntimeError(
            f"企业微信返回错误: {response.get('errcode')} {response.get('errmsg', '')}"
        )


def resolve_channel(requested, serverchan_sendkey, pushplus_token, wecom_url):
    """确定推送渠道；auto 时按可用凭证选择。"""
    if requested != "auto":
        return requested
    if serverchan_sendkey:
        return "serverchan"
    if pushplus_token:
        return "pushplus"
    if wecom_url:
        return "wecom"
    return None


def append_step_summary(report, location):
    """在 GitHub Actions 运行页写入可读摘要（本地运行时自动跳过）。"""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write(f"## {location}\n\n{report}\n\n")


def main():
    parser = argparse.ArgumentParser(description="🌅 预测晚霞并推送到微信")
    parser.add_argument(
        "--location", "-l", action="append",
        help=f"位置名，可重复或使用逗号分隔（默认 {DEFAULT_LOCATION}）",
    )
    parser.add_argument("--date", help="预测日期 YYYY-MM-DD（默认今天）")
    parser.add_argument(
        "--type", dest="event_type", default="sunset",
        choices=["sunset", "sunrise"], help="预测晚霞或朝霞",
    )
    parser.add_argument(
        "--channel", default="auto",
        choices=["auto", "serverchan", "pushplus", "wecom"],
        help="推送渠道（默认自动检测）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印报告，不发送")
    args = parser.parse_args()

    serverchan_sendkey = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    pushplus_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    wecom_url = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    channel = resolve_channel(
        args.channel, serverchan_sendkey, pushplus_token, wecom_url
    )

    if not args.dry_run:
        if channel == "serverchan" and not serverchan_sendkey:
            print("❌ 未配置 SERVERCHAN_SENDKEY。", file=sys.stderr)
            return 1
        if channel == "pushplus" and not pushplus_token:
            print("❌ 未配置 PUSHPLUS_TOKEN。", file=sys.stderr)
            return 1
        if channel == "wecom" and not wecom_url:
            print("❌ 未配置 WECOM_WEBHOOK_URL。", file=sys.stderr)
            return 1
        if channel is None:
            print(
                "❌ 未配置微信推送凭证。请设置 SERVERCHAN_SENDKEY（个人微信，免费）"
                "、PUSHPLUS_TOKEN 或 WECOM_WEBHOOK_URL，"
                "或使用 --dry-run 仅预览。",
                file=sys.stderr,
            )
            return 1

    raw_locations = args.location or [
        os.environ.get("SUNSET_LOCATIONS", DEFAULT_LOCATION)
    ]
    locations = parse_locations(raw_locations)
    if not locations:
        print("❌ 位置列表为空。", file=sys.stderr)
        return 1

    date_str = args.date or os.environ.get("SUNSET_DATE") or None
    predict = load_predict_module()

    unknown = [name for name in locations if name not in predict.LOCATION_MAP]
    if unknown:
        supported = "、".join(predict.LOCATION_MAP)
        print(
            f"❌ 不支持的位置: {', '.join(unknown)}\n"
            f"   可用位置: {supported}",
            file=sys.stderr,
        )
        return 1

    failures = []

    for index, location in enumerate(locations):
        print(f"\n=== {location} ===", flush=True)
        result = {}
        for attempt in range(1, 3):
            try:
                result = predict.run_prediction(
                    location=location,
                    date_str=date_str,
                    event_type=args.event_type,
                )
            except Exception as exc:
                result = {"error": str(exc)}
            if "error" not in result or attempt == 2:
                break
            print(f"⚠️ {location} 第 {attempt} 次预测失败，3 秒后重试", file=sys.stderr)
            time.sleep(3)

        if "error" in result:
            print(f"❌ {location} 预测失败: {result['error']}", file=sys.stderr)
            failures.append(location)
            continue

        report = result["discord_message"]
        print(report, flush=True)
        append_step_summary(report, location)

        if args.dry_run:
            continue

        title = result.get("short_summary") or (
            f"{location} 晚霞 {result['quality']:.0%}"
        )
        try:
            if channel == "serverchan":
                send_serverchan(
                    serverchan_sendkey, title, format_for_wechat(report)
                )
            elif channel == "pushplus":
                send_pushplus(pushplus_token, title, report)
            else:
                for chunk_index, chunk in enumerate(split_message_bytes(report)):
                    if chunk_index:
                        time.sleep(1.0)
                    send_wecom(wecom_url, chunk)
            print(f"✅ 已推送到微信: {location}", flush=True)
        except Exception as exc:
            print(f"❌ {location} 推送失败: {exc}", file=sys.stderr)
            failures.append(location)

        if index < len(locations) - 1:
            time.sleep(1.0)

    if failures:
        print(f"\n❌ 以下位置处理失败: {', '.join(failures)}", file=sys.stderr)
        return 1

    print(f"\n✅ 完成，共 {len(locations)} 个位置。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

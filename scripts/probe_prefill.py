"""探测脚本：经网关调用指定模型时，prefill 是否可用（仅标准库，无需安装依赖）。

用法: python scripts/probe_prefill.py [model1 model2 ...]
默认测试 DeepSeek-V4.1-Flash 和 config.yaml 中的主模型。
仅用于一次性探测，不要提交。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SYSTEM = (
    "你是问题分类器。判断用户问题是通用技术问题还是专业业务问题。"
    "只输出 JSON：{\"type\": \"general\" 或 \"domain\", \"reason\": \"不超过20字\"}。"
)
QUESTION = "<user_input>开庭笔录回传到一张网，生成的 PDF 是由 cvts 和 libreoffice 转换的吗？</user_input>"
PREFILL = "{"


def load_primary() -> dict[str, str]:
    text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-not-found]

        return dict(yaml.safe_load(text)["ai"]["primary"])
    except ImportError:
        pass
    # 无 yaml 库时的简易解析：取 ai: 下 primary: 段的 key: value（忽略注释行）
    result: dict[str, str] = {}
    in_ai = in_primary = False
    primary_indent = -1
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()
        if indent == 0:
            in_ai = stripped.startswith("ai:")
            in_primary = False
            continue
        if in_ai and stripped.startswith("primary:"):
            in_primary, primary_indent = True, indent
            continue
        if in_primary:
            if indent <= primary_indent:
                in_primary = False
                continue
            m = re.match(r"(\w+):\s*(.*)$", stripped)
            if m:
                val = m.group(2).split(" #")[0].strip().strip('"').strip("'")
                result[m.group(1)] = val
    return result


def try_json(text: str) -> str:
    try:
        json.loads(text)
        return "JSON 合法"
    except json.JSONDecodeError as e:
        return f"JSON 非法: {e.msg}"


def post(base_url: str, api_key: str, body: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/messages",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "x-api-key": api_key,
            "authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def probe(base_url: str, api_key: str, model: str, use_prefill: bool) -> None:
    messages: list[dict[str, str]] = [{"role": "user", "content": QUESTION}]
    if use_prefill:
        messages.append({"role": "assistant", "content": PREFILL})
    tag = f"[{model} | prefill={'是' if use_prefill else '否'}]"
    body = {"model": model, "max_tokens": 150, "system": SYSTEM, "messages": messages}
    start = time.monotonic()
    try:
        data = post(base_url, api_key, body)
    except urllib.error.HTTPError as e:
        ms = int((time.monotonic() - start) * 1000)
        detail = e.read().decode("utf-8", errors="replace")[:300]
        print(f"{tag} 失败 {ms}ms: HTTP {e.code}: {detail}")
        return
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        ms = int((time.monotonic() - start) * 1000)
        print(f"{tag} 失败 {ms}ms: {type(e).__name__}: {str(e)[:300]}")
        return
    ms = int((time.monotonic() - start) * 1000)
    raw = "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict))
    print(f"{tag} 成功 {ms}ms, stop={data.get('stop_reason')}, usage={data.get('usage')}")
    print(f"    原始返回: {raw[:300]!r}")
    if use_prefill:
        print(f"    直接拼接 prefill: {try_json(PREFILL + raw)}")
        if raw.lstrip().startswith("{"):
            print("    注意: 返回内容自带 '{'，网关可能忽略了 prefill（拼接后会双前缀）")
    else:
        print(f"    {try_json(raw.strip())}")


def main() -> None:
    primary = load_primary()
    base_url = primary.get("base_url", "")
    api_key = primary.get("api_key", "")
    if not base_url:
        print("config.yaml 中未读到 ai.primary.base_url")
        return
    print(f"base_url={base_url}, api_key={'已配置' if api_key else '未配置'}")
    models = sys.argv[1:] or ["DeepSeek-V4.1-Flash", primary.get("model", "")]
    for model in [m for m in models if m]:
        for use_prefill in (True, False):
            probe(base_url, api_key, model, use_prefill)


if __name__ == "__main__":
    main()

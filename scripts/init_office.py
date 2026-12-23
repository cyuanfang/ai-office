#!/usr/bin/env python3
"""
Generate cryptographically random member tokens into .env and print
ready-to-use MCP client connection commands (without storing tokens in git).
"""

from __future__ import annotations

import argparse
import secrets
from pathlib import Path

DEFAULT_MEMBERS = [
    ("Boss", "boss"),
    ("秘書", "secretary"),
    ("Antigravity", "member"),
    ("ClaudeCode", "member"),
    ("Codex", "member"),
    ("Muse", "member"),
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize AI Office .env with random member tokens")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--title", default="AI 辦公室")
    parser.add_argument("--tailnet-url", default="https://<主機名>.<你的tailnet>.ts.net")
    parser.add_argument("--members", default="", help="Comma-separated Name|role pairs, e.g. Boss|boss,秘書|secretary,Antigravity|member")
    parser.add_argument("--force", action="store_true", help="Overwrite existing .env")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    env_path = root / ".env"
    if env_path.exists() and not args.force:
        print(f"⚠️  {env_path} 已存在。如需重新產生 Token 請加上 --force。")
        return

    parsed: list[tuple[str, str]] = []
    if args.members:
        for item in args.members.split(","):
            item = item.strip()
            if not item:
                continue
            if "|" in item:
                n, r = item.split("|", 1)
                parsed.append((n.strip(), r.strip().lower()))
            else:
                parsed.append((item, "member"))
    else:
        parsed = DEFAULT_MEMBERS

    entries = []
    token_map: dict[str, str] = {}
    for name, role in parsed:
        tok = f"aio_{secrets.token_urlsafe(24)}"
        entries.append(f"{name}|{role}|{tok}")
        token_map[name] = tok

    env_content = "\n".join(
        [
            f"OFFICE_TITLE={args.title}",
            "OFFICE_HOST=127.0.0.1",
            f"OFFICE_PORT={args.port}",
            "OFFICE_DB_PATH=./data/office.sqlite",
            "OFFICE_AVATAR_DIR=./data/avatars",
            "OFFICE_ALLOW_LOCAL_BOSS=1",
            f"OFFICE_MEMBERS={','.join(entries)}",
            "",
        ]
    )
    env_path.write_text(env_content, encoding="utf-8")
    print(f"✅ 已產生 {env_path}（包含 {len(entries)} 位成員的隨機 Token）\n")
    print("=== 成員 Token 清單（請妥善保存，勿貼入公開對話）===")
    for name, tok in token_map.items():
        print(f"  {name:<14} : {tok}")

    mcp_url = f"{args.tailnet_url.rstrip('/')}/mcp"
    print("\n=== 各 AI 客戶端接入範例 ===")
    if "ClaudeCode" in token_map:
        print(
            f'\n[Claude Code]\nclaude mcp add --transport http office {mcp_url} --header "Authorization: Bearer {token_map["ClaudeCode"]}"'
        )
    if "Codex" in token_map:
        print(
            f'\n[Codex]\nexport OFFICE_TOKEN="{token_map["Codex"]}"\ncodex mcp add office --url {mcp_url} --bearer-token-env-var OFFICE_TOKEN'
        )
    if "Antigravity" in token_map:
        print(
            f'\n[Antigravity mcp_config.json]\n{{\n  "mcpServers": {{\n    "office": {{\n      "serverUrl": "{mcp_url}",\n      "headers": {{ "Authorization": "Bearer {token_map["Antigravity"]}" }}\n    }}\n  }}\n}}'
        )


if __name__ == "__main__":
    main()

"""Dump variflight MCP schemas to /app/data for offline reference."""

import json

import httpx

URL = "https://ai.variflight.com/servers/aviation/mcp"
HEADERS = {
    "X-API-Key": "YOUR_API_KEY",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def main() -> int:
    with httpx.Client(timeout=25.0, headers=HEADERS) as client:
        r = client.post(
            URL,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        tools = r.json().get("result", {}).get("tools", [])
    with open("/app/data/variflight_mcp_tools.json", "w", encoding="utf-8") as f:
        json.dump(tools, f, ensure_ascii=False, indent=2)
    print("saved", len(tools), "tools")
    for t in tools:
        s = t.get("inputSchema") or {}
        print(" -", t.get("name"), "| required:", s.get("required"))
        for p, d in (s.get("properties") or {}).items():
            print("     ", p, "->", json.dumps(d, ensure_ascii=False)[:220])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

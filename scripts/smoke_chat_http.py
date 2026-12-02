"""本地聊天入口验证：提交问题并回查保存结果，不自动批准调查。"""
import json
import os
from getpass import getpass
from uuid import uuid4
import httpx


def main():
    origin = os.environ["RISK_WEB_ORIGIN"]
    username = input("Username: ").strip()
    password = getpass("Password: ")
    with httpx.Client(base_url="http://127.0.0.1:8000", headers={"Origin": origin}, timeout=120) as client:
        if client.post("/auth/login", json={"username": username, "password": password}).status_code != 204:
            print(json.dumps({"status": "LOGIN_FAILED"}))
            return 1
        response = client.post("/chat/messages", json={"request_id": uuid4().hex, "message": "你好，请简短介绍你的功能。"})
        if response.status_code not in (200, 202):
            print(json.dumps({"status": "FAILED", "http_status": response.status_code}))
            return 1
        view = response.json()
        saved = client.get("/chat/turns/" + view["turn_id"])
        print(json.dumps({"status": saved.json()["status"]}))
        return 0 if saved.status_code in (200, 202) else 1


if __name__ == "__main__":
    raise SystemExit(main())

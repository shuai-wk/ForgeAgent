"""Interactive loopback demo. Session secrets only live in memory."""

from getpass import getpass

import httpx


def list_projects() -> int:
    try:
        with httpx.Client(base_url="http://localhost:8000/v1/", trust_env=False) as client:
            response = client.post(
                "auth/login", json={"username": input("用户名："), "password": getpass("密码：")}
            )
            token = response.raise_for_status().json()["access_token"]
            client.headers["Authorization"] = "Bearer " + token
            try:
                params: dict[str, str] = {}
                while True:
                    data = client.get("projects", params=params).raise_for_status().json()
                    for row in data["items"]:
                        print(row["id"], repr(row["name"]), row["role"], row["status"])
                    if not data["next_cursor"]:
                        break
                    params["cursor"] = data["next_cursor"]
            finally:
                client.post("auth/logout").raise_for_status()
    except httpx.HTTPError:
        print("请求失败，请检查本机服务、凭据及配额。")
        return 1
    return 0

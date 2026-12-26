"""Optional browser smoke test against the disposable test stack only."""

import os
import secrets
import threading
import time
from hashlib import sha256

import uvicorn
from playwright.sync_api import expect, sync_playwright
from task_demo import services


def main() -> None:
    origin = (
        "http://localhost:58194"
        if os.getenv("FORGEAGENT_CHECK_SHOWCASE") == "1"
        else "http://localhost:58193"
    )
    os.environ.update(
        FORGEAGENT_JWT_SECRET=secrets.token_hex(32),
        FORGEAGENT_DEMO_REGISTER="1",
        FORGEAGENT_ORIGIN=origin,
    )
    server = uvicorn.Server(
        uvicorn.Config("forgeagent.api.main:app", host="127.0.0.1", port=58193, access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.1)
        if not server.started:
            raise RuntimeError("local server unavailable")
        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel=os.getenv("FORGEAGENT_BROWSER", "msedge"))
            page = browser.new_page(viewport={"width": 390, "height": 844})
            streams = set()
            page.on(
                "request",
                lambda req: streams.add(req.url.split("?")[0]) if "/events?" in req.url else None,
            )
            page.goto(origin)
            assert page.request.get(origin + "/v1/health/ready").ok
            member = secrets.token_hex(10)
            for user in [member, secrets.token_hex(10)]:
                page.locator("#username").fill(user)
                page.locator("#password").fill(secrets.token_urlsafe(20))
                page.locator("#credentials button[value=register]").click()
                expect(page.locator("#board")).to_be_visible()
                if user == member:
                    page.locator("#logout").click()
            page.locator("#name").fill("团队测试")
            page.locator("#create button").click()
            page.locator("#person").fill(member)
            page.locator("#add button").click()
            expect(page.locator("#members")).to_contain_text(member)
            page.reload()
            expect(page.locator("#status")).to_contain_text("2 位成员")
            page.locator("#submitJob").click()
            expect(page.locator("#output")).to_contain_text("queued")
            page.get_by_role("button", name="取消任务").click()
            expect(page.locator("#output")).to_contain_text("CANCELLED")
            page.on("dialog", lambda dialog: dialog.accept())
            if (
                os.getenv("FORGEAGENT_CHECK_TASKS") == "1"
                or os.getenv("FORGEAGENT_CHECK_SHOWCASE") == "1"
            ):
                with services(api=False):
                    page.locator("#catalog").select_option(index=1)
                    page.locator("#import").click()
                    expect(page.locator("#indexState")).to_contain_text("已发布", timeout=90000)
                    page.locator("#question").fill("Parcel.units")
                    page.locator("#search button").click()
                    page.locator("#hits button").filter(has_text="Parcel.units").first.click()
                    expect(page.locator("#code")).to_contain_text("INVALID_WEIGHT")
                    page.locator("#prompt").fill("Parcel.units 如何计重？")
                    page.locator("#ask button").click()
                    expect(page.locator("#dialogue")).to_contain_text("COMPLETE", timeout=45000)
                    page.locator("#prompt").fill("那零克呢？")
                    page.locator("#ask button").click()
                    expect(page.locator("#dialogue p").last).to_contain_text(
                        "COMPLETE", timeout=45000
                    )
                    expect(page.locator("#dialogue pre").nth(1)).to_contain_text(
                        "INVALID_WEIGHT", timeout=45000
                    )
                    page.locator("#dialogue button").last.click()
                    expect(page.locator("#code")).to_contain_text("INVALID_WEIGHT")
                    page.reload()
                    expect(page.locator("#dialogue pre")).to_have_count(2, timeout=15000)
                    print("Chat follow-up, citation and reload passed", flush=True)
                    page.locator("#rebuild").click()
                    expect(page.locator("#history option:checked")).to_contain_text(
                        "第 2 代 · 当前", timeout=60000
                    )
                    page.locator("#history").select_option(index=1)
                    page.locator("#rollback").click()
                    expect(page.locator("#history option:checked")).to_contain_text(
                        "第 1 代 · 当前"
                    )
                    print("Index, search, citation and rollback passed", flush=True)
                    page.locator("#catalog").select_option(index=0)
                    page.locator("#import").click()
                    expect(page.locator("#binding")).to_contain_text("inventory", timeout=60000)
                    page.locator("#approval").check()
                    page.locator("#prompt").fill("为什么重复取消会多退库存？")
                    page.locator("#ask button").click()
                    page.get_by_role("button", name="查看修复草稿").click(timeout=45000)
                    page.get_by_role("button", name="批准计划").click(timeout=60000)
                    expect(page.locator("#output")).to_contain_text("patch_sha256", timeout=100000)
                    expect(page.locator("#output")).to_contain_text("SUCCEEDED")
                    expect(page.locator("#inspect .trail")).to_contain_text("验证通过")
                    expect(page.locator("#inspect .bill")).to_contain_text("离线回放")
                    expect(page.locator("#inspect .plus").first).to_be_visible()
                    expect(page.locator("#inspect")).to_contain_text("独立验收")
                    expect(page.locator("#output")).to_contain_text("acceptance")
                    expect(page.get_by_role("link", name="下载补丁")).to_be_visible()
                    with page.expect_download() as download:
                        page.get_by_role("link", name="下载补丁").click()
                    published = download.value.path().read_bytes()
                    assert published.startswith(b"--- a/inventory.py")
                    expect(page.locator("#output")).to_contain_text(sha256(published).hexdigest())
                    page.get_by_role("button", name="查看候选与工具记录").click()
                    expect(page.locator("#output")).to_contain_text("apply_patch")
                    for kind in ("messages", "tasks"):
                        urls = [url for url in streams if f"/{kind}/" in url]
                        assert urls, kind
                        for url in urls:
                            response = page.request.get(url)
                            assert response.ok
                            ids = [
                                int(line[3:])
                                for line in response.text().splitlines()
                                if line.startswith("id:")
                            ]
                            assert ids == list(range(1, len(ids) + 1)) and ids
                            if len(ids) > 5:
                                resumed = page.request.get(url, headers={"Last-Event-ID": "5"})
                                assert [
                                    int(line[3:])
                                    for line in resumed.text().splitlines()
                                    if line.startswith("id:")
                                ] == ids[5:]
                            assert page.request.get(url + f"?after={ids[-1]}").status == 204
                    print("Browser to Runner and back passed, SSE cursors verified", flush=True)
            page.locator("#archive").click()
            expect(page.locator("#status")).to_contain_text("已归档")
            expect(page.locator("#add")).to_be_hidden()
            expect(page.locator("#submitJob")).to_be_hidden()
            browser.close()
            print("Dashboard smoke passed")
    finally:
        server.should_exit = True
        thread.join(timeout=10)


if __name__ == "__main__":
    main()

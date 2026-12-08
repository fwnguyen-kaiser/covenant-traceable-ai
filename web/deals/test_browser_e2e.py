"""P7 real Chromium browser E2E verification across Analyst, Reviewer, and Release Admin sessions."""
from __future__ import annotations

import os
import threading
from decimal import Decimal
from pathlib import Path
from socketserver import ThreadingMixIn
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import openpyxl
import psycopg
import pytest
from django.contrib.auth.models import User
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.core.wsgi import get_wsgi_application

from covenant_ai.app.admin import AdminIdentityService
from covenant_ai.providers.db_schema import _read_env_var, assert_test_db_url
from covenant_ai.providers.postgres_repo import PostgresCaseRepository
from deals.auth_service import provision_web_user


BROWSER_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
)


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        return


class _BrowserTestServer(ThreadingMixIn, WSGIServer):
    # Chromium can open idle connections while another tab is sending a request.
    daemon_threads = True


def check_reflow(page):
    viewport = page.viewport_size
    sizes = ((320, 568), (390, 844), (768, 1024), (844, 390), (1024, 576),
             (1199, 720), (1200, 720), (1201, 720), (1280, 720), (1281, 720),
             (1366, 768), (1440, 900), (1920, 1080))
    for width, height in sizes:
        page.set_viewport_size({"width": width, "height": height})
        excess = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert excess <= 1, (page.url, width, excess)
    page.set_viewport_size(viewport)


@pytest.mark.parametrize(
    "browser_exe", [path for path in BROWSER_CANDIDATES if path.is_file()],
    ids=lambda path: path.stem if isinstance(path, Path) else "no-local-browser",
)
def test_p7_real_browser_e2e_chat_review_release_and_xlsx_download(tmp_path, browser_exe):
    playwright_mod = pytest.importorskip("playwright.sync_api")
    candidate = (
        os.getenv("COVENANT_TEST_DATABASE_URL")
        or _read_env_var("COVENANT_TEST_DATABASE_URL")
        or os.getenv("DATABASE_URL")
    )
    if not candidate:
        raise RuntimeError("Set COVENANT_TEST_DATABASE_URL or DATABASE_URL to a '*_test' database.")
    db_url = assert_test_db_url(candidate)
    os.environ["DATABASE_URL"] = db_url
    PostgresCaseRepository(db_url=db_url)
    admin_svc = AdminIdentityService(db_url)

    tag = uuid4().hex[:8]
    pw = f"E2EPw-{uuid4().hex[:12]}!"
    _, admin_id = provision_web_user(
        email=f"dave.{tag}@e2e.local",
        password=pw,
        role="admin",
        can_release_report=True,
        is_staff_admin=True,
        db_url=db_url,
    )
    _, alice_id = provision_web_user(
        email=f"alice.{tag}@e2e.local", password=pw, role="analyst", actor_id=admin_id, db_url=db_url
    )
    _, bob_id = provision_web_user(
        email=f"bob.{tag}@e2e.local", password=pw, role="analyst", actor_id=admin_id, db_url=db_url
    )
    _, carol_id = provision_web_user(
        email=f"carol.{tag}@e2e.local", password=pw, role="reviewer", actor_id=admin_id, db_url=db_url
    )

    wsgi_app = StaticFilesHandler(get_wsgi_application())
    httpd = make_server("127.0.0.1", 0, wsgi_app, server_class=_BrowserTestServer, handler_class=_QuietHandler)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    created_case_ids: list[str] = []
    try:
        with playwright_mod.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=str(browser_exe), headless=True)
            external_requests: list[str] = []

            def _watch_requests(page_obj):
                def _on_req(req):
                    if not (
                        req.url.startswith(base_url)
                        or req.url.startswith("data:")
                        or req.url.startswith("blob:")
                    ):
                        external_requests.append(req.url)
                page_obj.on("request", _on_req)

            try:
                # 1. Analyst Alice creates a case, saves v1, starts chat, and closes browser midway
                ctx_a1 = browser.new_context(accept_downloads=True)
                page_a1 = ctx_a1.new_page()
                _watch_requests(page_a1)
                page_a1.goto(f"{base_url}/login/", wait_until="networkidle")
                check_reflow(page_a1)
                page_a1.fill("#id_email", f"alice.{tag}@e2e.local")
                page_a1.fill("#id_password", pw)
                page_a1.click("button[type='submit']")
                page_a1.wait_for_url(f"{base_url}/")

                page_a1.click("#new-case")
                check_reflow(page_a1)
                page_a1.fill("#new_company_name", f"Defense Controls {tag}")
                page_a1.click("#create-case-form button[type='submit']")
                page_a1.wait_for_url("**/cases/**/")
                case_id = page_a1.locator("body").get_attribute("data-case-id")
                created_case_ids.append(case_id)

                # Assign Carol (reviewer) and Dave (release_admin)
                admin_svc.assign_case_member(
                    case_id=case_id, user_id=carol_id, role="reviewer", actor_id=admin_id
                )
                admin_svc.assign_case_member(
                    case_id=case_id, user_id=admin_id, role="release_admin", actor_id=admin_id
                )

                # Save v1 profile via browser form (debt left blank -> unknown, cash=0)
                page_a1.select_option("#prof_industry", "industrial_machinery")
                page_a1.select_option("#prof_period", "FY")
                page_a1.fill("#prof_geography", "US")
                page_a1.fill("#prof_ebitda", "4800000")
                page_a1.fill("#prof_revenue", "32000000")
                page_a1.fill("#prof_debt", "")
                page_a1.fill("#prof_cash", "0")
                page_a1.fill("#prof_desc", "Precision industrial controls")
                with page_a1.expect_navigation(wait_until="networkidle"):
                    page_a1.click("#profile-version-form button[type='submit']")
                page_a1.wait_for_selector("#btn-start-run")

                profiles = f"{base_url}/api/cases/{case_id}/profiles"
                adjustment = {
                    "category": "non_recurring_charges",
                    "amount": "200000",
                    "description": "Cleanup",
                    "source_note": "",
                    "evidence_quote": "PRIVATE_QUOTE_SECRET_DO_NOT_SHIP",
                }
                token = page_a1.locator("[name=csrfmiddlewaretoken]").first.input_value()
                rejected_inc = page_a1.request.post(profiles, headers={"X-CSRFToken": token}, data={
                    "base_version": 1, "partial": True,
                    "intake_answers": {
                        "adjustment_items": [adjustment], "preferred_equity": "50000.01",
                        "inconsistencies": ["Client injected warning"],
                    },
                })
                assert rejected_inc.status == 400
                v2 = page_a1.request.post(profiles, headers={"X-CSRFToken": token}, data={
                    "base_version": 1, "partial": True,
                    "intake_answers": {
                        "adjustment_items": [adjustment], "preferred_equity": "50000.01",
                        "customer_type": "direct_oem",
                    },
                })
                assert v2.status == 201, (v2.status, v2.text()[:200])
                page_a1.reload(wait_until="networkidle")
                assert Decimal(page_a1.input_value("#prof_ebitda")) == Decimal("4800000")
                assert page_a1.locator("#profile-version-form button[type=submit]").is_disabled()
                page_a1.fill("#prof_desc", "Updated industrial controls")
                with page_a1.expect_navigation(wait_until="networkidle"):
                    page_a1.click("#profile-version-form button[type=submit]")
                saved = page_a1.request.get(profiles + "/3").json()
                assert saved["intake_answers"]["adjustment_items"] == [adjustment]
                assert saved["intake_answers"]["preferred_equity"] == "50000.01"
                assert Decimal(saved["reported_ebitda"]) == Decimal("4800000")
                assert Decimal(saved["ebitda"]) == Decimal("5000000")
                check_reflow(page_a1)
                runs = f"{base_url}/api/cases/{case_id}/runs"
                assert page_a1.request.post(runs, headers={"X-CSRFToken": token}, data={"base_version": 2}).status == 409

                # Start run -> pauses at confirm_industry
                with page_a1.expect_navigation(wait_until="networkidle"):
                    page_a1.click("#btn-start-run")
                page_a1.wait_for_selector("#hitl-industry")
                assert page_a1.locator("body").get_attribute("data-version") == "3"
                active_run_url = page_a1.url
                ctx_a1.close()

                # Re-open in fresh browser context (mid-flow resume) -> still sees confirm_industry!
                ctx_a2 = browser.new_context(accept_downloads=True)
                page_a2 = ctx_a2.new_page()
                _watch_requests(page_a2)
                page_a2.goto(f"{base_url}/login/", wait_until="networkidle")
                page_a2.fill("#id_email", f"alice.{tag}@e2e.local")
                page_a2.fill("#id_password", pw)
                page_a2.click("button[type='submit']")
                page_a2.wait_for_url(f"{base_url}/")
                page_a2.goto(active_run_url, wait_until="networkidle")
                page_a2.wait_for_selector("#hitl-industry")

                # Confirm industry -> peer_review
                assert "Normalized EBITDA" in page_a2.locator("#chat-prompt-box").inner_text()
                page_a2.click("#chat-prompt-box button[type='submit']")
                page_a2.wait_for_selector("#hitl-peers")
                page_a2.locator(".candidates input").first.focus()
                check_reflow(page_a2)
                assert page_a2.locator(".candidates input").first.evaluate("e => e === document.activeElement")
                page_a2.get_by_text("View adjustments").click()
                assert "200,000" in page_a2.locator("#chat-prompt-box").inner_text()
                peers = page_a2.locator("#hitl-peers")
                original = peers.input_value()
                peers.fill("SAMPLE, SAMPLE")
                assert page_a2.locator("#chat-prompt-box button[type=submit]").is_disabled()
                page_a2.locator("[data-outside-ticker=SAMPLE]").fill("Related products")
                peers.fill(original + ", SAMPLE")
                assert page_a2.locator("[data-outside-ticker=SAMPLE]").input_value() == "Related products"
                peers.fill(original)

                # Approve peers -> finishes draft & reveals Submit Draft button
                page_a2.click("#chat-prompt-box button[type='submit']")
                page_a2.wait_for_selector("#report-card", state="visible")
                assert "DRAFT" in page_a2.locator("#report-meta").inner_text().upper()
                check_reflow(page_a2)
                run_id = page_a2.input_value("#run-selector")
                packet = page_a2.request.get(f"{base_url}/api/runs/{run_id}/report").json()
                assert packet["valuation"]["target_equity_bridge"]["preferred_equity"] == "50000.01"
                assert packet["audit_verdict"] == "warn"
                stale = page_a2.request.post(
                    f"{base_url}/api/runs/{run_id}/submit",
                    headers={"X-CSRFToken": page_a2.input_value("[name=csrfmiddlewaretoken]")},
                    data={"digest": "stale"},
                )
                assert stale.status == 409
                assert page_a2.request.get(f"{base_url}/api/runs/{run_id}/client-report").status in (403, 409)
                assert page_a2.locator("#btn-download-client-report").count() == 0
                assert page_a2.inner_text("#export-title") == "Internal exports only"
                fields = page_a2.locator("[data-disclosure]")
                assert fields.count() >= 1
                for field in fields.all():
                    field.fill("The stated customer channel is uncertain. Confirm peer fit before relying on the range.")
                page_a2.click("#report-actions button")
                page_a2.wait_for_function(
                    "() => document.querySelector('#report-meta').textContent.includes('SUBMITTED')"
                )

                # 2. Analyst Bob isolated from Alice's case in real browser
                ctx_b = browser.new_context()
                page_b = ctx_b.new_page()
                _watch_requests(page_b)
                page_b.goto(f"{base_url}/login/", wait_until="networkidle")
                page_b.fill("#id_email", f"bob.{tag}@e2e.local")
                page_b.fill("#id_password", pw)
                page_b.click("button[type='submit']")
                page_b.wait_for_url(f"{base_url}/")
                assert f"Defense Controls {tag}" not in page_b.content()
                resp_bob = page_b.goto(f"{base_url}/cases/{case_id}/")
                assert resp_bob is not None and resp_bob.status == 404
                ctx_b.close()

                # 3. Decisions belong to the frozen report opened from the assigned queue.
                ctx_c = browser.new_context()
                page_c = ctx_c.new_page()
                _watch_requests(page_c)
                page_c.goto(f"{base_url}/login/", wait_until="networkidle")
                page_c.fill("#id_email", f"carol.{tag}@e2e.local")
                page_c.fill("#id_password", pw)
                page_c.click("button[type='submit']")
                page_c.wait_for_url(f"{base_url}/")
                page_c.goto(f"{base_url}/reviews/", wait_until="networkidle")
                check_reflow(page_c)
                page_c.get_by_role("link", name="Open report", exact=False).first.click()
                page_c.wait_for_selector("#report-card")
                def mismatched_preview(route):
                    response = route.fetch()
                    data = response.json()
                    data["content_md"] += " altered in transit"
                    route.fulfill(response=response, json=data)

                page_c.route("**/client-preview", mismatched_preview)
                page_c.reload(wait_until="networkidle")
                retry = page_c.get_by_role("button", name="Reload preview")
                retry.wait_for()
                check_reflow(page_c)
                assert page_c.get_by_role("button", name="Mark reviewed").is_disabled()
                page_c.unroute("**/client-preview", mismatched_preview)
                retry.click()
                page_c.wait_for_function(
                    "() => [...document.querySelectorAll('button')].some("
                    "b => b.textContent === 'Mark reviewed' && !b.disabled)"
                )
                assert page_c.locator("#client-deliverable-box").is_visible()
                assert page_c.locator("#btn-download-client-report").count() == 0
                assert page_c.locator("#profile-version-form, #btn-start-run, #btn-archive-case").count() == 0
                with page_c.expect_navigation(wait_until="networkidle"):
                    page_c.get_by_role("button", name="Mark reviewed").click()
                assert "reviewed" in page_c.content().lower()
                ctx_c.close()

                # 4. Admin Dave releases & downloads Excel, tracing values back to Sources
                ctx_d = browser.new_context(accept_downloads=True)
                page_d = ctx_d.new_page()
                _watch_requests(page_d)
                page_d.goto(f"{base_url}/login/", wait_until="networkidle")
                page_d.fill("#id_email", f"dave.{tag}@e2e.local")
                page_d.fill("#id_password", pw)
                page_d.click("button[type='submit']")
                page_d.wait_for_url(f"{base_url}/")
                page_d.goto(f"{base_url}/admin-console/", wait_until="networkidle")
                for section in ("users", "assignments", "audit"):
                    page_d.click(f"[aria-controls='{section}']")
                    assert page_d.locator(f"#{section}").is_visible()
                    check_reflow(page_d)
                page_d.goto(f"{base_url}/reviews/", wait_until="networkidle")
                page_d.get_by_role("link", name="Open report", exact=False).first.click()
                page_d.wait_for_selector("#report-card")
                assert page_d.locator("#client-deliverable-box").is_visible()
                assert page_d.locator("#btn-download-client-report").count() == 0
                check_reflow(page_d)
                # A WARN packet requires an explicit acknowledgement on this version.
                ack_boxes = page_d.locator("input[type='checkbox'][id^='ack-warn-']")
                assert "direct_oem" in page_d.inner_text("#report-notices")
                assert page_d.get_by_role("button", name="Review release").is_disabled()
                ack_boxes.press("Space")
                page_d.get_by_role("button", name="Review release").click()
                assert page_d.locator("dialog").is_visible()
                page_d.keyboard.press("Escape")
                assert page_d.locator("dialog").is_hidden()
                page_d.keyboard.press("Enter")
                with page_d.expect_navigation(wait_until="networkidle"):
                    page_d.get_by_role("button", name="Confirm release").click()

                assert page_d.inner_text("#export-title") == "Internal exports only"
                assert page_d.locator("#btn-download-client-report").is_visible()
                check_reflow(page_d)

                with page_d.expect_download() as client_dl_info:
                    page_d.locator("#btn-download-client-report").click()
                client_dl_path = tmp_path / "client_report.md"
                client_dl_info.value.save_as(str(client_dl_path))
                client_md = client_dl_path.read_text(encoding="utf-8")
                assert "$4,800,000.00" in client_md
                assert "$5,000,000.00" in client_md
                assert "$50,000.01" in client_md
                assert "Missing / Not Provided" in client_md
                assert "$0.00" in client_md
                assert "Enterprise Value Only" in client_md
                assert "Arithmetic Range Midpoint" in client_md
                assert "PRIVATE_QUOTE_SECRET_DO_NOT_SHIP" not in client_md
                assert f"carol.{tag}@e2e.local" not in client_md
                assert f"dave.{tag}@e2e.local" not in client_md
                assert case_id not in client_md
                assert run_id not in client_md

                with page_d.expect_download() as dl_info:
                    page_d.locator("a:has-text('Download XLSX')").first.click()
                dl_path = tmp_path / "downloaded_report.xlsx"
                dl_info.value.save_as(str(dl_path))
                wb = openpyxl.load_workbook(str(dl_path), data_only=False)
                assert wb.sheetnames == ["Results", "Comparable Companies", "Sources"]
                ws_res = wb["Results"]
                res_map = {ws_res.cell(r, 1).value: ws_res.cell(r, 2) for r in range(2, ws_res.max_row + 1)}
                assert res_map["Target Total Debt"].value is None
                assert Decimal(str(res_map["Target Cash"].value)) == Decimal(0)
                assert Decimal(str(res_map["Median-Based EV"].value)) > 0
                assert Decimal(str(res_map["EV Arithmetic Midpoint ((Low+High)/2)"].value)) > 0
                assert wb["Sources"].max_row >= 50
                page_a2.click("[aria-controls=profile]")
                page_a2.click("#btn-start-run")
                page_a2.wait_for_selector("#hitl-industry")
                next_run = page_a2.input_value("#run-selector")
                assert next_run != run_id
                page_a2.select_option("#run-selector", run_id)
                page_a2.wait_for_selector("#report-card")
                page_a2.reload(wait_until="networkidle")
                assert run_id in page_a2.url
                assert "RELEASED" in page_a2.inner_text("#report-meta")
                page_a2.go_back(wait_until="networkidle")
                page_a2.wait_for_selector("#hitl-industry")
                assert next_run in page_a2.url and page_a2.locator("#report-card").is_hidden()
                # An old report can arrive after the analyst has switched to a pending run.
                late_report = []
                report_url = f"{base_url}/api/runs/{run_id}/report"
                page_a2.route(report_url, lambda route: late_report.append(route), times=1)
                with page_a2.expect_request(report_url):
                    page_a2.select_option("#run-selector", run_id)
                page_a2.select_option("#run-selector", next_run)
                page_a2.wait_for_selector("#hitl-industry")
                late_report[0].fulfill(json=packet)
                assert page_a2.locator("body").get_attribute("data-run-id") == next_run
                assert page_a2.locator("#report-card").is_hidden()
                page_a2.select_option("#hitl-industry", "application_software")
                with page_a2.expect_navigation(wait_until="networkidle"):
                    page_a2.click("#chat-prompt-box button[type=submit]")
                assert page_a2.locator("body").get_attribute("data-version") == "4"
                corrected = page_a2.request.get(profiles + "/4").json()
                assert corrected["industry"] == "application_software"
                assert Decimal(corrected["reported_ebitda"]) == Decimal("4800000")
                assert page_a2.request.get(f"{base_url}/cases/{case_id}/?run_id={uuid4()}").status == 404
                assert external_requests == [], f"Unexpected external browser requests: {external_requests}"
                ctx_d.close()
                ctx_a2.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        with psycopg.connect(db_url) as conn:
            for cid in created_case_ids:
                tids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT thread_id FROM analysis_runs WHERE case_id=%s AND thread_id IS NOT NULL;",
                        (cid,),
                    ).fetchall()
                ]
                for tid in tids:
                    conn.execute("DELETE FROM checkpoint_writes WHERE thread_id=%s;", (tid,))
                    conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id=%s;", (tid,))
                    conn.execute("DELETE FROM checkpoints WHERE thread_id=%s;", (tid,))
                conn.execute("DELETE FROM cases WHERE id=%s;", (cid,))
            for uid in (alice_id, bob_id, carol_id, admin_id):
                conn.execute("DELETE FROM audit_logs WHERE actor_id=%s OR entity_id=%s;", (str(uid), str(uid)))
                conn.execute("DELETE FROM users WHERE id=%s;", (str(uid),))
            conn.commit()
        User.objects.filter(username__endswith=f".{tag}@e2e.local").delete()

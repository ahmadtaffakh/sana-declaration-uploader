import sys
import json
import unittest
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

from sana_declaration_uploader import api_test_flow
from sana_declaration_uploader.attachment_api import AttachmentApiError, AttachmentType
from sana_declaration_uploader.live_browser import LoginCredentials
from sana_declaration_uploader.models import Attachment, DeclarationDraft
from sana_declaration_uploader.petition_api import SetPetitionDataResult


class DirectSetPetitionDataFlowTests(unittest.TestCase):
    def test_queued_open_petitions_uses_the_authenticated_playwright_page(self):
        page = Mock()
        page.locator.return_value.is_visible.return_value = True
        context = Mock()
        context.new_page.return_value = page
        browser = Mock()
        browser.new_context.return_value = context
        playwright = Mock()
        playwright.chromium.launch.return_value = browser
        close_event = Event()
        requests = Mock()
        credentials = LoginCredentials("n", "p", "l", "o")
        queued = iter(({"kind": "open_petitions", "credentials": credentials}, None))

        def next_request(*, timeout):
            request = next(queued)
            if request is None:
                close_event.set()
            return request

        requests.get.side_effect = next_request

        sync_context = Mock()
        sync_context.__enter__ = Mock(return_value=playwright)
        sync_context.__exit__ = Mock(return_value=False)
        with (
            patch.object(api_test_flow, "sync_playwright", create=True),
            patch.dict(
                sys.modules,
                {
                    "playwright": ModuleType("playwright"),
                    "playwright.sync_api": SimpleNamespace(
                        sync_playwright=Mock(return_value=sync_context)
                    ),
                },
            ),
            patch.object(api_test_flow, "login_self_service"),
        ):
            api_test_flow.run_live_setpetitiondata_batch(
                (), credentials, lambda: True, {}, Path("request.txt"),
                lookup_dir=Path("lookups"),
                pending_requests=requests,
                close_browser_event=close_event,
                open_petitions=True,
            )

        self.assertEqual(
            page.goto.call_args_list,
            [
                call(
                    api_test_flow.SANA_PETITIONS_URL,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                ),
                call(
                    api_test_flow.SANA_PETITIONS_URL,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                ),
            ],
        )

    def test_today_refresh_uses_portal_today_for_both_boundaries(self):
        callback = Mock()
        with patch.object(
            api_test_flow,
            "_portal_json_request",
            side_effect=[
                {"TodayDate": "1405/09/05"},
                {"ObjectList": [], "TotalRecords": 0, "PageNo": 0},
            ],
        ) as request:
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, callback, months="today"
            )

        report = json.loads(request.call_args_list[1].kwargs["payload"]["reportData"])
        self.assertEqual(report["saveFromDate"], "1405/09/05")
        self.assertEqual(report["saveToDate"], "1405/09/05")
        self.assertEqual(callback.call_args.args[0]["period"], "today")

    def test_yesterday_refresh_uses_only_previous_portal_day(self):
        with patch.object(
            api_test_flow,
            "_portal_json_request",
            side_effect=[
                {"TodayDate": "1405/07/01"},
                {"ObjectList": [], "TotalRecords": 0, "PageNo": 0},
            ],
        ) as request:
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, Mock(), months="yesterday"
            )

        report = json.loads(request.call_args_list[1].kwargs["payload"]["reportData"])
        self.assertEqual(report["saveFromDate"], "1405/06/31")
        self.assertEqual(report["saveToDate"], "1405/06/31")

    def test_weekly_refresh_uses_server_date_and_jalali_week_offset(self):
        callback = Mock()
        with patch.object(
            api_test_flow,
            "_portal_json_request",
            side_effect=[
                {"TodayDate": "1405/07/30"},
                {"ObjectList": [], "TotalRecords": 0, "PageNo": 0},
            ],
        ) as request:
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, callback, months="week_3"
            )

        report = json.loads(request.call_args_list[1].kwargs["payload"]["reportData"])
        self.assertEqual(report["saveFromDate"], "1405/07/09")
        self.assertEqual(report["saveToDate"], "1405/07/30")
        self.assertEqual(callback.call_args.args[0]["period"], "week_3")

    def test_weekly_refresh_date_offset_crosses_jalali_month_boundary(self):
        self.assertEqual(
            api_test_flow._portal_date_days_before("1405/07/05", 7),
            "1405/06/29",
        )

    def test_read_failure_keeps_session_available_without_retry(self):
        progress = Mock()
        action = Mock(side_effect=api_test_flow.LiveBrowserError("read_failed"))

        completed = api_test_flow._run_session_read(
            progress, "بررسی خواندنی", action
        )

        self.assertFalse(completed)
        action.assert_called_once_with()
        self.assertIn("نشست مرورگر باز می‌ماند", progress.call_args.args[0])
        self.assertIn("تکرار نمی‌شود", progress.call_args.args[0])

    def test_unexpected_read_failure_still_closes_fail_closed(self):
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            api_test_flow._run_session_read(
                None,
                "بررسی خواندنی",
                Mock(side_effect=RuntimeError("unexpected")),
            )

    def test_completes_observed_post_attachment_actions_once_in_order(self):
        tracking_code = "1" * 16
        petition_id = "P" * 32
        signature_document = {
            "JSSPetitionId": petition_id,
            "Id": "document-id",
            "TheJSSPetitionDocumentFileList": [{"Id": "file-id"}],
        }
        page = Mock()
        page.evaluate.side_effect = [
            {
                "status": 200,
                "text": json.dumps({
                    "No": tracking_code,
                    "State": 2,
                    "Id": petition_id,
                }),
            },
            {"status": 200, "text": json.dumps(signature_document)},
        ]

        api_test_flow._complete_after_attachments(
            page,
            SetPetitionDataResult(tracking_code, "12", petition_id),
            LoginCredentials("1" * 10, "password", "2" * 11, "otp"),
            1,
            1,
            None,
        )

        self.assertEqual(page.evaluate.call_count, 2)
        requests = [item.args[1] for item in page.evaluate.call_args_list]
        self.assertEqual(
            [item["url"] for item in requests],
            [
                api_test_flow.READY_FOR_PAYMENT_URL,
                api_test_flow.GET_PERSON_SIGNATURE_URL,
            ],
        )
        self.assertTrue(requests[0]["payload"]["forceReadyPayment"])
        self.assertIsNone(requests[0]["payload"]["masterJudgeUnitId"])
        self.assertEqual(requests[0]["payload"]["specialPermissionTypeCode"], "")
        self.assertEqual(requests[1]["payload"]["nationalityCode"], "1" * 10)

    def test_post_attachment_http_failure_is_not_retried(self):
        page = Mock()
        page.evaluate.return_value = {"status": 500, "text": ""}

        with self.assertRaisesRegex(
            api_test_flow.LiveBrowserError,
            "ready_for_payment_http_failed:http_status=500",
        ):
            api_test_flow._complete_after_attachments(
                page,
                SetPetitionDataResult("1" * 16, "12", "P" * 32),
                LoginCredentials("1" * 10, "password", "2" * 11, "otp"),
                1,
                1,
                None,
            )

        page.evaluate.assert_called_once()

    def test_recent_registration_refresh_reads_all_pages_and_matches_local_codes(self):
        callback = Mock()
        matched_code = "1" * 16
        unknown_codes = ("2" * 16, "3" * 16)
        with (
            patch.object(
                api_test_flow, "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "ThreeMonthLaterDate": "1405/04/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [
                            {"No": matched_code, "CreateDateTime": "1405/05/01"},
                            {"No": unknown_codes[0], "CreateDateTime": "1405/05/02"},
                        ],
                        "TotalRecords": 3,
                        "PageNo": 0,
                    },
                    {
                        "ObjectList": [{
                            "No": unknown_codes[1],
                            "CreateDateTime": "1405/05/03",
                        }],
                        "TotalRecords": 3,
                        "PageNo": 1,
                    },
                ],
            ) as request,
            patch.object(
                api_test_flow, "_get_petition_by_tracking_code",
                side_effect=lambda _page, code: {
                    "No": code,
                    "theJSSPetitionPerson": [{
                        "RoleType": 2,
                        "Name": f"name-{code[0]}",
                        "Family": f"family-{code[0]}",
                    }],
                },
            ) as details,
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (matched_code,), Mock(), None, callback, months=3
            )

        self.assertEqual(request.call_count, 3)
        self.assertEqual(
            request.call_args_list[0].args[1],
            api_test_flow.GET_PORTAL_DATETIME_URL,
        )
        first_page = request.call_args_list[1]
        second_page = request.call_args_list[2]
        self.assertEqual(first_page.args[1], api_test_flow.GET_PETITION_LIST_URL)
        self.assertEqual(first_page.kwargs["payload"]["fromPage"], 0)
        self.assertEqual(second_page.kwargs["payload"]["fromPage"], 1)
        report = json.loads(first_page.kwargs["payload"]["reportData"])
        self.assertEqual(report["saveFromDate"], "1405/04/30")
        self.assertEqual(report["saveToDate"], "1405/07/30")
        self.assertEqual(report["petitionTypeCodes"], "110")
        self.assertEqual(report["petitionTypes"], "3")
        self.assertEqual(
            details.call_args_list,
            [call(ANY, code) for code in (matched_code, *unknown_codes)],
        )
        summary = callback.call_args.args[0]
        self.assertEqual(summary["months"], 3)
        self.assertEqual(summary["received"], 3)
        self.assertEqual(summary["checked"], 3)
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(summary["unmatched"], 2)
        self.assertEqual(summary["petitions"][matched_code]["No"], matched_code)
        self.assertEqual(
            set(summary["registrations"]),
            {matched_code, *unknown_codes},
        )
        self.assertEqual(
            summary["registrations"][unknown_codes[0]][
                "theJSSPetitionPerson"
            ][0]["Name"],
            "name-2",
        )
        self.assertEqual(
            summary["registrations"][unknown_codes[0]]["CreateDateTime"],
            "1405/05/02",
        )

    def test_recent_registration_refresh_rejects_mismatched_unknown_detail(self):
        listed_code = "2" * 16
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [{
                            "No": listed_code,
                            "CreateDateTime": "1405/07/01",
                        }],
                        "TotalRecords": 1,
                        "PageNo": 0,
                    },
                ],
            ),
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                return_value={"No": "3" * 16},
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "tracked_petition_number_mismatch",
            ),
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, Mock(), months=1
            )

    def test_recent_refresh_keeps_summary_and_continues_after_one_detail_500(self):
        successful_code = "1" * 16
        failed_code = "2" * 16
        callback = Mock()
        progress = Mock()
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [
                            {"No": successful_code, "CreateDateTime": "1405/07/01"},
                            {"No": failed_code, "CreateDateTime": "1405/07/02"},
                        ],
                        "TotalRecords": 2,
                        "PageNo": 0,
                    },
                ],
            ),
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                side_effect=[
                    {"No": successful_code, "theJSSPetitionPerson": []},
                    api_test_flow.LiveBrowserError(
                        "tracked_petition_lookup_http_error:http_status=500"
                    ),
                ],
            ) as details,
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (successful_code, failed_code), Mock(), progress,
                callback, months=1,
            )

        self.assertEqual(details.call_count, 2)
        summary = callback.call_args.args[0]
        self.assertEqual(summary["detail_failed"], 1)
        self.assertEqual(set(summary["petitions"]), {successful_code})
        self.assertEqual(
            summary["registrations"][failed_code],
            {"No": failed_code, "CreateDateTime": "1405/07/02"},
        )
        self.assertTrue(any(
            "درخواست تکرار نمی‌شود" in call.args[0]
            for call in progress.call_args_list
        ))

    def test_recent_registration_refresh_stops_on_missing_portal_date(self):
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                return_value={
                    "TodayDate": "1405/07/30",
                },
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "recent_registrations_response_invalid",
            ),
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, Mock(), months=1
            )

    def test_recent_refresh_coalesces_same_code_rows_on_one_page(self):
        code = "1" * 16
        callback = Mock()
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [
                            {"No": code, "CreateDateTime": "1405/07/01"},
                            {"No": code, "CreateDateTime": "1405/07/01"},
                        ],
                        "TotalRecords": 2,
                        "PageNo": 0,
                    },
                ],
            ),
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                return_value={"No": code},
            ) as details,
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (code,), Mock(), None, callback, months=1
            )

        details.assert_called_once_with(ANY, code)
        summary = callback.call_args.args[0]
        self.assertEqual(summary["received"], 1)
        self.assertEqual(summary["checked"], 2)
        self.assertEqual(set(summary["registrations"]), {code})

    def test_recent_refresh_rejects_inconsistent_same_code_rows(self):
        code = "1" * 16
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [
                            {"No": code, "CreateDateTime": "1405/07/01"},
                            {"No": code, "CreateDateTime": "1405/07/02"},
                        ],
                        "TotalRecords": 2,
                        "PageNo": 0,
                    },
                ],
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "recent_registrations_duplicate_inconsistent",
            ),
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, Mock(), months=1
            )

    def test_recent_refresh_allows_same_declaration_across_page_boundary(self):
        first_code = "1" * 16
        shared_code = "2" * 16
        last_code = "3" * 16
        callback = Mock()
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [
                            {"No": first_code, "CreateDateTime": "1405/07/01"},
                            {"No": shared_code, "CreateDateTime": "1405/07/02"},
                        ],
                        "TotalRecords": 4,
                        "PageNo": 0,
                    },
                    {
                        "ObjectList": [
                            {"No": shared_code, "CreateDateTime": "1405/07/02"},
                            {"No": last_code, "CreateDateTime": "1405/07/03"},
                        ],
                        "TotalRecords": 4,
                        "PageNo": 1,
                    },
                ],
            ),
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                side_effect=lambda _page, code: {"No": code},
            ) as details,
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, callback, months=1
            )

        self.assertEqual(details.call_count, 3)
        summary = callback.call_args.args[0]
        self.assertEqual(summary["received"], 3)
        self.assertEqual(summary["checked"], 4)
        self.assertEqual(
            set(summary["registrations"]),
            {first_code, shared_code, last_code},
        )

    def test_recent_registration_refresh_stops_on_repeated_page_row(self):
        code = "1" * 16
        with (
            patch.object(
                api_test_flow,
                "_portal_json_request",
                side_effect=[
                    {
                        "OneMonthLaterDate": "1405/06/30",
                        "TodayDate": "1405/07/30",
                    },
                    {
                        "ObjectList": [{
                            "No": code, "CreateDateTime": "1405/07/01",
                        }],
                        "TotalRecords": 2,
                        "PageNo": 0,
                    },
                    {
                        "ObjectList": [{
                            "No": code, "CreateDateTime": "1405/07/01",
                        }],
                        "TotalRecords": 2,
                        "PageNo": 1,
                    },
                ],
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "recent_registrations_page_repeated",
            ),
        ):
            api_test_flow._refresh_recent_registrations(
                Mock(), (), Mock(), None, Mock(), months=1
            )

    def test_review_petition_returns_only_exact_tracking_code_response(self):
        callback = Mock()
        progress = []
        petition = {
            "No": "T-1",
            "Description": "شرح",
            "JSSPetitionDocumentCount": 0,
        }
        with (
            patch.object(
                api_test_flow, "_get_petition_by_tracking_code",
                return_value=petition,
            ),
            patch.object(
                api_test_flow, "_get_uploaded_attachment_count", return_value=3
            ) as attachment_count,
        ):
            api_test_flow._review_petitions(
                Mock(), ("T-1",), Mock(), progress.append, callback
            )

        attachment_count.assert_called_once()
        reviewed = callback.call_args.args[1]
        self.assertEqual(reviewed["JSSPetitionDocumentCount"], 3)
        self.assertEqual(petition["JSSPetitionDocumentCount"], 0)
        self.assertTrue(any(
            "شروع مرحله: دریافت تعداد ضمائم اظهارنامه" in event
            for event in progress
        ))

    def test_review_petition_reports_row_failure_event_before_reraising(self):
        code = "2" * 16
        progress = Mock()
        with (
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                side_effect=api_test_flow.LiveBrowserError(
                    "tracked_petition_lookup_http_error:http_status=500"
                ),
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "tracked_petition_lookup_http_error:http_status=500",
            ),
        ):
            api_test_flow._review_petitions(
                Mock(), (code,), Mock(), progress, None,
                failure_event="__petition_review_failed__",
            )

        self.assertIn(
            f"__petition_review_failed__:{code}:"
            "tracked_petition_lookup_http_error:http_status=500",
            [item.args[0] for item in progress.call_args_list],
        )

    def test_tracking_lookup_http_error_includes_status_without_response_body(self):
        page = Mock()
        page.evaluate.return_value = {
            "status": 429,
            "text": "sensitive response body",
        }

        with self.assertRaisesRegex(
            api_test_flow.LiveBrowserError,
            r"^tracked_petition_lookup_http_error:http_status=429$",
        ) as error:
            api_test_flow._get_petition_by_tracking_code(page, "1" * 16)

        self.assertNotIn("sensitive", str(error.exception))

    def test_review_petition_rejects_mismatched_tracking_code(self):
        with (
            patch.object(
                api_test_flow, "_get_petition_by_tracking_code",
                return_value={"No": "OTHER"},
            ),
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError,
                "tracked_petition_number_mismatch",
            ),
        ):
            api_test_flow._review_petitions(
                Mock(), ("T-1",), Mock(), None, Mock()
            )

    def test_reconciles_each_legacy_code_to_one_recipient(self):
        source = Path("shared.docx")
        drafts = tuple(
            DeclarationDraft(
                Path("."),
                {
                    "recipient_national_id": national_id,
                    "recipient_first_name": first_name,
                    "recipient_last_name": last_name,
                },
                source_path=source,
                source_recipient_ordinal=index,
            )
            for index, (national_id, first_name, last_name) in enumerate((
                ("001", "اول", "نمونه"),
                ("002", "دوم", "نمونه"),
                ("003", "سوم", "نمونه"),
            ), start=1)
        )
        petitions = {
            "T-FIRST": {
                "No": "T-FIRST",
                "JSSPetitionDocumentCount": 1,
                "theJSSPetitionPerson": [{
                    "RoleType": 2, "NationalityCode": "۰۰۱",
                    "Name": "اول", "Family": "نمونه",
                }],
            },
            "T-SECOND": {
                "No": "T-SECOND",
                "JSSPetitionDocumentCount": 2,
                "theJSSPetitionPerson": [{
                    "RoleType": 2, "NationalityCode": "002",
                    "Name": "دوم", "Family": "نمونه",
                }],
            },
        }

        with (
            patch.object(
                api_test_flow, "read_legacy_tracking_codes",
                return_value=("T-FIRST", "T-SECOND"),
            ),
            patch.object(
                api_test_flow, "_get_petition_by_tracking_code",
                side_effect=lambda _page, code: petitions[code],
            ),
            patch.object(
                api_test_flow, "migrate_legacy_registration"
            ) as migrate,
            patch.object(api_test_flow, "save_attachment_count") as save_count,
        ):
            matched, safe = api_test_flow._reconcile_legacy_registrations(
                Mock(), drafts, Mock(), None
            )

        self.assertEqual(
            matched,
            ((drafts[0], "T-FIRST"), (drafts[1], "T-SECOND")),
        )
        self.assertEqual(safe, (drafts[2],))
        self.assertEqual(migrate.call_count, 2)
        self.assertEqual(
            save_count.call_args_list,
            [
                call(drafts[0], "T-FIRST", 1),
                call(drafts[1], "T-SECOND", 2),
            ],
        )

    def test_blocks_unmatched_legacy_group_from_registration(self):
        drafts = (
            DeclarationDraft(
                Path("."),
                {"recipient_national_id": "001"},
                source_path=Path("shared.docx"),
                source_recipient_ordinal=1,
            ),
            DeclarationDraft(
                Path("."),
                {"recipient_national_id": "002"},
                source_path=Path("shared.docx"),
                source_recipient_ordinal=2,
            ),
        )
        petition = {
            "No": "T-UNKNOWN",
            "theJSSPetitionPerson": [{
                "RoleType": 2, "NationalityCode": "999",
            }],
        }

        with (
            patch.object(
                api_test_flow, "read_legacy_tracking_codes",
                return_value=("T-UNKNOWN",),
            ),
            patch.object(
                api_test_flow, "_get_petition_by_tracking_code",
                return_value=petition,
            ),
            patch.object(
                api_test_flow, "migrate_legacy_registration"
            ) as migrate,
        ):
            matched, safe = api_test_flow._reconcile_legacy_registrations(
                Mock(), drafts, Mock(), None
            )

        self.assertEqual(matched, ())
        self.assertEqual(safe, ())
        migrate.assert_not_called()

    def test_legacy_match_falls_back_to_name_only_when_draft_has_no_id(self):
        unnamed_id = DeclarationDraft(
            Path("."),
            {
                "recipient_national_id": "",
                "recipient_first_name": "علي",
                "recipient_last_name": "نمونه",
            },
        )
        conflicting_id = DeclarationDraft(
            Path("."),
            {
                "recipient_national_id": "111",
                "recipient_first_name": "علی",
                "recipient_last_name": "نمونه",
            },
        )
        petition = {
            "theJSSPetitionPerson": [{
                "RoleType": 2,
                "NationalityCode": "222",
                "Name": "علی",
                "Family": "نمونه",
            }],
        }

        actual = api_test_flow._match_legacy_draft(
            petition, (conflicting_id, unnamed_id)
        )

        self.assertIs(actual, unnamed_id)

    def test_stores_final_attachment_count_from_verified_petition(self):
        page = Mock()
        page.evaluate.side_effect = [
            {
                "status": 200,
                "text": json.dumps({"No": "T-0001"}),
            },
            {
                "status": 200,
                "text": json.dumps({
                    "TotalRecords": 2,
                    "ObjectList": [{
                        "theJSSPetitionDocument": [
                            {
                                "OtherDataDefinition": json.dumps({
                                    "TheInputFileList": [{}],
                                }),
                                "OtherData": json.dumps([
                                    {"Type": "FileUpload"},
                                    {"Type": "Count", "Value": "1"},
                                ]),
                            },
                            {
                                "OtherDataDefinition": json.dumps({
                                    "TheInputFileList": [{}, {}, {}],
                                }),
                                "OtherData": "[]",
                            },
                        ],
                    }],
                }),
            },
        ]
        draft = DeclarationDraft(
            Path("."), {}, source_path=Path("sample.docx")
        )
        progress = []
        statuses = []

        with patch.object(api_test_flow, "save_attachment_count") as save_count:
            count = api_test_flow._store_final_attachment_count(
                page, draft, "T-0001", 1, 1, progress.append,
                statuses.append,
            )

        self.assertEqual(count, 4)
        save_count.assert_called_once_with(draft, "T-0001", 4)
        self.assertTrue(any(
            "تعداد ضمیمه‌های ثبت‌شده در ثنا: 4" in item
            for item in progress
        ))
        self.assertEqual(statuses[0]["stage"], "attachment_count")
        self.assertEqual(statuses[0]["state"], "running")
        self.assertEqual(statuses[-1]["attachment_count"], 4)
        self.assertTrue(statuses[-1]["attachment_count_checked_at"])
        self.assertIn(
            api_test_flow.GET_PETITION_DOCUMENTS_URL,
            str(page.evaluate.call_args_list[1]),
        )
        count_script, count_arguments = page.evaluate.call_args_list[1].args
        self.assertIn("stateDocument: '1'", count_script)
        self.assertIn("AbortController", count_script)
        self.assertEqual(
            count_arguments["timeoutMs"], api_test_flow.PORTAL_READ_TIMEOUT_MS
        )

    def test_rejects_invalid_final_attachment_count(self):
        page = Mock()
        page.evaluate.side_effect = [
            {
                "status": 200,
                "text": json.dumps({"No": "T-0001"}),
            },
            {
                "status": 200,
                "text": json.dumps({
                    "ObjectList": [{
                        "theJSSPetitionDocument": [{
                            "OtherDataDefinition": "not-json",
                            "OtherData": "[]",
                        }],
                    }],
                }),
            },
        ]

        statuses = []
        with self.assertRaisesRegex(
            api_test_flow.LiveBrowserError, "attachment_count_response_invalid"
        ):
            api_test_flow._store_final_attachment_count(
                page,
                DeclarationDraft(Path("."), {}),
                "T-0001",
                1,
                1,
                None,
                statuses.append,
            )

        self.assertEqual(statuses[-1]["stage"], "attachment_count")
        self.assertEqual(statuses[-1]["state"], "failed")
        self.assertEqual(statuses[-1]["tracking_code"], "T-0001")

    def test_uploaded_attachment_count_can_be_zero(self):
        page = Mock()
        page.evaluate.return_value = {
            "status": 200,
            "text": json.dumps({
                "ObjectList": [{"theJSSPetitionDocument": []}],
            }),
        }

        count = api_test_flow._get_uploaded_attachment_count(page, "T-0001")

        self.assertEqual(count, 0)

    def test_rejects_count_below_uploaded_files(self):
        draft = DeclarationDraft(
            Path("."), {},
            attachments=(Attachment(Path("one.pdf"), "پیوست", "سایر ضمائم"),),
        )

        with (
            patch.object(
                api_test_flow,
                "_get_petition_by_tracking_code",
                return_value={"No": "T-0001"},
            ),
            patch.object(api_test_flow, "_get_uploaded_attachment_count", return_value=0),
            patch.object(api_test_flow, "save_attachment_count") as save_count,
            self.assertRaisesRegex(
                api_test_flow.LiveBrowserError, "attachment_count_inconsistent"
            ),
        ):
            api_test_flow._store_final_attachment_count(
                Mock(), draft, "T-0001", 1, 1, None
            )

        save_count.assert_not_called()

    def test_refresh_counts_continues_after_one_read_failure(self):
        drafts = (
            DeclarationDraft(Path("."), {}, source_path=Path("one.docx")),
            DeclarationDraft(Path("."), {}, source_path=Path("two.docx")),
        )
        ensure_authenticated = Mock()
        statuses = []
        progress = []

        with patch.object(
            api_test_flow,
            "_store_final_attachment_count",
            side_effect=[
                api_test_flow.LiveBrowserError("attachment_count_response_invalid"),
                2,
            ],
        ) as store_count:
            refreshed = api_test_flow._refresh_attachment_counts(
                Mock(),
                ((drafts[0], "T-0001"), (drafts[1], "T-0002")),
                ensure_authenticated,
                progress.append,
                statuses.append,
            )

        self.assertEqual(refreshed, 1)
        self.assertEqual(ensure_authenticated.call_count, 2)
        self.assertEqual(store_count.call_count, 2)
        self.assertEqual(store_count.call_args_list[0].kwargs["expected_minimum"], 0)
        self.assertEqual(statuses[0]["stage"], "attachment_count")
        self.assertEqual(statuses[0]["state"], "failed")
        self.assertTrue(any("موفق: 1 از 2" in item for item in progress))

    def test_matches_representation_document_default_to_live_title(self):
        live_type = AttachmentType(
            "021", "005", "تصوير مدرک نمايندگي", "شرح", {}, 1
        )

        actual = api_test_flow._match_attachment_type(
            "تصویر مدرک نمایندگی", [live_type]
        )

        self.assertIs(actual, live_type)

    def test_console_file_exists_when_attachment_lookup_fails(self):
        lookup_client = Mock()
        lookup_client.get_valid_attachment_types.side_effect = AttachmentApiError(
            "attachment_lookup_http_failed:http_status=500"
        )

        with TemporaryDirectory() as directory:
            root = Path(directory)
            attachment_path = root / "file.pdf"
            attachment_path.write_bytes(b"fixture")
            draft = DeclarationDraft(
                root,
                {},
                (Attachment(
                    attachment_path,
                    "سایر ضمائم",
                    "عنوان پیوست",
                    "1",
                    "1405/01/01",
                ),),
                root / "source.docx",
            )
            request_path = root / "request.txt"

            with patch.object(
                api_test_flow, "AttachmentClient", return_value=lookup_client
            ):
                with self.assertRaises(AttachmentApiError):
                    api_test_flow._attach_draft_files(
                        Mock(),
                        {
                            "PetitionTypeCode": "110",
                            "theJSSPetitionRelief": [{"Id": "relief-id"}],
                        },
                        SetPetitionDataResult("1" * 16, "12", "petition-id"),
                        draft,
                        1,
                        1,
                        None,
                        request_path,
                    )
            self.assertTrue(
                (root / "request.attachment-001.console.txt").is_file()
            )

    def test_ambiguous_legacy_attachment_context_falls_back_to_tracking_lookup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            attachment_path = root / "file.pdf"
            attachment_path.write_bytes(b"fixture")
            draft = DeclarationDraft(
                root,
                {},
                (Attachment(
                    attachment_path,
                    "سایر ضمائم",
                    "عنوان پیوست",
                    "1",
                    "1405/01/01",
                ),),
                root / "source.docx",
                source_recipient_ordinal=2,
            )
            petition = {
                "No": "T-SECOND",
                "Id": "petition-second",
                "PetitionTypeCode": "110",
                "theJSSPetitionRelief": [{"Id": "relief-second"}],
            }

            with (
                patch.object(
                    api_test_flow,
                    "read_saved_attachment_context",
                    side_effect=api_test_flow.ResultPersistenceError(
                        "legacy_results_ambiguous_for_multiple_recipients"
                    ),
                ),
                patch.object(
                    api_test_flow,
                    "_get_petition_by_tracking_code",
                    return_value=petition,
                ) as lookup,
                patch.object(api_test_flow, "_attach_draft_files") as attach,
                patch.object(
                    api_test_flow, "_store_final_attachment_count", return_value=1
                ) as store_count,
            ):
                api_test_flow._attach_existing_petitions(
                    Mock(),
                    ((draft, "T-SECOND"),),
                    Mock(),
                    None,
                    root / "request.txt",
                )

            lookup.assert_called_once()
            attach.assert_called_once()
            store_count.assert_called_once()

    def test_attaches_to_tracking_code_without_registering_petition(self):
        events = []
        statuses = []
        page = Mock()
        page.evaluate.return_value = {
            "status": 200,
            "text": json.dumps({
                "No": "1405000000000001",
                "Id": "petition-id",
                "PetitionTypeCode": "110",
                "theJSSPetitionRelief": [{"Id": "relief-id"}],
            }),
        }
        context = Mock()
        context.new_page.return_value = page
        browser = Mock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=Mock())
        playwright.chromium.launch.return_value = browser
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = Mock(return_value=manager)
        package = ModuleType("playwright")
        attachment_type = AttachmentType("099", "099", "ضمیمه", "شرح", {}, 1)
        lookup_client, register_client = Mock(), Mock()
        draft = None

        with TemporaryDirectory() as directory:
            attachment_path = Path(directory) / "file.pdf"
            attachment_path.write_bytes(b"fixture")
            draft = DeclarationDraft(
                Path(directory), {},
                (Attachment(attachment_path, "ضمیمه", "ضمیمه", "1", "1405/01/01"),),
                Path(directory) / "source.docx",
            )
            close_event = Event()
            close_event.set()
            with (
                patch.dict(
                    sys.modules,
                    {"playwright": package, "playwright.sync_api": sync_api},
                ),
                patch.object(api_test_flow, "login_self_service"),
                patch.object(api_test_flow, "submit_one_petition_data") as submit,
                patch.object(
                    api_test_flow, "AttachmentClient",
                    side_effect=[lookup_client, register_client],
                ),
                patch.object(api_test_flow, "save_attachment_console_text"),
                patch.object(
                    api_test_flow, "_store_final_attachment_count", return_value=1
                ) as store_count,
            ):
                lookup_client.get_valid_attachment_types.return_value = [attachment_type]
                actual = api_test_flow.run_live_setpetitiondata_batch(
                    (), LoginCredentials("n", "p", "l", "o"), lambda: True,
                    {}, Path(directory) / "request.txt", lookup_dir=Path(directory),
                    progress=events.append, status=statuses.append,
                    close_browser_event=close_event,
                    attachment_only=((draft, "1405000000000001"),),
                )

        self.assertEqual(actual, ())
        submit.assert_not_called()
        self.assertIn("1405000000000001", str(page.evaluate.call_args))
        self.assertTrue(any("ثبت اظهارنامه اجرا نمی‌شود" in event for event in events))
        register_client.register_attachment.assert_called_once()
        store_count.assert_called_once()
        self.assertEqual(
            [
                (event["state"], event["completed"], event["total"])
                for event in statuses if event["stage"] == "attachment"
            ],
            [("running", 0, 1), ("success", 1, 1)],
        )

    def test_logs_tracking_code_then_submits_next_row_once(self):
        events = []
        statuses = []
        page = Mock()
        context = Mock()
        context.new_page.return_value = page
        context.close.side_effect = lambda: events.append("close")
        browser = Mock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=Mock())
        playwright.chromium.launch.return_value = browser
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = Mock(return_value=manager)
        package = ModuleType("playwright")
        results = (
            SetPetitionDataResult("1" * 16, "12", "A" * 32),
            SetPetitionDataResult("2" * 16, "13", "B" * 32),
        )
        drafts = (
            DeclarationDraft(
                Path("."), {"declaration_text": "شرح اول"},
                source_path=Path("اول.docx"),
            ),
        )
        queued_draft = DeclarationDraft(
            Path("."), {"declaration_text": "شرح دوم"},
            source_path=Path("دوم.docx"),
        )
        close_event = Event()
        request_queue: Queue = Queue()

        with TemporaryDirectory() as directory:
            body_path = Path(directory) / "request.txt"
            with (
                patch.dict(
                    sys.modules,
                    {"playwright": package, "playwright.sync_api": sync_api},
                ),
                patch.object(api_test_flow, "_validate_live_draft"),
                patch.object(api_test_flow, "login_self_service") as login,
                patch.object(
                    api_test_flow,
                    "build_setpetitiondata_payload",
                    side_effect=lambda _template, draft: {
                        "Description": draft.fields["declaration_text"]
                    },
                ) as build_payload,
                patch.object(
                    api_test_flow,
                    "resolve_captured_jurisdiction_fields",
                    return_value={
                        "notify_owner_organization_id": "court-id",
                        "notify_owner_organization_code": "00100",
                        "notify_owner_organization_title": "حوزه نمونه",
                        "get_location_for_address_id": "address-id",
                    },
                ),
                patch.object(
                    api_test_flow,
                    "submit_one_petition_data",
                ) as submit,
                patch.object(
                    api_test_flow, "save_verified_result"
                ) as save_result,
                patch.object(
                    api_test_flow, "_store_final_attachment_count", return_value=0
                ) as store_count,
            ):
                def submit_side_effect(_page, petition_data):
                    if petition_data["Description"] == "شرح دوم":
                        self.assertTrue(
                            any(
                                "کد رهگیری: " + results[0].tracking_code in event
                                for event in events
                            )
                        )
                    result = results[len(submit.call_args_list) - 1]
                    if len(submit.call_args_list) == 2:
                        close_event.set()
                    return result

                submit.side_effect = submit_side_effect
                request_queue.put((
                    (queued_draft,),
                    LoginCredentials("n", "p", "l", "o"),
                    {"Description": "template"},
                    Path(directory) / "queued-request.txt",
                    Path(directory),
                ))
                actual = api_test_flow.run_live_setpetitiondata_batch(
                    drafts,
                    LoginCredentials("n", "p", "l", "o"),
                    lambda: True,
                    {"Description": "template"},
                    body_path,
                    lookup_dir=Path(directory),
                    progress=events.append,
                    status=statuses.append,
                    pending_requests=request_queue,
                    close_browser_event=close_event,
                )

            first_envelope = json.loads(body_path.read_text(encoding="utf-8"))
            second_envelope = json.loads(
                (Path(directory) / "queued-request.txt").read_text(encoding="utf-8")
            )
            self.assertEqual(
                json.loads(first_envelope["data"]),
                {"Description": "شرح اول"},
            )
            self.assertEqual(
                json.loads(second_envelope["data"]),
                {"Description": "شرح دوم"},
            )

        self.assertEqual(actual, results)
        login.assert_called_once()
        self.assertEqual(build_payload.call_count, 2)
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(save_result.call_count, 2)
        self.assertEqual(store_count.call_count, 2)
        self.assertEqual(save_result.call_args_list[0].args[0], drafts[0])
        self.assertEqual(
            save_result.call_args_list[0].args[1].tracking_code,
            results[0].tracking_code,
        )
        self.assertEqual(
            submit.call_args_list[0].args[1],
            {"Description": "شرح اول"},
        )
        self.assertEqual(
            submit.call_args_list[1].args[1],
            {"Description": "شرح دوم"},
        )
        self.assertTrue(any("کد رهگیری: " + "1" * 16 in e for e in events))
        self.assertTrue(any("کد رهگیری: " + "2" * 16 in e for e in events))
        successful_statuses = [
            event for event in statuses
            if event["stage"] == "petition" and event["state"] == "success"
        ]
        self.assertEqual(
            [event["tracking_code"] for event in successful_statuses],
            ["1" * 16, "2" * 16],
        )
        self.assertEqual(
            [event["source_recipient_ordinal"] for event in successful_statuses],
            [1, 1],
        )
        page.goto.assert_not_called()
        self.assertEqual(page.locator.call_count, 4)
        self.assertIn("__api_browser_ready_to_close__", events)
        self.assertEqual(context.close.call_count, 1)
        browser.close.assert_called_once()

    def test_expired_session_reauthenticates_before_the_next_write(self):
        page = Mock()
        page.locator.return_value.is_visible.side_effect = [False, True]
        initial = LoginCredentials("n", "p", "l", "old")
        refreshed = LoginCredentials("n", "p", "l", "fresh")
        credentials = [initial]
        provider = Mock(return_value=refreshed)
        progress = []
        guard = api_test_flow._authentication_guard(
            page, credentials, provider, 60_000, progress.append
        )

        with patch.object(api_test_flow, "login_self_service") as login:
            guard()
            guard()

        provider.assert_called_once_with(initial)
        login.assert_called_once_with(
            page, refreshed.as_portal_fields(), timeout_ms=60_000
        )
        self.assertEqual(credentials[0], refreshed)

    def test_attaches_to_same_petition_after_tracking_code(self):
        events = []
        page = Mock()
        context = Mock()
        context.new_page.return_value = page
        context.close.return_value = None
        browser = Mock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=Mock())
        playwright.chromium.launch.return_value = browser
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = Mock(return_value=manager)
        package = ModuleType("playwright")
        result = SetPetitionDataResult("1" * 16, "12", "A" * 32)
        attachment_type = AttachmentType(
            "099", "099", "سایر ضمائم", "شرح", {}, 1
        )
        attachment = Attachment(
            Path("attachment.pdf"), "attachment", "سایر ضمائم",
            "17", "1405/05/05",
        )
        draft = DeclarationDraft(
            Path("."), {"declaration_text": "شرح"}, (attachment,)
        )
        lookup_client = Mock()
        lookup_client.get_valid_attachment_types.return_value = [attachment_type]
        register_client = Mock()

        with TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.txt"
            close_event = Event()
            close_event.set()
            with (
                patch.dict(
                    sys.modules,
                    {"playwright": package, "playwright.sync_api": sync_api},
                ),
                patch.object(api_test_flow, "_validate_live_draft"),
                patch.object(api_test_flow, "login_self_service"),
                patch.object(
                    api_test_flow,
                    "build_setpetitiondata_payload",
                    return_value={
                        "PetitionTypeCode": "110",
                        "theJSSPetitionRelief": [{"Id": "relief-id"}],
                    },
                ),
                patch.object(
                    api_test_flow,
                    "resolve_captured_jurisdiction_fields",
                    return_value={},
                ),
                patch.object(
                    api_test_flow, "submit_one_petition_data", return_value=result
                ) as submit,
                patch.object(
                    api_test_flow,
                    "AttachmentClient",
                    side_effect=[lookup_client, register_client],
                ) as client_factory,
                patch.object(
                    api_test_flow, "save_attachment_console_text"
                ) as save_console,
                patch.object(
                    api_test_flow, "_store_final_attachment_count", return_value=1
                ) as store_count,
            ):
                actual = api_test_flow.run_live_setpetitiondata_batch(
                    (draft,),
                    LoginCredentials("n", "p", "l", "o"),
                    lambda: True,
                    {"Description": "template"},
                    request_path,
                    lookup_dir=Path(directory),
                    progress=events.append,
                    close_browser_event=close_event,
                )

        self.assertEqual(actual, (result,))
        submit.assert_called_once()
        self.assertEqual(save_console.call_args.args[1], result.tracking_code)
        self.assertEqual(client_factory.call_count, 2)
        lookup_reliefs = lookup_client.get_valid_attachment_types.call_args.args[0]
        self.assertEqual(lookup_reliefs[0]["JSSPetitionId"], result.petition_id)
        self.assertEqual(
            lookup_client.get_valid_attachment_types.call_args.kwargs[
                "petition_type_code"
            ],
            "110",
        )
        lookup_args, lookup_kwargs = client_factory.call_args_list[0]
        self.assertEqual(lookup_args[1], result.tracking_code)
        self.assertEqual(
            lookup_args[2], result.petition_id
        )
        register_client.register_attachment.assert_called_once_with(
            attachment_type,
            document_number="17",
            document_date="1405/05/05",
            file_path=attachment.path,
            show_original=True,
            document_title="attachment",
        )
        store_count.assert_called_once()
        tracking_event = next(
            i for i, message in enumerate(events)
            if "کد رهگیری: " + result.tracking_code in message
        )
        lookup_event = next(
            i for i, message in enumerate(events)
            if "شروع مرحله: دریافت نوع‌های مجاز پیوست" in message
        )
        self.assertLess(tracking_event, lookup_event)

    def test_attachment_failure_after_registration_stops_batch(self):
        events = []
        statuses = []
        page = Mock()
        context = Mock()
        context.new_page.return_value = page
        browser = Mock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=Mock())
        playwright.chromium.launch.return_value = browser
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = Mock(return_value=manager)
        package = ModuleType("playwright")
        first_result = SetPetitionDataResult("1" * 16, "12", "A" * 32)
        draft = DeclarationDraft(
            Path("."), {"declaration_text": "شرح"},
            (Attachment(Path("attachment.pdf"), "attachment", "نوع", "1", "1405/05/05"),),
        )
        lookup_client = Mock()
        lookup_client.get_valid_attachment_types.return_value = [
            AttachmentType("099", "099", "نوع", "شرح", {}, 1)
        ]
        register_client = Mock()
        register_client.register_attachment.side_effect = AttachmentApiError(
            "attachment_file_upload_transport_ambiguous"
        )

        with TemporaryDirectory() as directory:
            close_event = Event()
            close_event.set()
            with (
                patch.dict(
                    sys.modules,
                    {"playwright": package, "playwright.sync_api": sync_api},
                ),
                patch.object(api_test_flow, "_validate_live_draft"),
                patch.object(api_test_flow, "login_self_service"),
                patch.object(
                    api_test_flow,
                    "build_setpetitiondata_payload",
                    return_value={"theJSSPetitionRelief": [{"Id": "relief"}]},
                ),
                patch.object(
                    api_test_flow,
                    "resolve_captured_jurisdiction_fields",
                    return_value={},
                ),
                patch.object(
                    api_test_flow,
                    "submit_one_petition_data",
                    return_value=first_result,
                ) as submit,
                patch.object(
                    api_test_flow,
                    "AttachmentClient",
                    side_effect=[lookup_client, register_client],
                ),
                patch.object(api_test_flow, "save_attachment_console_text"),
            ):
                with self.assertRaisesRegex(
                    api_test_flow.LiveBrowserError,
                    "attachment_failed_after_petition_registered",
                ):
                    api_test_flow.run_live_setpetitiondata_batch(
                        (draft, draft),
                        LoginCredentials("n", "p", "l", "o"),
                        lambda: True,
                        {"Description": "template"},
                        Path(directory) / "request.txt",
                        lookup_dir=Path(directory),
                        progress=events.append,
                        status=statuses.append,
                        close_browser_event=close_event,
                    )

        submit.assert_called_once()
        self.assertTrue(
            any("ثبت اظهارنامه موفق است، اما پیوست کامل نشد" in m for m in events)
        )
        self.assertTrue(any(
            event["stage"] == "petition" and event["state"] == "success"
            for event in statuses
        ))
        self.assertTrue(any(
            event["stage"] == "attachment" and event["state"] == "unknown"
            and "پیش از تکرار" in event["message"]
            for event in statuses
        ))


if __name__ == "__main__":
    unittest.main()

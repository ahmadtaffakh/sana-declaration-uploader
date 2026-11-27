import os
import json
import threading
import time
import unittest
from datetime import date
from queue import Queue
from threading import Event
from unittest.mock import Mock, patch
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QCloseEvent, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QTableWidgetSelectionRange,
    QWizard,
)

from sana_declaration_uploader.desktop import (
    DeclarationContentPage,
    PreprocessingPage,
    RecipientReviewPage,
    RecipientWizard,
    RegistrationHistoryWidget,
    _build_desktop_drafts,
    _close_previous_packaged_instances,
    _days_since_related_date,
    _application_icon_path,
    _ensure_setpetitiondata_template,
    _load_attachment_settings,
    _load_declaration_settings,
    _load_last_source_directory,
    _load_login_settings,
    _load_saved_attachment_paths,
    _petition_review_fields,
    _petition_review_summary,
    _registration_date_display,
    _save_attachment_settings,
    _save_declaration_settings,
    _save_last_source_directory,
    _save_login_settings,
    main,
)
from sana_declaration_uploader import __version__
from sana_declaration_uploader.config import lookup_directory
from sana_declaration_uploader.live_browser import LiveBrowserError, LoginCredentials
from sana_declaration_uploader.lookups import LookupResolutionError
from sana_declaration_uploader.models import (
    Attachment,
    DeclarationDraft,
    RecipientCandidate,
    UploadResult,
)
from sana_declaration_uploader.results import (
    RESULTS_FILENAME,
    ResultPersistenceError,
    registration_history,
    save_attachment_count,
    save_verified_result,
)


def _valid_registration_template() -> dict[str, object]:
    return {
        "Description": "",
        "theJSSPetitionPerson": [
            {"RoleType": 1},
            {"RoleType": 2},
        ],
    }


class DesktopStartupTests(unittest.TestCase):
    def test_starts_without_loading_registration_template(self) -> None:
        app = Mock()
        app.exec.return_value = 0
        wizard = Mock()

        with patch(
            "sana_declaration_uploader.desktop._close_previous_packaged_instances"
        ), patch.object(
            QApplication, "instance", return_value=app
        ), patch(
            "sana_declaration_uploader.desktop.RecipientWizard",
            return_value=wizard,
        ), patch(
            "sana_declaration_uploader.desktop._ensure_setpetitiondata_template"
        ) as ensure_template, patch(
            "sana_declaration_uploader.desktop.QIcon"
        ) as icon_factory:
            app_icon = Mock()
            app_icon.isNull.return_value = False
            icon_factory.return_value = app_icon
            result = main()

        self.assertEqual(result, 0)
        ensure_template.assert_not_called()
        app.setWindowIcon.assert_called_once()
        self.assertFalse(app.setWindowIcon.call_args.args[0].isNull())
        self.assertTrue(_application_icon_path().is_file())
        wizard.setWindowIcon.assert_called_once_with(
            app.setWindowIcon.call_args.args[0]
        )
        wizard.show.assert_called_once_with()

    def test_keeps_an_existing_valid_registration_template(self) -> None:
        with TemporaryDirectory() as directory:
            target = Path(directory) / "setpetitiondata-template.json"
            original = json.dumps(_valid_registration_template())
            target.write_text(original, encoding="utf-8")

            with patch(
                "sana_declaration_uploader.desktop._setpetitiondata_template_path",
                return_value=target,
            ):
                result = _ensure_setpetitiondata_template()

            self.assertEqual(result, target)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_recovers_missing_template_from_latest_valid_local_request(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "setpetitiondata-template.json"
            request = root / "setpetitiondata-request-row-001.txt"
            request.write_text(
                json.dumps({
                    "data": json.dumps(_valid_registration_template()),
                    "isAuthenticate": True,
                }),
                encoding="utf-8",
            )

            with patch(
                "sana_declaration_uploader.desktop._setpetitiondata_template_path",
                return_value=target,
            ):
                result = _ensure_setpetitiondata_template()

            self.assertEqual(result, target)
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8")),
                _valid_registration_template(),
            )

    def test_fails_closed_when_no_valid_template_can_be_recovered(self) -> None:
        with TemporaryDirectory() as directory:
            target = Path(directory) / "setpetitiondata-template.json"
            (target.parent / "setpetitiondata-request.txt").write_text(
                "not json", encoding="utf-8"
            )

            with patch(
                "sana_declaration_uploader.desktop._setpetitiondata_template_path",
                return_value=target,
            ), self.assertRaisesRegex(
                RuntimeError, "set_petition_data_template_invalid"
            ):
                _ensure_setpetitiondata_template()

    def test_closes_only_other_instances_with_the_same_packaged_image(self) -> None:
        processes = [
            (100, Path(r"C:\old\SanaDeclarationUploader.exe")),
            (200, Path(r"C:\other\python.exe")),
            (300, Path(r"C:\new\SanaDeclarationUploader.exe")),
        ]
        with patch.object(os, "name", "nt"), patch.object(
            __import__("sys"), "frozen", True, create=True
        ), patch.object(
            __import__("sys"), "executable", r"C:\new\SanaDeclarationUploader.exe"
        ), patch(
            "sana_declaration_uploader.desktop.os.getpid", return_value=300
        ), patch(
            "sana_declaration_uploader.desktop._iter_windows_process_paths",
            return_value=processes,
        ), patch(
            "sana_declaration_uploader.desktop._terminate_windows_process",
            return_value=True,
        ) as terminate:
            closed = _close_previous_packaged_instances()

        self.assertEqual(closed, (100,))
        terminate.assert_called_once_with(100)


class RecipientWizardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.history_directory = TemporaryDirectory()
        self.history_path = Path(self.history_directory.name) / "sana-history.sqlite3"
        self.login_path = Path(self.history_directory.name) / "login.json"
        self.history_patch = patch(
            "sana_declaration_uploader.results.history_database_path",
            return_value=self.history_path,
        )
        self.login_path_patch = patch(
            "sana_declaration_uploader.desktop._login_settings_path",
            return_value=self.login_path,
        )
        self.history_patch.start()
        self.login_path_patch.start()

    def tearDown(self) -> None:
        self.login_path_patch.stop()
        self.history_patch.stop()
        self.history_directory.cleanup()

    def test_recent_registration_period_options(self) -> None:
        widget = RegistrationHistoryWidget()

        self.assertEqual(
            [widget.recent_period_combo.itemText(index) for index in range(
                widget.recent_period_combo.count()
            )],
            ["امروز", "دیروز", "یک هفته", "دو هفته", "سه هفته", "یک ماه", "سه ماه"],
        )
        self.assertEqual(
            [widget.recent_period_combo.itemData(index) for index in range(
                widget.recent_period_combo.count()
            )],
            ["today", "yesterday", "week_1", "week_2", "week_3", "month_1", "month_3"],
        )

    def test_window_title_displays_the_application_version(self) -> None:
        wizard = RecipientWizard()

        self.assertEqual(
            wizard.windowTitle(),
            f"دستیار ثبت اظهارنامه ثنا — نسخه {__version__}",
        )

    def _wait_for_background(
        self,
        wizard: RecipientWizard,
        timeout: float = 3.0,
    ) -> None:
        deadline = time.monotonic() + timeout
        while wizard._background_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            thread = wizard._background_thread
            if thread is not None:
                thread.wait(10)
        self.app.processEvents()
        self.assertIsNone(wizard._background_thread)

    def test_first_page_history_is_newest_first_and_searchable(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            first = DeclarationDraft(
                source,
                {
                    "related_declaration_number": "R-1",
                    "recipient_national_id": "001",
                    "recipient_first_name": "علی",
                    "recipient_last_name": "نمونه",
                },
                source_path=source / "first.docx",
            )
            second = DeclarationDraft(
                source,
                {"recipient_first_name": "رضا"},
                source_path=source / "second.docx",
            )
            save_verified_result(first, UploadResult("success", "T-FIRST"))
            save_verified_result(second, UploadResult("success", "T-SECOND"))

            wizard = RecipientWizard()
            report = wizard.files_page.registration_report

            self.assertEqual(report.table.rowCount(), 2)
            self.assertEqual(report.table.item(0, 5).text(), "T-SECOND")
            report.search.setText("۰۰۱")
            self.assertFalse(report.table.isRowHidden(1))
            self.assertTrue(report.table.isRowHidden(0))

    def test_registration_history_shows_time_and_sorts_by_it(self) -> None:
        rows = (
            {
                "registered_at": "2026-10-16T08:05:06+03:30",
                "tracking_code": "T-EARLY",
            },
            {
                "registered_at": "2026-10-16T18:15:16+03:30",
                "tracking_code": "T-LATE",
            },
        )
        with patch(
            "sana_declaration_uploader.desktop.registration_history",
            return_value=rows,
        ):
            report = RecipientWizard().files_page.registration_report

        self.assertEqual(report.table.item(0, 5).text(), "T-LATE")
        self.assertEqual(
            report.table.item(0, 0).text(), "1405/07/24 18:15:16"
        )
        self.assertEqual(
            report.table.item(1, 0).text(), "1405/07/24 08:05:06"
        )

    def test_registration_history_action_uses_authenticated_session_callback(self) -> None:
        tracking_code = "1" * 16
        callback = Mock()
        with patch(
            "sana_declaration_uploader.desktop.registration_history",
            return_value=({"tracking_code": tracking_code},),
        ):
            report = RegistrationHistoryWidget()
            report.open_callback = callback
            action_column = report.HEADERS.index("نمایش در ثنا")
            report.table.cellWidget(0, action_column).click()

        self.assertEqual(QApplication.clipboard().text(), tracking_code)
        callback.assert_called_once_with(tracking_code)

    def test_registration_history_action_does_not_open_external_browser(self) -> None:
        tracking_code = "1" * 16
        with (
            patch(
                "sana_declaration_uploader.desktop.registration_history",
                return_value=({"tracking_code": tracking_code},),
            ),
            patch(
                "sana_declaration_uploader.desktop.QDesktopServices.openUrl"
            ) as open_url,
        ):
            report = RegistrationHistoryWidget()
            action_column = report.HEADERS.index("نمایش در ثنا")
            report.table.cellWidget(0, action_column).click()

        open_url.assert_not_called()
        self.assertIn("نشست ثنای برنامه", report.message.text())

    def test_registration_history_action_columns_are_on_the_right(self) -> None:
        report = RegistrationHistoryWidget()
        header = report.table.horizontalHeader()

        self.assertEqual(
            header.visualIndex(report.HEADERS.index("کپی کد رهگیری")), 0
        )
        self.assertEqual(
            header.visualIndex(report.HEADERS.index("نمایش در ثنا")), 1
        )
        self.assertLessEqual(
            header.sectionSize(report.HEADERS.index("کپی کد رهگیری")), 30
        )
        self.assertLessEqual(
            header.sectionSize(report.HEADERS.index("نمایش در ثنا")), 30
        )

    def test_registration_history_has_one_click_tracking_code_copy(self) -> None:
        tracking_code = "2" * 16
        with patch(
            "sana_declaration_uploader.desktop.registration_history",
            return_value=({"tracking_code": tracking_code},),
        ):
            report = RegistrationHistoryWidget()

        copy_column = report.HEADERS.index("کپی کد رهگیری")
        copy_button = report.table.cellWidget(0, copy_column)
        self.assertEqual(copy_button.text(), "")
        self.assertEqual(copy_button.objectName(), "HistoryIconButton")
        self.assertFalse(copy_button.icon().isNull())
        self.assertLessEqual(copy_button.maximumWidth(), 22)
        open_button = report.table.cellWidget(
            0, report.HEADERS.index("نمایش در ثنا")
        )
        self.assertEqual(open_button.objectName(), "HistoryIconButton")
        self.assertLessEqual(open_button.maximumWidth(), 22)
        with patch(
            "sana_declaration_uploader.desktop.QToolTip.showText"
        ) as tooltip:
            copy_button.click()

        self.assertEqual(QApplication.clipboard().text(), tracking_code)
        tooltip.assert_called_once()
        self.assertIn("کپی شد", tooltip.call_args.args[1])
        self.assertEqual(
            report.message.text(),
            "کد رهگیری این ردیف در کلیپ‌بورد کپی شد.",
        )

    def test_completed_operation_can_show_refreshed_history(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            wizard = RecipientWizard()
            save_verified_result(
                DeclarationDraft(
                    source, {}, source_path=source / "sample.docx"
                ),
                UploadResult("success", "T-NEW"),
            )

            wizard._show_registration_history()

            self.assertEqual(
                wizard.login_page.output_tabs.currentWidget(),
                wizard.login_page.registration_report,
            )
            self.assertEqual(
                wizard.files_page.registration_report.table.item(0, 5).text(),
                "T-NEW",
            )

    def test_history_review_button_passes_selected_record(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            save_verified_result(
                DeclarationDraft(source, {}, source_path=source / "sample.docx"),
                UploadResult("success", "T-REVIEW"),
            )
            wizard = RecipientWizard()
            report = wizard.files_page.registration_report
            callback = Mock()
            report.review_callback = callback
            report.table.setCurrentCell(0, 0)
            report.table.selectRow(0)

            with patch(
                "sana_declaration_uploader.desktop.QMessageBox.information"
            ) as information:
                report.review_button.click()

            information.assert_not_called()
            callback.assert_called_once()
            self.assertEqual(
                callback.call_args.args[0]["tracking_code"], "T-REVIEW"
            )

    def test_history_row_double_click_runs_sana_review(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            for name, tracking_code in (
                ("first.docx", "T-FIRST"),
                ("second.docx", "T-DOUBLE-CLICK"),
            ):
                save_verified_result(
                    DeclarationDraft(source, {}, source_path=source / name),
                    UploadResult("success", tracking_code),
                )
            report = RecipientWizard().files_page.registration_report
            callback = Mock()
            report.review_callback = callback
            tracking_column = report.HEADERS.index("کد رهگیری")
            target_row = next(
                row for row in range(report.table.rowCount())
                if report.table.item(row, tracking_column).text()
                == "T-DOUBLE-CLICK"
            )
            other_row = 1 - target_row
            report.table.selectRow(other_row)

            report.table.itemDoubleClicked.emit(report.table.item(target_row, 0))

        callback.assert_called_once()
        self.assertEqual(
            callback.call_args.args[0]["tracking_code"], "T-DOUBLE-CLICK"
        )

    def test_history_recent_refresh_button_calls_read_only_callback(self) -> None:
        report = RecipientWizard().files_page.registration_report
        callback = Mock()
        report.recent_refresh_callback = callback

        report.recent_refresh_button.click()

        callback.assert_called_once_with("today")
        report.recent_period_combo.setCurrentIndex(1)
        report.recent_refresh_button.click()
        self.assertEqual(callback.call_args_list[-1].args, ("yesterday",))
        self.assertIn("فیلدهای خالی", report.recent_refresh_button.toolTip())

    def test_recent_refresh_fills_only_missing_report_fields(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "sample.docx"
            save_verified_result(
                DeclarationDraft(
                    source,
                    {"recipient_first_name": "نام موجود"},
                    source_path=source_path,
                ),
                UploadResult("success", "T-MONTH"),
            )
            wizard = RecipientWizard()
            payload = {
                "months": 3,
                "received": 2,
                "checked": 2,
                "matched": 1,
                "unmatched": 1,
                "petitions": {
                    "T-MONTH": {
                        "No": "T-MONTH",
                        "RelatedNo": "R-1",
                        "theJSSPetitionPerson": [{
                            "RoleType": 2,
                            "NationalityCode": "001",
                            "Name": "نام ثنا",
                            "Family": "خانوادگی",
                        }],
                    },
                },
                "registrations": {
                    "T-MONTH": {
                        "No": "T-MONTH",
                        "CreateDateTime": "1405/07/01 09:00:00",
                    },
                    "2222222222222222": {
                        "No": "2222222222222222",
                        "CreateDateTime": "1405/07/02 10:00:00",
                        "RelatedNo": "R-UNKNOWN",
                        "theJSSPetitionPerson": [{
                            "RoleType": 2,
                            "NationalityCode": "002",
                            "Name": "نام جدید",
                            "Family": "خانوادگی جدید",
                        }],
                    },
                },
            }

            with patch.object(QMessageBox, "information"):
                wizard._recent_registration_refresh_received(payload)

            records = {
                record["tracking_code"]: record
                for record in registration_history()
            }
            record = records["T-MONTH"]
            self.assertEqual(record["first_name"], "نام موجود")
            self.assertEqual(record["last_name"], "خانوادگی")
            self.assertEqual(record["national_id"], "001")
            self.assertEqual(record["related_declaration_number"], "R-1")
            self.assertEqual(len(records), 2)
            self.assertEqual(records["2222222222222222"]["origin"], "sana")
            self.assertEqual(records["2222222222222222"]["first_name"], "نام جدید")
            self.assertEqual(
                records["2222222222222222"]["last_name"], "خانوادگی جدید"
            )
            self.assertEqual(
                records["2222222222222222"]["sana_recipients"],
                "نام جدید خانوادگی جدید",
            )
            report = wizard.files_page.registration_report
            source_column = report.HEADERS.index("منبع")
            source_labels = {
                report.table.item(row, source_column).text()
                for row in range(report.table.rowCount())
            }
            self.assertIn("دریافت‌شده از ثنا", source_labels)

    def test_recent_refresh_displays_string_period_labels_without_conversion(self) -> None:
        wizard = RecipientWizard()
        for period, label in (("today", "امروز"), ("week_1", "یک هفته")):
            payload = {
                "period": period,
                "months": period,
                "received": 0,
                "checked": 0,
                "matched": 0,
                "unmatched": 0,
                "detail_failed": 0,
                "petitions": {},
                "registrations": {},
            }
            with self.subTest(period=period), patch.object(
                QMessageBox, "information"
            ) as information:
                wizard._recent_registration_refresh_received(payload)

            information.assert_called_once()
            self.assertIn(f"بازه: {label}", information.call_args.args[2])

    def test_registration_date_display_accepts_observed_sana_jalali_format(self) -> None:
        self.assertEqual(
            _registration_date_display("1405/07/02-10:15", include_time=True),
            "1405/07/02 10:15:00",
        )
        self.assertEqual(
            _registration_date_display("۱۴۰۵/۰۷/۰۲ ۱۰:۱۵:۳۰", include_time=True),
            "1405/07/02 10:15:30",
        )

    def test_recent_refresh_displays_all_ambiguous_sana_recipients(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "sample.docx"
            save_verified_result(
                DeclarationDraft(source, {}, source_path=source_path),
                UploadResult("success", "T-MULTI"),
            )
            wizard = RecipientWizard()
            petition = {
                "No": "T-MULTI",
                "theJSSPetitionPerson": [
                    {"RoleType": 2, "Name": "اول", "Family": "نمونه"},
                    {"RoleType": 2, "Name": "دوم", "Family": "نمونه"},
                ],
            }
            payload = {
                "months": 1,
                "received": 1,
                "checked": 1,
                "matched": 1,
                "unmatched": 0,
                "detail_failed": 0,
                "petitions": {"T-MULTI": petition},
                "registrations": {"T-MULTI": petition},
            }

            with patch.object(QMessageBox, "information"):
                wizard._recent_registration_refresh_received(payload)

            record = registration_history()[0]
            self.assertEqual(record["first_name"], "")
            self.assertEqual(record["last_name"], "")
            self.assertEqual(record["sana_recipients"], "اول نمونه، دوم نمونه")
            report = wizard.files_page.registration_report
            column = report.HEADERS.index("مخاطبان ثنا")
            self.assertEqual(report.table.item(0, column).text(), "اول نمونه، دوم نمونه")

    def test_recent_refresh_reports_detail_500_as_incomplete(self) -> None:
        wizard = RecipientWizard()
        payload = {
            "months": 1,
            "received": 1,
            "checked": 1,
            "matched": 0,
            "unmatched": 1,
            "detail_failed": 1,
            "petitions": {},
            "registrations": {
                "2" * 16: {
                    "No": "2" * 16,
                    "CreateDateTime": "1405/07/02-10:00",
                },
            },
        }

        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "information") as information,
        ):
            wizard._recent_registration_refresh_received(payload)

        warning.assert_called_once()
        self.assertIn("حدس زده نشد", warning.call_args.args[2])
        information.assert_not_called()
        imported = registration_history()[0]
        self.assertEqual(imported["tracking_code"], "2" * 16)
        self.assertEqual(imported["first_name"], "")

    def test_sana_read_buttons_stay_enabled_during_background_work(self) -> None:
        wizard = RecipientWizard()
        wizard._set_background_controls_enabled(False)

        self.assertTrue(
            wizard.files_page.registration_report.recent_refresh_button.isEnabled()
        )
        self.assertTrue(
            wizard.login_page.registration_report.review_button.isEnabled()
        )
        self.assertTrue(wizard.login_page.refresh_counts_button.isEnabled())
        self.assertFalse(wizard.login_page.api_test_button.isEnabled())
        self.assertFalse(wizard.login_page.attach_existing_button.isEnabled())
        self.assertFalse(
            wizard.button(QWizard.WizardButton.CustomButton1).isEnabled()
        )
        self.assertTrue(
            wizard.button(QWizard.WizardButton.CancelButton).isEnabled()
        )

        wizard._api_browser_ready = True
        wizard._set_api_session_controls_enabled()

        self.assertTrue(
            wizard.files_page.registration_report.recent_refresh_button.isEnabled()
        )
        self.assertTrue(
            wizard.login_page.registration_report.review_button.isEnabled()
        )
        self.assertTrue(
            wizard.button(QWizard.WizardButton.CustomButton1).isEnabled()
        )
        self.assertTrue(
            wizard.button(QWizard.WizardButton.CancelButton).isEnabled()
        )

    def test_api_failure_closes_session_and_restores_fetch_buttons(self) -> None:
        wizard = RecipientWizard()
        close_event = Event()
        wizard._api_browser_close_event = close_event
        wizard._api_request_queue = Queue()
        wizard._background_thread = object()
        wizard._set_background_controls_enabled(False)

        wizard._background_progressed("__api_browser_failed__")

        self.assertTrue(close_event.is_set())
        self.assertIsNone(wizard._api_request_queue)
        self.assertTrue(
            wizard.files_page.registration_report.recent_refresh_button.isEnabled()
        )

        wizard._background_thread_finished()

        self.assertTrue(
            wizard.files_page.registration_report.recent_refresh_button.isEnabled()
        )
        self.assertTrue(
            wizard.login_page.registration_report.review_button.isEnabled()
        )

    def test_petition_review_fields_use_unique_matching_recipient(self) -> None:
        petition = {
            "RelatedNo": "R-1",
            "theJSSPetitionPerson": [
                {
                    "RoleType": 2,
                    "NationalityCode": "001",
                    "Name": "علی",
                    "Family": "نمونه",
                },
                {
                    "RoleType": 2,
                    "NationalityCode": "002",
                    "Name": "رضا",
                    "Family": "نمونه",
                },
            ],
        }

        fields = _petition_review_fields(petition, {"national_id": "۰۰۲"})

        self.assertEqual(fields["related_declaration_number"], "R-1")
        self.assertEqual(fields["recipient_national_id"], "002")
        self.assertEqual(fields["recipient_first_name"], "رضا")
        self.assertEqual(fields["recipient_last_name"], "نمونه")
        self.assertEqual(fields["sana_recipients"], "علی نمونه، رضا نمونه")

    def test_petition_review_explains_record_specific_http_500(self) -> None:
        wizard = RecipientWizard()
        wizard.login_page.national_code.setText("national")
        wizard.login_page.password.setText("password")
        wizard.login_page.legal_identity.setText("identity")
        wizard.login_page.api_session_active_callback = lambda: True
        record = {"tracking_code": "2" * 16}
        with (
            patch.object(wizard, "_start_background") as start_background,
        ):
            wizard._start_petition_review(record)

        failed = start_background.call_args.args[3]
        with patch.object(QMessageBox, "warning") as warning:
            failed(
                LiveBrowserError(
                    "tracked_petition_lookup_http_error:http_status=500"
                ),
                "technical details",
            )

        warning.assert_called_once()
        self.assertIn("اعتراض به قرار دادسرا", warning.call_args.args[2])
        self.assertIn("قابل بازیابی در این فرم نیست", warning.call_args.args[2])

    def test_queued_petition_review_500_shows_user_message(self) -> None:
        wizard = RecipientWizard()
        code = "2" * 16
        wizard._petition_review_records[code] = {"tracking_code": code}

        with patch.object(QMessageBox, "warning") as warning:
            wizard._background_progressed(
                f"__petition_review_failed__:{code}:"
                "tracked_petition_lookup_http_error:http_status=500"
            )

        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "بازیابی ردیف ناموفق")
        self.assertIn("اعتراض به قرار دادسرا", warning.call_args.args[2])
        self.assertIn("قابل بازیابی در این فرم نیست", warning.call_args.args[2])
        self.assertNotIn(code, wizard._petition_review_records)

    def test_petition_review_fills_only_missing_history_fields(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "sample.docx"
            save_verified_result(
                DeclarationDraft(source, {}, source_path=source_path),
                UploadResult("success", "T-REVIEW"),
            )
            wizard = RecipientWizard()
            record = registration_history()[0]
            petition = {
                "No": "T-REVIEW",
                "RelatedNo": "R-1",
                "theJSSPetitionPerson": [{
                    "RoleType": 2,
                    "NationalityCode": "001",
                    "Name": "علی",
                    "Family": "نمونه",
                }],
            }

            with (
                patch.object(QMessageBox, "show") as show_box,
                patch(
                    "sana_declaration_uploader.desktop."
                    "_backfill_missing_registration_history"
                ) as backfill_all,
            ):
                wizard._petition_review_received({
                    "record": record,
                    "petition": petition,
                })

            show_box.assert_called_once()
            backfill_all.assert_not_called()
            result_box = wizard.findChildren(QMessageBox)[-1]
            self.assertEqual(result_box.detailedText(), "")
            self.assertFalse(result_box.isModal())
            updated = registration_history()[0]
            self.assertEqual(updated["related_declaration_number"], "R-1")
            self.assertEqual(updated["national_id"], "001")
            self.assertEqual(updated["first_name"], "علی")
            self.assertEqual(updated["last_name"], "نمونه")

    def test_petition_review_summary_bounds_large_remote_text(self) -> None:
        summary = _petition_review_summary({"Description": "الف" * 10_000})

        self.assertLess(len(summary), 600)
        self.assertTrue(summary.endswith("…"))

    def test_history_backfills_missing_name_from_matching_source_recipient(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "sample.docx"
            source_path.write_text("placeholder", encoding="utf-8")
            save_verified_result(
                DeclarationDraft(source, {}, source_path=source_path),
                UploadResult("success", "T-OLD"),
            )
            candidate = RecipientCandidate(
                source_path=source_path,
                first_name="علی",
                last_name="نمونه",
                national_id="001",
                source_recipient_ordinal=1,
            )

            with patch(
                "sana_declaration_uploader.desktop.extract_recipients",
                return_value=(candidate,),
            ):
                wizard = RecipientWizard()

            report = wizard.files_page.registration_report.table
            self.assertEqual(report.item(0, 3).text(), "علی")
            self.assertEqual(report.item(0, 4).text(), "نمونه")

    def test_lookup_directory_uses_project_root_during_source_run(self) -> None:
        with TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir)
            module_file = (
                project_dir / "src" / "sana_declaration_uploader" / "config.py"
            )

            self.assertEqual(
                lookup_directory(module_file=module_file),
                project_dir / "lookups",
            )

    def test_lookup_directory_uses_bundle_root_during_frozen_run(self) -> None:
        with TemporaryDirectory() as temp_dir:
            bundle_dir = Path(temp_dir) / "bundle"

            self.assertEqual(
                lookup_directory(bundle_dir=bundle_dir),
                bundle_dir / "lookups",
            )

    def test_navigation_is_persian_clear_and_cancel_is_at_far_left(self) -> None:
        wizard = RecipientWizard()
        wizard.show()
        self.app.processEvents()

        cancel_button = wizard.button(QWizard.WizardButton.CancelButton)
        back_button = wizard.button(QWizard.WizardButton.BackButton)
        next_button = wizard.button(QWizard.WizardButton.NextButton)
        home_button = wizard.button(QWizard.WizardButton.CustomButton1)
        self.assertEqual(
            [button.text() for button in (
                cancel_button, back_button, next_button, home_button
            )],
            ["انصراف", "→", "←", "بازگشت به صفحهٔ اول"],
        )
        self.assertLess(cancel_button.geometry().x(), wizard.width() / 3)
        self.assertLess(home_button.geometry().x(), wizard.width() / 3)
        self.assertLessEqual(
            home_button.geometry().left() - cancel_button.geometry().right(),
            12,
        )
        self.assertTrue(all(
            button.geometry().x() > wizard.width() / 2
            for button in (back_button, next_button)
        ))
        finish_button = wizard.button(QWizard.WizardButton.FinishButton)
        self.assertTrue(finish_button.isHidden())
        self.assertTrue(all(
            not button.icon().isNull() for button in (cancel_button, home_button)
        ))
        self.assertTrue(back_button.icon().isNull())
        self.assertTrue(next_button.icon().isNull())
        self.assertIn("24px", back_button.styleSheet())
        self.assertIn("24px", next_button.styleSheet())
        self.assertEqual(back_button.objectName(), "SecondaryButton")
        self.assertEqual(next_button.objectName(), "PrimaryButton")
        self.assertEqual(cancel_button.objectName(), "OutlineDangerButton")
        self.assertEqual(home_button.objectName(), "HomeButton")
        self.assertGreater(back_button.geometry().x(), next_button.geometry().x())
        wizard._exit_requested = True
        wizard.close()

    def test_login_fields_are_displayed_on_the_first_page(self) -> None:
        wizard = RecipientWizard()
        group = wizard.login_page.credentials_group
        wizard.show()
        self.app.processEvents()

        self.assertIs(group.parentWidget(), wizard.files_page)
        self.assertEqual(wizard.files_page.main_layout.indexOf(group), 0)
        self.assertEqual(wizard.login_page.main_layout.indexOf(group), -1)
        self.assertTrue(group.isVisible())
        self.assertTrue(all(
            wizard.files_page.isAncestorOf(field) and field.isVisible()
            for field in (
                wizard.login_page.national_code,
                wizard.login_page.password,
                wizard.login_page.legal_identity,
                wizard.login_page.otp,
            )
        ))
        wizard.close()

    def test_home_navigation_button_returns_to_first_page(self) -> None:
        wizard = RecipientWizard()
        wizard.setStartId(wizard.content_page_id)
        wizard.restart()
        self.assertEqual(wizard.currentId(), wizard.content_page_id)

        wizard.button(QWizard.WizardButton.CustomButton1).click()

        self.assertEqual(wizard.currentId(), wizard.files_page_id)
        self.assertEqual(wizard.startId(), wizard.files_page_id)

    def test_preprocessing_shows_navigation_processing_feedback(self) -> None:
        wizard = RecipientWizard()
        candidate = RecipientCandidate(source_path=Path("sample.docx"))
        wizard.review_page.set_candidates((candidate,))
        next_button = wizard.button(QWizard.WizardButton.NextButton)

        def preprocess(source, lookup_dir):
            self.assertEqual(source, (candidate,))
            self.assertEqual(lookup_dir, wizard._lookup_dir)
            self.assertEqual(next_button.text(), "در حال پردازش...")
            self.assertEqual(
                QApplication.overrideCursor().shape(),
                Qt.CursorShape.WaitCursor,
            )
            return source

        with patch(
            "sana_declaration_uploader.desktop.preprocess_candidates",
            side_effect=preprocess,
        ):
            wizard._page_changed(wizard.preprocessing_page_id)

        self.assertEqual(next_button.text(), "بعدی")
        self.assertIsNone(QApplication.overrideCursor())
        self.assertEqual(
            wizard.preprocessing_page.candidates()[0].source_path,
            candidate.source_path,
        )
        self.assertEqual(wizard._preprocess_source, (candidate,))

    def test_preprocessing_restores_navigation_feedback_after_error(self) -> None:
        wizard = RecipientWizard()
        wizard.review_page.set_candidates(
            (RecipientCandidate(source_path=Path("sample.docx")),)
        )
        next_button = wizard.button(QWizard.WizardButton.NextButton)

        with (
            patch(
                "sana_declaration_uploader.desktop.preprocess_candidates",
                side_effect=RuntimeError("test error"),
            ),
            self.assertRaisesRegex(RuntimeError, "test error"),
        ):
            wizard._page_changed(wizard.preprocessing_page_id)

        self.assertEqual(next_button.text(), "بعدی")
        self.assertIsNone(QApplication.overrideCursor())

    def test_other_synchronous_page_preparation_shows_feedback(self) -> None:
        wizard = RecipientWizard()
        next_button = wizard.button(QWizard.WizardButton.NextButton)
        observed = []

        def record_feedback(*_args, **_kwargs):
            observed.append((
                next_button.text(),
                QApplication.overrideCursor().shape(),
            ))
            return ()

        with patch.object(
            wizard.content_page,
            "set_candidates",
            side_effect=record_feedback,
        ):
            wizard._page_changed(wizard.content_page_id)

        with patch(
            "sana_declaration_uploader.desktop._build_desktop_drafts",
            side_effect=record_feedback,
        ):
            wizard._page_changed(wizard.login_page_id)

        self.assertEqual(observed, [
            ("در حال پردازش...", Qt.CursorShape.WaitCursor),
            ("در حال پردازش...", Qt.CursorShape.WaitCursor),
        ])
        self.assertEqual(next_button.text(), "بعدی")
        self.assertIsNone(QApplication.overrideCursor())

    def test_back_button_keeps_its_position_on_the_last_page(self) -> None:
        positions = []
        for page_name in ("content_page_id", "login_page_id"):
            wizard = RecipientWizard()
            wizard.setStartId(getattr(wizard, page_name))
            wizard.show()
            self.app.processEvents()
            positions.append(
                wizard.button(QWizard.WizardButton.BackButton).geometry().x()
            )
            wizard.close()

        self.assertEqual(positions[0], positions[1])

    def test_pages_have_bold_titles_guidance_and_organizational_style(self) -> None:
        wizard = RecipientWizard()

        self.assertTrue(wizard.files_page.title().startswith("<b>"))
        self.assertTrue(wizard.review_page.title().startswith("<b>"))
        self.assertTrue(wizard.preprocessing_page.title().startswith("<b>"))
        self.assertTrue(wizard.content_page.title().startswith("<b>"))
        self.assertTrue(wizard.login_page.title().startswith("<b>"))
        guidance = wizard.findChildren(QLabel, "Guidance")
        self.assertEqual(len(guidance), 5)
        self.assertTrue(all(label.wordWrap() for label in guidance))
        self.assertIn("#1769AA", wizard.styleSheet())
        self.assertIn("alternate-background-color: #E9EFF5", wizard.styleSheet())
        self.assertIn(
            "حذف ردیف",
            [button.text() for button in wizard.review_page.findChildren(QPushButton)],
        )

    def test_light_form_fields_use_explicit_readable_text_colors(self) -> None:
        wizard = RecipientWizard()
        stylesheet = wizard.styleSheet()

        field_style = stylesheet.split(
            "QLineEdit, QTextEdit, QComboBox {", 1
        )[1].split("}", 1)[0]
        self.assertIn("background-color: #FFFFFF", field_style)
        self.assertIn("color: #1F2937", field_style)
        self.assertIn("selection-background-color: #B9D7EE", field_style)
        self.assertIn("selection-color: #102F49", field_style)

        table_style = stylesheet.split(
            "QListWidget, QTableWidget {", 1
        )[1].split("}", 1)[0]
        self.assertIn("background-color: #FFFFFF", table_style)
        self.assertIn("color: #1F2937", table_style)
        self.assertEqual(
            wizard.files_page.findChildren(QLabel, "FieldLabel")[0].text(),
            "<b>گزارش اظهارنامه‌های ثبت‌شده</b>",
        )

    def test_last_page_has_read_only_copyable_python_output(self) -> None:
        wizard = RecipientWizard()
        output = wizard.login_page.python_output

        output.setPlainText("traceback sample")
        self.assertTrue(output.isReadOnly())
        self.assertEqual(output.toPlainText(), "traceback sample")
        self.assertTrue(
            output.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
        )

    def test_last_page_status_tab_tracks_each_source_recipient(self) -> None:
        page = RecipientWizard().login_page
        source = Path("shared.docx")
        drafts = (
            DeclarationDraft(
                Path("."),
                {
                    "recipient_first_name": "علی",
                    "recipient_last_name": "احمدی",
                    "declaration_subject": "موضوع اول",
                },
                source_path=source,
                source_recipient_ordinal=1,
            ),
            DeclarationDraft(
                Path("."),
                {
                    "recipient_first_name": "رضا",
                    "recipient_last_name": "کریمی",
                    "declaration_subject": "موضوع دوم",
                },
                source_path=source,
                source_recipient_ordinal=2,
            ),
        )

        page.set_operation_drafts(drafts, reset=True)
        page.update_operation_status({
            "source_path": str(source.resolve()),
            "source_recipient_ordinal": 1,
            "stage": "petition",
            "state": "success",
            "tracking_code": "T-FIRST",
        })
        page.update_operation_status({
            "source_path": str(source.resolve()),
            "source_recipient_ordinal": 2,
            "stage": "attachment",
            "state": "unknown",
            "completed": 1,
            "total": 2,
            "message": "نیازمند بررسی دستی",
        })
        page.update_operation_status({
            "source_path": str(source.resolve()),
            "source_recipient_ordinal": 1,
            "stage": "attachment_count",
            "state": "success",
            "attachment_count": 0,
            "attachment_count_checked_at": "1405/07/27 10:30",
        })
        page.update_operation_status({
            "source_path": str(source.resolve()),
            "source_recipient_ordinal": 2,
            "stage": "attachment_count",
            "state": "failed",
            "message": "تعداد ضمائم از ثنا دریافت نشد.",
        })

        self.assertEqual(page.output_tabs.tabText(0), "وضعیت اظهارنامه‌ها")
        self.assertEqual(page.output_tabs.tabText(1), "گزارش ثبت")
        self.assertEqual(page.output_tabs.tabText(2), "گزارش فنی")
        self.assertEqual(page.output_tabs.currentIndex(), 0)
        self.assertEqual(page.status_table.rowCount(), 2)
        tracking_column = page.STATUS_HEADERS.index("کد رهگیری")
        petition_column = page.STATUS_HEADERS.index("وضعیت اظهارنامه")
        attachment_column = page.STATUS_HEADERS.index("وضعیت پیوست")
        count_column = page.STATUS_HEADERS.index("تعداد ضمائم در ثنا")
        self.assertEqual(page.status_table.item(0, tracking_column).text(), "T-FIRST")
        self.assertEqual(page.status_table.item(0, petition_column).text(), "✓ موفق")
        self.assertEqual(
            page.status_table.item(1, attachment_column).text(),
            "؟ نیازمند بررسی 1 از 2",
        )
        self.assertEqual(page.status_table.item(0, count_column).text(), "0")
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("توضیح")
            ).text(),
            "",
        )
        self.assertEqual(
            page.status_table.item(1, count_column).text(), "✕ ناموفق"
        )
        self.assertEqual(
            page.status_table.item(
                1, page.STATUS_HEADERS.index("توضیح")
            ).text(),
            "تعداد ضمائم از ثنا دریافت نشد.",
        )
        self.assertIn(
            "1405/07/27 10:30",
            page.status_table.item(0, count_column).toolTip(),
        )
        self.assertEqual(
            page.status_table.item(0, count_column).foreground().color().name(),
            "#247a3d",
        )

        page.append_output("خطای نمونه", level="error")
        self.assertEqual(page.output_tabs.tabText(1), "گزارش ثبت")
        self.assertEqual(
            page.output_tabs.tabText(2), "گزارش فنی — دارای خطا"
        )

    def test_last_page_copies_selected_status_rows_for_excel_and_word(self) -> None:
        page = RecipientWizard().login_page
        drafts = (
            DeclarationDraft(
                Path("."),
                {
                    "recipient_first_name": "علی",
                    "recipient_last_name": "احمدی",
                    "declaration_subject": "موضوع اول",
                },
                source_path=Path("first.docx"),
            ),
            DeclarationDraft(
                Path("."),
                {
                    "recipient_first_name": "رضا",
                    "recipient_last_name": "کریمی",
                    "declaration_subject": "موضوع دوم",
                },
                source_path=Path("second.docx"),
            ),
        )
        page.set_operation_drafts(drafts, reset=True)
        page.status_table.setRangeSelected(
            QTableWidgetSelectionRange(
                0, 0, 1, page.status_table.columnCount() - 1
            ),
            True,
        )

        with patch.object(QMessageBox, "information") as information:
            page.copy_status_button.click()

        mime_data = QApplication.clipboard().mimeData()
        lines = mime_data.text().splitlines()
        self.assertEqual(lines[0].split("\t"), list(page.STATUS_HEADERS))
        self.assertIn("علی احمدی", lines[1])
        self.assertIn("رضا کریمی", lines[2])
        self.assertTrue(mime_data.hasHtml())
        self.assertIn('<table dir="rtl"', mime_data.html())
        self.assertIn("<th>نام مخاطب</th>", mime_data.html())
        self.assertEqual(
            page.status_table.selectionMode(),
            QAbstractItemView.SelectionMode.ExtendedSelection,
        )
        self.assertEqual(
            page.copy_status_shortcut.context(),
            Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )
        information.assert_called_once()
        self.assertIn("2 ردیف کپی شد", information.call_args.args[2])
        self.assertIn("Word یا Excel", information.call_args.args[2])
        self.assertEqual(page.status_message.text(), information.call_args.args[2])
        QApplication.clipboard().clear()

    def test_last_page_copy_button_explains_missing_selection(self) -> None:
        page = RecipientWizard().login_page

        with patch.object(QMessageBox, "information") as information:
            page.copy_status_button.click()

        information.assert_called_once()
        self.assertIn("ابتدا یک یا چند ردیف", information.call_args.args[2])

    def test_last_page_shows_queue_feedback_in_ghost_message(self) -> None:
        page = RecipientWizard().login_page
        page.set_operation_drafts((), reset=True)

        self.assertEqual(page.status_message.objectName(), "GhostMessage")
        self.assertEqual(page.status_message.text(), "0 اظهارنامه در صف نمایش داده شد.")

    def test_sana_fetch_buttons_have_clear_names(self) -> None:
        report = RecipientWizard().files_page.registration_report

        self.assertEqual(report.recent_refresh_button.text(), "واکشی لیست از ثنا")
        self.assertEqual(report.review_button.text(), "واکشی یک ردیف از ثنا")

    def test_file_buttons_have_large_green_add_and_red_delete_actions(self) -> None:
        wizard = RecipientWizard()
        page = wizard.files_page
        add_button = page.findChild(QPushButton, "AddFileButton")
        delete_button = page.findChild(QPushButton, "DeleteFileButton")

        self.assertIsNotNone(add_button)
        self.assertIsNotNone(delete_button)
        self.assertFalse(add_button.icon().isNull())
        self.assertFalse(delete_button.icon().isNull())
        self.assertEqual(add_button.iconSize(), QSize(28, 28))
        self.assertEqual(delete_button.iconSize(), QSize(28, 28))
        stylesheet = wizard.styleSheet()
        self.assertIn("QPushButton#AddFileButton", stylesheet)
        self.assertIn("QPushButton#DeleteFileButton", stylesheet)

    def test_first_page_keeps_file_guidance_in_a_compact_tooltip(self) -> None:
        page = RecipientWizard().files_page

        self.assertNotIn("\n", page.subTitle())
        self.assertLess(len(page.subTitle()), 100)
        self.assertIn("راهنما", page.files_label.text())
        self.assertIn("قبل از ادامه بررسی و اصلاح کنید", page.files_label.toolTip())
        self.assertEqual(page.registration_report.table.minimumHeight(), 100)
        self.assertLessEqual(page.main_layout.spacing(), 6)

    def test_security_warning_is_kept_in_the_remember_checkbox_tooltip(self) -> None:
        page = RecipientWizard().login_page

        self.assertIn("هشدار امنیتی", page.remember_credentials.toolTip())
        self.assertIn("فایل JSON", page.remember_credentials.toolTip())
        self.assertFalse(any(
            label.objectName() == "Guidance"
            and "هشدار امنیتی" in label.text()
            for label in page.credentials_group.findChildren(QLabel)
        ))

    def test_refreshing_existing_status_row_does_not_reinsert_items(self) -> None:
        page = RecipientWizard().login_page
        draft = DeclarationDraft(
            Path("."),
            {
                "recipient_first_name": "علی",
                "recipient_last_name": "احمدی",
                "declaration_subject": "موضوع اول",
            },
            source_path=Path("shared.docx"),
        )
        page.set_operation_drafts((draft,), reset=True)

        with patch.object(
            page.status_table,
            "setItem",
            wraps=page.status_table.setItem,
        ) as set_item:
            page.set_operation_drafts(
                (draft,),
                reset=False,
                tracking_codes={page._draft_status_key(draft): "T-UPDATED"},
            )

        set_item.assert_not_called()
        self.assertEqual(page.status_table.rowCount(), 1)
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("کد رهگیری")
            ).text(),
            "T-UPDATED",
        )

    def test_blue_action_shows_and_scrolls_to_first_ready_row(self) -> None:
        page = RecipientWizard().login_page
        old_draft = DeclarationDraft(
            Path("."), {}, source_path=Path("old.docx")
        )
        ready_drafts = (
            DeclarationDraft(Path("."), {}, source_path=Path("ready-one.docx")),
            DeclarationDraft(Path("."), {}, source_path=Path("ready-two.docx")),
        )
        page.set_operation_drafts((old_draft,), reset=True)
        page.set_operation_drafts(ready_drafts, reset=False)
        page.output_tabs.setCurrentWidget(page.python_output)

        with (
            patch.object(page.status_table, "scrollToItem") as scroll,
            patch.object(page.status_table, "setFocus") as focus,
        ):
            page.show_ready_operation_rows(ready_drafts)

        self.assertIs(page.output_tabs.currentWidget(), page.status_table)
        self.assertEqual(page.status_table.currentRow(), 1)
        scroll.assert_called_once_with(
            page.status_table.item(1, 0),
            QAbstractItemView.ScrollHint.PositionAtTop,
        )
        focus.assert_called_once_with(Qt.FocusReason.OtherFocusReason)

    def test_first_status_tab_refreshes_from_saved_registration_result(self) -> None:
        with TemporaryDirectory() as directory:
            source_dir = Path(directory)
            source_path = source_dir / "sample.docx"
            draft = DeclarationDraft(
                source_dir,
                {},
                attachments=(Attachment(
                    source_dir / "attachment.pdf", "عنوان", "سایر ضمائم"
                ),),
                source_path=source_path,
            )
            save_verified_result(draft, UploadResult("success", "T-SAVED"))
            save_attachment_count(draft, "T-SAVED", 1)
            wizard = RecipientWizard()
            wizard._api_drafts = [draft]
            wizard.login_page.set_operation_drafts((draft,), reset=True)

            wizard._refresh_operation_status_from_saved_results()

            table = wizard.login_page.status_table
            self.assertEqual(
                table.item(
                    0, wizard.login_page.STATUS_HEADERS.index("کد رهگیری")
                ).text(),
                "T-SAVED",
            )
            self.assertEqual(
                table.item(
                    0, wizard.login_page.STATUS_HEADERS.index("وضعیت اظهارنامه")
                ).data(Qt.ItemDataRole.UserRole),
                "success",
            )
            self.assertEqual(
                table.item(
                    0, wizard.login_page.STATUS_HEADERS.index("وضعیت پیوست")
                ).data(Qt.ItemDataRole.UserRole),
                "success",
            )
            self.assertEqual(
                table.item(
                    0, wizard.login_page.STATUS_HEADERS.index("تعداد ضمائم در ثنا")
                ).text(),
                "1",
            )

    def test_entering_last_page_prepares_status_rows_before_execution(self) -> None:
        wizard = RecipientWizard()
        draft = DeclarationDraft(
            Path("."),
            {
                "recipient_first_name": "نام",
                "recipient_last_name": "نمونه",
                "declaration_subject": "موضوع نمونه",
            },
            source_path=Path("input.docx"),
        )
        wizard.login_page.status_table.insertRow(0)
        wizard.login_page.status_table.setItem(0, 0, QTableWidgetItem("قدیمی"))
        wizard.login_page.output_tabs.setCurrentWidget(
            wizard.login_page.registration_report
        )

        with (
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(draft,),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                return_value={
                    "tracking_code": "TRACK-SAVED",
                    "registered_at": "1405/07/26",
                    "attachment_count": 3,
                    "attachment_count_checked_at": "1405/07/27 11:00",
                },
            ),
        ):
            wizard._page_changed(wizard.login_page_id)

        page = wizard.login_page
        self.assertIs(page.output_tabs.currentWidget(), page.status_table)
        self.assertEqual(page.status_table.rowCount(), 1)
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("نام مخاطب")
            ).text(),
            "نام نمونه",
        )
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("وضعیت اظهارنامه")
            ).text(),
            "✓ موفق",
        )
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("کد رهگیری")
            ).text(),
            "TRACK-SAVED",
        )
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("تعداد ضمائم در ثنا")
            ).text(),
            "3",
        )
        self.assertEqual(
            page.status_table.item(
                0, page.STATUS_HEADERS.index("وضعیت اظهارنامه")
            ).foreground().color().name(),
            "#247a3d",
        )

    def test_last_page_log_is_colored_numbered_and_traceable(self) -> None:
        page = RecipientWizard().login_page
        page.start_log()
        page.append_output("مرحله جاری", level="progress")
        page.append_output("مرحله موفق", level="success")
        page.append_output("هشدار نمونه", level="warning")
        page.append_output("خطای نمونه", level="error")
        page.append_output("Traceback\nValueError", level="debug")

        text = page.python_output.toPlainText()
        html = page.python_output.toHtml().lower()
        self.assertRegex(text, r"RUN-\d{8}-\d{6}-\d{3}")
        self.assertIn("[#001]", text)
        self.assertIn("[#006]", text)
        for label in (
            "[اطلاعات]", "[در حال اجرا]", "[موفق]", "[هشدار]",
            "[خطا]", "[جزئیات فنی]",
        ):
            self.assertIn(label, text)
        for color in ("#e8f1fb", "#e6f7fa", "#e8f6ec", "#fff4dd", "#fdebec"):
            self.assertIn(f'bgcolor="{color}"', html)
        self.assertIn("dir='rtl'", html)
        self.assertIn("consolas", html)

    def test_last_page_log_escapes_markup_and_redacts_credentials(self) -> None:
        page = RecipientWizard().login_page
        page.national_code.setText("0012345678")
        page.password.setText("secret-password")
        page.legal_identity.setText("legal-secret")
        page.otp.setText("otp-secret")
        page.start_log()
        page.append_output(
            "<b>خطا</b> 0012345678 secret-password legal-secret otp-secret",
            level="error",
        )

        text = page.python_output.toPlainText()
        self.assertIn("<b>خطا</b>", text)
        self.assertEqual(text.count("[حذف‌شده]"), 4)
        for secret in (
            "0012345678", "secret-password", "legal-secret", "otp-secret",
        ):
            self.assertNotIn(secret, text)

    def test_file_page_shows_loaded_file_count(self) -> None:
        with TemporaryDirectory() as directory:
            first = Path(directory) / "one.docx"
            second = Path(directory) / "two.docx"
            first.write_bytes(b"test")
            second.write_bytes(b"test")
            page = RecipientWizard().files_page

            page._add_paths((first, second))

            self.assertEqual(
                page.file_count_label.text(), "تعداد فایل‌های بارگذاری‌شده: 2"
            )

    def test_file_page_reopens_last_selected_source_directory(self) -> None:
        with TemporaryDirectory() as directory:
            source_directory = Path(directory) / "documents"
            source_directory.mkdir()
            source = source_directory / "input.docx"
            source.write_bytes(b"test")
            with (
                patch(
                    "sana_declaration_uploader.desktop._load_last_source_directory",
                    return_value=source_directory,
                ),
                patch(
                    "sana_declaration_uploader.desktop._save_last_source_directory"
                ) as save,
                patch(
                    "sana_declaration_uploader.desktop.QFileDialog.getOpenFileNames",
                    return_value=([str(source)], ""),
                ) as choose,
            ):
                page = RecipientWizard().files_page
                page._choose_files()

        self.assertEqual(choose.call_args.args[2], str(source_directory))
        save.assert_called_once_with(source_directory.resolve())
        self.assertEqual(page.selected_paths(), [source.resolve()])

    def test_last_source_directory_is_saved_and_loaded(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source_directory = root / "documents"
            source_directory.mkdir()
            settings_path = root / "file-selection.json"

            _save_last_source_directory(source_directory, settings_path)

            self.assertEqual(
                _load_last_source_directory(settings_path),
                source_directory.resolve(),
            )

    def test_review_edits_are_preserved_for_preprocessing(self) -> None:
        page = RecipientReviewPage()
        page.set_candidates((RecipientCandidate(
            source_path=Path("input.pdf"),
            full_name="نام اولیه",
            job_title="کارمند",
            address="نشانی اولیه",
        ),))

        page.table.item(0, page.HEADERS.index("آدرس")).setText("نشانی اصلاح‌شده")

        candidate = page.candidates()[0]
        self.assertEqual(candidate.job_title, "کارمند")
        self.assertEqual(candidate.address, "نشانی اصلاح‌شده")

        page.set_candidates(page.candidates())
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("آدرس")).text(),
            "نشانی اصلاح‌شده",
        )

    def test_review_rows_can_be_removed_by_selection_or_row_button(self) -> None:
        page = RecipientReviewPage()
        page.set_candidates((
            RecipientCandidate(source_path=Path("one.docx"), full_name="شخص اول"),
            RecipientCandidate(source_path=Path("two.docx"), full_name="شخص دوم"),
            RecipientCandidate(source_path=Path("three.docx"), full_name="شخص سوم"),
        ))

        page.table.selectRow(0)
        page._remove_selected()
        self.assertEqual(
            [candidate.full_name for candidate in page.candidates()],
            ["شخص دوم", "شخص سوم"],
        )

        button = page.table.cellWidget(
            0, page.HEADERS.index("حذف")
        ).findChild(QPushButton, "TableIconButton")
        button.click()
        self.assertEqual(
            [candidate.full_name for candidate in page.candidates()],
            ["شخص سوم"],
        )

    def test_returning_to_file_page_reloads_removed_rows(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "input.docx"
            source.write_bytes(b"test")
            candidates = (
                RecipientCandidate(source_path=source, full_name="شخص اول"),
                RecipientCandidate(source_path=source, full_name="شخص دوم"),
            )
            wizard = RecipientWizard()
            wizard.files_page._add_paths((source,))
            wizard._loaded_paths = (source.resolve(),)
            wizard._preprocess_source = candidates
            wizard.review_page.set_candidates(candidates[1:])

            wizard._page_changed(wizard.files_page_id)
            with patch(
                "sana_declaration_uploader.desktop.extract_recipients",
                return_value=candidates,
            ) as extract:
                wizard._page_changed(wizard.review_page_id)
                self._wait_for_background(wizard)

            extract.assert_called_once_with([source.resolve()])
            self.assertEqual(
                [candidate.full_name for candidate in wizard.review_page.candidates()],
                ["شخص اول", "شخص دوم"],
            )
            self.assertEqual(wizard._preprocess_source, ())

    def test_file_extraction_runs_without_blocking_the_ui_thread(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "input.docx"
            source.write_bytes(b"test")
            wizard = RecipientWizard()
            wizard.files_page._add_paths((source,))
            started = threading.Event()
            release = threading.Event()

            def extract(_paths):
                started.set()
                release.wait(2)
                return (RecipientCandidate(
                    source_path=source,
                    full_name="نام نمونه",
                ),)

            with patch(
                "sana_declaration_uploader.desktop.extract_recipients",
                side_effect=extract,
            ):
                wizard._page_changed(wizard.review_page_id)
                self.assertTrue(started.wait(1))
                self.assertIsNotNone(wizard._background_thread)
                self.assertFalse(
                    wizard.button(QWizard.WizardButton.NextButton).isEnabled()
                )
                release.set()
                self._wait_for_background(wizard)

            self.assertEqual(
                wizard.review_page.candidates()[0].full_name,
                "نام نمونه",
            )

    def test_last_page_keeps_essential_buttons_with_beginner_tooltips(self) -> None:
        wizard = RecipientWizard()
        wizard.setStartId(wizard.login_page_id)
        wizard.show()
        self.app.processEvents()
        page = wizard.login_page

        self.assertFalse(hasattr(page, "test_login_button"))
        self.assertEqual(
            page.api_test_button.text(),
            "ثبت اظهارنامه، افزودن پیوست و امضای شخص",
        )
        self.assertEqual(page.api_test_button.objectName(), "PrimaryButton")
        self.assertTrue(page.api_test_button.toolTip())
        self.assertFalse(page.api_test_button.isHidden())
        self.assertTrue(page.attach_existing_button.text().startswith("فقط افزودن"))
        self.assertEqual(
            page.attach_existing_button.objectName(),
            "SuccessButton",
        )
        self.assertEqual(page.refresh_counts_button.objectName(), "SecondaryButton")
        self.assertIn("هیچ ثبت یا آپلودی", page.refresh_counts_button.toolTip())
        self.assertFalse(hasattr(page, "api_template_button"))
        self.assertEqual(page.close_browser_button.text(), "بستن نشست ثنا")
        self.assertEqual(page.close_browser_button.objectName(), "SessionButton")
        self.assertTrue(page.close_browser_button.toolTip())
        self.assertTrue(page.close_browser_button.isHidden())
        session_style = page.window().styleSheet().split(
            "QPushButton#SessionButton {", 1
        )[1].split("}", 1)[0]
        self.assertIn("background-color: #C65D13", session_style)
        self.assertEqual(page.exit_button.text(), "خروج از برنامه")
        self.assertEqual(page.exit_button.objectName(), "ExitButton")
        self.assertTrue(page.exit_button.toolTip())
        self.assertFalse(page.exit_button.isHidden())
        self.assertTrue(page.stop_button.toolTip())
        self.assertTrue(page.stop_button.isHidden())
        for button in (
            page.api_test_button,
            page.attach_existing_button,
            page.refresh_counts_button,
            page.close_browser_button,
            page.exit_button,
            page.stop_button,
        ):
            self.assertGreaterEqual(page.action_row.indexOf(button), 0)
        visible_buttons = (
            page.api_test_button,
            page.attach_existing_button,
            page.refresh_counts_button,
            page.exit_button,
        )
        self.assertEqual(len({button.geometry().y() for button in visible_buttons}), 1)
        self.assertFalse(hasattr(page, "primary_action_group"))
        self.assertFalse(hasattr(page, "existing_attachment_group"))
        self.assertFalse(hasattr(page, "advanced_group"))
        self.assertFalse(hasattr(page, "final_registration_warning"))
        self.assertEqual(
            [
                label for label in page.findChildren(QLabel)
                if label.objectName() == "ActionHint"
            ],
            [],
        )
        wizard._exit_requested = True
        wizard.close()

    def test_first_page_places_all_credential_fields_on_one_row(self) -> None:
        wizard = RecipientWizard()
        wizard.show()
        self.app.processEvents()

        page = wizard.login_page
        fields = (
            page.national_code,
            page.password,
            page.legal_identity,
            page.otp,
        )
        field_y_positions = {
            field.mapToGlobal(field.rect().topLeft()).y() for field in fields
        }

        self.assertEqual(len(field_y_positions), 1)
        self.assertTrue(all(field.isVisible() for field in fields))
        wizard.close()

    def test_preprocessing_location_edits_survive_reloading_the_same_rows(self) -> None:
        wizard = RecipientWizard()
        page = wizard.preprocessing_page
        page.set_candidates((RecipientCandidate(
            source_path=Path("input.pdf"),
            full_name="نام نمونه",
            job_title="کارمند",
            city="تهران",
        ),))

        page.table.item(0, page.HEADERS.index("شهر")).setText("ری")
        page.table.item(0, page.HEADERS.index("کد شهر")).setText("123")

        page.set_candidates(page.candidates())

        for header, expected in (
            ("شهر", "ری"),
            ("کد شهر", "123"),
        ):
            self.assertEqual(
                page.table.item(0, page.HEADERS.index(header)).text(),
                expected,
            )

    def test_preprocessing_page_shows_codes_and_review_status(self) -> None:
        wizard = RecipientWizard()
        candidate = RecipientCandidate(
            source_path=Path("input.pdf"),
            full_name="نمونه",
            province="استان تهران",
            province_code="23",
            issues=("court_unit_unresolved",),
        )

        wizard.preprocessing_page.set_candidates((candidate,))

        table = wizard.preprocessing_page.table
        self.assertEqual(
            table.item(
                0, wizard.preprocessing_page.HEADERS.index("نام شخص")
            ).text(),
            "نمونه",
        )
        self.assertEqual(
            table.item(0, wizard.preprocessing_page.HEADERS.index("کد استان")).text(),
            "23",
        )
        for header in ("شغل", "کد شغل"):
            self.assertFalse(
                table.item(0, wizard.preprocessing_page.HEADERS.index(header)).flags()
                & Qt.ItemFlag.ItemIsEditable
            )
        self.assertEqual(
            table.item(
                0, wizard.preprocessing_page.HEADERS.index("وضعیت")
            ).text(),
            "نیازمند تکمیل",
        )

    def test_preprocessing_page_shows_previous_tracking_code_date_and_color(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "input.docx"
            (source / "results.json").write_text(json.dumps({
                "schema_version": 1,
                "declarations": {
                    "input.docx": {"registrations": [{
                        "tracking_code": "1405111222333444",
                        "registered_at": "2026-10-16T10:20:00+03:30",
                    }]}
                },
            }), encoding="utf-8")
            page = PreprocessingPage()
            page.set_candidates((RecipientCandidate(source_path=source_path),))

            code = page.table.item(0, page.HEADERS.index("کد رهگیری"))
            registered = page.table.item(0, page.HEADERS.index("تاریخ ثبت"))
            self.assertEqual(code.text(), "1405111222333444")
            self.assertEqual(registered.text(), "1405/07/24")
            self.assertEqual(code.background().color().name(), "#fff0c2")

    def test_preprocessing_page_keeps_same_file_recipients_separate(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "input.docx"
            candidates = (
                RecipientCandidate(
                    source_path=source_path,
                    source_recipient_ordinal=1,
                ),
                RecipientCandidate(
                    source_path=source_path,
                    source_recipient_ordinal=2,
                ),
            )
            for candidate, tracking_code in zip(
                candidates, ("T-FIRST", "T-SECOND"), strict=True
            ):
                save_verified_result(
                    DeclarationDraft(
                        source_dir=source,
                        fields={},
                        source_path=source_path,
                        source_recipient_ordinal=(
                            candidate.source_recipient_ordinal
                        ),
                    ),
                    UploadResult("success", tracking_code),
                )

            page = PreprocessingPage()
            page.set_candidates(candidates)

            code_column = page.HEADERS.index("کد رهگیری")
            self.assertEqual(
                [page.table.item(row, code_column).text() for row in range(2)],
                ["T-FIRST", "T-SECOND"],
            )

    def test_preprocessing_actions_are_rightmost_icon_buttons_with_tooltips(self) -> None:
        page = PreprocessingPage()
        page.set_candidates((RecipientCandidate(source_path=Path("sample.docx")),))

        self.assertEqual(page.HEADERS[:2], ("حذف", "بازکردن"))
        for column, tooltip in (("حذف", "حذف ردیف"), ("بازکردن", "بازکردن فایل")):
            button = page.table.cellWidget(
                0, page.HEADERS.index(column)
            ).findChild(QPushButton)
            self.assertEqual(button.toolTip(), tooltip)
            self.assertEqual(button.accessibleName(), tooltip)
            self.assertEqual(button.text(), "")

    def test_preprocessing_page_refreshes_newly_saved_tracking_result(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory)
            source_path = source / "input.docx"
            candidate = RecipientCandidate(source_path=source_path)
            page = PreprocessingPage()
            page.set_candidates((candidate,))
            save_verified_result(
                DeclarationDraft(
                    source_dir=source,
                    fields={},
                    source_path=source_path,
                ),
                UploadResult(status="success", tracking_code="1405111222333444"),
            )

            page.refresh_registration_results()

            self.assertEqual(
                page.table.item(0, page.HEADERS.index("کد رهگیری")).text(),
                "1405111222333444",
            )
            self.assertNotEqual(
                page.table.item(0, page.HEADERS.index("تاریخ ثبت")).text(),
                "نامشخص",
            )
            self.assertEqual(
                page.table.item(0, page.HEADERS.index("نام شخص"))
                .background().color().name(),
                "#fff0c2",
            )

    def test_review_uses_requested_column_order_and_numbers_every_page(self) -> None:
        wizard = RecipientWizard()

        self.assertEqual(
            [
                page.title().split("—", 1)[0].replace("<b>", "").strip()
                for page in (
                    wizard.files_page,
                    wizard.review_page,
                    wizard.preprocessing_page,
                    wizard.content_page,
                    wizard.login_page,
                )
            ],
            [f"مرحله {number} از ۵" for number in "۱۲۳۴۵"],
        )
        self.assertEqual(wizard.review_page.HEADERS, (
            "حذف", "بازکردن", "نام فایل مرتبط", "تاریخ اظهارنامه مرتبط",
            "تعداد روز گذشته از آن تاریخ", "کد رهگیری", "تاریخ ثبت",
            "نام و نام خانوادگی", "نام پدر", "کد ملی", "شماره اظهارنامه",
            "نام", "نام خانوادگی", "آدرس", "شاهد استخراج",
        ))
        self.assertTrue(wizard.review_page.table.isSortingEnabled())
        self.assertFalse(wizard.review_page.table.wordWrap())
        self.assertEqual(
            wizard.review_page.table.columnWidth(
                wizard.review_page.HEADERS.index("آدرس")
            ),
            520,
        )
        self.assertEqual(
            wizard.review_page.table.columnWidth(
                wizard.review_page.HEADERS.index("شاهد استخراج")
            ),
            660,
        )
        self.assertLess(
            wizard.review_page.table.columnWidth(
                wizard.review_page.HEADERS.index("نام پدر")
            ),
            wizard.review_page.table.columnWidth(
                wizard.review_page.HEADERS.index("نام و نام خانوادگی")
            ),
        )
        for removed in ("شماره ابلاغیه", "شغل", "کد پرسنلی"):
            self.assertNotIn(removed, wizard.review_page.HEADERS)

    def test_review_opens_source_and_displays_date_left_to_right(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "input.docx"
            source.write_bytes(b"test")
            page = RecipientReviewPage()
            page.set_candidates((RecipientCandidate(
                source_path=source,
                full_name="نام نمونه",
                related_declaration_date="1405/01/02",
            ),))

            date_item = page.table.item(
                0, page.HEADERS.index("تاریخ اظهارنامه مرتبط")
            )
            self.assertEqual(date_item.text(), "1405/01/02")
            self.assertTrue(
                date_item.textAlignment() & Qt.AlignmentFlag.AlignLeft
            )
            self.assertIsNone(page.table.cellWidget(
                0, page.HEADERS.index("تاریخ اظهارنامه مرتبط")
            ))
            self.assertIsInstance(
                page.table.item(
                    0, page.HEADERS.index("تعداد روز گذشته از آن تاریخ")
                ).data(Qt.ItemDataRole.DisplayRole),
                int,
            )
            with patch(
                "sana_declaration_uploader.desktop.QDesktopServices.openUrl"
            ) as open_url:
                page.table.cellWidget(
                    0, page.HEADERS.index("بازکردن")
                ).findChild(QPushButton, "TableIconButton").click()

            open_url.assert_called_once()

    def test_review_splits_long_full_name_before_compound_family_name(self) -> None:
        page = RecipientReviewPage()
        page.set_candidates((RecipientCandidate(
            source_path=Path("sample.docx"),
            full_name="مریم شمسیان جهان بخش",
        ),))

        self.assertEqual(page.table.item(0, page.HEADERS.index("نام")).text(), "مریم")
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("نام خانوادگی")).text(),
            "شمسیان جهان بخش",
        )

    def test_review_row_actions_use_compact_accessible_icons(self) -> None:
        page = RecipientReviewPage()
        page.set_candidates((RecipientCandidate(
            source_path=Path("input.docx"),
            full_name="نام نمونه",
        ),))

        for header, label in (
            ("حذف", "حذف ردیف"),
            ("بازکردن", "بازکردن فایل"),
        ):
            button = page.table.cellWidget(
                0, page.HEADERS.index(header)
            ).findChild(QPushButton, "TableIconButton")
            self.assertEqual(button.text(), "")
            self.assertEqual(button.toolTip(), label)
            self.assertEqual(button.accessibleName(), label)
            self.assertFalse(button.icon().isNull())
            self.assertEqual(button.iconSize(), QSize(14, 14))
            self.assertEqual(button.maximumSize(), QSize(24, 24))

    def test_review_normalizes_and_sorts_related_dates(self) -> None:
        page = RecipientReviewPage()
        page.set_candidates((
            RecipientCandidate(
                source_path=Path("later.docx"),
                full_name="بعدی",
                related_declaration_date="10/06/1405",
            ),
            RecipientCandidate(
                source_path=Path("earlier.docx"),
                full_name="قبلی",
                related_declaration_date="۱۴۰۵/۰۱/۰۲",
            ),
        ))

        date_column = page.HEADERS.index("تاریخ اظهارنامه مرتبط")
        page.table.sortItems(date_column, Qt.SortOrder.AscendingOrder)

        self.assertEqual(page.table.item(0, date_column).text(), "1405/01/02")
        self.assertEqual(page.table.item(1, date_column).text(), "1405/06/10")
        self.assertEqual(
            _days_since_related_date("1405/01/02", today=date(2026, 10, 13)),
            205,
        )

    def test_preprocessing_edit_resolves_codes_and_row_can_be_removed(self) -> None:
        wizard = RecipientWizard()
        page = wizard.preprocessing_page
        page.set_candidates((RecipientCandidate(
            source_path=Path(__file__),
            full_name="نام نمونه",
            job_title="آزاد",
            job_code="00002",
            address=(
                "استان خوزستان - شهرستان امیدیه - شهر امیدیه - "
                "خیابان اصلی آزادی - کد پستی 1234567890"
            ),
        ),))

        with patch(
            "sana_declaration_uploader.desktop.resolve_captured_jurisdiction_fields",
            return_value={
                "notify_owner_organization_title": "حوزه قضایی شهرستان امیدیه",
                "notify_owner_organization_code": "06160",
                "notify_owner_organization_id": "court-id",
                "get_location_for_address_id": "address-id",
            },
        ):
            for header, value in (
                ("استان", "خوزستان"),
                ("شهرستان", "امیدیه"),
                ("شهر", "امیدیه"),
            ):
                page.table.item(0, page.HEADERS.index(header)).setText(value)

        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد استان")).text(), "06"
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد شهرستان")).text(), "0616"
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد شهر")).text(),
            "0616022111",
        )
        self.assertEqual(
            page.HEADERS.index("حوزه قضایی"),
            page.HEADERS.index("کد شهر") + 1,
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("حوزه قضایی")).text(),
            "حوزه قضایی شهرستان امیدیه",
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد حوزه")).text(),
            "06160",
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("خیابان اصلی")).text(),
            "آزادی",
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد پستی")).text(),
            "1234567890",
        )
        candidate = page.candidates()[0]
        self.assertEqual(candidate.province, "استان خوزستان")
        self.assertEqual(candidate.county, "شهرستان امیدیه")
        self.assertEqual(candidate.court_unit_name, "حوزه قضایی شهرستان امیدیه")
        self.assertEqual(candidate.court_unit_code, "06160")
        self.assertEqual(candidate.main_street, "آزادی")
        self.assertEqual(candidate.postal_code, "1234567890")

        address_item = page.table.item(0, page.HEADERS.index("آدرس"))
        address_item.setText("نشانی اصلاح‌شده")
        self.assertEqual(
            page.candidates()[0].address,
            "استان خوزستان - شهرستان امیدیه - شهر امیدیه - اصلاح‌شده",
        )

        with patch(
            "sana_declaration_uploader.desktop.QDesktopServices.openUrl"
        ) as open_url:
            page.table.cellWidget(
                0, page.HEADERS.index("بازکردن")
            ).findChild(QPushButton).click()
        open_url.assert_called_once()

        page.table.item(
            0, page.HEADERS.index("انتخاب")
        ).setCheckState(Qt.CheckState.Checked)
        page._remove_selected()
        self.assertEqual(page.table.rowCount(), 0)

    def test_preprocessing_limits_main_street_to_twenty_nine_characters(self) -> None:
        page = RecipientWizard().preprocessing_page
        page.set_candidates((RecipientCandidate(
            source_path=Path(__file__),
            main_street="الف" * 35,
        ),))
        street_item = page.table.item(
            0, page.HEADERS.index("خیابان اصلی")
        )

        self.assertEqual(len(street_item.text()), 29)

        street_item.setText("ب" * 35)

        self.assertEqual(street_item.text(), "ب" * 29)
        self.assertEqual(page.candidates()[0].main_street, "ب" * 29)

    def test_selecting_gachsaran_county_sets_dogonbadan_city(self) -> None:
        page = RecipientWizard().preprocessing_page
        page.set_candidates((RecipientCandidate(
            source_path=Path(__file__),
            province="استان کهگیلویه و بویر احمد",
        ),))

        page.table.item(
            0, page.HEADERS.index("شهرستان")
        ).setText("گچساران")

        self.assertEqual(
            page.table.item(0, page.HEADERS.index("شهر")).text(),
            "دوگنبدان",
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد شهر")).text(),
            "1703021515",
        )

    def test_selecting_dashtestan_county_sets_borazjan_city(self) -> None:
        page = RecipientWizard().preprocessing_page
        page.set_candidates((RecipientCandidate(
            source_path=Path(__file__),
            province="استان بوشهر",
        ),))

        page.table.item(
            0, page.HEADERS.index("شهرستان")
        ).setText("دشتستان")

        self.assertEqual(
            page.table.item(0, page.HEADERS.index("شهر")).text(),
            "برازجان",
        )
        self.assertEqual(
            page.table.item(0, page.HEADERS.index("کد شهر")).text(),
            "1803031520",
        )

    def test_clicking_a_cell_selects_its_whole_row(self) -> None:
        wizard = RecipientWizard()

        self.assertEqual(
            wizard.review_page.table.selectionBehavior(),
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        self.assertEqual(
            wizard.preprocessing_page.table.selectionBehavior(),
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        self.assertTrue(wizard.review_page.table.alternatingRowColors())
        self.assertTrue(wizard.preprocessing_page.table.alternatingRowColors())

    def test_preprocessing_delete_action_is_compact_and_right_aligned(self) -> None:
        page = PreprocessingPage()
        page.resize(900, 500)
        page.show()
        self.app.processEvents()

        button = page.findChild(QPushButton, "TableIconButton")
        self.assertIsNotNone(button)
        assert button is not None
        self.assertEqual(button.size(), QSize(24, 24))
        self.assertEqual(button.text(), "")
        self.assertEqual(button.toolTip(), "حذف ردیف")
        self.assertGreater(button.mapTo(page, button.rect().topLeft()).x(), page.width() // 2)
        page.close()

    def test_common_content_is_seeded_for_each_person_when_scope_changes(self) -> None:
        with patch(
            "sana_declaration_uploader.desktop._load_attachment_settings",
            return_value={
                "attachment_kind": "سایر دلایل و مستندات",
                "attachment_title": "",
                "attachment_number": "شماره مدرک",
                "attachment_date": "۱۴۰۵/۰۷/۲۰",
                "shared_description": "true",
                "shared_attachments": "true",
            },
        ):
            page = DeclarationContentPage()
            page.set_candidates((
                RecipientCandidate(source_path=Path("one.pdf"), full_name="شخص اول"),
                RecipientCandidate(source_path=Path("two.pdf"), full_name="شخص دوم"),
            ))
            page.description.setPlainText("شرح مشترک")

            page.shared_checkbox.setChecked(False)

            payloads = page.payloads()
            self.assertEqual(payloads[0]["description"], "شرح مشترک")
            self.assertEqual(payloads[1]["description"], "شرح مشترک")
            self.assertTrue(page.recipient_combo.isEnabled())

    def test_content_page_uses_compact_right_side_fields_and_tall_description(self) -> None:
        page = DeclarationContentPage()
        page.resize(1200, 900)
        page.show()
        self.app.processEvents()

        recipient_panel = page.recipient_combo.parentWidget()
        description_panel = page.description.parentWidget()
        attachment_panel = page.attachment_kind.parentWidget()

        self.assertIs(page.subject.parentWidget(), recipient_panel)
        self.assertGreater(recipient_panel.x(), description_panel.x())
        self.assertGreaterEqual(
            description_panel.width(), recipient_panel.width() * 2
        )
        self.assertEqual(page.description.minimumHeight(), 480)
        self.assertIs(page.attachment_number.parentWidget(), attachment_panel)
        self.assertIs(page.attachment_date.parentWidget(), attachment_panel)
        self.assertIs(page.attachment_title.parentWidget(), attachment_panel)
        self.assertLessEqual(attachment_panel.width(), page.width() // 3)
        self.assertGreater(attachment_panel.x(), page.width() // 2)

    def test_extracted_descriptions_seed_separate_recipient_content(self) -> None:
        page = DeclarationContentPage()
        page.set_candidates((
            RecipientCandidate(
                source_path=Path("one.docx"),
                full_name="شخص اول",
                declaration_subject="سایر موضوعات",
                declaration_text="شرح اول",
            ),
            RecipientCandidate(
                source_path=Path("two.docx"),
                full_name="شخص دوم",
                declaration_subject="سایر موضوعات",
                declaration_text="شرح دوم",
            ),
        ))

        self.assertFalse(page.shared_checkbox.isChecked())
        payloads = page.payloads()
        self.assertEqual(payloads[0]["description"], "شرح اول")
        self.assertEqual(payloads[1]["description"], "شرح دوم")

    def test_content_page_uses_combo_with_representation_document_default(self) -> None:
        with patch(
            "sana_declaration_uploader.desktop._load_attachment_settings",
            return_value={
                "attachment_kind": "تصویر مدرک نمایندگی",
                "attachment_title": "",
                "attachment_number": "شماره مدرک",
                "attachment_date": "۱۴۰۵/۰۷/۲۰",
                "shared_description": "true",
                "shared_attachments": "true",
            },
        ):
            page = DeclarationContentPage()

        self.assertFalse(page.attachment_kind.isEditable())
        self.assertEqual(
            page.attachment_kind.currentText(), "تصویر مدرک نمایندگی"
        )
        self.assertGreater(page.attachment_kind.count(), 1)

    def test_saved_attachment_files_are_restored_without_reselection(self) -> None:
        with TemporaryDirectory() as directory:
            attachment = Path(directory) / "representation.jpg"
            attachment.write_bytes(b"image")
            with patch(
                "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                return_value=(attachment.resolve(),),
            ):
                page = DeclarationContentPage()
                page.set_candidates((RecipientCandidate(
                    source_path=Path("input.docx"), full_name="شخص اول"
                ),))

            self.assertEqual(page._attachment_paths(), [attachment.resolve()])
            self.assertEqual(page.payloads()[0]["attachments"], (attachment.resolve(),))

    def test_choosing_attachment_immediately_persists_its_path(self) -> None:
        with TemporaryDirectory() as directory:
            attachment = Path(directory) / "representation.jpg"
            attachment.write_bytes(b"image")
            with (
                patch(
                    "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                    return_value=(),
                ),
                patch(
                    "sana_declaration_uploader.desktop.QFileDialog.getOpenFileNames",
                    return_value=([str(attachment)], ""),
                ),
                patch(
                    "sana_declaration_uploader.desktop._save_attachment_settings"
                ) as save,
            ):
                page = DeclarationContentPage()
                page.set_candidates((RecipientCandidate(
                    source_path=Path("input.docx"), full_name="شخص اول"
                ),))
                page._choose_attachments()

        self.assertEqual(
            save.call_args.kwargs["attachment_paths"], (attachment.resolve(),)
        )

    def test_next_from_content_page_informs_when_no_attachment_was_added(self) -> None:
        with (
            patch(
                "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                return_value=(),
            ),
            patch("sana_declaration_uploader.desktop._save_declaration_settings"),
            patch("sana_declaration_uploader.desktop._save_attachment_settings"),
            patch.object(QMessageBox, "information") as information,
        ):
            page = DeclarationContentPage()
            page.set_candidates((RecipientCandidate(
                source_path=Path("input.docx"), full_name="شخص نمونه"
            ),))
            page.subject.setText("موضوع نمونه")
            page.description.setPlainText("شرح نمونه")

            self.assertTrue(page.validatePage())

        information.assert_called_once()
        title, message = information.call_args.args[1:3]
        self.assertEqual(title, "پیوستی اضافه نشده است")
        self.assertIn("هیچ فایل پیوستی اضافه نشده است", message)
        self.assertIn("بدون پیوست به مرحلهٔ بعد می‌روند", message)

    def test_next_from_content_page_does_not_inform_when_attachment_exists(self) -> None:
        with (
            patch(
                "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                return_value=(),
            ),
            patch("sana_declaration_uploader.desktop._save_declaration_settings"),
            patch("sana_declaration_uploader.desktop._save_attachment_settings"),
            patch.object(QMessageBox, "information") as information,
        ):
            page = DeclarationContentPage()
            page.set_candidates((RecipientCandidate(
                source_path=Path("input.docx"), full_name="شخص نمونه"
            ),))
            page.subject.setText("موضوع نمونه")
            page.description.setPlainText("شرح نمونه")
            page.attachment_title.setText("عنوان پیوست")
            page._add_attachment(Path(__file__))

            self.assertTrue(page.validatePage())

        information.assert_not_called()

    def test_descriptions_can_differ_while_attachments_stay_shared(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch(
                "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                return_value=(),
            ),
        ):
            attachment = Path(directory) / "shared.pdf"
            attachment.write_bytes(b"%PDF-test")
            page = DeclarationContentPage()
            page.set_candidates((
                RecipientCandidate(
                    source_path=Path("one.docx"),
                    full_name="شخص اول",
                    declaration_text="شرح اول",
                ),
                RecipientCandidate(
                    source_path=Path("two.docx"),
                    full_name="شخص دوم",
                    declaration_text="شرح دوم",
                ),
            ))

            self.assertFalse(page.shared_checkbox.isChecked())
            self.assertTrue(page.shared_attachments_checkbox.isChecked())
            page._add_attachment(attachment)
            page.recipient_combo.setCurrentIndex(1)

            self.assertEqual(page.description.toPlainText(), "شرح دوم")
            self.assertIn("شخص دوم", page.active_recipient_label.text())
            self.assertEqual(page.attachment_list.count(), 1)
            page.description.setPlainText("شرح دوم اصلاح‌شده")
            page.recipient_combo.setCurrentIndex(0)

            self.assertEqual(page.description.toPlainText(), "شرح اول")
            self.assertEqual(page.attachment_list.count(), 1)
            payloads = page.payloads()
            self.assertEqual(payloads[1]["description"], "شرح دوم اصلاح‌شده")
            self.assertEqual(
                payloads[0]["attachments"], payloads[1]["attachments"]
            )

    def test_api_test_draft_contains_only_the_active_recipient(self) -> None:
        page = DeclarationContentPage()
        candidates = (
            RecipientCandidate(
                source_path=Path("one.docx"), full_name="شخص اول"
            ),
            RecipientCandidate(
                source_path=Path("two.docx"), full_name="شخص دوم"
            ),
        )
        page.set_candidates(candidates)
        page.recipient_combo.setCurrentIndex(1)
        page.subject.setText("موضوع نفر دوم")
        page.description.setPlainText("شرح نفر دوم")
        draft = DeclarationDraft(source_dir=Path("source"), fields={})

        with (
            patch(
                "sana_declaration_uploader.desktop.resolve_lookup_fields",
                return_value={
                    "province": "استان",
                    "province_id": "province-id",
                    "province_code": "province-code",
                    "county": "شهرستان",
                    "county_id": "county-id",
                    "county_code": "county-code",
                    "city": "شهر",
                    "city_id": "city-id",
                    "city_code": "city-code",
                },
            ) as resolve_locations,
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(draft,),
            ) as build_drafts,
        ):
            result = page.active_draft(Path("lookups"))

        self.assertIsNot(result, draft)
        build_drafts.assert_called_once()
        args, kwargs = build_drafts.call_args
        self.assertEqual(args[0], (candidates[1],))
        self.assertEqual(args[1][0]["subject"], "موضوع نفر دوم")
        self.assertEqual(args[1][0]["description"], "شرح نفر دوم")
        self.assertFalse(kwargs["shared"])
        resolve_locations.assert_called_once_with(
            {
                "job_title": "آزاد",
                "province": "",
                "county": "",
                "city": "",
            },
            Path("lookups"),
        )
        self.assertEqual(result.fields["city_code"], "city-code")

    def test_api_draft_rejects_location_that_was_defaulted_to_tehran(self) -> None:
        candidate = RecipientCandidate(
            source_path=Path("one.docx"),
            province="استان تهران",
            county="شهرستان تهران",
            city="تهران",
            issues=("location_defaulted",),
        )
        page = DeclarationContentPage()
        page.set_candidates((candidate,))

        with self.assertRaisesRegex(
            LookupResolutionError, "recipient_location_not_found"
        ):
            page.active_draft(Path("lookups"))

    def test_api_test_button_requires_complete_credentials(self) -> None:
        wizard = RecipientWizard()
        callback = Mock()
        wizard.login_page.api_test_callback = callback
        for field in (
            wizard.login_page.national_code,
            wizard.login_page.password,
            wizard.login_page.legal_identity,
            wizard.login_page.otp,
        ):
            field.clear()

        with patch.object(QMessageBox, "warning") as warning:
            wizard.login_page.api_test_button.click()

        callback.assert_not_called()
        warning.assert_called_once()
        self.assertIn("اطلاعات کاربری مرحلهٔ اول", warning.call_args.args[2])
        self.assertIn("کد ملی/شناسه ورود", warning.call_args.args[2])
        self.assertIn("رمز موقت (OTP)", warning.call_args.args[2])

    def test_all_login_actions_warn_before_running_with_empty_credentials(self) -> None:
        page = RecipientWizard().login_page
        actions = (
            (page.api_test_button, "api_test_callback"),
            (page.attach_existing_button, "attach_existing_callback"),
            (page.refresh_counts_button, "refresh_counts_callback"),
        )
        for field in (
            page.national_code, page.password, page.legal_identity, page.otp
        ):
            field.clear()

        for button, callback_name in actions:
            with self.subTest(button=button.text()):
                callback = Mock()
                setattr(page, callback_name, callback)
                with patch.object(QMessageBox, "warning") as warning:
                    button.click()

                callback.assert_not_called()
                warning.assert_called_once()
                self.assertIn(
                    "اطلاعات کاربری مرحلهٔ اول", warning.call_args.args[2]
                )

    def test_first_page_sana_refresh_warns_with_empty_credentials(self) -> None:
        wizard = RecipientWizard()
        for field in (
            wizard.login_page.national_code,
            wizard.login_page.password,
            wizard.login_page.legal_identity,
            wizard.login_page.otp,
        ):
            field.clear()

        with (
            patch("sana_declaration_uploader.desktop.registration_history", return_value=[]),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(wizard, "_start_background") as start_background,
        ):
            wizard.files_page.registration_report.recent_refresh_button.click()

        start_background.assert_not_called()
        warning.assert_called_once()
        self.assertIn("اطلاعات کاربری مرحلهٔ اول", warning.call_args.args[2])

    def test_api_test_button_calls_single_item_callback(self) -> None:
        wizard = RecipientWizard()
        callback = Mock()
        wizard.login_page.api_test_callback = callback
        page = wizard.login_page
        page.national_code.setText("national")
        page.password.setText("password")
        page.legal_identity.setText("identity")
        page.otp.setText("otp")

        with patch.object(page, "_save_credentials"):
            page.api_test_button.click()

        callback.assert_called_once_with(
            LoginCredentials("national", "password", "identity", "otp")
        )

    def test_api_test_button_allows_active_session_without_otp(self) -> None:
        page = RecipientWizard().login_page
        callback = Mock()
        page.api_test_callback = callback
        page.api_session_active_callback = lambda: True
        page.national_code.setText("national")
        page.password.setText("password")
        page.legal_identity.setText("identity")
        page.otp.clear()

        with patch.object(page, "_save_credentials"):
            page._test_api_registration()

        callback.assert_called_once_with(
            LoginCredentials("national", "password", "identity", "")
        )

    def test_attach_existing_button_calls_attachment_only_callback(self) -> None:
        page = RecipientWizard().login_page
        callback = Mock()
        page.attach_existing_callback = callback
        page.api_session_active_callback = lambda: True
        page.national_code.setText("national")
        page.password.setText("password")
        page.legal_identity.setText("identity")
        page.otp.clear()

        with patch.object(page, "_save_credentials"):
            page.attach_existing_button.click()

        callback.assert_called_once_with(
            LoginCredentials("national", "password", "identity", "")
        )
        self.assertIn("دوباره ثبت", page.attach_existing_button.toolTip())

    def test_refresh_counts_button_calls_read_only_callback(self) -> None:
        page = RecipientWizard().login_page
        callback = Mock()
        page.refresh_counts_callback = callback
        page.api_session_active_callback = lambda: True
        page.national_code.setText("national")
        page.password.setText("password")
        page.legal_identity.setText("identity")
        page.otp.clear()

        with patch.object(page, "_save_credentials"):
            page.refresh_counts_button.click()

        callback.assert_called_once_with(
            LoginCredentials("national", "password", "identity", "")
        )

    def test_refresh_counts_queues_only_rows_with_tracking_codes(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("registered.docx")),
            RecipientCandidate(source_path=Path("unregistered.docx")),
        )
        registered = DeclarationDraft(
            Path("."), {}, source_path=Path("registered.docx")
        )
        unregistered = DeclarationDraft(
            Path("."), {}, source_path=Path("unregistered.docx")
        )
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=candidates
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(registered, unregistered),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                side_effect=[{"tracking_code": "1" * 16}, None],
            ),
        ):
            wizard._start_attachment_count_refresh(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued["kind"], "refresh_counts")
        self.assertEqual(queued["requests"], ((registered, "1" * 16),))

    def test_attachment_only_queues_ambiguous_legacy_for_reconciliation(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("ambiguous.docx")),
            RecipientCandidate(source_path=Path("registered.docx")),
        )
        ambiguous = DeclarationDraft(
            source_dir=Path("."),
            fields={},
            attachments=(Attachment(Path("attachment.pdf"), "نوع", "عنوان"),),
            source_path=Path("ambiguous.docx"),
            source_recipient_ordinal=2,
        )
        registered = DeclarationDraft(
            source_dir=Path("."),
            fields={},
            attachments=(Attachment(Path("attachment.pdf"), "نوع", "عنوان"),),
            source_path=Path("registered.docx"),
        )
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=candidates
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(ambiguous, registered),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                side_effect=[
                    ResultPersistenceError(
                        "legacy_results_ambiguous_for_multiple_recipients"
                    ),
                    {"tracking_code": "1" * 16},
                ],
            ),
            patch.object(QInputDialog, "getText") as get_text,
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "information") as information,
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
        ):
            wizard._start_attach_existing(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued["kind"], "attach_existing")
        self.assertEqual(queued["requests"], ((registered, "1" * 16),))
        self.assertEqual(queued["legacy_drafts"], (ambiguous,))
        get_text.assert_not_called()
        warning.assert_not_called()
        information.assert_not_called()

    def test_api_registration_queues_ambiguous_legacy_for_reconciliation(self) -> None:
        wizard = RecipientWizard()
        candidate = RecipientCandidate(source_path=Path("shared.docx"))
        draft = DeclarationDraft(
            Path("."), {"person_type": "حقیقی"},
            source_path=Path("shared.docx"),
            source_recipient_ordinal=2,
        )
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch(
                "sana_declaration_uploader.desktop.load_setpetitiondata_template",
                return_value={"template": True},
            ),
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=(candidate,)
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(draft,),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                side_effect=ResultPersistenceError(
                    "legacy_results_ambiguous_for_multiple_recipients"
                ),
            ),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(
                QMessageBox, "question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
        ):
            wizard._start_api_test(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued[0], ())
        self.assertEqual(queued[5], (draft,))
        warning.assert_not_called()

    def test_api_registration_skips_unsupported_person_type(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("natural.docx")),
            RecipientCandidate(source_path=Path("legal.docx")),
        )
        natural = DeclarationDraft(Path("."), {"person_type": "حقیقی"})
        legal = DeclarationDraft(Path("."), {"person_type": "حقوقی"})
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch(
                "sana_declaration_uploader.desktop.load_setpetitiondata_template",
                return_value={"template": True},
            ),
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=candidates
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(natural, legal),
            ),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
        ):
            wizard._start_api_test(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued_drafts, *_rest = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued_drafts, (natural,))
        warning.assert_not_called()

    def test_api_registration_silently_skips_saved_tracking_code(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("registered.docx")),
            RecipientCandidate(source_path=Path("new.docx")),
        )
        registered = DeclarationDraft(
            Path("."), {"person_type": "حقیقی"},
            source_path=Path("registered.docx"),
        )
        new = DeclarationDraft(
            Path("."), {"person_type": "حقیقی"},
            source_path=Path("new.docx"),
        )
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch(
                "sana_declaration_uploader.desktop.load_setpetitiondata_template",
                return_value={"template": True},
            ),
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=candidates
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(registered, new),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                side_effect=[{"tracking_code": "1" * 16}, None],
            ),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
        ):
            wizard._start_api_test(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued_drafts, *_rest = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued_drafts, (new,))
        warning.assert_not_called()

    def test_attachment_only_silently_skips_unsupported_person_type(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("natural.docx")),
            RecipientCandidate(source_path=Path("legal.docx")),
        )
        attachment = Attachment(Path("attachment.pdf"), "نوع", "عنوان")
        natural = DeclarationDraft(
            Path("."), {"person_type": "حقیقی"},
            attachments=(attachment,), source_path=Path("natural.docx"),
        )
        legal = DeclarationDraft(
            Path("."), {"person_type": "حقوقی"},
            attachments=(attachment,), source_path=Path("legal.docx"),
        )
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()

        with (
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=candidates
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(natural, legal),
            ),
            patch(
                "sana_declaration_uploader.desktop.read_saved_result",
                return_value={"tracking_code": "1" * 16},
            ) as read_result,
            patch.object(QMessageBox, "warning") as warning,
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
        ):
            wizard._start_attach_existing(
                LoginCredentials("national", "password", "identity", "otp")
            )

        queued = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued["requests"], ((natural, "1" * 16),))
        read_result.assert_called_once()
        warning.assert_not_called()

    def test_api_browser_close_button_releases_browser_wait(self) -> None:
        wizard = RecipientWizard()
        close_event = threading.Event()
        wizard._api_browser_close_event = close_event
        wizard._api_browser_ready = True
        wizard.login_page.close_browser_button.setEnabled(True)

        wizard.login_page.close_browser_button.click()

        self.assertTrue(close_event.is_set())
        self.assertIs(wizard._api_browser_close_event, close_event)
        self.assertFalse(wizard.login_page.close_browser_button.isEnabled())

    def test_show_in_sana_is_queued_to_the_existing_browser_session(self) -> None:
        wizard = RecipientWizard()
        wizard.login_page.national_code.setText("national")
        wizard.login_page.password.setText("password")
        wizard.login_page.legal_identity.setText("identity")
        wizard.login_page.otp.setText("otp")
        wizard._api_request_queue = Queue()
        wizard._api_browser_close_event = Event()
        wizard._api_browser_ready = True

        wizard._open_registration_in_sana("1" * 16)

        queued = wizard._api_request_queue.get_nowait()
        self.assertEqual(queued["kind"], "open_petitions")
        self.assertEqual(
            queued["credentials"],
            LoginCredentials("national", "password", "identity", "otp"),
        )
        self.assertFalse(wizard._api_browser_ready)

    def test_window_close_warns_but_allows_application_to_exit(self) -> None:
        wizard = RecipientWizard()
        event = QCloseEvent()
        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(wizard.content_page, "persist_settings") as persist,
            patch.object(wizard.login_page, "_save_credentials") as save,
        ):
            wizard.closeEvent(event)

        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "هشدار خروج")
        self.assertTrue(event.isAccepted())
        self.assertTrue(wizard._exit_requested)
        persist.assert_called_once_with()
        save.assert_called_once_with()

    def test_window_close_hides_and_finishes_active_row_before_exit(self) -> None:
        wizard = RecipientWizard()
        wizard.show()
        close_event = Event()
        stop_event = Event()
        wizard._api_browser_close_event = close_event
        wizard._registration_stop_event = stop_event
        wizard._background_thread = object()
        event = QCloseEvent()
        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(wizard.content_page, "persist_settings"),
            patch.object(wizard.login_page, "_save_credentials"),
        ):
            wizard.closeEvent(event)

        warning.assert_called_once()
        self.assertFalse(event.isAccepted())
        self.assertFalse(wizard.isVisible())
        self.assertTrue(wizard._exit_requested)
        self.assertTrue(close_event.is_set())
        self.assertTrue(stop_event.is_set())
        wizard._background_thread = None
        wizard.close()

    def test_repeated_close_cannot_destroy_an_active_thread(self) -> None:
        wizard = RecipientWizard()
        wizard._background_thread = object()
        wizard._exit_requested = True
        event = QCloseEvent()

        wizard.closeEvent(event)

        self.assertFalse(event.isAccepted())

    def test_exit_button_closes_browser_and_application_without_message(self) -> None:
        wizard = RecipientWizard()
        close_event = threading.Event()
        wizard._api_browser_close_event = close_event

        with (
            patch.object(wizard, "close") as close,
            patch.object(QMessageBox, "information") as information,
            patch.object(QMessageBox, "question") as question,
        ):
            wizard.login_page.exit_button.click()

        self.assertTrue(close_event.is_set())
        self.assertTrue(wizard._exit_requested)
        close.assert_called_once_with()
        information.assert_not_called()
        question.assert_not_called()

    def test_exit_button_waits_for_active_operation_to_finish(self) -> None:
        wizard = RecipientWizard()
        close_event = threading.Event()
        stop_event = threading.Event()
        wizard._api_browser_close_event = close_event
        wizard._registration_stop_event = stop_event
        wizard._background_thread = object()

        with patch.object(wizard, "close") as close:
            wizard.login_page.exit_button.click()

        self.assertTrue(close_event.is_set())
        self.assertTrue(stop_event.is_set())
        self.assertFalse(wizard.isEnabled())
        close.assert_not_called()

    def test_open_api_session_allows_navigation_for_new_file_extraction(self) -> None:
        wizard = RecipientWizard()
        wizard._api_browser_ready = True

        wizard._set_api_session_controls_enabled()

        self.assertTrue(wizard.login_page.api_test_button.isEnabled())
        self.assertTrue(wizard.login_page.close_browser_button.isEnabled())
        self.assertTrue(wizard.button(QWizard.WizardButton.BackButton).isEnabled())
        self.assertTrue(wizard.button(QWizard.WizardButton.NextButton).isEnabled())
        self.assertFalse(
            wizard.button(QWizard.WizardButton.FinishButton).isEnabled()
        )
        self.assertTrue(
            wizard.button(QWizard.WizardButton.FinishButton).isHidden()
        )
        self.assertTrue(wizard.login_page.stop_button.isHidden())

    def test_new_file_extraction_uses_separate_worker_while_api_browser_is_open(self) -> None:
        with TemporaryDirectory() as directory:
            source_path = Path(directory) / "new.txt"
            source_path.write_text("متن", encoding="utf-8")
            wizard = RecipientWizard()
            wizard._api_browser_ready = True
            wizard._background_thread = object()
            wizard.files_page._add_paths((source_path,))

            with (
                patch.object(wizard, "_start_session_extraction") as start_extraction,
                patch.object(wizard, "_start_background") as start_background,
            ):
                wizard._page_changed(wizard.review_page_id)

            start_extraction.assert_called_once()
            start_background.assert_not_called()

    def test_separate_file_extraction_worker_returns_result_on_ui_thread(self) -> None:
        wizard = RecipientWizard()
        results = []
        failures = []

        wizard._start_session_extraction(
            lambda _progress: ("candidate",), results.append,
            lambda exc, _details: failures.append(exc),
        )
        deadline = time.monotonic() + 3.0
        while wizard._file_extraction_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            thread = wizard._file_extraction_thread
            if thread is not None:
                thread.wait(10)
        self.app.processEvents()

        self.assertIsNone(wizard._file_extraction_thread)
        self.assertEqual(results, [("candidate",)])
        self.assertEqual(failures, [])

    def test_review_page_shows_saved_tracking_and_single_line_tooltips(self) -> None:
        with TemporaryDirectory() as directory:
            source_path = Path(directory) / "input.docx"
            (Path(directory) / "results.json").write_text(json.dumps({
                "schema_version": 1,
                "declarations": {
                    "input.docx": {"registrations": [{
                        "tracking_code": "1405111222333444",
                        "registered_at": "2026-10-16T10:20:00+03:30",
                    }]}
                },
            }), encoding="utf-8")
            address = "نشانی نمونه\n" + "کوچه نمونه " * 30
            evidence = "شاخص استخراج نمونه " * 30
            page = RecipientReviewPage()
            page.set_candidates((RecipientCandidate(
                source_path=source_path,
                address=address,
                evidence=evidence,
            ),))

            table = page.table
            self.assertEqual(
                table.item(0, page.HEADERS.index("کد رهگیری")).text(),
                "1405111222333444",
            )
            self.assertEqual(
                table.item(0, page.HEADERS.index("تاریخ ثبت")).text(), "1405/07/24"
            )
            self.assertEqual(
                table.item(0, page.HEADERS.index("آدرس")).toolTip(), address
            )
            self.assertEqual(
                table.item(0, page.HEADERS.index("شاهد استخراج")).toolTip(), evidence
            )
            for header in ("آدرس", "شاهد استخراج"):
                self.assertNotIn(
                    "\n", table.item(0, page.HEADERS.index(header)).text()
                )
            self.assertEqual(
                table.item(0, page.HEADERS.index("نام و نام خانوادگی"))
                .background().color().name(),
                "#fff0c2",
            )

    def test_file_selection_page_shows_saved_tracking_result(self) -> None:
        with TemporaryDirectory() as directory:
            source_path = Path(directory) / "input.txt"
            source_path.write_text("متن", encoding="utf-8")
            (Path(directory) / "results.json").write_text(json.dumps({
                "schema_version": 1,
                "declarations": {
                    "input.txt": {"registrations": [{
                        "tracking_code": "1405111222333444",
                        "registered_at": "2026-10-16T10:20:00+03:30",
                    }]}
                },
            }), encoding="utf-8")
            wizard = RecipientWizard()

            wizard.files_page._add_paths((source_path,))

            item = wizard.files_page.file_list.item(0)
            self.assertIn("1405111222333444", item.text())
            self.assertIn("1405/07/24", item.text())
            self.assertEqual(item.background().color().name(), "#fff0c2")

    def test_file_list_selected_row_uses_readable_light_colors(self) -> None:
        wizard = RecipientWizard()
        stylesheet = wizard.styleSheet()
        palette = wizard.files_page.file_list.palette()

        self.assertIn("QListWidget::item:selected", stylesheet)
        self.assertIn("background-color: #B9D7EE", stylesheet)
        self.assertIn("color: #102F49", stylesheet)
        self.assertEqual(
            palette.color(QPalette.ColorRole.Highlight).name(), "#b9d7ee"
        )
        self.assertEqual(
            palette.color(QPalette.ColorRole.HighlightedText).name(), "#102f49"
        )

    def test_declaration_fields_survive_back_navigation_and_reentry(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("sana_declaration_uploader.desktop._save_declaration_settings"),
            patch("sana_declaration_uploader.desktop._save_attachment_settings"),
        ):
            attachment = Path(directory) / "attachment.pdf"
            attachment.write_bytes(b"%PDF-test")
            page = DeclarationContentPage()
            candidates = (
                RecipientCandidate(source_path=Path("one.pdf"), full_name="شخص اول"),
            )
            page.set_candidates(candidates)
            page.subject.setText("موضوع اظهارنامه")
            page.description.setPlainText("شرح اظهارنامه")
            page.attachment_kind.setCurrentText("سایر ضمائم")
            page.attachment_title.setText("عنوان نمونه")
            page.attachment_number.setText("۱۲۳")
            page.attachment_date.setText("۱۴۰۵/۰۷/۲۰")
            page._add_attachment(attachment)

            page.cleanupPage()
            page.set_candidates(candidates)

            self.assertEqual(page.subject.text(), "موضوع اظهارنامه")
            self.assertEqual(page.description.toPlainText(), "شرح اظهارنامه")
            self.assertEqual(page.attachment_kind.currentText(), "سایر ضمائم")
            self.assertEqual(page.attachment_title.text(), "عنوان نمونه")
            self.assertEqual(page.attachment_number.text(), "۱۲۳")
            self.assertEqual(page.attachment_date.text(), "۱۴۰۵/۰۷/۲۰")
            self.assertEqual(page.attachment_list.count(), 1)
            self.assertEqual(page._attachment_paths(), [attachment.resolve()])
            self.assertEqual(page.payloads()[0]["attachment_title"], "عنوان نمونه")

            renamed_candidates = (
                RecipientCandidate(
                    source_path=Path("one.pdf"), full_name="نام اصلاح‌شده"
                ),
            )
            page.set_candidates(renamed_candidates)
            self.assertEqual(page.subject.text(), "موضوع اظهارنامه")
            self.assertEqual(page.description.toPlainText(), "شرح اظهارنامه")

    def test_closing_wizard_persists_login_and_attachment_inputs(self) -> None:
        wizard = RecipientWizard()
        wizard.content_page.set_candidates((RecipientCandidate(
            source_path=Path("input.docx"), full_name="شخص اول"
        ),))
        wizard.content_page.attachment_kind.setCurrentText("سایر ضمائم")
        wizard.content_page.attachment_title.setText("عنوان نمونه")
        wizard.content_page.attachment_number.setText("۴۲")
        wizard.content_page.attachment_date.setText("۱۴۰۵/۰۷/۲۲")

        with (
            patch.object(wizard.content_page, "persist_settings") as persist,
            patch.object(wizard.login_page, "_save_credentials") as save_login,
        ):
            wizard.close()
            self.app.processEvents()

        persist.assert_called_once_with()
        save_login.assert_called_once_with()

    def test_exit_button_persists_login_and_attachment_inputs(self) -> None:
        wizard = RecipientWizard()

        with (
            patch.object(wizard.content_page, "persist_settings") as persist,
            patch.object(wizard.login_page, "_save_credentials") as save_login,
            patch.object(wizard, "close") as close,
        ):
            wizard._request_application_exit()

        persist.assert_called_once_with()
        save_login.assert_called_once_with()
        close.assert_called_once_with()

    def test_login_json_contains_all_fields_when_requested(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "login.json"

            _save_login_settings(
                "national", "password", "legal", "otp", remember=True, path=path
            )

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw, {
                "national_code": "national",
                "password": "password",
                "legal_identity": "legal",
                "otp": "otp",
            })
            self.assertEqual(_load_login_settings(path), raw)
            with patch(
                "sana_declaration_uploader.desktop._load_login_settings",
                return_value=raw,
            ):
                self.assertEqual(RecipientWizard().login_page.otp.text(), "otp")

            _save_login_settings("", "", "", "", remember=False, path=path)
            self.assertFalse(path.exists())

    def test_changing_login_fields_immediately_preserves_them(self) -> None:
        with (
            patch(
                "sana_declaration_uploader.desktop._load_login_settings",
                return_value={},
            ),
            patch(
                "sana_declaration_uploader.desktop._save_login_settings"
            ) as save,
        ):
            page = RecipientWizard().login_page
            page.national_code.setText("national")
            page.password.setText("password")
            page.legal_identity.setText("legal")
            page.otp.setText("new-otp")

        self.assertEqual(save.call_count, 4)
        save.assert_called_with(
            "national", "password", "legal", "new-otp", remember=True
        )

    def test_finishing_each_login_field_persists_all_four_inputs(self) -> None:
        with (
            patch(
                "sana_declaration_uploader.desktop._load_login_settings",
                return_value={},
            ),
            patch(
                "sana_declaration_uploader.desktop._save_login_settings"
            ) as save,
        ):
            page = RecipientWizard().login_page
            page.national_code.setText("national")
            page.password.setText("password")
            page.legal_identity.setText("legal")
            page.otp.setText("otp")
            save.reset_mock()

            for field in (
                page.national_code,
                page.password,
                page.legal_identity,
                page.otp,
            ):
                field.editingFinished.emit()

        self.assertEqual(save.call_count, 4)
        save.assert_called_with(
            "national", "password", "legal", "otp", remember=True
        )

    def test_attachment_defaults_are_persisted_for_the_next_run(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "attachment-defaults.json"
            attachment = Path(directory) / "representation.jpg"
            attachment.write_bytes(b"image")

            _save_attachment_settings(
                "نوع دلخواه", "عنوان دلخواه", "شماره دلخواه",
                "۱۴۰۵/۰۷/۲۱", shared_description=False,
                shared_attachments=False,
                attachment_paths=(attachment,),
                path=path,
            )

            self.assertEqual(_load_attachment_settings(path), {
                "attachment_kind": "نوع دلخواه",
                "attachment_title": "عنوان دلخواه",
                "attachment_number": "شماره دلخواه",
                "attachment_date": "۱۴۰۵/۰۷/۲۱",
                "shared_description": "false",
                "shared_attachments": "false",
            })
            self.assertEqual(
                _load_saved_attachment_paths(path), (attachment.resolve(),)
            )

            defaults = _load_attachment_settings(path)
            with patch(
                "sana_declaration_uploader.desktop._load_attachment_settings",
                return_value=defaults,
            ):
                page = DeclarationContentPage()
            self.assertFalse(page.shared_checkbox.isChecked())
            self.assertFalse(page.shared_attachments_checkbox.isChecked())

    def test_legacy_attachment_kind_migrates_to_representation_document(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "attachment-defaults.json"
            path.write_text(
                json.dumps({
                    "attachment_kind": "سایر دلایل و مستندات",
                    "attachment_title": "عنوان ذخیره‌شده",
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            settings = _load_attachment_settings(path)

        self.assertEqual(
            settings["attachment_kind"], "تصویر مدرک نمایندگی"
        )
        self.assertEqual(settings["attachment_title"], "عنوان ذخیره‌شده")

    def test_declaration_defaults_are_persisted_for_the_next_run(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "declaration-defaults.json"

            _save_declaration_settings(
                "موضوع دلخواه", "شرح دلخواه", path=path
            )

            self.assertEqual(_load_declaration_settings(path), {
                "subject": "موضوع دلخواه",
                "description": "شرح دلخواه",
            })

    def test_default_settings_fall_back_for_invalid_json_payloads(self) -> None:
        cases = (
            (
                "attachment-defaults.json",
                _load_attachment_settings,
                {
                    "attachment_kind": "تصویر مدرک نمایندگی",
                    "attachment_title": "",
                    "attachment_number": "شماره مدرک",
                    "attachment_date": "۱۴۰۵/۰۷/۲۰",
                    "shared_description": "",
                    "shared_attachments": "true",
                },
            ),
            (
                "declaration-defaults.json",
                _load_declaration_settings,
                {
                    "subject": "سایر موضوعات",
                    "description": "شرح موضوع",
                },
            ),
        )
        with TemporaryDirectory() as directory:
            for filename, loader, defaults in cases:
                with self.subTest(filename=filename, payload="invalid-json"):
                    path = Path(directory) / filename
                    path.write_text("{", encoding="utf-8")
                    self.assertEqual(loader(path), defaults)
                with self.subTest(filename=filename, payload="list"):
                    path.write_text("[]", encoding="utf-8")
                    self.assertEqual(loader(path), defaults)

    def test_default_settings_strip_values_and_fill_missing_keys(self) -> None:
        with TemporaryDirectory() as directory:
            attachment_path = Path(directory) / "attachment-defaults.json"
            attachment_path.write_text(
                json.dumps({"attachment_kind": "  نوع دلخواه  "}),
                encoding="utf-8",
            )
            self.assertEqual(_load_attachment_settings(attachment_path), {
                "attachment_kind": "نوع دلخواه",
                "attachment_title": "",
                "attachment_number": "شماره مدرک",
                "attachment_date": "۱۴۰۵/۰۷/۲۰",
                "shared_description": "",
                "shared_attachments": "true",
            })

            declaration_path = Path(directory) / "declaration-defaults.json"
            declaration_path.write_text(
                json.dumps({"subject": "  موضوع دلخواه  "}),
                encoding="utf-8",
            )
            self.assertEqual(_load_declaration_settings(declaration_path), {
                "subject": "موضوع دلخواه",
                "description": "شرح موضوع",
            })

    def test_declaration_fields_start_with_defaults_and_save_edits(self) -> None:
        defaults = {
            "subject": "سایر موضوعات",
            "description": "شرح موضوع",
        }
        with (
            patch(
                "sana_declaration_uploader.desktop._load_declaration_settings",
                return_value=defaults,
            ),
            patch(
                "sana_declaration_uploader.desktop._save_declaration_settings"
            ) as save,
        ):
            page = DeclarationContentPage()
            self.assertEqual(page.subject.text(), "سایر موضوعات")
            self.assertEqual(page.description.toPlainText(), "شرح موضوع")

            page.subject.setText("موضوع جدید")
            page.description.setPlainText("شرح جدید")
            page.cleanupPage()

            save.assert_called_once_with("موضوع جدید", "شرح جدید")

    def test_attachment_fields_start_with_defaults_and_save_edits(self) -> None:
        defaults = {
            "attachment_kind": "سایر دلایل و مستندات",
            "attachment_title": "عنوان ذخیره‌شده",
            "attachment_number": "شماره مدرک",
            "attachment_date": "۱۴۰۵/۰۷/۲۰",
        }
        with (
            patch(
                "sana_declaration_uploader.desktop._load_attachment_settings",
                return_value=defaults,
            ),
            patch(
                "sana_declaration_uploader.desktop._save_attachment_settings"
            ) as save,
            patch(
                "sana_declaration_uploader.desktop._load_saved_attachment_paths",
                return_value=(),
            ),
        ):
            page = DeclarationContentPage()
            self.assertEqual(
                page.attachment_kind.currentText(), defaults["attachment_kind"]
            )
            self.assertEqual(page.attachment_title.text(), defaults["attachment_title"])
            self.assertEqual(
                page.attachment_number.text(), defaults["attachment_number"]
            )
            self.assertEqual(page.attachment_date.text(), defaults["attachment_date"])

            page.attachment_kind.setCurrentText("سایر ضمائم")
            page.attachment_title.setText("عنوان جدید")
            page.attachment_number.setText("۴۲")
            page.attachment_date.setText("۱۴۰۵/۰۷/۲۲")
            page.attachment_title.editingFinished.emit()

            save.assert_called_once_with(
                "سایر ضمائم", "عنوان جدید", "۴۲", "۱۴۰۵/۰۷/۲۲",
                shared_description=True,
                shared_attachments=True,
                attachment_paths=(),
            )

    def test_final_browser_registration_button_is_removed(self) -> None:
        wizard = RecipientWizard()
        page = wizard.login_page
        wizard.setStartId(wizard.login_page_id)
        wizard.show()
        self.app.processEvents()

        self.assertTrue(
            wizard.button(QWizard.WizardButton.FinishButton).isHidden()
        )
        self.assertNotIn("ثبت نهایی در ثنا با روش مرورگر", [
            button.text() for button in wizard.findChildren(QPushButton)
            if not button.isHidden()
        ])
        self.assertIsNone(page.registration_callback)
        self.assertFalse(page.api_test_button.isHidden())
        wizard.close()

    def test_registration_saves_successes_and_reports_failed_rows(self) -> None:
        wizard = RecipientWizard()
        candidates = (
            RecipientCandidate(source_path=Path("one.docx"), full_name="شخص اول"),
            RecipientCandidate(source_path=Path("two.docx"), full_name="شخص دوم"),
        )
        drafts = (
            DeclarationDraft(source_dir=Path("one"), fields={
                "recipient_first_name": "شخص", "recipient_last_name": "اول",
            }, source_path=Path("one.docx")),
            DeclarationDraft(source_dir=Path("two"), fields={
                "recipient_first_name": "شخص", "recipient_last_name": "دوم",
            }, source_path=Path("two.docx")),
        )
        results = (
            UploadResult(status="success", tracking_code="111111111111"),
            UploadResult(status="failed", message="recipient_person_type_not_supported"),
        )

        def run_batch(*_args, progress=None, **_kwargs):
            progress("[ردیف 1 از 2] اقدام جاری: ثبت اطلاعات مخاطب")
            return results

        with (
            patch.object(wizard.preprocessing_page, "candidates", return_value=candidates),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch("sana_declaration_uploader.desktop._build_desktop_drafts", return_value=drafts),
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
            patch(
                "sana_declaration_uploader.desktop.run_live_upload_batch",
                side_effect=run_batch,
            ),
            patch("sana_declaration_uploader.desktop.save_verified_result") as save,
            patch.object(QMessageBox, "warning") as warning,
        ):
            completed = wizard._register_declarations(
                LoginCredentials("national", "password", "identity", "otp")
            )
            self._wait_for_background(wizard)

        self.assertFalse(completed)
        save.assert_called_once_with(
            drafts[0], results[0], filename=RESULTS_FILENAME
        )
        self.assertIn("ناموفق: 1", warning.call_args.args[2])
        self.assertIn("recipient_person_type_not_supported", warning.call_args.args[2])
        self.assertIn("ردیف 1: ثبت موفق", wizard.login_page.python_output.toPlainText())
        self.assertIn(
            "اقدام جاری: ثبت اطلاعات مخاطب",
            wizard.login_page.python_output.toPlainText(),
        )
        self.assertIn(
            "recipient_person_type_not_supported",
            wizard.login_page.python_output.toPlainText(),
        )

    def test_registration_warns_about_prior_result_then_continues(self) -> None:
        wizard = RecipientWizard()
        with TemporaryDirectory() as directory:
            source_dir = Path(directory)
            source_path = source_dir / "one.docx"
            candidate = RecipientCandidate(source_path=source_path, full_name="نمونه")
            draft = DeclarationDraft(
                source_dir=source_dir, fields={}, source_path=source_path
            )
            from sana_declaration_uploader.results import save_verified_result

            save_verified_result(
                draft, UploadResult(status="success", tracking_code="T-OLD")
            )
            wizard.preprocessing_page.set_candidates((candidate,))
            with (
                patch.object(
                    wizard.preprocessing_page, "candidates", return_value=(candidate,)
                ),
                patch.object(wizard.content_page, "payloads", return_value={}),
                patch(
                    "sana_declaration_uploader.desktop._build_desktop_drafts",
                    return_value=(draft,),
                ),
                patch.object(QMessageBox, "warning") as warning,
                patch.object(
                    QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
                ) as question,
                patch.object(QMessageBox, "information"),
                patch(
                    "sana_declaration_uploader.desktop.run_live_upload_batch",
                    return_value=(UploadResult(
                        status="success", tracking_code="T-NEW"
                    ),),
                ) as run_batch,
            ):
                completed = wizard._register_declarations(
                    LoginCredentials("national", "password", "identity", "otp")
                )
                self._wait_for_background(wizard)
            history = registration_history()

        self.assertFalse(completed)
        warning.assert_called_once()
        warning_text = warning.call_args.args[2]
        self.assertIn("T-OLD", warning_text)
        self.assertIn("تاریخ ثبت", warning_text)
        question.assert_called_once()
        run_batch.assert_called_once()
        self.assertEqual(
            wizard.preprocessing_page.table.item(
                0, wizard.preprocessing_page.HEADERS.index("کد رهگیری")
            ).text(),
            "T-NEW",
        )
        self.assertEqual(
            [item["tracking_code"] for item in history],
            ["T-NEW", "T-OLD"],
        )

    def test_registration_writes_chained_traceback_to_python_output(self) -> None:
        wizard = RecipientWizard()
        candidate = RecipientCandidate(source_path=Path("one.docx"), full_name="نمونه")
        draft = DeclarationDraft(source_dir=Path("one"), fields={})

        def fail_upload(*_args, **_kwargs):
            try:
                raise TimeoutError("browser timed out")
            except TimeoutError as exc:
                raise LiveBrowserError("site_response_ambiguous") from exc

        with (
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=(candidate,)
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(draft,),
            ),
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ),
            patch(
                "sana_declaration_uploader.desktop.run_live_upload_batch",
                side_effect=fail_upload,
            ),
            patch.object(QMessageBox, "critical"),
        ):
            completed = wizard._register_declarations(
                LoginCredentials("national", "password", "identity", "otp")
            )
            self._wait_for_background(wizard)

        output = wizard.login_page.python_output.toPlainText()
        self.assertFalse(completed)
        self.assertIn("TimeoutError: browser timed out", output)
        self.assertIn("LiveBrowserError: site_response_ambiguous", output)
        self.assertNotIn("password", output)
        self.assertNotIn("otp", output)

    def test_registration_prompts_are_marshaled_to_the_ui_thread(self) -> None:
        wizard = RecipientWizard()
        candidate = RecipientCandidate(
            source_path=Path("one.docx"), full_name="نمونه"
        )
        draft = DeclarationDraft(source_dir=Path("one"), fields={
            "recipient_first_name": "نام",
            "recipient_last_name": "نمونه",
        })
        ui_thread = self.app.thread()
        prompt_threads = []

        def question(*_args, **_kwargs):
            prompt_threads.append(self.app.thread().currentThread())
            return QMessageBox.StandardButton.Yes

        def get_text(*_args, **_kwargs):
            prompt_threads.append(self.app.thread().currentThread())
            return "new-otp", True

        def run_batch(
            _drafts,
            credentials_provider,
            final_confirmation,
            **_kwargs,
        ):
            self.assertEqual(credentials_provider().otp, "otp")
            self.assertEqual(credentials_provider().otp, "new-otp")
            self.assertTrue(final_confirmation(draft))
            return (UploadResult(
                status="success", tracking_code="111111111111"
            ),)

        with (
            patch.object(
                wizard.preprocessing_page, "candidates", return_value=(candidate,)
            ),
            patch.object(wizard.content_page, "payloads", return_value={}),
            patch(
                "sana_declaration_uploader.desktop._build_desktop_drafts",
                return_value=(draft,),
            ),
            patch.object(QMessageBox, "question", side_effect=question),
            patch.object(QInputDialog, "getText", side_effect=get_text),
            patch.object(QMessageBox, "information"),
            patch(
                "sana_declaration_uploader.desktop.run_live_upload_batch",
                side_effect=run_batch,
            ),
            patch("sana_declaration_uploader.desktop.save_verified_result"),
        ):
            self.assertFalse(wizard._register_declarations(
                LoginCredentials("national", "password", "identity", "otp")
            ))
            self._wait_for_background(wizard)

        self.assertEqual(prompt_threads, [ui_thread, ui_thread, ui_thread])

    def test_reviewed_rows_build_registration_drafts_with_exact_lookups(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.pdf"
            source.write_bytes(b"%PDF-test")
            candidate = RecipientCandidate(
                source_path=source,
                full_name="نام خانوادگی",
                first_name="نام",
                last_name="خانوادگی",
                gender="مرد",
                national_id="0000000000",
                birth_date="1370/01/01",
                address="خیابان نمونه",
                job_title="آزاد",
                province="استان تهران",
                county="شهرستان تهران",
                city="تهران",
                court_unit_name="واحد قدیمی که باید نادیده گرفته شود",
            )

            drafts = _build_desktop_drafts(
                (candidate,),
                {-1: {
                    "subject": "موضوع",
                    "description": "شرح",
                    "attachments": (),
                }},
                shared=True,
                lookup_dir=Path(__file__).resolve().parents[1] / "lookups",
            )

            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0].fields["recipient_first_name"], "نام")
            self.assertEqual(drafts[0].fields["job_code"], "00002")
            self.assertEqual(drafts[0].fields["province_code"], "23")
            self.assertNotIn("court_unit_code", drafts[0].fields)
            self.assertEqual(drafts[0].fields["declaration_text"], "شرح")

    def test_draft_forces_free_job_and_tehran_for_unknown_location(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.pdf"
            source.write_bytes(b"%PDF-test")
            candidate = RecipientCandidate(
                source_path=source,
                full_name="نام خانوادگی",
                first_name="نام",
                last_name="خانوادگی",
                job_title="کارمند",
                province="استان ناشناخته",
                county="شهرستان ناشناخته",
                city="شهر ناشناخته",
            )

            draft = _build_desktop_drafts(
                (candidate,), {-1: {}}, shared=True,
                lookup_dir=Path(__file__).resolve().parents[1] / "lookups",
            )[0]

            self.assertEqual(draft.fields["job_title"], "آزاد")
            self.assertEqual(draft.fields["province"], "استان تهران")
            self.assertEqual(draft.fields["county"], "شهرستان تهران")
            self.assertEqual(draft.fields["city"], "تهران")


if __name__ == "__main__":
    unittest.main()

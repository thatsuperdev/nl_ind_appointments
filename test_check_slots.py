"""Run with: python3 -m unittest -q test_check_slots.py"""
import io
import unittest
from contextlib import redirect_stdout
from datetime import date
from unittest.mock import Mock, patch

import check_slots as slots


class BootstrapTests(unittest.TestCase):
    def run_bootstrap(self, failures, expected_attempts, succeeds=False):
        output = io.StringIO()
        with (
            patch.object(slots, "SERVICE_NAMES", {"1": "Passport Services"}),
            patch.object(slots, "fetch_blocked_dates", side_effect=failures) as blocked,
            patch.object(slots, "fresh_session_and_token", return_value=(None, "token")),
            patch.object(slots.time, "sleep") as sleep,
            patch.object(slots, "get_weekdays", return_value=[date(2026, 10, 2)]) as weekdays,
            patch.object(slots, "fetch_slot_data", return_value={
                "date": date(2026, 10, 2), "date_str": "02-10-2026",
                "available_times": [], "services": {}, "error": None,
            }) as fetch,
            patch.object(slots, "write_slots_json") as write,
            redirect_stdout(output),
        ):
            if succeeds:
                slots.main()
                write.assert_called_once()
            else:
                with self.assertRaises(SystemExit) as raised:
                    slots.main()
                self.assertEqual(raised.exception.code, 1)
                weekdays.assert_not_called()
                fetch.assert_not_called()
                write.assert_not_called()
            self.assertEqual(blocked.call_count, expected_attempts)
            self.assertEqual(sleep.call_count, expected_attempts - 1)
        return output.getvalue()

    def test_exhaustion_preserves_data_and_reports_original_error(self):
        output = self.run_bootstrap(slots.requests.exceptions.Timeout("upstream timeout"), 5)
        self.assertIn("upstream timeout", output)

    def test_recovers_on_fifth_attempt(self):
        self.run_bootstrap([slots.requests.exceptions.Timeout("timeout")] * 4 + [set()], 5, True)

    def test_invalid_certificate_stops_without_retry_or_write(self):
        output = self.run_bootstrap(slots.requests.exceptions.SSLError("certificate has expired"), 1)
        self.assertIn("TLS verification failed", output)
        self.assertIn("certificate has expired", output)


class BookingFlowTests(unittest.TestCase):
    def page(self, html):
        return Mock(text=html)

    def test_dropdown_confirmation_application(self):
        session = Mock()
        session.get.return_value = self.page('''<meta name="csrf-token" content="first">
            <form action="/appointment"><select name="appointment_type">
            <option value="mainappointment">Regular</option></select></form>''')
        session.post.side_effect = [
            self.page('''<input name="_token" value="second">
                <form action="/submitInstruction"><input name="agree" value="accept"></form>'''),
            self.page('''<meta name="csrf-token" content="third">
                <form id="getAppointment"></form><script>time_slots</script>'''),
        ]
        html = slots.booking_form_html(session)
        self.assertEqual(slots.extract_csrf_token(html), "third")
        self.assertEqual(session.post.call_args_list[0].args[0], slots.BOOKING_URL + "appointment")
        self.assertEqual(session.post.call_args_list[0].kwargs["data"],
                         {"_token": "first", "appointment_type": "mainappointment"})
        self.assertEqual(session.post.call_args_list[1].args[0], slots.SUBMIT_INSTRUCTION_URL)
        self.assertEqual(session.post.call_args_list[1].kwargs["data"],
                         {"_token": "second", "agree": "accept"})
        self.assertEqual(session.post.call_count, 2)  # Never submit an appointment.

    def test_direct_application_still_supported(self):
        session = Mock()
        session.get.return_value = self.page('<form id="getAppointment">time_slots</form>')
        self.assertIn("getAppointment", slots.booking_form_html(session))
        session.post.assert_not_called()

    def test_unknown_step_fails_explicitly(self):
        session = Mock()
        session.get.return_value = self.page('<meta name="csrf-token" content="token">maintenance')
        with self.assertRaisesRegex(RuntimeError, "booking pre-step"):
            slots.booking_form_html(session)
        session.post.assert_not_called()

    def test_all_endpoints_use_certificate_valid_canonical_host(self):
        for endpoint in [slots.BOOKING_URL, slots.TIME_SLOTS_URL,
                         slots.BLOCKED_DATES_URL, slots.SUBMIT_INSTRUCTION_URL]:
            self.assertTrue(endpoint.startswith("https://appointment.indianembassynetherland.com/"))


class ApiTests(unittest.TestCase):
    def test_explicit_no_slots_is_success(self):
        payload = {"status": False, "data": [],
                   "message": "No Timeslots available for the selected date.Kindly select another date."}
        self.assertEqual(slots.slot_html_from_payload(payload), "")

    def test_available_slots_and_legacy_payload(self):
        html = '<li><input id="09:00" />(Available)</li><li><input id="10:00" disabled />(Available)</li>'
        for payload in [{"status": True, "data": {"timeslots_html": html}}, {"data": html}]:
            self.assertEqual(slots.parse_available_slots_v2(slots.slot_html_from_payload(payload)), ["09:00"])

    def test_schema_changes_and_upstream_errors_are_not_empty_availability(self):
        for payload in [[], {}, {"data": []}, {"data": {}},
                        {"status": False, "data": [], "message": "Session expired"}]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                slots.slot_html_from_payload(payload)

    def test_rate_limit_exhaustion_remains_an_error(self):
        session = Mock()
        session.post.return_value = Mock(status_code=429)
        with patch.object(slots, "fresh_session_and_token", return_value=(session, "token")), \
             patch.object(slots.time, "sleep"):
            result = slots.fetch_slot_data(date(2026, 10, 19), "1", set())
        self.assertIn("429", result["error"])
        self.assertEqual(session.post.call_count, slots.MAX_ATTEMPTS)

    def test_real_empty_response_completes_a_service_check(self):
        session = Mock()
        session.post.return_value.json.return_value = {
            "status": False, "data": [],
            "message": "No Timeslots available for the selected date.Kindly select another date.",
        }
        with patch.object(slots, "fresh_session_and_token", return_value=(session, "token")):
            result = slots.fetch_slot_data(date(2026, 10, 19), "1", set())
        self.assertIsNone(result["error"])
        self.assertEqual(result["services"]["1"]["available"], 0)
        session.post.assert_called_once()

    def test_worker_recovers_after_transient_timeouts(self):
        session = Mock()
        session.post.return_value.json.return_value = {"status": True, "data": {"timeslots_html": ""}}
        attempts = [slots.requests.Timeout("timeout")] * 4 + [(session, "token")]
        with patch.object(slots, "fresh_session_and_token", side_effect=attempts), \
             patch.object(slots.time, "sleep") as sleep:
            result = slots.fetch_slot_data(date(2026, 10, 19), "1", set())
        self.assertIsNone(result["error"])
        self.assertEqual(sleep.call_count, 4)

    def test_http_method_error_does_not_mean_no_availability(self):
        session = Mock()
        session.post.return_value = Mock(status_code=405)
        session.post.return_value.raise_for_status.side_effect = slots.requests.HTTPError("HTTP 405")
        with patch.object(slots, "fresh_session_and_token", return_value=(session, "token")), \
             patch.object(slots.time, "sleep"):
            result = slots.fetch_slot_data(date(2026, 10, 19), "1", set())
        self.assertIn("405", result["error"])

    def test_blocked_date_schema_change_is_an_error(self):
        session = Mock()
        session.post.return_value.json.return_value = {"status": True, "data": {}}
        with patch.object(slots.requests, "Session", return_value=session), \
             patch.object(slots, "booking_form_html", return_value='<input name="_token" value="token">'):
            with self.assertRaisesRegex(ValueError, "blockedDateslist"):
                slots.fetch_blocked_dates("1")

    def test_partial_scan_preserves_previous_data(self):
        checked = date(2026, 10, 19)
        results = [
            {"date": checked, "date_str": "19-10-2026", "available_times": [],
             "services": {"1": {"available": 0}}, "error": None},
            {"date": checked, "date_str": "19-10-2026", "available_times": [],
             "services": {}, "error": "HTTP 503"},
        ]
        with patch.object(slots, "SERVICE_NAMES", {"1": "Passport", "2": "Visa"}), \
             patch.object(slots, "fetch_blocked_dates", return_value=set()), \
             patch.object(slots, "get_weekdays", return_value=[checked]), \
             patch.object(slots, "fetch_slot_data", side_effect=results), \
             patch.object(slots, "write_slots_json") as write, redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                slots.main()
            write.assert_not_called()


if __name__ == "__main__":
    unittest.main()

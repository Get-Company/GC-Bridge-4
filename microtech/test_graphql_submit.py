from unittest.mock import patch

from django.test import SimpleTestCase

from microtech.services.graphql_client import GraphQLMicrotechError, MicrotechGraphQLClientService


class SubmitMutationTest(SimpleTestCase):
    def _accepted(self):
        return {"accepted": True, "jobId": "job-123", "retryAfterSeconds": 42}

    @staticmethod
    def _worker(*, running: bool, connected: bool) -> dict:
        return {
            "running": running,
            "microtechConnected": connected,
            "microtechUser": "api-benutzer",
            "connectionMessage": "status",
        }

    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_submit_update_customer_returns_job_id_without_polling(self, mock_mutation):
        mock_mutation.return_value = self._accepted()
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        job_id, retry_after = client.submit_update_customer("100012", {"city": "Kassel"})

        self.assertEqual(job_id, "job-123")
        self.assertEqual(retry_after, 42.0)
        mock_mutation.assert_called_once()
        # field-Argument der Mutation ist updateCustomer
        self.assertEqual(mock_mutation.call_args.args[1], "updateCustomer")

    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_submit_create_postal_address_uses_create_field(self, mock_mutation):
        mock_mutation.return_value = self._accepted()
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        job_id, _ = client.submit_create_postal_address(100012, {"city": "Kassel"})

        self.assertEqual(job_id, "job-123")
        self.assertEqual(mock_mutation.call_args.args[1], "createPostalAddress")

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_submit_contact_update_keeps_zero_ids_and_sends_a_boolean(self, mock_execute):
        mock_execute.return_value = {"updateContactPerson": self._accepted()}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)
        input_data = {"isDefault": "False", "firstName": "Ada"}

        client.submit_update_contact_person(100012, 0, 0, input_data)

        variables = mock_execute.call_args.args[1]
        self.assertEqual(variables["addressSubNumber"], 0)
        self.assertEqual(variables["contactNumber"], 0)
        self.assertIs(variables["input"]["isDefault"], False)
        self.assertEqual(variables["input"]["firstName"], "Ada")
        self.assertEqual(input_data["isDefault"], "False")

    @patch.object(MicrotechGraphQLClientService, "_poll_customer_job")
    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_postal_update_preserves_zero_and_converts_rule_values(self, mock_execute, mock_poll):
        mock_execute.return_value = {"updatePostalAddress": self._accepted()}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        client.update_postal_address(100012, 0, {"isDefaultShipping": "ja", "isDefaultBilling": "0"})

        variables = mock_execute.call_args.args[1]
        self.assertEqual(variables["addressSubNumber"], 0)
        self.assertIs(variables["input"]["isDefaultShipping"], True)
        self.assertIs(variables["input"]["isDefaultBilling"], False)
        mock_poll.assert_called_once()

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_invalid_default_flag_does_not_clear_a_contact(self, mock_execute):
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        with self.assertRaisesRegex(ValueError, "isDefault"):
            client.submit_create_contact_person(100012, 0, {"isDefault": "unbekannt"})

        mock_execute.assert_not_called()

    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_submit_upsert_customer_uses_upsert_field(self, mock_mutation):
        mock_mutation.return_value = self._accepted()
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        job_id, _ = client.submit_upsert_customer("100012", {"city": "Kassel"})

        self.assertEqual(job_id, "job-123")
        self.assertEqual(mock_mutation.call_args.args[1], "upsertCustomer")

    @patch.object(MicrotechGraphQLClientService, "poll_job")
    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_delete_customer_requires_wrapper_confirmation(self, mock_mutation, mock_poll):
        mock_mutation.return_value = self._accepted()
        mock_poll.return_value = {"status": "DONE", "deleted": True}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.delete_customer("100012")

        self.assertTrue(result["deleted"])
        self.assertEqual(mock_mutation.call_args.args[1], "deleteCustomer")
        self.assertEqual(mock_mutation.call_args.args[2], {"customerNumber": "100012"})

    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_submit_search_customers_uses_structured_customer_input(self, mock_mutation):
        mock_mutation.return_value = self._accepted()
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        job_id, retry_after = client.submit_search_customers(
            customer_number="100012",
            email="max@example.com",
            first_name="Max",
            last_name="Mustermann",
            limit=20,
        )

        self.assertEqual((job_id, retry_after), ("job-123", 42.0))
        self.assertEqual(mock_mutation.call_args.args[1], "searchCustomers")
        self.assertEqual(
            mock_mutation.call_args.args[2],
            {
                "input": {
                    "adrNr": "100012",
                    "email": "max@example.com",
                    "firstName": "Max",
                    "lastName": "Mustermann",
                    "limit": 20,
                }
            },
        )

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_customer_search_job_uses_dedicated_query(self, mock_execute):
        mock_execute.return_value = {"customerSearchJob": {"status": "DONE", "customers": []}}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.customer_search_job("job-123")

        self.assertEqual(result["status"], "DONE")
        self.assertIn("customerSearchJob", mock_execute.call_args.args[0])
        self.assertEqual(mock_execute.call_args.args[1], {"jobId": "job-123"})

    @patch.object(MicrotechGraphQLClientService, "customer_search_job")
    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_customer_search_poll_defers_full_result_until_done(self, mock_execute, mock_full):
        mock_execute.return_value = {"customerSearchJob": {"status": "RUNNING"}}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.customer_search_job_for_poll("job-123")

        self.assertEqual(result["status"], "RUNNING")
        self.assertNotIn("customers", mock_execute.call_args.args[0])
        mock_full.assert_not_called()

    @patch.object(MicrotechGraphQLClientService, "customer_job")
    @patch.object(MicrotechGraphQLClientService, "customer_job_status")
    def test_customer_job_waits_with_status_only_before_fetching_full_result(self, mock_status, mock_full):
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)
        mock_status.return_value = {"status": "RUNNING"}

        result = client.customer_job_for_operation("job-123", "requestCustomer")

        self.assertEqual(result, {"status": "RUNNING"})
        mock_full.assert_not_called()

    @patch.object(MicrotechGraphQLClientService, "postal_address_job")
    @patch.object(MicrotechGraphQLClientService, "customer_job_status")
    def test_postal_address_job_fetches_only_the_terminal_address_result(self, mock_status, mock_postal):
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)
        mock_status.return_value = {"status": "DONE"}
        mock_postal.return_value = {
            "status": "DONE",
            "postalAddress": {"addressNumber": 100012, "addressSubNumber": 7},
        }

        result = client.customer_job_for_operation("job-123", "updatePostalAddress")

        self.assertEqual(result["postalAddress"]["addressSubNumber"], 7)
        mock_postal.assert_called_once_with("job-123")

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_postal_results_request_company_and_contact_details_in_all_queries(self, mock_execute):
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)
        for read, fields in (
            (client.postal_address_job, ("postalAddress",)),
            (client.customer_job, ("addresses", "postalAddress")),
            (client.customer_search_job, ("addresses",)),
        ):
            read("job-123")
            query = " ".join(mock_execute.call_args.args[0].split())
            for field in fields:
                with self.subTest(method=read.__name__, field=field):
                    postal = query.split(field + " {", 1)[1].split("}", 1)[0]
                    address_fields, contact_fields = postal.split("contacts {")
                    self.assertTrue({"name1", "name2", "name3", "department"} <= set(address_fields.split()))
                    self.assertTrue({
                        "addressNumber", "addressSubNumber", "contactNumber", "isDefault",
                        "salutation", "firstName", "lastName", "displayName", "department", "email", "phone",
                    } <= set(contact_fields.split()))

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_customer_status_query_does_not_request_address_tree(self, mock_execute):
        mock_execute.return_value = {"customerJob": {"status": "RUNNING"}}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        client.customer_job_status("job-123")

        query = mock_execute.call_args.args[0]
        self.assertIn("CustomerJobStatus", query)
        self.assertNotIn("addresses", query)
        self.assertNotIn("contacts", query)

    @patch.object(MicrotechGraphQLClientService, "poll_job")
    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_microtech_connection_uses_connection_mutation(self, mock_execute, mock_poll):
        mock_execute.return_value = {"microtechConnection": self._accepted()}
        mock_poll.return_value = {"result": {"mandant": "58"}}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.microtech_connection(timeout=5)

        self.assertEqual(result, {"mandant": "58"})
        self.assertIn("microtechConnection", mock_execute.call_args.args[0])
        self.assertEqual(mock_poll.call_args.kwargs["timeout"], 5)

    @patch.object(MicrotechGraphQLClientService, "poll_job")
    @patch.object(MicrotechGraphQLClientService, "_mutation_with_job")
    def test_switch_microtech_mandant_uses_switch_field(self, mock_mutation, mock_poll):
        mock_mutation.return_value = self._accepted()
        mock_poll.return_value = {"result": {"mandant": "59"}}
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.switch_microtech_mandant("59", timeout=5)

        self.assertEqual(result, {"mandant": "59"})
        self.assertEqual(mock_mutation.call_args.args[1], "switchMicrotechMandant")
        self.assertEqual(mock_mutation.call_args.args[2], {"mandant": "59"})
        self.assertEqual(mock_poll.call_args.kwargs["timeout"], 5)

    # Wartungsoperationen laufen im API-Prozess des Wrappers und antworten
    # synchron - anders als die Job-Mutationen, die der COM-Worker abarbeitet.

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_stop_microtech_worker_returns_the_result_synchronously(self, mock_execute):
        mock_execute.return_value = {
            "stopMicrotechWorker": {
                "success": True,
                "message": "Worker beendet.",
                "errorMessage": None,
                "worker": {"running": False, "microtechConnected": False},
            }
        }
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.stop_microtech_worker()

        self.assertTrue(result["success"])
        self.assertFalse(result["worker"]["microtechConnected"])
        self.assertIn("stopMicrotechWorker", mock_execute.call_args.args[0])
        self.assertTrue(mock_execute.call_args.kwargs["bypass_backup_mode"])

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_start_microtech_worker_returns_the_result_synchronously(self, mock_execute):
        mock_execute.return_value = {
            "startMicrotechWorker": {
                "success": True,
                "message": "Worker gestartet.",
                "errorMessage": None,
                "worker": {"running": True, "microtechConnected": True},
            }
        }
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.start_microtech_worker()

        self.assertTrue(result["worker"]["microtechConnected"])
        self.assertIn("startMicrotechWorker", mock_execute.call_args.args[0])

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_maintenance_failure_raises_with_the_wrapper_message(self, mock_execute):
        mock_execute.return_value = {
            "stopMicrotechWorker": {
                "success": False,
                "message": "Worker konnte nicht stop werden.",
                "errorMessage": "Task manager timed out.",
                "worker": None,
            }
        }
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        with self.assertRaises(GraphQLMicrotechError) as caught:
            client.stop_microtech_worker()

        self.assertIn("Task manager timed out.", str(caught.exception))

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_enter_backup_mode_passes_deadline_and_requester(self, mock_execute):
        mock_execute.return_value = {
            "enterMicrotechBackupMode": {
                "success": True,
                "ready": True,
                "message": "Backup-Fenster geoeffnet.",
                "errorMessage": None,
                "deadlineAt": "2026-08-18T14:00:00+00:00",
                "services": [],
                "worker": None,
            }
        }
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.enter_microtech_backup_mode(deadline_minutes=45, requested_by="7")

        self.assertTrue(result["ready"])
        self.assertEqual(
            mock_execute.call_args.args[1],
            {"deadlineMinutes": 45, "requestedBy": "7"},
        )

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_backup_mode_query_reports_state_even_when_not_ready(self, mock_execute):
        mock_execute.return_value = {
            "microtechBackupMode": {
                "success": True,
                "ready": False,
                "active": True,
                "message": "Backup-Fenster ist aktiv.",
                "errorMessage": None,
                "services": [],
                "worker": None,
            }
        }
        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)

        result = client.microtech_backup_mode()

        self.assertTrue(result["active"])
        self.assertFalse(result["ready"])

    @patch.object(MicrotechGraphQLClientService, "execute")
    def test_worker_status_uses_status_query(self, mock_execute):
        mock_execute.return_value = {
            "microtechWorkerStatus": {
                "success": True,
                "worker": self._worker(running=True, connected=True),
            }
        }

        client = MicrotechGraphQLClientService.__new__(MicrotechGraphQLClientService)
        result = client.microtech_worker_status()

        self.assertTrue(result["worker"]["microtechConnected"])
        self.assertIn("microtechWorkerStatus", mock_execute.call_args.args[0])

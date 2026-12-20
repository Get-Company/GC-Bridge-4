from unittest.mock import patch

from django.test import TestCase

from customer.models import Address, Customer
from microtech.models import MicrotechGraphQLJob, MicrotechOrderRuleAction
from orders.models import MicrotechOrderSyncWorkflow, Order
from orders.services.order_address_reconciliation import OrderAddressReconciliationService
from orders.services.order_customer_change import OrderCustomerChangeService
from orders.services.order_rule_resolver import ResolvedDatasetAction, ResolvedOrderRule
from orders.services.order_sync import OrderSyncService
from orders.services.order_sync_workflow import OrderSyncWorkflowService
from orders.services.order_upsert_microtech import OrderUpsertMicrotechService


class OrderContactTest(TestCase):
    def setUp(self):
        self.enterContext(patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService"))
        self.customer = Customer.objects.create(erp_nr="46555", name="Firma", api_id="shop")
        self.address = Address.objects.create(
            customer=self.customer, api_id="saved-address", erp_nr=46555, erp_ans_nr=0, erp_asp_nr=0,
            name1="Firma", name2="Beispiel GmbH", first_name="Anne", last_name="Meyer",
            street="Hauptstr. 1", postal_code="34117", city="Kassel", email="info@example.test",
            is_shipping=True, is_invoice=True,
        )
        self.order = Order.objects.create(
            api_id="shop-order", customer=self.customer, shipping_address=self.address, billing_address=self.address,
        )
        self.service = OrderSyncWorkflowService()
        self.workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=self.order, state=self.service._initial_workflow_state(self.order),
        )
        self.remote = {
            "customerNumber": "46555", "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{
                "addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True,
                "name1": "Firma", "name2": "Beispiel GmbH",
                "contacts": [
                    {"contactNumber": 2, "firstName": "Eva", "lastName": "Alt", "isDefault": False},
                    {"contactNumber": 0, "firstName": "Anne", "lastName": "Meyer", "isDefault": True,
                     "displayName": "Frau Anne Meyer", "email": "anne@example.test"},
                ],
            }],
        }

    def test_import_of_checkout_snapshot_after_merge_keeps_customer_address_and_company(self):
        service = OrderSyncService()
        checkout = {"id": "order-address", "firstName": "Anne", "lastName": "Meyer",
                    "street": "Hauptstr. 1", "zipcode": "34117", "city": "Kassel", "company": "Firma"}
        with patch.object(service, "_load_shopware_customer", return_value={
            "id": "shop", "customerNumber": "46555", "company": "", "defaultShippingAddressId": "saved-address",
            "defaultBillingAddressId": "saved-address", "addresses": [{**checkout, "id": "saved-address", "company": ""}],
        }):
            customer, bill, ship, count = service._upsert_customer_block(
                order_data={"billingAddress": checkout, "deliveries": [{"shippingOrderAddress": checkout}]},
                order_customer={"customerId": "shop", "customerNumber": "900012"},
            )
        self.assertEqual((customer.pk, bill.pk, ship.pk, count), (self.customer.pk, self.address.pk, self.address.pk, 1))
        self.address.refresh_from_db()
        self.assertEqual(self.address.api_id, "saved-address")
        self.assertEqual((self.address.erp_ans_nr, self.address.erp_asp_nr), (0, 0))
        # A manually mapped address keeps its original Microtech name lines.
        self.assertEqual((self.address.name1, self.address.name2), ("Firma", "Beispiel GmbH"))

    def test_shared_mailbox_cannot_replace_another_person(self):
        result = OrderSyncService()._find_contact_address(
            customer=self.customer,
            address_data={"street": "Hauptstr. 1", "zipcode": "34117", "city": "Kassel",
                          "firstName": "Eva", "lastName": "Alt", "email": "info@example.test"},
        )
        self.assertIsNone(result)

    def test_missing_order_shipping_fk_never_picks_arbitrary_default_contact(self):
        self.order.shipping_address = None
        Address.objects.create(customer=self.customer, erp_ans_nr=0, erp_asp_nr=3, is_shipping=True)
        with self.assertRaisesRegex(ValueError, "Mehrere unterschiedliche"):
            self.service._resolve_addresses(self.order)

    def test_customer_change_uses_contact_flag_instead_of_first_row(self):
        self.remote["addresses"][0]["email"] = "invoice@example.test"
        self.remote["phone"] = "1234"
        _, ship, bill = OrderCustomerChangeService()._import_customer(self.remote)
        self.assertEqual((ship.erp_asp_nr, bill.erp_asp_nr), (0, 0))
        self.assertEqual(ship.company, "Beispiel GmbH")
        self.assertEqual((ship.email, ship.phone), ("anne@example.test", ""))
        self.assertFalse(self.customer.addresses.get(erp_asp_nr=2).is_invoice)

    def test_customer_change_does_not_guess_when_multiple_contacts_are_default(self):
        self.remote["addresses"][0]["contacts"][0]["isDefault"] = True
        with self.assertRaisesRegex(ValueError, "eindeutiger Standard-Ansprechpartner"):
            OrderCustomerChangeService()._import_customer(self.remote)

    def test_reassigning_only_postal_address_clears_previous_scoped_contact(self):
        OrderAddressReconciliationService._persist_mapping(
            address=self.address, address_number=46555, address_sub_number=3, contact_number=None,
        )
        self.address.refresh_from_db()
        self.assertIsNone(self.address.erp_asp_nr)

    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_existing_mapping_suppresses_implicit_customer_postal_and_contact_write(self, submit):
        self.service.submit_step(self.workflow, "write_customer")
        data = submit.call_args.kwargs["request_payload"]["input"]
        self.assertFalse({"firstName", "lastName", "salutation", "name1", "name2", "street", "phone"} & data.keys())

    def test_inconsistent_customer_numbers_cannot_replace_the_contact_inventory(self):
        self.remote["erpAddressNumber"] = 46555
        self.remote["customerNumber"] = "900000"
        with self.assertRaisesRegex(ValueError, "Kundennummer"):
            self.service._apply_result(
                self.workflow, "write_customer", {"customer": self.remote},
                job=MicrotechGraphQLJob(operation="upsertCustomer"),
            )
        self.assertNotIn("remote_default_contacts", self.workflow.state)

    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_automatic_match_fills_email_on_implicit_contact_without_creating_another(self, submit):
        self.address.erp_asp_nr = None
        self.address.save()
        self.workflow.state = self.service._initial_workflow_state(self.order)
        postal = self.remote["addresses"][0]
        postal["contacts"][1].update(email="", isDefault=False)
        self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": postal})
        self.service.submit_step(self.workflow, "shipping_contact")
        request = submit.call_args.kwargs
        self.assertEqual(request["operation"], "updateContactPerson")
        self.assertEqual(request["request_payload"]["contactNumber"], 0)
        self.assertEqual(request["request_payload"]["input"]["email"], self.address.email)

    def test_two_explicit_contact_defaults_on_the_same_address_are_rejected_before_upsert(self):
        billing = Address.objects.get(pk=self.address.pk)
        billing.pk = None
        billing.erp_asp_nr = 2
        billing.save()
        self.order.billing_address = billing
        with self.assertRaisesRegex(ValueError, "Standard-Ansprechpartner"):
            self.service._initial_workflow_state(self.order)
        billing.erp_ans_nr = 1
        self.assertFalse(self.service._initial_workflow_state(self.order)["billing_same_as_shipping"])

    def test_postal_response_reuses_matching_zero_contact_and_clears_every_default(self):
        self.address.erp_asp_nr = None
        self.address.save()
        self.workflow.state = self.service._initial_workflow_state(self.order)
        postal = self.remote["addresses"][0]
        postal["contacts"][0]["isDefault"] = True
        postal["contacts"][1]["email"] = self.address.email
        self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": postal})
        self.address.refresh_from_db()
        self.assertEqual(self.address.erp_asp_nr, 0)
        self.assertEqual(self.service._pending_default_contact_clear_refs(self.workflow, role="shipping"), [
            {"address_sub_number": 0, "contact_number": 2},
            {"address_sub_number": 0, "contact_number": 0},
        ])

    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_explicit_selection_clears_every_default_on_only_this_address_before_reselecting(self, submit):
        def fake_submit(**kwargs):
            return MicrotechGraphQLJob.objects.create(
                kind=kwargs["kind"], operation=kwargs["operation"], context=kwargs["context"],
                request_payload=kwargs["request_payload"], status=MicrotechGraphQLJob.Status.SUCCEEDED,
            )

        submit.side_effect = fake_submit
        self.workflow.state["remote_default_contacts"] = [{"address_sub_number": 4, "contact_number": 0}]
        postal = self.remote["addresses"][0]
        postal["contacts"][0]["isDefault"] = True
        self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": postal})
        self.workflow.step_log = [
            {"step": "write_customer", "status": "completed"},
            {"step": "shipping_address", "status": "completed"},
        ]
        self.workflow.save()
        self.service._advance(self.workflow)
        for expected in (2, 0):
            self.workflow.refresh_from_db()
            job = self.workflow.current_job
            self.assertEqual(job.context["step"], "clear_default_shipping_contact")
            self.assertEqual(job.request_payload, {
                "addressNumber": 46555, "addressSubNumber": 0, "contactNumber": expected,
                "input": {"isDefault": False},
            })
            self.service.advance(job)
        self.workflow.refresh_from_db()
        selected = self.workflow.current_job
        self.assertEqual(selected.context["step"], "shipping_contact")
        self.assertEqual(selected.request_payload["contactNumber"], 0)
        self.assertTrue(selected.request_payload["input"]["isDefault"])
        self.assertEqual(submit.call_count, 3)

    def test_existing_sole_default_is_cleared_on_explicit_selection_but_not_on_readback(self):
        self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": self.remote["addresses"][0]})
        self.assertEqual(self.service._pending_default_contact_clear_refs(self.workflow, role="shipping"),
                         [{"address_sub_number": 0, "contact_number": 0}])
        self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        self.assertFalse(self.service._is_step_applicable(self.workflow, "repair_default_contacts"))
        self.assertFalse(self.service._is_step_applicable(self.workflow, "verify_repaired_contacts"))

    def test_billing_cleanup_queue_never_touches_other_addresses(self):
        self.workflow.state["pending_default_billing_clear_contacts"] = [
            {"address_sub_number": 3, "contact_number": 0},
            {"address_sub_number": 0, "contact_number": 0},
        ]
        self.assertEqual(self.service._pending_default_contact_clear_refs(self.workflow, role="billing"),
                         [{"address_sub_number": 0, "contact_number": 0}])

    def test_check_repairs_duplicate_standards_including_selected_and_a_missing_billing_default(self):
        self.order.billing_address = Address.objects.create(customer=self.customer, erp_ans_nr=3, erp_asp_nr=7)
        self.workflow.state = self.service._initial_workflow_state(self.order)
        self.remote["addresses"][0]["contacts"][0]["isDefault"] = True
        self.remote["addresses"][0]["isDefaultBilling"] = False
        self.remote["defaultBillingAddressNumber"] = 3
        self.remote["addresses"].extend([
            {"addressSubNumber": 3, "isDefaultBilling": True, "contacts": [{"contactNumber": 7, "isDefault": False}]},
            {"addressSubNumber": 4, "contacts": [{"contactNumber": 7, "isDefault": True}]},
        ])
        self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        repairs = self.workflow.state["pending_contact_repairs"]
        self.assertEqual(
            [(item["address_sub_number"], item["contact_number"], item["is_default"]) for item in repairs],
            [(0, 2, False), (0, 0, False), (0, 0, True), (3, 7, True)],
        )

    def test_company_without_person_never_clears_default_or_creates_a_contact(self):
        self.address.first_name = self.address.last_name = ""
        self.address.erp_asp_nr = None
        self.address.save()
        self.workflow.state = self.service._initial_workflow_state(self.order)
        self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": self.remote["addresses"][0]})
        for step in ("clear_default_shipping_contact", "shipping_contact", "clear_default_billing_contact", "billing_contact"):
            self.assertFalse(self.service._is_step_applicable(self.workflow, step), step)
        self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        self.assertFalse(self.workflow.state.get("pending_contact_repairs"))

    def test_wrong_contact_response_cannot_override_selected_zero(self):
        job = MicrotechGraphQLJob(request_payload={"addressSubNumber": 0, "contactNumber": 0})
        with self.assertRaisesRegex(ValueError, "statt 0"):
            self.service._apply_result(self.workflow, "shipping_contact", {
                "contactPerson": {"addressSubNumber": 0, "contactNumber": 2},
            }, job=job)
        self.address.refresh_from_db()
        self.assertEqual(self.address.erp_asp_nr, 0)

    def test_partial_postal_job_cannot_create_an_unverified_second_contact(self):
        job = MicrotechGraphQLJob(operation="updatePostalAddress", request_payload={"addressSubNumber": 0})
        with self.assertRaisesRegex(ValueError, "vollständige Ansprechpartnerliste"):
            self.service._apply_result(self.workflow, "shipping_address", {
                "postalAddress": {"addressNumber": 46555, "addressSubNumber": 0},
            }, job=job)

    def test_foreign_contact_cannot_be_used_to_clear_or_change_a_default(self):
        job = MicrotechGraphQLJob(operation="updatePostalAddress", request_payload={"addressSubNumber": 0})
        postal = self.remote["addresses"][0]
        postal["contacts"][0].update(addressSubNumber=1, isDefault=True)
        with self.assertRaisesRegex(ValueError, "widersprüchliche Ansprechpartnerdaten"):
            self.service._apply_result(self.workflow, "shipping_address", {"postalAddress": postal}, job=job)
        self.assertNotIn("shipping_ans_nr", self.workflow.state)

    def test_reexport_cannot_write_the_contact_to_a_different_customer(self):
        with self.assertRaisesRegex(ValueError, "Kunden 3456 statt 46555"):
            self.service._apply_result(self.workflow, "probe_vorgang", {
                "records": [{"BelegNr": "WB1", "AdrNr": "3456", "VorgangArt": 111}],
            })

    def test_old_step_cannot_send_verified_person_after_manual_contact_correction(self):
        self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        Address.objects.filter(pk=self.address.pk).update(erp_asp_nr=2)
        with self.assertRaisesRegex(ValueError, "Adresszuordnung wurde"):
            self.service.submit_step(self.workflow, "write_vorgang")

    def test_duplicate_shipping_roles_stop_export_before_another_write(self):
        self.remote["addresses"].append({"addressSubNumber": 8, "isDefaultShipping": True})
        with self.assertRaisesRegex(ValueError, "isDefaultShipping"):
            self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        self.assertFalse(self.workflow.state.get("pending_contact_repairs"))

    def test_separate_billing_never_adopts_implicit_delivery_address(self):
        self.address.erp_ans_nr = self.address.erp_asp_nr = None
        self.address.save()
        self.order.billing_address = Address.objects.create(customer=self.customer, street="Andere Straße")
        self.workflow.state = {
            "is_new_customer": True, "requested_customer_number": "900012",
            "billing_same_as_shipping": False, "billing_contact_same_as_shipping": False,
        }
        self.service._apply_result(self.workflow, "write_customer", {"customer": self.remote})
        self.assertEqual(self.workflow.state["shipping_ans_nr"], 0)
        self.assertNotIn("billing_ans_nr", self.workflow.state)
        self.assertIsNone(self.order.billing_address.erp_ans_nr)

    def test_existing_unmapped_address_reuses_the_unique_implicit_record(self):
        self.address.erp_ans_nr = self.address.erp_asp_nr = None
        self.address.save()
        self.workflow.state = self.service._initial_workflow_state(self.order)
        data = {"name1": "Firma", "name2": "Beispiel GmbH", "street": "Hauptstr. 1",
                "zipCode": "34117", "city": "Kassel"}
        self.remote["addresses"][0].update(data)
        self.remote["addresses"][0]["contacts"][1]["email"] = self.address.email
        job = MicrotechGraphQLJob(request_payload={"input": data})
        self.service._apply_result(self.workflow, "write_customer", {"customer": self.remote}, job=job)
        self.address.refresh_from_db()
        self.assertEqual((self.address.erp_ans_nr, self.address.erp_asp_nr), (0, 0))

    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_default_changed_during_sync_is_repaired_and_read_back_before_order_creation(self, submit):
        people = self.remote["addresses"][0]["contacts"]
        people[0]["isDefault"], people[1]["isDefault"] = True, False
        self.service._apply_result(self.workflow, "verify_default_addresses", {"customer": self.remote})
        for number, flag in ((2, False), (0, True)):
            self.service.submit_step(self.workflow, "repair_default_contacts")
            self.assertEqual(submit.call_args.kwargs["request_payload"],
                             {"addressNumber": 46555, "addressSubNumber": 0, "contactNumber": number,
                              "input": {"isDefault": flag}})
            self.service._apply_result(
                self.workflow, "repair_default_contacts", {},
                job=MicrotechGraphQLJob(request_payload=submit.call_args.kwargs["request_payload"]),
            )
        self.assertFalse(self.service._is_step_applicable(self.workflow, "repair_default_contacts"))
        self.assertTrue(self.service._is_step_applicable(self.workflow, "verify_repaired_contacts"))
        with self.assertRaisesRegex(ValueError, "nicht eindeutig"):
            self.service._apply_result(self.workflow, "verify_repaired_contacts", {"customer": self.remote})
        people[0]["isDefault"], people[1]["isDefault"] = False, True
        self.service._apply_result(self.workflow, "verify_repaired_contacts", {"customer": self.remote})
        self.assertEqual(self.workflow.state["vorgang_contact_fields"]["ReAspNNa"], "Meyer")

    def test_order_snapshots_both_verified_contacts_and_respects_explicit_rules(self):
        other = {"addressSubNumber": 3, "contacts": [{
            "contactNumber": 0, "isDefault": True, "lastName": "Schulz", "firstName": "Berta",
            "displayName": "Berta Schulz", "phone": "123",
        }]}
        self.remote["addresses"].append(other)
        self.remote["defaultBillingAddressNumber"] = 3
        rule = ResolvedOrderRule(dataset_actions=(ResolvedDatasetAction(
            action_type=MicrotechOrderRuleAction.ActionType.SET_FIELD, dataset_source_identifier="Vorgang - Vorgange",
            dataset_field_name="LiAspAbt", target_value="Versand",
        ),))
        service = OrderUpsertMicrotechService()
        with patch("microtech.rule_engine.mapping_resolver.resolve_order_mapping_fields", return_value=None):
            result = service._build_graphql_order_inputs(
                order=self.order, positions=[], order_type_number=1, customer_number="46555", resolved_rule=rule,
                contact_fields=service._vorgang_contact_fields(self.remote),
            )
        for payload in result:
            fields = {item["name"]: item["value"] for item in payload["datasetFields"]}
            self.assertEqual(len(fields), len(payload["datasetFields"]))
            self.assertEqual((fields["LiAspNNa"], fields["ReAspNNa"]), ("Meyer", "Schulz"))
            self.assertEqual((fields["LiAspTel1"], fields["ReAspTel1"]), ("", "123"))
            self.assertEqual((fields["LiAspAbt"], fields["ReAspEMail1"]), ("Versand", ""))

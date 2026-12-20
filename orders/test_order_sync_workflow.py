from decimal import Decimal

from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase
from unittest.mock import MagicMock, patch

from customer.models import Address, Customer
from orders.models import MicrotechOrderSyncWorkflow, Order

_ORDER_SEQ = [0]


def make_order() -> Order:
    """Erzeugt eine minimale, gültige Order-Instanz für Tests."""
    _ORDER_SEQ[0] += 1
    n = _ORDER_SEQ[0]
    api_id = f"WF{n}"
    customer = Customer.objects.create(erp_nr=f"100{n:05d}", name="Testkunde GmbH", is_gross=True)
    billing = Address.objects.create(customer=customer, first_name="Max", last_name="Mustermann", country_code="DE", is_invoice=True)
    shipping = Address.objects.create(customer=customer, first_name="Max", last_name="Mustermann", country_code="DE", is_shipping=True)
    return Order.objects.create(
        api_id=api_id,
        order_number=f"ORDER-{api_id}",
        customer=customer,
        billing_address=billing,
        shipping_address=shipping,
        payment_method="Rechnung",
        shipping_method="Standard",
        total_price=Decimal("0.00"),
        shopware_price_snapshot={"version": 1, "currency": "EUR", "price": {"taxStatus": "tax-free", "netPrice": "0.00", "totalPrice": "0.00"}, "shipping": {}, "lines": []},
        total_tax=Decimal("0.00"),
        shipping_costs=Decimal("0.00"),
    )


from orders.services.order_sync_workflow import OrderSyncWorkflowService  # noqa: E402


class AddressMappingGuardTest(SimpleTestCase):
    def test_different_streets_cannot_share_microtech_address_with_different_contacts(self):
        shipping = Address(pk=970, street="Ernst-Tellering-Str. 24c", postal_code="40764", city="Langenfeld", country_code="DE")
        billing = Address(pk=973, street="Herzogstr. 8", postal_code="40764", city="Langenfeld", country_code="DE")
        workflow = MagicMock(state={})
        service = OrderSyncWorkflowService()

        with patch.object(service, "_resolve_addresses", return_value=(shipping, billing)), patch.object(
            service,
            "_address_mappings",
            return_value={
                "shipping": {"address_id": 970, "ans_nr": 1, "asp_nr": 1},
                "billing": {"address_id": 973, "ans_nr": 1, "asp_nr": 0},
            },
        ):
            with self.assertRaisesMessage(ValueError, "dieselbe Microtech-Anschrift"):
                service._assert_address_mappings_current(workflow)


class DefaultAddressVerificationTest(TestCase):
    def test_distinct_addresses_need_postal_billing_correction(self):
        workflow = MagicMock(state={"shipping_ans_nr": 3, "billing_ans_nr": 1})
        service = OrderSyncWorkflowService()
        self.assertTrue(service._is_step_applicable(workflow, "clear_shipping_billing_default"))
        self.assertTrue(service._is_step_applicable(workflow, "set_billing_postal_default"))

    def test_same_address_skips_postal_billing_correction(self):
        workflow = MagicMock(state={"shipping_ans_nr": 3, "billing_ans_nr": 3})
        service = OrderSyncWorkflowService()
        self.assertFalse(service._is_step_applicable(workflow, "clear_shipping_billing_default"))
        self.assertFalse(service._is_step_applicable(workflow, "set_billing_postal_default"))

    def test_remote_defaults_must_match_order_mapping(self):
        order = make_order()
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=3, erp_asp_nr=7)
        Address.objects.filter(pk=order.billing_address_id).update(erp_ans_nr=1, erp_asp_nr=4)
        order = Order.objects.get(pk=order.pk)
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order, state={"shipping_ans_nr": 3, "billing_ans_nr": 1},
        )
        service = OrderSyncWorkflowService()
        with self.assertRaisesMessage(ValueError, "nicht wie zugeordnet"):
            service._apply_result(
                workflow,
                "verify_default_addresses",
                {"customer": {"customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 3, "defaultBillingAddressNumber": 3}},
            )
        with self.assertRaisesMessage(ValueError, "isDefaultBilling nicht eindeutig"):
            service._apply_result(
                workflow,
                "verify_default_addresses",
                {"customer": {"customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 3, "defaultBillingAddressNumber": 1,
                              "addresses": [
                                  {"addressSubNumber": 3, "isDefaultShipping": True,
                                   "isDefaultBilling": True, "contacts": [
                                       {"contactNumber": 7, "isDefault": True}]},
                                  {"addressSubNumber": 1, "isDefaultShipping": False,
                                   "isDefaultBilling": True, "contacts": [
                                       {"contactNumber": 4, "isDefault": True}]},
                              ]}},
            )
        service._apply_result(
            workflow,
            "verify_default_addresses",
            {"customer": {"customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 3, "defaultBillingAddressNumber": 1,
                          "addresses": [
                              {"addressSubNumber": 3, "isDefaultShipping": True,
                               "isDefaultBilling": False, "contacts": [
                                   {"contactNumber": 7, "isDefault": True}]},
                              {"addressSubNumber": 1, "isDefaultShipping": False,
                               "isDefaultBilling": True, "contacts": [
                                   {"contactNumber": 4, "isDefault": True}]},
                          ]}},
        )

    def test_wrong_remote_default_contact_is_queued_for_repair(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        service = OrderSyncWorkflowService()
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0,
            "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": False},
                {"contactNumber": 2, "isDefault": True},
            ]}],
        }}

        service._apply_result(workflow, "verify_default_addresses", result)
        self.assertEqual(workflow.state["pending_contact_repairs"], [
            {"address_sub_number": 0, "contact_number": 2, "is_default": False},
            {"address_sub_number": 0, "contact_number": 1, "is_default": True},
        ])
        result["customer"]["addresses"][0]["contacts"] = [
            {"contactNumber": 1, "isDefault": True},
            {"contactNumber": 2, "isDefault": False},
        ]
        service._apply_result(workflow, "verify_repaired_contacts", result)

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_wrong_contact_verification_schedules_repair_before_vorgang(self, mock_submit):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order, state=state, status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="verify_default_addresses",
            step_log=[
                {"step": step, "status": "completed"}
                for step in OrderSyncWorkflowService.STEP_ORDER
                if step not in ("verify_default_addresses", "repair_default_contacts",
                                "verify_repaired_contacts", "write_vorgang", "verify_vorgang_prices")
            ],
        )
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_READ,
            operation="requestCustomer",
            status=MicrotechGraphQLJob.Status.SUCCEEDED,
            context={"workflow_id": workflow.pk, "step": "verify_default_addresses",
                     "address_mappings": OrderSyncWorkflowService()._address_mappings(workflow)},
            result_payload={"customer": {
                "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0,
                "defaultBillingAddressNumber": 0,
                "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                               "isDefaultBilling": True, "contacts": [
                    {"contactNumber": 1, "isDefault": False},
                    {"contactNumber": 2, "isDefault": True},
                ]}],
            }},
        )

        OrderSyncWorkflowService().advance(job)

        workflow.refresh_from_db()
        self.assertEqual(workflow.state["pending_contact_repairs"][0]["contact_number"], 2)
        mock_submit.assert_called_once_with(workflow, "repair_default_contacts")

    def test_multiple_non_default_contacts_do_not_block_export(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)

        OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", {
            "customer": {"customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
                         "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                                        "isDefaultBilling": True, "contacts": [
                             {"contactNumber": 1, "isDefault": True},
                             {"contactNumber": 2, "isDefault": False},
                             {"contactNumber": 3, "isDefault": False},
                         ]}]},
        })

        self.assertEqual(workflow.state["pending_contact_repairs"], [])
        self.assertFalse(workflow.state["contact_repair_required"])
        self.assertFalse(OrderSyncWorkflowService()._is_step_applicable(workflow, "repair_default_contacts"))
        self.assertFalse(OrderSyncWorkflowService()._is_step_applicable(workflow, "verify_repaired_contacts"))

    def test_two_default_contacts_are_repaired_one_job_at_a_time(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"erp_nr": order.customer.erp_nr, "address_number": int(order.customer.erp_nr),
                      "shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        service = OrderSyncWorkflowService()
        snapshot = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": True},
                {"contactNumber": 3, "isDefault": False},
            ]}],
        }}
        service._apply_result(workflow, "verify_default_addresses", snapshot)
        self.assertEqual(workflow.state["pending_contact_repairs"], [
            {"address_sub_number": 0, "contact_number": 1, "is_default": False},
            {"address_sub_number": 0, "contact_number": 2, "is_default": False},
            {"address_sub_number": 0, "contact_number": 1, "is_default": True},
        ])

        with patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService"), patch(
            "orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job"
        ) as submit:
            submit.return_value = MagicMock(pk=1)
            for number, flag in ((1, False), (2, False), (1, True)):
                service.submit_step(workflow, "repair_default_contacts")
                payload = submit.call_args.kwargs["request_payload"]
                self.assertEqual(payload["contactNumber"], number)
                self.assertEqual(payload["input"], {"isDefault": flag})
                service._apply_result(
                    workflow, "repair_default_contacts", {},
                    job=MagicMock(context={"address_mappings": service._address_mappings(workflow)},
                                  request_payload=payload),
                )
        self.assertEqual(workflow.state["pending_contact_repairs"], [])
        self.assertTrue(service._is_step_applicable(workflow, "verify_repaired_contacts"))
        snapshot["customer"]["addresses"][0]["contacts"][1]["isDefault"] = False
        service._apply_result(workflow, "verify_repaired_contacts", snapshot)

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_completed_repair_advances_to_readback_once(self, mock_submit):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0,
                      "contact_repair_required": True,
                      "pending_contact_repairs": [
                          {"address_sub_number": 0, "contact_number": 2, "is_default": False},
                      ]})
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order, state=state, status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="repair_default_contacts",
            step_log=[
                {"step": step, "status": "completed"}
                for step in OrderSyncWorkflowService.STEP_ORDER
                if step not in ("repair_default_contacts", "verify_repaired_contacts",
                                "write_vorgang", "verify_vorgang_prices")
            ],
        )
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="updateContactPerson",
            status=MicrotechGraphQLJob.Status.SUCCEEDED,
            context={"workflow_id": workflow.pk, "step": "repair_default_contacts",
                     "address_mappings": OrderSyncWorkflowService()._address_mappings(workflow)},
            request_payload={"addressNumber": int(order.customer.erp_nr),
                             "addressSubNumber": 0, "contactNumber": 2,
                             "input": {"isDefault": False}},
            result_payload={"contactPerson": {"addressSubNumber": 0, "contactNumber": 2,
                                              "isDefault": False}},
        )

        OrderSyncWorkflowService().advance(job)

        workflow.refresh_from_db()
        self.assertEqual(workflow.state["pending_contact_repairs"], [])
        self.assertIn("repair_default_contacts", OrderSyncWorkflowService()._completed_steps(workflow))
        mock_submit.assert_called_once_with(workflow, "verify_repaired_contacts")

    def test_distinct_addresses_reconcile_each_selected_contact(self):
        order = make_order()
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=3, erp_asp_nr=7)
        Address.objects.filter(pk=order.billing_address_id).update(erp_ans_nr=1, erp_asp_nr=4)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 3, "billing_ans_nr": 1,
                      "billing_same_as_shipping": False, "billing_contact_same_as_shipping": False})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 3, "defaultBillingAddressNumber": 1,
            "addresses": [
                {"addressSubNumber": 3, "isDefaultShipping": True, "isDefaultBilling": False,
                 "contacts": [{"contactNumber": 7, "isDefault": False},
                              {"contactNumber": 8, "isDefault": True}]},
                {"addressSubNumber": 1, "isDefaultShipping": False, "isDefaultBilling": True,
                 "contacts": [{"contactNumber": 4, "isDefault": True},
                              {"contactNumber": 5, "isDefault": True}]},
            ],
        }}

        OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", result)
        self.assertEqual(workflow.state["pending_contact_repairs"], [
            {"address_sub_number": 1, "contact_number": 4, "is_default": False},
            {"address_sub_number": 1, "contact_number": 5, "is_default": False},
            {"address_sub_number": 1, "contact_number": 4, "is_default": True},
            {"address_sub_number": 3, "contact_number": 8, "is_default": False},
            {"address_sub_number": 3, "contact_number": 7, "is_default": True},
        ])

    def test_same_postal_address_cannot_select_two_different_contacts(self):
        order = make_order()
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        Address.objects.filter(pk=order.billing_address_id).update(erp_ans_nr=0, erp_asp_nr=2)
        order = Order.objects.get(pk=order.pk)
        with self.assertRaisesMessage(ValueError, "Standard-Ansprechpartner"):
            OrderSyncWorkflowService()._initial_workflow_state(order)
        # A workflow persisted before the early guard must also stop at readback.
        state = {"shipping_ans_nr": 0, "billing_ans_nr": 0, "billing_contact_same_as_shipping": False}
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": False},
            ]}],
        }}
        with self.assertRaisesMessage(ValueError, "verschiedenen Ansprechpartnern"):
            OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", result)

    def test_missing_selected_contact_is_not_replaced_by_another(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 2, "isDefault": True},
            ]}],
        }}
        with self.assertRaisesMessage(ValueError, "fehlt an Microtech-Anschrift 0"):
            OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", result)

    def test_multiple_defaults_without_selected_contact_are_ambiguous(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": True},
            ]}],
        }}
        with self.assertRaisesMessage(ValueError, "keine ausgewählte Microtech-AnspNr"):
            OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", result)

    def test_one_wrong_default_without_local_contact_is_not_accepted(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 2, "isDefault": True},
            ]}],
        }}
        with self.assertRaisesMessage(ValueError, "keine ausgewählte Microtech-AnspNr"):
            OrderSyncWorkflowService()._apply_result(workflow, "verify_default_addresses", result)
        with self.assertRaisesMessage(ValueError, "keine vollständige Microtech-AnsNr/AnspNr-Zuordnung"):
            OrderSyncWorkflowService().submit_step(workflow, "write_vorgang")

    def test_failed_contact_repair_readback_stops_before_order(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        state = OrderSyncWorkflowService()._initial_workflow_state(order)
        state.update({"shipping_ans_nr": 0, "billing_ans_nr": 0,
                      "contact_repair_required": True, "pending_contact_repairs": []})
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order, state=state)
        result = {"customer": {
            "customerNumber": order.customer.erp_nr, "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True,
                           "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": True},
            ]}],
        }}
        with self.assertRaisesMessage(ValueError, "nach der Korrektur nicht eindeutig"):
            OrderSyncWorkflowService()._apply_result(workflow, "verify_repaired_contacts", result)

    def test_contact_remap_while_paused_is_not_overwritten(self):
        order = make_order()
        Address.objects.filter(pk=order.shipping_address_id).update(erp_ans_nr=0, erp_asp_nr=1)
        order = Order.objects.get(pk=order.pk)
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order, state=OrderSyncWorkflowService()._initial_workflow_state(order),
        )
        service = OrderSyncWorkflowService()
        self.assertEqual(order.shipping_address.erp_asp_nr, 1)  # Cached relation.
        Address.objects.filter(pk=order.shipping_address_id).update(erp_asp_nr=2)

        self.assertEqual(service._target_contact_number(workflow, role="shipping"), 2)
        with self.assertRaisesMessage(ValueError, "Ansprechpartner wurde seit dem Start"):
            service.submit_step(workflow, "write_vorgang")


class NextStepResolverTest(TestCase):
    def _wf(self, *, state=None, completed=None):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            state=state or {},
            step_log=[{"step": s, "status": "completed"} for s in (completed or [])],
        )
        return wf

    def test_first_step_is_customer_upsert(self):
        wf = self._wf()
        self.assertEqual(OrderSyncWorkflowService().next_step(wf), "write_customer")

    def test_new_customer_writes_back_resolved_adrnr_before_address_sync(self):
        wf = self._wf(
            state={"is_new_customer": True},
            completed=["write_customer"],
        )
        self.assertEqual(OrderSyncWorkflowService().next_step(wf), "writeback_adrnr")

    def test_existing_customer_skips_writeback_and_syncs_shipping_address(self):
        wf = self._wf(
            state={"is_new_customer": False},
            completed=["write_customer"],
        )
        self.assertEqual(OrderSyncWorkflowService().next_step(wf), "shipping_address")

    def test_syncs_shipping_address_after_customer_number_writeback(self):
        wf = self._wf(
            state={"is_new_customer": True},
            completed=["write_customer", "writeback_adrnr"],
        )
        self.assertEqual(OrderSyncWorkflowService().next_step(wf), "shipping_address")

    def test_different_billing_address_is_synced_after_shipping_contact(self):
        wf = self._wf(
            state={"is_new_customer": False, "billing_same_as_shipping": False},
            completed=["write_customer", "shipping_address", "shipping_contact"],
        )

        self.assertEqual(OrderSyncWorkflowService().next_step(wf), "billing_address")

    def test_same_billing_address_skips_the_separate_billing_steps(self):
        wf = self._wf(state={"billing_same_as_shipping": True})

        self.assertFalse(OrderSyncWorkflowService()._is_step_applicable(wf, "billing_address"))
        self.assertFalse(OrderSyncWorkflowService()._is_step_applicable(wf, "billing_contact"))

    def test_separately_saved_identical_addresses_are_synced_once(self):
        order = make_order()

        state = OrderSyncWorkflowService()._initial_workflow_state(order)

        self.assertTrue(state["billing_same_as_shipping"])

    def test_different_postal_emails_require_separate_addresses(self):
        order = make_order()
        order.shipping_address.email = "delivery@example.test"
        order.billing_address.email = "invoice@example.test"

        state = OrderSyncWorkflowService()._initial_workflow_state(order)

        self.assertFalse(state["billing_same_as_shipping"])

    def test_missing_order_billing_address_is_rejected_instead_of_using_shipping_address(self):
        order = make_order()
        order.billing_address = None
        order.save(update_fields=("billing_address", "updated_at"))

        with self.assertRaisesMessage(ValueError, "Rechnungsadresse"):
            OrderSyncWorkflowService()._resolve_addresses(order)

    def test_all_done_returns_none(self):
        wf = self._wf(
            state={"is_new_customer": True},
            completed=list(OrderSyncWorkflowService.STEP_ORDER),
        )
        self.assertIsNone(OrderSyncWorkflowService().next_step(wf))


class NewCustomerAddressMappingTest(TestCase):
    def test_shared_address_snapshot_uses_one_current_mapping(self):
        order = make_order()
        order.billing_address = order.shipping_address
        order.save(update_fields=("billing_address", "updated_at"))
        order = Order.objects.get(pk=order.pk)
        shipping = order.shipping_address
        billing = order.billing_address
        self.assertIsNot(shipping, billing)

        shipping.erp_ans_nr = 0
        shipping.save(update_fields=("erp_ans_nr", "updated_at"))
        self.assertIsNone(billing.erp_ans_nr)  # Cached before the write.

        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order, state={"shipping_ans_nr": 0, "billing_ans_nr": 0},
        )
        service = OrderSyncWorkflowService()
        mappings = service._address_mappings(workflow)
        self.assertEqual(mappings["shipping"], mappings["billing"])
        self.assertEqual(mappings["shipping"]["ans_nr"], 0)
        service._assert_address_mappings_current(
            workflow, job=MicrotechGraphQLJob(context={"address_mappings": mappings}),
        )

    def test_reuses_sole_implicit_contact_with_different_email(self):
        address = make_order().shipping_address
        address.first_name = "Max"
        address.last_name = "Mustermann"
        address.email = "order@example.test"
        address.phone = "12345"
        customer = {"addresses": [{"addressSubNumber": 0, "contacts": [{
            "contactNumber": 0, "firstName": "Max", "lastName": "Mustermann",
            "email": "other@example.test", "phone": "12345", "isDefault": True,
        }]}]}
        self.assertEqual(
            OrderSyncWorkflowService._matching_remote_contact_number(
                customer=customer, address_sub_number=0, address=address,
            ), 0,
        )


class WorkflowModelTest(TestCase):
    def test_defaults(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(order=order)
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.PENDING)
        self.assertEqual(wf.state, {})
        self.assertEqual(wf.step_log, [])
        self.assertTrue(wf.is_active)

    def test_only_one_active_workflow_per_order(self):
        order = make_order()
        MicrotechOrderSyncWorkflow.objects.create(order=order, status=MicrotechOrderSyncWorkflow.Status.WAITING)
        with self.assertRaises(IntegrityError):
            MicrotechOrderSyncWorkflow.objects.create(order=order, status=MicrotechOrderSyncWorkflow.Status.PENDING)


from unittest.mock import MagicMock, patch  # noqa: E402

from microtech.models import MicrotechGraphQLJob  # noqa: E402
from microtech.services.job_sentinel import MicrotechJobSentinelService  # noqa: E402
from orders.services.order_sync import OrderSyncService  # noqa: E402


class AdvanceHandlerTest(TestCase):
    def _job(self, workflow, step, result):
        return MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="op",
            status=MicrotechGraphQLJob.Status.SUCCEEDED,
            context={"workflow_id": workflow.id, "step": step},
            result_payload=result,
            continuation="microtech_order_sync_advance",
        )

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_advance_probe_customer_found_marks_existing(self, mock_submit):
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(), status=MicrotechOrderSyncWorkflow.Status.WAITING, current_step="probe_customer"
        )
        job = self._job(
            wf,
            "probe_customer",
            {
                "customer": {
                    "customerNumber": "100012",
                    "erpAddressNumber": 100012,
                    "defaultShippingAddressNumber": 4,
                    "addresses": [{"addressSubNumber": 8, "isDefaultShipping": True, "isDefaultBilling": True}],
                }
            },
        )

        OrderSyncWorkflowService().advance(job)

        wf.refresh_from_db()
        self.assertFalse(wf.state["is_new_customer"])
        self.assertEqual(wf.state["address_number"], 100012)
        self.assertEqual(wf.state["existing_default_shipping_ans_nr"], 8)
        self.assertEqual(wf.state["existing_default_billing_ans_nr"], 8)
        self.assertIn({"step": "probe_customer", "status": "completed"}, [
            {"step": e["step"], "status": e["status"]} for e in wf.step_log
        ])
        mock_submit.assert_called_once()  # nächster Step (write_customer) submitted

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    @patch("orders.services.order_upsert_microtech.OrderUpsertMicrotechService._sync_erp_order_id_to_shopware")
    def test_advance_write_vorgang_persists_wrapped_beleg_nr_and_vorgang_id(self, mock_shopware_sync, mock_submit):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
            state={"beleg_nr": ""},
        )
        job = self._job(
            wf,
            "write_vorgang",
            {
                "data": {
                    "vorgangJob": {
                        "vorgang": {"belegNr": "WB26/325", "description": "VORGANG-4711"}
                    }
                }
            },
        )

        OrderSyncWorkflowService().advance(job)

        order.refresh_from_db()
        wf.refresh_from_db()
        self.assertEqual(order.erp_order_id, "WB26/325")
        self.assertEqual(order.erp_vorgang_id, "VORGANG-4711")
        self.assertEqual(wf.state["erp_order_id"], "WB26/325")
        self.assertEqual(wf.state["erp_vorgang_id"], "VORGANG-4711")
        self.assertEqual(wf.state["beleg_nr"], "WB26/325")
        mock_shopware_sync.assert_called_once()

    def test_beleg_nr_extractor_accepts_operation_wrapped_payload(self):
        beleg = OrderSyncWorkflowService._beleg_nr_from_vorgang_result(
            {"data": {"createVorgang": {"vorgang": {"belegNr": "WB26/326"}}}}
        )

        self.assertEqual(beleg, "WB26/326")

    def test_vorgang_id_extractor_reads_vorgangsbezeichnung_from_dataset_record(self):
        vorgang_id = OrderSyncWorkflowService._vorgang_id_from_vorgang_result(
            {"records": [{"BelegNr": "WB26/326", "Bez": "VORGANG-4712"}]}
        )

        self.assertEqual(vorgang_id, "VORGANG-4712")

    def test_vorgangsart_extractor_reads_dataset_record(self):
        vorgangsart_id = OrderSyncWorkflowService._vorgangsart_from_vorgang_result(
            {"records": [{"BelegNr": "WB26/326", "VorgangArt": "111"}]}
        )

        self.assertEqual(vorgangsart_id, "111")

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_advance_probe_vorgang_blocks_a_converted_document(self, mock_submit):
        order = make_order()
        order.erp_order_id = "RE-2026-42"
        order.erp_vorgang_id = "Rechnung 2026-42"
        order.save(update_fields=("erp_order_id", "erp_vorgang_id", "updated_at"))
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="probe_vorgang",
        )
        job = self._job(
            workflow,
            "probe_vorgang",
            {"records": [{"BelegNr": "RE-2026-42", "VorgangArt": "120"}]},
        )

        OrderSyncWorkflowService().advance(job)

        workflow.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        self.assertIn("Vorgangsart 120", workflow.error_message)
        self.assertEqual(order.erp_order_id, "RE-2026-42")
        self.assertEqual(order.erp_vorgang_id, "Rechnung 2026-42")
        mock_submit.assert_not_called()

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_advance_ignores_stale_step(self, mock_submit):
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(), status=MicrotechOrderSyncWorkflow.Status.WAITING, current_step="write_customer"
        )
        job = self._job(wf, "probe_customer", {"customer": None})

        OrderSyncWorkflowService().advance(job)

        mock_submit.assert_not_called()

    def test_apply_address_result_falls_back_to_persisted_address_sub_number(self):
        order = make_order()
        order.shipping_address.erp_ans_nr = 7
        order.shipping_address.save(update_fields=("erp_ans_nr",))
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_address",
            state={"billing_same_as_shipping": True},
        )

        OrderSyncWorkflowService()._apply_result(wf, "shipping_address", {})

        self.assertEqual(wf.state["shipping_ans_nr"], 7)
        self.assertEqual(wf.state["billing_ans_nr"], 7)

    def test_apply_address_result_reads_customer_addresses(self):
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_address",
            state={"billing_same_as_shipping": False},
        )
        result = {
            "customer": {
                "addresses": [
                    {"addressSubNumber": 4, "isDefaultShipping": False},
                    {"addressSubNumber": 8, "isDefaultShipping": True},
                ]
            }
        }

        OrderSyncWorkflowService()._apply_result(wf, "shipping_address", result)

        self.assertEqual(wf.state["shipping_ans_nr"], 8)

    def test_apply_created_address_without_sub_number_defaults_to_first_sub_number(self):
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="createPostalAddress",
            status=MicrotechGraphQLJob.Status.SUCCEEDED,
        )
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_address",
            state={"address_number": int(order.customer.erp_nr), "billing_same_as_shipping": True},
            current_job=job,
        )

        OrderSyncWorkflowService()._apply_result(wf, "shipping_address", {}, job=job)

        order.shipping_address.refresh_from_db()
        self.assertNotIn("shipping_ans_nr", wf.state)
        self.assertNotIn("billing_ans_nr", wf.state)
        self.assertIsNone(order.shipping_address.erp_ans_nr)

    def test_apply_write_customer_remembers_remote_address_inventory_and_all_default_flags(self):
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_customer",
            state={"requested_customer_number": "100001"},
        )

        OrderSyncWorkflowService()._apply_result(
            wf,
            "write_customer",
            {
                "customer": {
                    "customerNumber": "100001",
                    "erpAddressNumber": 100001,
                    "defaultShippingAddressNumber": 2,
                    "addresses": [
                        {"addressSubNumber": 2, "isDefaultShipping": True},
                        {"addressSubNumber": 4, "isDefaultShipping": True, "isDefaultBilling": True},
                    ],
                }
            },
        )

        self.assertTrue(wf.state["remote_address_inventory_known"])
        self.assertEqual(wf.state["remote_address_sub_numbers"], [2, 4])
        self.assertEqual(wf.state["existing_default_shipping_ans_nrs"], [2, 4])
        self.assertEqual(wf.state["existing_default_billing_ans_nrs"], [4])

    def test_apply_write_customer_keeps_zero_in_remote_address_inventory(self):
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_customer",
            state={"requested_customer_number": "100001"},
        )

        OrderSyncWorkflowService()._apply_result(
            wf,
            "write_customer",
            {
                "customer": {
                    "customerNumber": "100001",
                    "erpAddressNumber": 100001,
                    "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True}],
                }
            },
        )

        self.assertEqual(wf.state["remote_address_sub_numbers"], [0])
        self.assertEqual(wf.state["existing_default_shipping_ans_nrs"], [0])
        self.assertEqual(wf.state["existing_default_billing_ans_nrs"], [0])

    def test_apply_new_customer_reuses_its_only_implicit_address_for_shipping_and_billing(self):
        order = make_order()
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_customer",
            state={
                "requested_customer_number": "900001",
                "is_new_customer": True,
                "billing_same_as_shipping": True,
            },
        )

        OrderSyncWorkflowService()._apply_result(
            workflow,
            "write_customer",
            {
                "customer": {
                    "customerNumber": "100001",
                    "erpAddressNumber": 100001,
                    "addresses": [{"addressSubNumber": 2}],
                }
            },
        )

        order.shipping_address.refresh_from_db()
        order.billing_address.refresh_from_db()
        self.assertEqual(workflow.state["remote_address_sub_numbers"], [2])
        self.assertEqual(workflow.state["shipping_ans_nr"], 2)
        self.assertEqual(workflow.state["billing_ans_nr"], 2)
        self.assertEqual(order.shipping_address.erp_nr, 100001)
        self.assertEqual(order.shipping_address.erp_ans_nr, 2)
        self.assertEqual(order.billing_address.erp_nr, 100001)
        self.assertEqual(order.billing_address.erp_ans_nr, 2)

    def test_apply_new_customer_reuses_its_matching_implicit_contact_once(self):
        order = make_order()
        order.shipping_address.title = "Herr"
        order.billing_address.title = "Herr"
        order.shipping_address.save(update_fields=("title",))
        order.billing_address.save(update_fields=("title",))
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_customer",
            state={
                "requested_customer_number": "900001",
                "is_new_customer": True,
                "billing_same_as_shipping": True,
                "billing_contact_same_as_shipping": True,
            },
        )

        OrderSyncWorkflowService()._apply_result(
            workflow,
            "write_customer",
            {
                "customer": {
                    "customerNumber": "100001",
                    "erpAddressNumber": 100001,
                    "addresses": [
                        {
                            "addressSubNumber": 2,
                            "contacts": [
                                {
                                    "contactNumber": 7,
                                    "isDefault": True,
                                    "salutation": "Herr",
                                    "firstName": "Max",
                                    "lastName": "Mustermann",
                                }
                            ],
                        }
                    ],
                }
            },
        )

        order.shipping_address.refresh_from_db()
        order.billing_address.refresh_from_db()
        self.assertEqual(order.shipping_address.erp_asp_nr, 7)
        self.assertEqual(order.billing_address.erp_asp_nr, 7)
        self.assertFalse(OrderSyncWorkflowService()._is_step_applicable(workflow, "billing_contact"))

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_customer_merge_contact_becomes_the_only_default_for_order_creation(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=1)
        order = make_order()
        order.shipping_address.erp_ans_nr = 12
        order.shipping_address.erp_asp_nr = 7
        order.shipping_address.save(update_fields=("erp_ans_nr", "erp_asp_nr"))
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "shipping_ans_nr": 12,
                "billing_same_as_shipping": True,
                "billing_contact_same_as_shipping": True,
                "remote_default_contacts": [
                    {"address_sub_number": 12, "contact_number": 3},
                ],
            },
        )
        service = OrderSyncWorkflowService()

        self.assertEqual(service.next_step(workflow), "write_customer")
        workflow.step_log = [
            {"step": "write_customer", "status": "completed"},
            {"step": "shipping_address", "status": "completed"},
        ]
        self.assertEqual(service.next_step(workflow), "clear_default_shipping_contact")

        service.submit_step(workflow, "clear_default_shipping_contact")
        cleanup_payload = mock_submit.call_args.kwargs["request_payload"]
        self.assertEqual(cleanup_payload["contactNumber"], 3)
        self.assertEqual(cleanup_payload["input"], {"isDefault": False})

        cleanup_job = MagicMock(request_payload=cleanup_payload)
        service._apply_result(workflow, "clear_default_shipping_contact", {}, job=cleanup_job)
        workflow.step_log.append({"step": "clear_default_shipping_contact", "status": "completed"})
        self.assertEqual(service.next_step(workflow), "shipping_contact")

        service.submit_step(workflow, "shipping_contact")
        selected_payload = mock_submit.call_args.kwargs["request_payload"]
        self.assertEqual(selected_payload["contactNumber"], 7)
        self.assertEqual(selected_payload["input"], {"isDefault": True})

    def test_apply_address_result_persists_address_identity(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_address",
            state={"address_number": int(order.customer.erp_nr), "billing_same_as_shipping": False},
        )

        OrderSyncWorkflowService()._apply_result(
            wf,
            "shipping_address",
            {"postalAddress": {"addressNumber": int(order.customer.erp_nr), "addressSubNumber": 12}},
        )

        order.shipping_address.refresh_from_db()
        self.assertEqual(order.shipping_address.erp_nr, int(order.customer.erp_nr))
        self.assertEqual(order.shipping_address.erp_ans_nr, 12)

    def test_apply_contact_result_persists_contact_identity(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_contact",
            state={"address_number": int(order.customer.erp_nr), "shipping_ans_nr": 12},
        )

        OrderSyncWorkflowService()._apply_result(
            wf,
            "shipping_contact",
            {
                "contactPerson": {
                    "addressNumber": int(order.customer.erp_nr),
                    "addressSubNumber": 12,
                    "contactNumber": 3,
                }
            },
        )

        order.shipping_address.refresh_from_db()
        self.assertEqual(order.shipping_address.erp_ans_nr, 12)
        self.assertEqual(order.shipping_address.erp_asp_nr, 3)
        self.assertIsNone(order.shipping_address.erp_asp_id)

    def test_contact_mutation_without_number_fails_instead_of_succeeding(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_contact",
            state={"address_number": int(order.customer.erp_nr), "shipping_ans_nr": 12},
        )

        with self.assertRaisesMessage(ValueError, "keine AnspNr zurückgegeben"):
            OrderSyncWorkflowService()._apply_result(
                wf, "shipping_contact", {"contactPerson": {"addressSubNumber": 12}},
            )

        order.shipping_address.refresh_from_db()
        self.assertIsNone(order.shipping_address.erp_asp_nr)

    def test_apply_contact_result_persists_zero_address_and_contact_identity(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_contact",
            state={"address_number": int(order.customer.erp_nr), "shipping_ans_nr": 0},
        )

        OrderSyncWorkflowService()._apply_result(
            wf,
            "shipping_contact",
            {
                "contactPerson": {
                    "addressNumber": int(order.customer.erp_nr),
                    "addressSubNumber": 0,
                    "contactNumber": 0,
                }
            },
        )

        order.shipping_address.refresh_from_db()
        self.assertEqual(order.shipping_address.erp_ans_nr, 0)
        self.assertEqual(order.shipping_address.erp_asp_nr, 0)
        self.assertIsNone(order.shipping_address.erp_asp_id)

    def test_apply_contact_result_reads_nested_customer_contacts(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_contact",
            state={"address_number": int(order.customer.erp_nr), "shipping_ans_nr": 8},
        )
        result = {
            "customer": {
                "addresses": [
                    {"addressSubNumber": 4, "contacts": [{"contactNumber": 1, "isDefault": True}]},
                    {"addressSubNumber": 8, "contacts": [{"contactNumber": 5, "isDefault": True}]},
                ]
            }
        }

        OrderSyncWorkflowService()._apply_result(wf, "shipping_contact", result)

        order.shipping_address.refresh_from_db()
        self.assertEqual(order.shipping_address.erp_asp_nr, 5)


class StartAndSubmitTest(TestCase):
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_start_creates_workflow_and_submits_customer_upsert(self, mock_submit, mock_client):
        job = MagicMock(pk=1)
        mock_submit.return_value = job
        order = make_order()
        order.customer.vat_id = "ATU12345678"
        order.customer.shopware_customer_group = "GC | Italien Firma B2B"
        order.customer.save(update_fields=("vat_id", "shopware_customer_group"))
        order.billing_address.country_code = "AT"
        order.billing_address.save(update_fields=("country_code",))

        wf = OrderSyncWorkflowService().start_for_order(order)

        wf.refresh_from_db()
        self.assertEqual(wf.current_step, "write_customer")
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.WAITING)
        self.assertEqual(wf.state["erp_nr"], order.customer.erp_nr)
        self.assertEqual(wf.state["requested_customer_number"], order.customer.erp_nr)
        called = mock_submit.call_args.kwargs
        self.assertEqual(called["kind"], MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT)
        self.assertEqual(called["context"]["step"], "write_customer")
        self.assertEqual(called["continuation"], "microtech_order_sync_advance")
        self.assertEqual(called["request_payload"]["input"]["taxCategory"], 3)

    @patch("orders.services.order_sync_workflow.resolve_order_rule_with_mode")
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_customer_step_applies_adressen_tax_category_rule(
        self,
        mock_submit,
        mock_client,
        mock_resolve_rule,
    ):
        from microtech.models import MicrotechOrderRuleAction
        from orders.services.order_rule_resolver import ResolvedDatasetAction, ResolvedOrderRule

        mock_submit.return_value = MagicMock(pk=1)
        mock_resolve_rule.return_value = ResolvedOrderRule(
            dataset_actions=(
                ResolvedDatasetAction(
                    action_type=MicrotechOrderRuleAction.ActionType.SET_FIELD,
                    dataset_source_identifier="Adressen - Adressen",
                    dataset_name="Adressen",
                    dataset_field_name="UStKat",
                    dataset_field_type="Integer",
                    target_value="3",
                ),
            ),
        )
        order = make_order()

        OrderSyncWorkflowService().start_for_order(order)

        input_data = mock_submit.call_args.kwargs["request_payload"]["input"]
        self.assertEqual(input_data["taxCategory"], 3)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_new_customer_updates_its_implicit_address_instead_of_creating_a_second_one(
        self,
        mock_submit,
        mock_client,
    ):
        mock_submit.return_value = MagicMock(pk=1)
        order = make_order()
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_customer",
            state={
                "requested_customer_number": "900001",
                "is_new_customer": True,
                "billing_same_as_shipping": True,
            },
        )
        service = OrderSyncWorkflowService()

        service._apply_result(
            workflow,
            "write_customer",
            {
                "customer": {
                    "customerNumber": "100001",
                    "erpAddressNumber": 100001,
                    "addresses": [{"addressSubNumber": 2}],
                }
            },
        )
        service.submit_step(workflow, "shipping_address")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updatePostalAddress")
        self.assertEqual(called["request_payload"]["addressNumber"], 100001)
        self.assertEqual(called["request_payload"]["addressSubNumber"], 2)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_start_reexports_order_with_stale_beleg_references(self, mock_submit, mock_client):
        """Ein Re-Export sondiert den Vorgang, ohne seine Referenzen vorab zu löschen."""
        mock_submit.return_value = MagicMock(pk=2)
        order = make_order()
        order.erp_order_id = "WB26/325"
        order.erp_vorgang_id = "{1234}"
        order.save(update_fields=("erp_order_id", "erp_vorgang_id", "updated_at"))

        wf = OrderSyncWorkflowService().start_for_order(order)

        order.refresh_from_db()
        self.assertEqual(order.erp_order_id, "WB26/325")
        self.assertEqual(order.erp_vorgang_id, "{1234}")
        self.assertEqual(wf.current_step, "write_customer")
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.WAITING)
        self.assertTrue(wf.state["force_vorgang_probe"])
        # Trotz gespeicherter BelegNr sondiert der Workflow den Vorgang erneut,
        # statt blind zu aktualisieren.
        self.assertTrue(
            OrderSyncWorkflowService()._is_step_applicable(wf, "probe_vorgang")
        )

    def test_start_rejects_order_excluded_from_export(self):
        order = make_order()
        order.microtech_export_enabled = False
        order.microtech_export_exclusion_reason = "Testausschluss"
        order.save(
            update_fields=(
                "microtech_export_enabled",
                "microtech_export_exclusion_reason",
                "updated_at",
            )
        )

        with self.assertRaises(ValueError) as raised:
            OrderSyncWorkflowService().start_for_order(order)

        self.assertIn("Testausschluss", str(raised.exception))

    def test_start_keeps_beleg_references_while_a_workflow_is_active(self):
        order = make_order()
        order.erp_order_id = "WB26/325"
        order.save(update_fields=("erp_order_id", "updated_at"))
        MicrotechOrderSyncWorkflow.objects.create(order=order, status=MicrotechOrderSyncWorkflow.Status.WAITING)

        with self.assertRaises(ValueError):
            OrderSyncWorkflowService().start_for_order(order)

        order.refresh_from_db()
        self.assertEqual(order.erp_order_id, "WB26/325")

    def test_start_rejects_second_active_workflow(self):
        order = make_order()
        MicrotechOrderSyncWorkflow.objects.create(order=order, status=MicrotechOrderSyncWorkflow.Status.WAITING)
        with self.assertRaises(ValueError):
            OrderSyncWorkflowService().start_for_order(order)

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService._advance")
    def test_start_pending_workflow_locks_only_workflow_with_nullable_order_relations(self, mock_advance):
        order = make_order()
        order.customer = None
        order.billing_address = None
        order.shipping_address = None
        order.save(update_fields=("customer", "billing_address", "shipping_address", "updated_at"))
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=order)

        started = OrderSyncWorkflowService().start_pending_workflow(workflow_id=workflow.pk)

        self.assertEqual(started.pk, workflow.pk)
        self.assertEqual(started.status, MicrotechOrderSyncWorkflow.Status.RUNNING)
        mock_advance.assert_called_once_with(started)

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService._submit_order_step")
    def test_remote_job_recovery_locks_only_workflow_with_nullable_order_relations(self, mock_submit):
        order = make_order()
        order.customer = None
        order.billing_address = None
        order.shipping_address = None
        order.save(update_fields=("customer", "billing_address", "shipping_address", "updated_at"))
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.ORDER_UPSERT,
            operation="createVorgang",
            status=MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
            external_job_id="lost-vorgang-job",
        )
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
            current_job=job,
        )

        recovered = OrderSyncWorkflowService().recover_missing_remote_job(
            workflow_id=workflow.pk,
            job_id=job.pk,
            error_message="remote job not found",
        )

        self.assertTrue(recovered)
        workflow.refresh_from_db()
        self.assertEqual(workflow.current_step, "probe_vorgang")
        mock_submit.assert_called_once_with(workflow, "probe_vorgang")


class LocalStepTest(TestCase):
    @patch("customer.services.customer_upsert_microtech.CustomerUpsertMicrotechService._sync_new_customer_number_to_shopware")
    def test_writeback_adrnr_calls_shopware_sync(self, mock_sync):
        mock_sync.return_value = True
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            state={"erp_nr": order.customer.erp_nr, "is_new_customer": True},
        )

        OrderSyncWorkflowService()._run_local_step(wf, "writeback_adrnr")

        mock_sync.assert_called_once()
        self.assertEqual(mock_sync.call_args.kwargs["erp_nr"], order.customer.erp_nr)


class OrderStepTest(TestCase):
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_write_vorgang_creates_with_the_resolved_customer_number(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=5)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            state={"erp_nr": "10042"},
        )

        with patch(
            "orders.services.order_upsert_microtech.OrderUpsertMicrotechService._build_graphql_positions",
            return_value=([], MagicMock()),
        ) as mock_positions:
            OrderSyncWorkflowService()._submit_order_step(wf, "write_vorgang")

        called = mock_submit.call_args.kwargs
        self.assertFalse(mock_positions.call_args.kwargs["allow_remote_article_lookup"])
        self.assertEqual(called["kind"], MicrotechGraphQLJob.Kind.ORDER_UPSERT)
        self.assertEqual(called["operation"], "createVorgang")
        self.assertEqual(called["request_payload"]["input"]["customerNumber"], "10042")

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_write_vorgang_updates_a_known_beleg_nr(self, mock_submit, mock_client_cls):
        """Eine bekannte BelegNr darf keinen zweiten Vorgang in Microtech anlegen."""
        mock_submit.return_value = MagicMock(pk=6)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            state={"erp_nr": "10042", "beleg_nr": "WB26/325"},
        )

        with patch(
            "orders.services.order_upsert_microtech.OrderUpsertMicrotechService._build_graphql_positions",
            return_value=([], MagicMock()),
        ):
            OrderSyncWorkflowService()._submit_order_step(wf, "write_vorgang")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["kind"], MicrotechGraphQLJob.Kind.ORDER_UPSERT)
        self.assertEqual(called["operation"], "updateVorgang")
        self.assertEqual(called["request_payload"]["belegNr"], "WB26/325")


class ShopwareAddressMatchingTest(TestCase):
    def test_upsert_address_matches_same_location_and_contact(self):
        order = make_order()
        existing = Address.objects.create(
            customer=order.customer,
            street="Hauptstr. 1",
            postal_code="34117",
            city="Kassel",
            first_name="Anna",
            last_name="Alt",
            is_shipping=True,
            erp_ans_nr=12,
            erp_asp_nr=3,
        )
        matching_contact = Address.objects.create(
            customer=order.customer,
            street="Hauptstr. 1",
            postal_code="34117",
            city="Kassel",
            first_name="Berta",
            last_name="Neu",
            erp_ans_nr=12,
            erp_asp_nr=4,
        )

        address = OrderSyncService()._upsert_address(
            customer=order.customer,
            address_data={
                "street": "Hauptstr. 1",
                "zipcode": "34117",
                "city": "Kassel",
                "firstName": "Berta",
                "lastName": "Neu",
            },
            fallback_email="",
            is_invoice=False,
            is_shipping=True,
        )

        existing.refresh_from_db()
        matching_contact.refresh_from_db()
        self.assertEqual(address.pk, matching_contact.pk)
        self.assertEqual(existing.first_name, "Anna")
        self.assertTrue(matching_contact.is_shipping)

    def test_upsert_address_never_reuses_a_different_address_only_by_role(self):
        order = make_order()
        shipping = Address.objects.create(
            customer=order.customer,
            street="Lieferweg 1",
            postal_code="34117",
            city="Kassel",
            first_name="Anna",
            last_name="Lieferung",
            is_shipping=True,
        )

        billing = OrderSyncService()._upsert_address(
            customer=order.customer,
            address_data={
                "street": "Rechnungsweg 2",
                "zipcode": "10115",
                "city": "Berlin",
                "firstName": "Berta",
                "lastName": "Rechnung",
            },
            fallback_email="",
            is_invoice=True,
            is_shipping=False,
        )

        shipping.refresh_from_db()
        self.assertNotEqual(billing.pk, shipping.pk)
        self.assertEqual(billing.street, "Rechnungsweg 2")
        self.assertTrue(billing.is_invoice)
        self.assertTrue(shipping.is_shipping)


class ContactStepTest(TestCase):
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_shipping_and_billing_contacts_use_their_respective_address(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=8)
        order = make_order()
        order.shipping_address.first_name = "Sina"
        order.shipping_address.last_name = "Lieferung"
        order.shipping_address.email = "shipping@example.test"
        order.shipping_address.erp_ans_nr = 7
        order.shipping_address.save()
        order.billing_address.first_name = "Bernd"
        order.billing_address.last_name = "Rechnung"
        order.billing_address.email = "billing@example.test"
        order.billing_address.erp_ans_nr = 8
        order.billing_address.save()
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "shipping_ans_nr": 7,
                "billing_ans_nr": 8,
                "billing_same_as_shipping": False,
            },
        )

        service = OrderSyncWorkflowService()
        service.submit_step(workflow, "shipping_contact")
        service.submit_step(workflow, "billing_contact")

        shipping_input = mock_submit.call_args_list[0].kwargs["request_payload"]["input"]
        billing_input = mock_submit.call_args_list[1].kwargs["request_payload"]["input"]
        self.assertEqual(shipping_input["firstName"], "Sina")
        self.assertEqual(shipping_input["email"], "shipping@example.test")
        self.assertEqual(billing_input["firstName"], "Bernd")
        self.assertEqual(billing_input["email"], "billing@example.test")

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_address_step_does_not_reuse_a_sibling_mapping_without_remote_confirmation(
        self,
        mock_submit,
        mock_client_cls,
    ):
        mock_submit.return_value = MagicMock(pk=8)
        order = make_order()
        sibling = Address.objects.create(
            customer=order.customer,
            street="Hauptstr. 1",
            postal_code="34117",
            city="Kassel",
            country_code="DE",
            erp_nr=int(order.customer.erp_nr),
            erp_ans_nr=12,
            erp_asp_nr=3,
            first_name="Anna",
            last_name="Alt",
        )
        order.shipping_address.street = sibling.street
        order.shipping_address.postal_code = sibling.postal_code
        order.shipping_address.city = sibling.city
        order.shipping_address.country_code = sibling.country_code
        order.shipping_address.first_name = "Berta"
        order.shipping_address.last_name = "Neu"
        order.shipping_address.save()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "address_number": int(order.customer.erp_nr)},
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_address")

        order.shipping_address.refresh_from_db()
        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "createPostalAddress")
        self.assertNotIn("addressSubNumber", called["request_payload"])
        self.assertIsNone(order.shipping_address.erp_ans_nr)
        self.assertIsNone(order.shipping_address.erp_asp_nr)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_address_step_updates_only_a_remote_confirmed_ans_nr(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=8)
        order = make_order()
        order.shipping_address.erp_ans_nr = 12
        order.shipping_address.save(update_fields=("erp_ans_nr",))
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "remote_address_inventory_known": True,
                "remote_address_sub_numbers": [12],
            },
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_address")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updatePostalAddress")
        self.assertEqual(called["request_payload"]["addressSubNumber"], 12)
        self.assertFalse(called["request_payload"]["input"]["isDefaultShipping"])
        self.assertFalse(called["request_payload"]["input"]["isDefaultBilling"])

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_address_step_updates_a_remote_confirmed_zero_ans_nr(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=8)
        order = make_order()
        order.shipping_address.erp_ans_id = 12
        order.shipping_address.erp_ans_nr = 0
        order.shipping_address.erp_asp_id = 0
        order.shipping_address.erp_asp_nr = 0
        order.shipping_address.save()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "remote_address_inventory_known": True,
                "remote_address_sub_numbers": [0],
            },
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_address")

        order.shipping_address.refresh_from_db()
        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updatePostalAddress")
        self.assertEqual(called["request_payload"]["addressSubNumber"], 0)
        self.assertEqual(order.shipping_address.erp_ans_nr, 0)
        self.assertEqual(order.shipping_address.erp_asp_nr, 0)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_address_step_creates_when_local_ans_nr_is_absent_from_microtech(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=8)
        order = make_order()
        order.shipping_address.erp_ans_id = 22
        order.shipping_address.erp_ans_nr = 2
        order.shipping_address.erp_asp_id = 3
        order.shipping_address.erp_asp_nr = 3
        order.shipping_address.save()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "remote_address_inventory_known": True,
                "remote_address_sub_numbers": [1],
            },
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_address")

        order.shipping_address.refresh_from_db()
        self.assertEqual(mock_submit.call_args.kwargs["operation"], "createPostalAddress")
        self.assertIsNone(order.shipping_address.erp_ans_id)
        self.assertIsNone(order.shipping_address.erp_ans_nr)
        self.assertIsNone(order.shipping_address.erp_asp_id)
        self.assertIsNone(order.shipping_address.erp_asp_nr)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_shipping_contact_falls_back_to_locally_persisted_ans_nr(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=6)
        order = make_order()
        order.shipping_address.erp_ans_nr = 7
        order.shipping_address.save(update_fields=("erp_ans_nr",))
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "address_number": int(order.customer.erp_nr)},
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_contact")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "createContactPerson")
        self.assertEqual(called["request_payload"]["addressSubNumber"], 7)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_shipping_contact_updates_zero_address_and_contact_number(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=6)
        order = make_order()
        order.shipping_address.erp_ans_nr = 0
        order.shipping_address.erp_asp_nr = 0
        order.shipping_address.save()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "address_number": int(order.customer.erp_nr), "shipping_ans_nr": 0},
        )

        OrderSyncWorkflowService().submit_step(wf, "shipping_contact")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updateContactPerson")
        self.assertEqual(called["request_payload"]["addressSubNumber"], 0)
        self.assertEqual(called["request_payload"]["contactNumber"], 0)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_shipping_contact_rejects_a_create_result_without_address_sub_number(self, mock_submit, mock_client_cls):
        mock_submit.return_value = MagicMock(pk=7)
        order = make_order()
        previous_job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="createPostalAddress",
            status=MicrotechGraphQLJob.Status.FAILED,
            result_payload={},
        )
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.FAILED,
            current_step="shipping_contact",
            current_job=previous_job,
            state={"erp_nr": order.customer.erp_nr, "address_number": int(order.customer.erp_nr)},
        )

        with self.assertRaises(ValueError):
            OrderSyncWorkflowService().submit_step(wf, "shipping_contact")
        mock_submit.assert_not_called()


class ReconcileTest(TestCase):
    def _waiting_wf(self, step, job_status, error=""):
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="op",
            status=job_status,
            error_message=error,
            context={"step": step},
            external_job_id=f"ext-{step}-{job_status}",
        )
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step=step,
            current_job=job,
            state={"erp_nr": order.customer.erp_nr},
        )
        return wf

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_failed_write_step_marks_workflow_failed(self, mock_submit):
        wf = self._waiting_wf("write_customer", MicrotechGraphQLJob.Status.FAILED, error="boom")
        changed = OrderSyncWorkflowService().reconcile_failures()
        wf.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        self.assertIn("boom", wf.error_message)

    def test_waiting_workflow_without_job_is_marked_failed(self):
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
        )

        changed = OrderSyncWorkflowService().reconcile_failures()

        workflow.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        self.assertIn("Microtech-Job fehlt", workflow.error_message)

    def test_waiting_job_without_external_id_is_marked_failed(self):
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.ORDER_UPSERT,
            operation="createVorgang",
            status=MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
        )
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
            current_job=job,
        )

        changed = OrderSyncWorkflowService().reconcile_failures()

        workflow.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        self.assertEqual(job.status, MicrotechGraphQLJob.Status.FAILED)
        self.assertIn("keine externe GraphQL-Job-ID", workflow.error_message)

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_failed_probe_customer_treated_as_new(self, mock_submit):
        wf = self._waiting_wf("probe_customer", MicrotechGraphQLJob.Status.FAILED, error="not found")
        OrderSyncWorkflowService().reconcile_failures()
        wf.refresh_from_db()
        self.assertTrue(wf.state["is_new_customer"])
        mock_submit.assert_called_once()

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_failed_probe_customer_technical_error_marks_workflow_failed(self, mock_submit):
        wf = self._waiting_wf("probe_customer", MicrotechGraphQLJob.Status.FAILED, error="COM unavailable")
        OrderSyncWorkflowService().reconcile_failures()
        wf.refresh_from_db()
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        mock_submit.assert_not_called()

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_technical_probe_error_logs_warning(self, mock_submit):
        self._waiting_wf("probe_customer", MicrotechGraphQLJob.Status.FAILED, error="COM unavailable")
        with self.assertLogs("orders.services.order_sync_workflow", level="WARNING") as logs:
            OrderSyncWorkflowService().reconcile_failures()
        self.assertTrue(any("COM unavailable" in message for message in logs.output))


class JobDeletionCleanupTest(TestCase):
    def test_deleting_current_job_removes_waiting_order_workflow_reference(self):
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.ORDER_UPSERT,
            operation="createVorgang",
            status=MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
            external_job_id="ext-order-cleanup",
        )
        MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
            current_job=job,
        )

        MicrotechJobSentinelService().delete_job(job_id=job.pk, delete_remote=False)

        self.assertFalse(MicrotechGraphQLJob.objects.filter(pk=job.pk).exists())
        workflow = MicrotechOrderSyncWorkflow.objects.get(order=order)
        self.assertIsNone(workflow.current_job)


class ResumeTest(TestCase):
    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_resume_resubmits_current_step(self, mock_submit):
        mock_submit.return_value = MagicMock(pk=9)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.FAILED,
            current_step="shipping_address",
            error_message="boom",
            state={"erp_nr": order.customer.erp_nr},
        )

        OrderSyncWorkflowService().resume(wf)

        wf.refresh_from_db()
        self.assertEqual(wf.error_message, "")
        mock_submit.assert_called_once_with(wf, "shipping_address")

    def test_resume_noop_when_not_failed(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(order=order, status=MicrotechOrderSyncWorkflow.Status.WAITING)
        self.assertIsNone(OrderSyncWorkflowService().resume(wf))

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_resume_recreates_a_missing_postal_address_instead_of_repeating_the_update(self, mock_submit):
        order = make_order()
        order.shipping_address.erp_ans_nr = 2
        order.shipping_address.erp_asp_nr = 3
        order.shipping_address.save()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT,
            operation="updatePostalAddress",
            status=MicrotechGraphQLJob.Status.FAILED,
            error_message="Anschrift '100001/2' wurde nicht gefunden.",
        )
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.FAILED,
            current_step="shipping_address",
            current_job=job,
            error_message=job.error_message,
            state={"erp_nr": order.customer.erp_nr, "shipping_ans_nr": 2},
        )

        OrderSyncWorkflowService().resume(wf)

        order.shipping_address.refresh_from_db()
        wf.refresh_from_db()
        self.assertIsNone(order.shipping_address.erp_ans_nr)
        self.assertIsNone(order.shipping_address.erp_asp_nr)
        self.assertNotIn("shipping_ans_nr", wf.state)
        mock_submit.assert_called_once_with(wf, "shipping_address")

    @patch("orders.services.order_sync_workflow.OrderSyncWorkflowService.submit_step")
    def test_resume_skips_already_completed_step(self, mock_submit):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.FAILED,
            current_step="probe_customer",
            error_message="submit des Folgeschritts fehlgeschlagen",
            state={"erp_nr": order.customer.erp_nr, "is_new_customer": False},
            step_log=[{"step": "probe_customer", "status": "completed"}],
        )

        OrderSyncWorkflowService().resume(wf)

        # probe_customer ist bereits erledigt -> nicht erneut submitten, sondern den Folgeschritt
        mock_submit.assert_called_once()
        self.assertEqual(mock_submit.call_args.args[1], "write_customer")


class OneButtonWorkflowTriggerTest(TestCase):
    def test_creates_and_starts_a_new_workflow(self):
        order = make_order()
        service = OrderSyncWorkflowService()

        with patch.object(service, "start_pending_workflow") as mock_start:
            mock_start.side_effect = lambda *, workflow_id: MicrotechOrderSyncWorkflow.objects.get(pk=workflow_id)
            workflow = service.start_or_resume_for_order(order)

        mock_start.assert_called_once_with(workflow_id=workflow.pk)
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.PENDING)

    def test_claims_an_existing_pending_workflow(self):
        workflow = MicrotechOrderSyncWorkflow.objects.create(order=make_order())
        service = OrderSyncWorkflowService()

        with patch.object(service, "start_pending_workflow", return_value=workflow) as mock_start:
            returned = service.start_or_resume_for_order(workflow.order)

        self.assertEqual(returned.pk, workflow.pk)
        mock_start.assert_called_once_with(workflow_id=workflow.pk)

    def test_resumes_a_failed_workflow_at_its_current_step(self):
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.FAILED,
            current_step="shipping_address",
        )
        service = OrderSyncWorkflowService()

        with patch.object(service, "resume") as mock_resume:
            returned = service.start_or_resume_for_order(workflow.order)

        self.assertEqual(returned.pk, workflow.pk)
        mock_resume.assert_called_once_with(workflow)

    def test_leaves_an_active_remote_workflow_untouched(self):
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=make_order(),
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="shipping_address",
        )
        service = OrderSyncWorkflowService()

        with (
            patch.object(service, "start_pending_workflow") as mock_start,
            patch.object(service, "resume") as mock_resume,
        ):
            returned = service.start_or_resume_for_order(workflow.order)

        self.assertEqual(returned.pk, workflow.pk)
        mock_start.assert_not_called()
        mock_resume.assert_not_called()


class SubmitFailureTest(TestCase):
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_start_marks_workflow_failed_when_submit_raises(self, mock_submit, mock_client):
        mock_submit.side_effect = RuntimeError("wrapper down")
        order = make_order()

        with self.assertRaises(RuntimeError):
            OrderSyncWorkflowService().start_for_order(order)

        wf = MicrotechOrderSyncWorkflow.objects.get(order=order)
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.FAILED)
        self.assertIn("wrapper down", wf.error_message)
        self.assertEqual(wf.current_step, "write_customer")
        self.assertEqual(wf.step_log[-1]["step"], "write_customer")
        self.assertEqual(wf.step_log[-1]["status"], "failed")

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_failed_start_can_be_resumed(self, mock_submit, mock_client):
        mock_submit.side_effect = RuntimeError("wrapper down")
        order = make_order()
        with self.assertRaises(RuntimeError):
            OrderSyncWorkflowService().start_for_order(order)
        wf = MicrotechOrderSyncWorkflow.objects.get(order=order)

        mock_submit.side_effect = None
        mock_submit.return_value = MagicMock(pk=2)
        OrderSyncWorkflowService().resume(wf)

        wf.refresh_from_db()
        self.assertEqual(wf.status, MicrotechOrderSyncWorkflow.Status.WAITING)
        self.assertEqual(wf.current_step, "write_customer")


class AbortAndRestartTest(TestCase):
    def test_abort_cancels_workflow_with_nullable_current_job(self):
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.ORDER_UPSERT,
            operation="createVorgang",
            status=MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
            external_job_id="stalled-job",
        )
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="probe_customer",
            current_job=job,
        )

        self.assertTrue(OrderSyncWorkflowService().abort(workflow))

        workflow.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.CANCELLED)
        self.assertIsNone(workflow.current_job)
        self.assertEqual(job.status, MicrotechGraphQLJob.Status.CANCELLED)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_restart_abandons_stalled_workflow_and_starts_a_new_one(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=99)
        order = make_order()
        job = MicrotechGraphQLJob.objects.create(
            kind=MicrotechGraphQLJob.Kind.ORDER_UPSERT,
            operation="createVorgang",
            status=MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
            external_job_id="stalled-job",
        )
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.WAITING,
            current_step="write_vorgang",
            current_job=job,
        )

        restarted = OrderSyncWorkflowService().restart(workflow)

        workflow.refresh_from_db()
        job.refresh_from_db()
        self.assertIsNotNone(restarted)
        self.assertNotEqual(restarted.pk, workflow.pk)
        self.assertEqual(workflow.status, MicrotechOrderSyncWorkflow.Status.CANCELLED)
        self.assertIsNone(workflow.current_job)
        self.assertEqual(job.status, MicrotechGraphQLJob.Status.CANCELLED)
        self.assertEqual(restarted.status, MicrotechOrderSyncWorkflow.Status.WAITING)


class LogStepDedupeTest(TestCase):
    def test_log_step_does_not_duplicate_completed_entries(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(order=order)
        service = OrderSyncWorkflowService()

        service._log_step(wf, "probe_customer", "completed")
        service._log_step(wf, "probe_customer", "completed")

        entries = [e for e in wf.step_log if e["step"] == "probe_customer" and e["status"] == "completed"]
        self.assertEqual(len(entries), 1)

    def test_log_step_allows_repeated_failed_entries(self):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(order=order)
        service = OrderSyncWorkflowService()

        service._log_step(wf, "write_customer", "failed", error="a")
        service._log_step(wf, "write_customer", "failed", error="b")

        entries = [e for e in wf.step_log if e["step"] == "write_customer" and e["status"] == "failed"]
        self.assertEqual(len(entries), 2)


class SetDefaultAddressesTest(TestCase):
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_clear_default_shipping_submits_false_flag(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=4)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "existing_default_shipping_ans_nr": 2,
                "shipping_ans_nr": 3,
            },
        )

        OrderSyncWorkflowService().submit_step(wf, "clear_default_shipping_address")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updatePostalAddress")
        self.assertEqual(
            called["request_payload"],
            {
                "addressNumber": int(order.customer.erp_nr),
                "addressSubNumber": 2,
                "input": {"isDefaultShipping": False},
            },
        )

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_clear_default_billing_submits_false_flag(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=4)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "existing_default_billing_ans_nr": 2,
                "billing_ans_nr": 3,
            },
        )

        OrderSyncWorkflowService().submit_step(wf, "clear_default_billing_address")

        called = mock_submit.call_args.kwargs
        self.assertEqual(called["operation"], "updatePostalAddress")
        self.assertEqual(
            called["request_payload"],
            {
                "addressNumber": int(order.customer.erp_nr),
                "addressSubNumber": 2,
                "input": {"isDefaultBilling": False},
            },
        )

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_clear_default_shipping_processes_every_legacy_flag(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=4)
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={
                "erp_nr": order.customer.erp_nr,
                "address_number": int(order.customer.erp_nr),
                "existing_default_shipping_ans_nrs": [2, 4],
                "shipping_ans_nr": 3,
            },
        )
        service = OrderSyncWorkflowService()

        service.submit_step(wf, "clear_default_shipping_address")
        first_job = MagicMock(request_payload=mock_submit.call_args.kwargs["request_payload"])
        service._apply_result(wf, "clear_default_shipping_address", {}, job=first_job)

        self.assertEqual(wf.state["pending_default_shipping_clear_ans_nrs"], [4])
        self.assertTrue(service._is_step_applicable(wf, "clear_default_shipping_address"))

        service.submit_step(wf, "clear_default_shipping_address")
        self.assertEqual(mock_submit.call_args.kwargs["request_payload"]["addressSubNumber"], 4)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_falls_back_to_locally_persisted_ans_nr(self, mock_submit, mock_client):
        mock_submit.return_value = MagicMock(pk=3)
        order = make_order()
        order.shipping_address.erp_ans_nr = "3"
        order.shipping_address.save(update_fields=("erp_ans_nr",))
        order.billing_address.erp_ans_nr = "4"
        order.billing_address.save(update_fields=("erp_ans_nr",))
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "billing_same_as_shipping": False},
        )

        OrderSyncWorkflowService().submit_step(wf, "set_default_addresses")

        input_data = mock_submit.call_args.kwargs["request_payload"]["input"]
        self.assertEqual(input_data["defaultShippingAddressNumber"], 3)
        self.assertEqual(input_data["defaultBillingAddressNumber"], 4)

    @patch("orders.services.order_sync_workflow.resolve_order_rule_with_mode")
    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_default_address_update_preserves_rule_tax_category(
        self,
        mock_submit,
        mock_client,
        mock_resolve_rule,
    ):
        from microtech.models import MicrotechOrderRuleAction
        from orders.services.order_rule_resolver import ResolvedDatasetAction, ResolvedOrderRule

        mock_submit.return_value = MagicMock(pk=3)
        mock_resolve_rule.return_value = ResolvedOrderRule(
            dataset_actions=(
                ResolvedDatasetAction(
                    action_type=MicrotechOrderRuleAction.ActionType.SET_FIELD,
                    dataset_source_identifier="Adressen - Adressen",
                    dataset_name="Adressen",
                    dataset_field_name="UStKat",
                    dataset_field_type="Integer",
                    target_value="3",
                ),
            ),
        )
        order = make_order()
        order.shipping_address.erp_ans_nr = "3"
        order.shipping_address.save(update_fields=("erp_ans_nr",))
        order.billing_address.erp_ans_nr = "4"
        order.billing_address.save(update_fields=("erp_ans_nr",))
        workflow = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "billing_same_as_shipping": False},
        )

        OrderSyncWorkflowService().submit_step(workflow, "set_default_addresses")

        input_data = mock_submit.call_args.kwargs["request_payload"]["input"]
        self.assertEqual(input_data["taxCategory"], 3)
        self.assertIsInstance(input_data["taxCategory"], int)

    @patch("orders.services.order_sync_workflow.MicrotechGraphQLClientService")
    @patch("orders.services.order_sync_workflow.MicrotechJobSentinelService.submit_wrapper_job")
    def test_rejects_missing_ans_nr(self, mock_submit, mock_client):
        order = make_order()
        wf = MicrotechOrderSyncWorkflow.objects.create(
            order=order,
            status=MicrotechOrderSyncWorkflow.Status.RUNNING,
            state={"erp_nr": order.customer.erp_nr, "billing_same_as_shipping": True},
        )

        with self.assertRaises(ValueError):
            OrderSyncWorkflowService().submit_step(wf, "set_default_addresses")
        mock_submit.assert_not_called()

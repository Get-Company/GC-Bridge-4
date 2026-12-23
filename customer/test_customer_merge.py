import json
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest import skipUnless
from unittest.mock import MagicMock, call, patch

from django.test import RequestFactory, SimpleTestCase, TestCase

from customer.models import Address, Customer
from customer.services.customer_merge import (
    CustomerDeleteService,
    CustomerIdUpdateService,
    CustomerMergeService,
    CustomerMergeSearchService,
    CustomerSyncDirectionService,
    ShopwareCustomerAddressService,
    ShopwareCustomerMergeService,
    ShopwareMergeError,
    _has_wildcard,
    _split_terms,
    _wildcard_segments,
)
from microtech.services.graphql_client import GraphQLMicrotechError


def _sw_customer(
    cid,
    number,
    email="",
    *,
    last_login="",
    first_name="",
    last_name="",
    company="",
    addresses=None,
):
    return {
        "data": [
            {
                "id": cid,
                "attributes": {
                    "customerNumber": number,
                    "email": email,
                    "lastLogin": last_login,
                    "firstName": first_name,
                    "lastName": last_name,
                    "company": company,
                    "addresses": addresses or [],
                },
            }
        ]
    }


class CustomerIdUpdateServiceTest(TestCase):
    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    @patch("customer.services.customer_merge.Customer")
    def test_erp_nr_changes_only_the_local_bridge_customer(
        self, customer_model, customer_service, microtech_connection
    ):
        customer = MagicMock(pk=7, erp_nr="10001", api_id="a" * 32)
        by_pk = MagicMock()
        by_pk.first.return_value = customer
        duplicates = MagicMock()
        duplicates.exclude.return_value.first.return_value = None
        customer_model.objects.filter.side_effect = [by_pk, duplicates]

        result = CustomerIdUpdateService().update_erp_nr(7, "20002")

        self.assertEqual(result, {"old_erp_nr": "10001", "new_erp_nr": "20002"})
        self.assertEqual(customer.erp_nr, "20002")
        customer.save.assert_called_once_with(update_fields=["erp_nr", "erp_id", "updated_at"])
        customer_service.assert_not_called()
        microtech_connection.assert_not_called()

    @patch("customer.services.customer_merge.Customer")
    def test_bridge_name_is_changed_only_in_django(self, customer_model):
        customer = MagicMock(pk=7)
        customer.name = "Alter Name"
        customer_model.objects.filter.return_value.first.return_value = customer

        result = CustomerIdUpdateService().update_django_name(7, "Neuer Name")

        self.assertEqual(result, {"old_name": "Alter Name", "new_name": "Neuer Name"})
        self.assertEqual(customer.name, "Neuer Name")
        customer.save.assert_called_once_with(update_fields=["name", "updated_at"])

    @patch("shopware.services.CustomerService")
    def test_customer_shopware_mapping_never_changes_remote_customer_number(
        self, customer_service
    ):
        customer = Customer.objects.create(erp_nr="10001")
        shopware_id = "0196a3dfc5d670dc84590dfaf9078e19"
        customer_service.return_value.get_by_id.return_value = _sw_customer(shopware_id, "20002")

        result = CustomerIdUpdateService().update_shopware_id(customer.pk, shopware_id)

        customer.refresh_from_db()
        self.assertEqual(result["new_api_id"], shopware_id)
        self.assertEqual(customer.api_id, shopware_id)
        self.assertEqual(customer.erp_nr, "10001")
        customer_service.return_value.update_customer_number.assert_not_called()

    @patch("shopware.services.CustomerService")
    def test_address_mapping_requires_an_address_of_the_linked_shopware_customer(
        self, customer_service
    ):
        customer = Customer.objects.create(erp_nr="10001", api_id="0196a3dfc5d670dc84590dfaf9078e19")
        address = Address.objects.create(customer=customer)
        address_id = "53de4ecb66cd522186401fd64a8fd0d4"
        customer_service.return_value.get_by_id.return_value = _sw_customer(
            customer.api_id, customer.erp_nr, addresses=[{"id": address_id, "customerId": customer.api_id}]
        )

        result = CustomerIdUpdateService().update_shopware_address_id(address.pk, address_id)

        address.refresh_from_db()
        self.assertEqual(result["new_api_id"], address_id)
        self.assertEqual(address.api_id, address_id)
        customer_service.return_value.get_by_id.assert_called_once_with(customer.api_id)

    @patch("customer.services.customer_merge.Address")
    def test_microtech_mapping_uses_business_numbers_and_clears_opaque_ids(self, address_model):
        address = MagicMock(
            pk=81,
            erp_ans_nr=1,
            erp_asp_nr=2,
            erp_ans_id=75,
            erp_asp_id=88,
            erp_combined_id="10001-75-88",
            customer=MagicMock(),
        )
        selected = MagicMock()
        selected.filter.return_value.first.return_value = address
        address_model.objects.select_related.return_value = selected
        candidates = MagicMock()
        candidates.filter.return_value.first.return_value = None
        address_model.objects.filter.return_value.exclude.return_value = candidates

        result = CustomerIdUpdateService().update_microtech_address_mapping(81, 7, 3)

        self.assertEqual(result["old_mapping"], {"ans_nr": 1, "asp_nr": 2})
        self.assertEqual(address.erp_ans_nr, 7)
        self.assertEqual(address.erp_asp_nr, 3)
        self.assertIsNone(address.erp_ans_id)
        self.assertIsNone(address.erp_asp_id)
        self.assertIsNone(address.erp_combined_id)
        address.save.assert_called_once_with(
            update_fields=[
                "erp_nr",
                "erp_ans_nr",
                "erp_asp_nr",
                "erp_ans_id",
                "erp_asp_id",
                "erp_combined_id",
                "updated_at",
            ]
        )

    @patch("customer.services.customer_merge.Address")
    def test_microtech_mapping_persists_zero_as_a_valid_address_and_contact_number(self, address_model):
        address = MagicMock(
            pk=81,
            erp_ans_nr=1,
            erp_asp_nr=2,
            erp_ans_id=75,
            erp_asp_id=88,
            erp_combined_id="10001-75-88",
            customer=MagicMock(),
        )
        selected = MagicMock()
        selected.filter.return_value.first.return_value = address
        address_model.objects.select_related.return_value = selected
        candidates = MagicMock()
        candidates.filter.return_value.first.return_value = None
        address_model.objects.filter.return_value.exclude.return_value = candidates

        result = CustomerIdUpdateService().update_microtech_address_mapping(81, 0, 0)

        self.assertEqual(result, {"old_mapping": {"ans_nr": 1, "asp_nr": 2}, "ans_nr": 0, "asp_nr": 0})
        self.assertEqual(address.erp_ans_nr, 0)
        self.assertEqual(address.erp_asp_nr, 0)


class CustomerDeleteServiceTest(SimpleTestCase):
    @patch("customer.services.customer_merge.Order.objects.filter")
    @patch("customer.services.customer_merge.Customer.objects.filter")
    def test_delete_django_keeps_addresses_referenced_by_another_customer_order(self, customers, orders):
        customer = MagicMock(pk=1, erp_nr="950111", name="Raiffeisenbank")
        customer.orders.count.return_value = 0
        customer.addresses.count.return_value = 1
        customers.return_value.first.return_value = customer
        orders.return_value.exists.return_value = True

        with self.assertRaisesRegex(ValueError, "von Bestellungen verwendet"):
            CustomerDeleteService().delete_django("950111")

        customer.delete.assert_not_called()

    @patch("microtech.services.microtech_connection")
    def test_microtech_customer_delete_requires_confirmed_wrapper_result(self, connection):
        client = MagicMock()
        client.delete_customer.return_value = {"status": "DONE", "deleted": True}
        connection.return_value.__enter__.return_value = client

        result = CustomerDeleteService().delete_microtech("10001")

        self.assertEqual(result, {"deleted_erp_nr": "10001"})
        client.delete_customer.assert_called_once_with("10001")


class CustomerMergeAddressRetentionTest(SimpleTestCase):
    @patch("customer.services.customer_merge.Order.objects.filter")
    @patch("customer.services.customer_merge.Customer.objects.filter")
    def test_merge_rejects_discarding_an_address_used_by_an_order(self, customers, orders):
        target = MagicMock(pk=2)
        source = MagicMock(pk=1)
        customers.return_value.first.side_effect = [target, source]
        orders.return_value.values_list.side_effect = [[11], []]

        with self.assertRaisesRegex(ValueError, "Quellanschrift ist noch an einer Bestellung"):
            CustomerMergeService().merge_customers(
                target_erp_nr="66206", source_erp_nr="950111", address_mapping={"11": None},
            )

        orders.return_value.update.assert_not_called()
        source.delete.assert_not_called()

    @patch("customer.services.customer_merge.Order.objects.filter")
    @patch("customer.services.customer_merge.Address.objects.get")
    def test_merge_repoints_order_addresses_before_source_address_is_deleted(self, get_address, orders):
        source = MagicMock(pk=1)
        target = MagicMock(pk=2)
        source_address = MagicMock(pk=11, street="Hauptplatz 12", postal_code="9100", city="Völkermarkt")
        target_address = MagicMock(pk=22)
        get_address.side_effect = [source_address, target_address]

        moved = CustomerMergeService()._merge_addresses(
            target=target, source=source, address_mapping={"11": "22"},
        )

        self.assertEqual(moved, 1)
        self.assertEqual(orders.call_args_list[0].kwargs, {"billing_address": source_address})
        self.assertEqual(orders.call_args_list[1].kwargs, {"shipping_address": source_address})
        self.assertEqual(orders.return_value.update.call_count, 2)
        orders.return_value.update.assert_any_call(billing_address=target_address)
        orders.return_value.update.assert_any_call(shipping_address=target_address)
        source_address.delete.assert_called_once()


class ManualAddressLinksTest(SimpleTestCase):
    def setUp(self):
        self.editor = CustomerIdUpdateService()
        self.target = Address(pk=11, api_id="a" * 32, customer=Customer(pk=5, erp_nr="45631"),
                              erp_ans_nr=1, erp_asp_nr=0, erp_asp_id=7, erp_ans_id=9)
        self.previous = {"api_id": self.target.api_id, "ans_nr": 1, "asp_nr": 0}
        self.addresses = self.enterContext(patch("customer.services.customer_merge.Address")).objects
        self.locked = self.addresses.select_for_update()
        self.addresses.filter.return_value.exclude.return_value.exists.return_value = False
        self.locked.select_related.return_value.filter.return_value.first.return_value = self.target
        self.target.save = MagicMock()

    def save_links(self, value, ans, asp, **kwargs):
        return self.editor.save_address_links.__wrapped__(
            self.editor, 11, value, {"ans_nr": ans, "asp_nr": asp}, self.previous, **kwargs,
        )

    @patch("customer.services.customer_merge.Customer")
    @patch.object(CustomerIdUpdateService, "_check_manual_address_link")
    def test_batch_checks_the_final_state_and_rejects_stale_and_duplicate_keys(self, check, customers):
        customer = customers.objects.select_for_update.return_value.filter.return_value.first.return_value
        other = Address(pk=12, customer=self.target.customer, api_id="b" * 32, erp_ans_nr=0, erp_asp_nr=0)
        other.save = MagicMock()
        customer.addresses.select_for_update.return_value = [self.target, other]
        other_before = {"api_id": other.api_id, "ans_nr": 0, "asp_nr": 0}
        first = {"address_id": 11, "previous": self.previous, **other_before}
        second = {"address_id": 12, "previous": other_before, **self.previous}

        def save(changes):
            return self.editor.save_address_link_batch.__wrapped__(self.editor, 5, changes)

        for changes, error in (
            ([first], "AnsNr 0"),
            ([first, {**second, "api_id": other.api_id}], "mehrfach"),
            ([first, {**second, "previous": {}}], "geändert"),
            ([first, {**second, "address_id": 77}], "fehlt"),
            ([first, {**second, "asp_nr": -1}], "Ungültige"),
        ):
            with self.assertRaisesRegex(ValueError, error):
                save(changes)
        customer.addresses.filter.assert_not_called()
        self.target.save.assert_not_called()
        check.assert_not_called()
        save([first, second])
        self.assertEqual(self.target.api_id, "b" * 32)
        self.assertEqual(self.target.erp_ans_nr, 0)
        self.assertEqual(other.api_id, "a" * 32)
        self.assertEqual(other.erp_ans_nr, 1)
        self.assertEqual(check.call_args_list, [call(12, "a" * 32), call(11, "b" * 32)])

    @patch("django.contrib.admin.models.LogEntry.objects.log_actions")
    @patch("customer.services.customer_merge.Customer")
    @patch.object(CustomerSyncDirectionService, "set_address_default")
    def test_both_roles_use_one_reviewed_pair_and_recheck_contact(self, sync, customers, log):
        customer = customers.objects.select_for_update.return_value.filter.return_value.first.return_value
        customer.addresses.select_for_update.return_value = [self.target]
        service = CustomerSyncDirectionService()
        selection = {"address_id": 11, **self.previous, "defaults": [0]}
        targets = {"shipping": selection, "billing": dict(selection, asp_nr=3)}
        save = service.save_default_selection.__wrapped__
        with self.assertRaisesRegex(ValueError, "geändert"):
            save(service, erp_nr="45631", targets=targets, user_id=1)
        sync.assert_not_called()
        targets["billing"] = selection
        save(service, erp_nr="45631", targets=targets, user_id=1)
        sync.assert_called_once_with(erp_nr="45631", django_address_id=11, role="shipping",
                                     expected_defaults=[0], paired=selection)
        log.assert_called_once()

    @patch("customer.services.customer_upsert_microtech.CustomerUpsertMicrotechService._build_customer_input",
           return_value={"taxCategory": 1})
    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Customer")
    def test_explicit_pair_replaces_both_old_defaults_with_one_shopware_call(
        self, customers, atomic, shopware, connection, _build,
    ):
        from customer.test_customer_upsert_microtech import _FakeMicrotechClient

        customer = customers.objects.select_for_update.return_value.filter.return_value.first.return_value
        customer.erp_nr, customer.api_id = "45631", "c" * 32
        shipping = MagicMock(pk=11, api_id="a" * 32, customer=customer, erp_ans_nr=0, erp_asp_nr=0)
        billing = MagicMock(pk=12, api_id="b" * 32, customer=customer, erp_ans_nr=1, erp_asp_nr=0)
        customer.addresses.filter.return_value.first.return_value = billing
        self.addresses.select_related.return_value.filter.return_value.first.return_value = shipping
        sw = shopware.return_value
        sw.get_by_customer_number.return_value = {"data": [{
            "id": customer.api_id, "customerNumber": customer.erp_nr,
            "addresses": [{"id": a.api_id} for a in (shipping, billing)],
            "defaultShippingAddressId": billing.api_id, "defaultBillingAddressId": shipping.api_id,
        }]}
        client = _FakeMicrotechClient()
        client.customer = {
            "customerNumber": "45631", "defaultShippingAddressNumber": 1, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": sub, "isDefaultShipping": sub == 1, "isDefaultBilling": sub == 0,
                           "contacts": [{"contactNumber": 0, "isDefault": True}]} for sub in (0, 1)],
        }
        connection.return_value.__enter__.return_value = client
        sync = CustomerSyncDirectionService()
        kwargs = dict(erp_nr="45631", django_address_id=11, role="shipping", expected_defaults=[0])
        with self.assertRaisesRegex(ValueError, "zweite Standardkontakt"):
            sync.set_address_default(**kwargs, paired={"address_id": 12, "defaults": [1]})
        sw.update_customer.assert_not_called()
        self.assertFalse(client.update_customer_calls)
        sync.set_address_default(**kwargs, paired={"address_id": 12, "defaults": [0]})
        sw.update_customer.assert_called_once_with(customer.api_id, {
            "defaultShippingAddressId": shipping.api_id, "defaultBillingAddressId": billing.api_id,
        })
        self.assertEqual(client.customer["defaultShippingAddressNumber"], 0)
        self.assertEqual(client.customer["defaultBillingAddressNumber"], 1)
        customer.addresses.filter.return_value.update.assert_has_calls([call(is_shipping=True), call(is_invoice=True)])

    def test_manual_links_check_the_whole_microtech_pair_including_zero(self):
        self.addresses.filter.return_value.exclude.return_value.exists.return_value = True
        for asp in (0, 1, None):
            with self.assertRaisesRegex(ValueError, "AnsNr 0 · AnspNr .* ist bereits zugeordnet"):
                self.save_links("a" * 32, 0, asp)
            self.addresses.filter.assert_called_with(customer=self.target.customer, erp_ans_nr=0, erp_asp_nr=asp)
        self.target.save.assert_not_called()

    @patch("customer.services.customer_merge.Customer")
    def test_batch_accepts_different_contacts_on_one_postal_but_rejects_duplicate_pairs(self, customers):
        customer = customers.objects.select_for_update.return_value.filter.return_value.first.return_value
        other = Address(pk=12, customer=self.target.customer, erp_ans_nr=0, erp_asp_nr=0)
        customer.addresses.select_for_update.return_value = [self.target, other]
        save = self.editor.save_address_link_batch.__wrapped__
        change = {"address_id": 11, "previous": self.previous, "api_id": "", "ans_nr": 0, "asp_nr": 1}
        duplicate = {"address_id": 12, "previous": {"api_id": "", "ans_nr": 0, "asp_nr": 0},
                     "api_id": "", "ans_nr": 0, "asp_nr": 1}
        with self.assertRaisesRegex(ValueError, "AnsNr 0 · AnspNr 1"):
            save(self.editor, 5, [change, duplicate])
        self.target.save.assert_not_called()
        save(self.editor, 5, [change])
        self.assertEqual((self.target.erp_ans_nr, self.target.erp_asp_nr), (0, 1))

    def test_existing_sw6_link_can_be_cleared_with_zero_pair(self):
        self.save_links("", 0, 0)
        self.assertEqual((self.target.api_id, self.target.erp_ans_nr, self.target.erp_asp_nr), ("", 0, 0))
        self.assertIsNone(self.target.erp_asp_id)
        self.assertIsNone(self.target.erp_ans_id)

    def test_manual_links_reject_missing_identity_bad_numbers_and_stale_edits(self):
        for ans, asp in ((None, None), (0, None), (None, 0), (False, 0), (1, -1)):
            with self.assertRaises(ValueError):
                self.save_links("", ans, asp)
        self.target.api_id = "d" * 32
        with self.assertRaisesRegex(ValueError, "geändert"):
            self.save_links("", 0, 0)
        self.target.save.assert_not_called()

    @patch.object(CustomerIdUpdateService, "_check_manual_address_link")
    def test_cut_and_paste_rechecks_source_and_can_clear_microtech(self, check):
        source = Address(pk=12, api_id="b" * 32)
        source.save = MagicMock()
        self.locked.filter.return_value.first.return_value = source
        with self.assertRaisesRegex(ValueError, "geändert"):
            self.save_links("c" * 32, 0, 0, move_from=12)
        source.save.assert_not_called()
        self.save_links("B" * 32, None, None, move_from=12)
        self.locked.filter.assert_called_with(pk=12, customer=self.target.customer)
        check.assert_called_once_with(11, "b" * 32)
        self.assertEqual(source.api_id, "")
        self.assertEqual((self.target.api_id, self.target.erp_ans_nr, self.target.erp_asp_nr), ("b" * 32, None, None))

    @patch("django.db.connection")
    @patch.object(CustomerIdUpdateService, "_shopware_links")
    def test_duplicate_sw6_id_checked_again_on_save(self, links, connection):
        connection.vendor = "postgresql"
        links.return_value.exists.return_value = False
        peer = Address(pk=55, street="Parkweg", customer=Customer(erp_nr="45632"))
        links.return_value.exclude.return_value.select_related.return_value.first.return_value = peer
        with self.assertRaisesRegex(ValueError, "45632.*55"):
            self.save_links("C" * 32, 0, 0)
        links.return_value.exclude.assert_called_once_with(pk=11)
        self.target.save.assert_not_called()


class CustomerIdUpdateViewTest(SimpleTestCase):
    @patch("customer.views.CustomerIdUpdateService")
    def test_bridge_name_update_is_dispatched(self, service_class):
        from customer.views import customer_update_ids_api

        service_class.return_value.update_django_name.return_value = {"new_name": "Neuer Name"}
        request = RequestFactory().post(
            "/admin/customer-merge/api/update-ids/",
            data=json.dumps({"action": "update_django_name", "customer_id": 81, "value": "Neuer Name"}),
            content_type="application/json",
        )

        response = customer_update_ids_api(request)

        self.assertEqual(response.status_code, 200)
        service_class.return_value.update_django_name.assert_called_once_with(81, "Neuer Name")

    @patch("django.contrib.admin.models.LogEntry.objects.log_actions")
    @patch("customer.models.Address.objects.filter")
    @patch("customer.views.transaction.atomic", return_value=nullcontext())
    @patch("customer.views._backfill_orders_after_mapping")
    @patch("customer.views.CustomerIdUpdateService")
    def test_microtech_address_mapping_is_dispatched(self, service_class, backfill, atomic, addresses, log_actions):
        from customer.views import customer_update_ids_api

        backfill.return_value = {"orders_linked": 0, "addresses_linked": 0, "unresolved": [], "errors": []}
        service_class.return_value.confirm_microtech_assignment.return_value = {
            "ans_nr": 7,
            "asp_nr": 3, "previous_defaults": [1],
            "old_mapping": {"ans_nr": 2, "asp_nr": 1},
        }
        request = RequestFactory().post(
            "/admin/customer-merge/api/update-ids/",
            data=json.dumps(
                {
                    "action": "update_microtech_address_mapping",
                    "address_id": 81,
                    "ans_nr": 7,
                    "asp_nr": 3, "confirmation": {"confirmed": True},
                }
            ),
            content_type="application/json",
        )

        request.user = MagicMock(pk=12)
        response = customer_update_ids_api(request)

        self.assertEqual(response.status_code, 200)
        service_class.return_value.confirm_microtech_assignment.assert_called_once_with(
            address_id=81, ans_nr=7, asp_nr=3, confirmation={"confirmed": True}, role="",
        )
        self.assertEqual(log_actions.call_args.kwargs["user_id"], 12)
        backfill.assert_called_once_with(81)


class CustomerDeleteAddressesViewTest(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("customer.views.transaction.atomic", side_effect=nullcontext))

    @patch("customer.models.Address")
    def test_default_address_blocks_the_whole_selection(self, address_model):
        from customer.views import customer_delete_addresses_api

        query = address_model.objects.filter.return_value
        for role in [(True, False), (False, True), (True, True)]:
            with self.subTest(role=role):
                query.select_for_update.return_value.values_list.return_value = [(False, False), role]
                request = RequestFactory().post(
                    "/admin/customer-merge/api/delete-addresses/",
                    data=json.dumps({"erp_nr": "60041", "address_ids": [81, 82]}),
                    content_type="application/json",
                )
                request.user = MagicMock()
                request.user.has_perm.return_value = True
                response = customer_delete_addresses_api(request)
                self.assertEqual(response.status_code, 400)
                self.assertIn("geschützt", json.loads(response.content)["error"])
                query.delete.assert_not_called()

    @patch("customer.models.Address")
    def test_django_address_delete_never_calls_shopware_or_microtech(self, address_model):
        from customer.views import customer_delete_addresses_api

        deletion_query = MagicMock()
        deletion_query.select_for_update.return_value.values_list.return_value = [(False, False)]
        address_model.objects.filter.return_value = deletion_query
        request = RequestFactory().post(
            "/admin/customer-merge/api/delete-addresses/",
            data=json.dumps({"erp_nr": "60041", "address_ids": [81]}),
            content_type="application/json",
        )
        request.user = MagicMock()
        request.user.has_perm.return_value = True

        response = customer_delete_addresses_api(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"success": True, "deleted": 1})
        address_model.objects.filter.assert_called_once_with(customer__erp_nr="60041", id__in={81})
        deletion_query.delete.assert_called_once_with()

    @patch("customer.models.Address")
    def test_django_address_delete_rejects_other_customer(self, address_model):
        from customer.views import customer_delete_addresses_api

        address_model.objects.filter.return_value.select_for_update.return_value.values_list.return_value = []
        request = RequestFactory().post(
            "/admin/customer-merge/api/delete-addresses/",
            data=json.dumps({"erp_nr": "60041", "address_ids": [81]}),
            content_type="application/json",
        )
        request.user = MagicMock()
        request.user.has_perm.return_value = True

        response = customer_delete_addresses_api(request)

        self.assertEqual(response.status_code, 400)
        address_model.objects.filter.return_value.delete.assert_not_called()


class CustomerMergeResolveViewTest(SimpleTestCase):
    @patch("customer.views.CustomerMergeSearchService")
    def test_email_results_drive_exact_microtech_lookups_only_for_existing_customers(self, service_class):
        from customer.views import customer_merge_resolve_api

        service = service_class.return_value
        service.resolve_shopware_erp_numbers.return_value = ["13013", "950035"]
        service.resolve_django_erp_numbers.return_value = ["13013"]
        service.microtech_candidate_numbers.return_value = ["13013"]
        service.start_microtech_resolution_search.return_value = [{"job_id": 5, "search_kind": "customer"}]

        request = RequestFactory().get("/", {"email": "jeremy@example.com"})
        response = customer_merge_resolve_api(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["erp_nrs"], ["13013", "950035"])
        service.start_microtech_resolution_search.assert_called_once_with(customer_number="13013")
        self.assertEqual(json.loads(response.content)["search_summary"]["microtech_candidates"], 1)

    @patch("customer.views.CustomerMergeSearchService")
    def test_new_customer_number_skips_single_microtech_cell_lookup(self, service_class):
        from customer.views import customer_merge_search_cell_api

        service_class.return_value.is_microtech_existing_customer_number.return_value = False
        request = RequestFactory().get("/", {"erp_nr": "950035", "system": "microtech"})
        response = customer_merge_search_cell_api(request)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(json.loads(response.content)["data"])
        service_class.return_value.start_microtech_customer_search.assert_not_called()

    @patch("customer.views.CustomerMergeSearchService")
    def test_address_criteria_are_forwarded_to_both_local_searches(self, service_class):
        from customer.views import customer_merge_resolve_api

        service = service_class.return_value
        service.resolve_shopware_erp_numbers.return_value = []
        service.resolve_django_erp_numbers.return_value = []
        service.microtech_candidate_numbers.return_value = []
        service.start_microtech_resolution_search.return_value = []
        request = RequestFactory().get(
            "/",
            {"street": "Musterstraße", "postal_code": "12345", "city": "Berlin"},
        )

        response = customer_merge_resolve_api(request)

        self.assertEqual(response.status_code, 200)
        expected = {
            "customer_number": "",
            "email": "",
            "first_name": "",
            "last_name": "",
            "company": "",
            "street": "Musterstraße",
            "postal_code": "12345",
            "city": "Berlin",
        }
        service.resolve_shopware_erp_numbers.assert_called_once_with(**expected)
        service.resolve_django_erp_numbers.assert_called_once_with(**expected)

    @patch("customer.views.CustomerMergeSearchService")
    def test_shopware_customer_id_resolves_to_local_and_microtech_customer_number(self, service_class):
        from customer.views import customer_merge_resolve_api

        service = service_class.return_value
        customer_id = "a" * 32
        service.resolve_shopware_customer_id_erp_numbers.return_value = ["950009"]
        service.resolve_shopware_erp_numbers.return_value = ["950009"]
        service.resolve_django_erp_numbers.return_value = []
        service.microtech_candidate_numbers.return_value = ["950009"]
        service.start_microtech_resolution_search.return_value = [
            {"job_id": 5, "search_kind": "customer"}
        ]

        response = customer_merge_resolve_api(
            RequestFactory().get("/", {"shopware_customer_id": customer_id})
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["erp_nrs"], ["950009"])
        self.assertEqual(payload["search_summary"]["shopware_ids_found"], 1)
        service.resolve_shopware_customer_id_erp_numbers.assert_called_once_with(customer_id=customer_id)
        expected = {
            "customer_number": "950009",
            "email": "",
            "first_name": "",
            "last_name": "",
            "company": "",
            "street": "",
            "postal_code": "",
            "city": "",
        }
        service.resolve_shopware_erp_numbers.assert_called_once_with(**expected)
        service.resolve_django_erp_numbers.assert_called_once_with(**expected)
        service.start_microtech_resolution_search.assert_called_once_with(customer_number="950009")


class CustomerMergeMicrotechSearchTest(SimpleTestCase):
    @patch.object(CustomerMergeSearchService, "start_microtech_customer_search")
    def test_customer_number_search_uses_exact_microtech_lookup(self, mock_search):
        mock_search.return_value = {"job_id": 123}

        jobs = CustomerMergeSearchService().start_microtech_resolution_search(
            customer_number="10001",
        )

        mock_search.assert_called_once_with("10001", purpose="resolve")
        self.assertEqual(jobs, [{"job_id": 123, "search_kind": "customer"}])

    @patch.object(CustomerMergeSearchService, "start_microtech_customer_search")
    def test_email_company_and_names_never_start_a_microtech_search(self, mock_search):
        jobs = CustomerMergeSearchService().start_microtech_resolution_search(
            email="?@example.com",
            first_name="Jeremy ?",
            last_name="Bennett",
            company="? Beispiel GmbH ?",
        )

        self.assertEqual(jobs, [])
        mock_search.assert_not_called()

    def test_customer_search_result_unwraps_and_deduplicates_full_customers(self):
        customers = CustomerMergeSearchService._microtech_customers_from_search_result(
            {
                "data": {
                    "customerSearchJob": {
                        "customers": [
                            {"customerNumber": "10001", "name1": "Muster GmbH"},
                            {"customerNumber": "10001", "name1": "Doppelter Treffer"},
                            {"customerNumber": "10002", "firstName": "Mia", "lastName": "Muster"},
                        ]
                    }
                }
            }
        )

        self.assertEqual([customer["erp_nr"] for customer in customers], ["10001", "10002"])
        self.assertEqual(customers[0]["name"], "Muster GmbH")
        self.assertEqual(customers[1]["name"], "Mia Muster")

    def test_running_microtech_search_has_a_non_technical_wait_message(self):
        message = CustomerMergeSearchService._microtech_wait_message(
            "waiting_webhook", "searchCustomers"
        )

        self.assertIn("Microtech durchsucht", message)
        self.assertIn("automatisch ergänzt", message)

    def test_dataset_result_returns_unique_erp_numbers(self):
        result = {
            "records": [
                {"AdrNr": "10001"},
                {"AdrNr": "10001"},
                {"AdrNr": 10002},
                {"NNa": "ohne Nummer"},
            ]
        }

        self.assertEqual(
            CustomerMergeSearchService._erp_numbers_from_dataset_result(result),
            ["10001", "10002"],
        )

    def test_missing_customer_in_successful_job_is_not_a_match(self):
        self.assertIsNone(CustomerMergeSearchService._microtech_customer_from_result({"customer": None}))

    def test_customer_job_result_is_unwrapped_from_graphql_webhook_payload(self):
        customer = CustomerMergeSearchService._microtech_customer_from_result(
            {
                "data": {
                    "customerJob": {
                        "status": "DONE",
                        "customer": {
                            "customerNumber": "10001",
                            "name1": "Muster GmbH",
                        },
                    }
                }
            }
        )

        self.assertEqual(customer["erp_nr"], "10001")
        self.assertEqual(customer["name"], "Muster GmbH")

    def test_customer_job_result_is_normalized_for_merge_column(self):
        result = {
            "customer": {
                "customerNumber": "10001",
                "erpAddressNumber": 42,
                "name1": "Muster GmbH",
                "email": "info@example.com",
                "source": "microtech-com",
                "addresses": [
                    {
                        "addressNumber": 42,
                        "addressSubNumber": 1,
                        "name1": "Muster GmbH",
                        "street": "Musterstraße 1",
                        "zipCode": "12345",
                        "city": "Musterstadt",
                        "country": "DE",
                        "isDefaultShipping": True,
                        "isDefaultBilling": True,
                        "contacts": [
                            {
                                "isDefault": True,
                                "contactNumber": 3,
                                "firstName": "Max",
                                "lastName": "Muster",
                                "email": "max@example.com",
                            }
                        ],
                    }
                ],
            }
        }

        customer = CustomerMergeSearchService._microtech_customer_from_result(result)

        self.assertEqual(customer["erp_nr"], "10001")
        self.assertEqual(customer["erp_id"], 42)
        self.assertEqual(customer["addresses"][0]["firstName"], "Max")
        self.assertEqual(customer["addresses"][0]["email"], "max@example.com")
        self.assertEqual(customer["addresses"][0]["contact_numbers"], [3])
        self.assertEqual(customer["addresses"][0]["contacts"][0]["asp_nr"], 3)
        self.assertEqual(customer["addresses"][0]["contacts"][0]["first_name"], "Max")
        self.assertTrue(customer["addresses"][0]["is_shipping"])
        self.assertTrue(customer["addresses"][0]["is_invoice"])

    def test_conflicting_postal_flags_use_customer_numbers_and_do_not_pick_an_arbitrary_contact(self):
        result = CustomerMergeSearchService._microtech_customer_from_result({"customer": {
            "customerNumber": "10001", "name1": "Firma", "name2": "Test GmbH",
            "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 1,
            "addresses": [{
                "addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True,
                "contacts": [
                    {"contactNumber": 0, "firstName": "Ada", "isDefault": True},
                    {"contactNumber": 1, "firstName": "Grace", "isDefault": True},
                ],
            }],
        }})
        self.assertEqual(result["name"], "Test GmbH")
        row = result["addresses"][0]
        self.assertEqual(row["firstName"], "")
        self.assertEqual(row["role_conflicts"], ["Rechnungsanschrift"])
        self.assertTrue(row["is_shipping"])
        self.assertFalse(row["is_invoice"])

    @patch("shopware.services.CustomerService")
    def test_shopware_search_marks_default_addresses(self, customer_service_class):
        service = customer_service_class.return_value
        service.get_by_customer_number.return_value = {
            "data": [{
                "id": "customer-id",
                "attributes": {
                    "customerNumber": "10001",
                    "defaultShippingAddressId": "shipping-id",
                    "defaultBillingAddressId": "billing-id",
                    "addresses": [
                        {
                            "id": "shipping-id",
                            "attributes": {
                                "firstName": "Max",
                                "lastName": "Mustermann",
                                "title": "Dr.",
                                "salutation": {"attributes": {"displayName": "Herr"}},
                            },
                        },
                        {"id": "billing-id"},
                    ],
                },
            }]
        }

        customer = CustomerMergeSearchService().search_shopware("10001")

        self.assertTrue(customer["addresses"][0]["is_shipping"])
        self.assertFalse(customer["addresses"][0]["is_invoice"])
        self.assertEqual(customer["addresses"][0]["salutation"], "Herr")
        self.assertEqual(customer["addresses"][0]["title"], "Dr.")
        self.assertEqual(customer["addresses"][0]["firstName"], "Max")
        self.assertEqual(customer["addresses"][0]["lastName"], "Mustermann")
        self.assertTrue(customer["addresses"][1]["is_invoice"])


class SearchTermParsingTest(SimpleTestCase):
    def test_split_terms_handles_comma_separated_numbers(self):
        self.assertEqual(_split_terms(" 10001 , 10002 ,, 10003 "), ["10001", "10002", "10003"])
        self.assertEqual(_split_terms(""), [])

    def test_has_wildcard_detects_question_mark(self):
        self.assertTrue(_has_wildcard("?@x.de"))
        self.assertFalse(_has_wildcard("plain"))

    def test_wildcard_segments_extract_literal_parts(self):
        self.assertEqual(_wildcard_segments("? Insulation ?"), ["Insulation"])
        self.assertEqual(_wildcard_segments("JACKSON ?"), ["JACKSON"])
        self.assertEqual(_wildcard_segments("?@jackodur.com"), ["@jackodur.com"])
        # A plain term without "?" yields itself.
        self.assertEqual(_wildcard_segments("Müller"), ["Müller"])
        self.assertEqual(_wildcard_segments(""), [])

    @patch("customer.services.customer_merge.Customer")
    def test_django_address_criteria_are_combined_with_and(self, customer_model):
        matches = customer_model.objects.filter.return_value
        matches.distinct.return_value.order_by.return_value.values_list.return_value = []

        CustomerMergeSearchService().resolve_django_erp_numbers(
            street="Musterstraße",
            postal_code="12345",
            city="Berlin",
        )

        query = customer_model.objects.filter.call_args.args[0]
        self.assertEqual(query.connector, "AND")
        for lookup in (
            "addresses__street__icontains",
            "addresses__postal_code__icontains",
            "addresses__city__icontains",
        ):
            self.assertIn(lookup, str(query))

    @patch("shopware.services.CustomerService")
    def test_shopware_address_criteria_use_address_fields(self, customer_service):
        customer_service.return_value.request_post.return_value = {"data": []}

        CustomerMergeSearchService().resolve_shopware_erp_numbers(
            street="Musterstraße",
            postal_code="12345",
            city="Berlin",
        )

        criteria = customer_service.return_value.request_post.call_args.kwargs["payload"]
        rendered = str(criteria)
        self.assertIn("addresses.street", rendered)
        self.assertIn("addresses.zipcode", rendered)
        self.assertIn("addresses.city", rendered)

    @patch("shopware.services.CustomerService")
    def test_shopware_multi_value_and_company_filters_use_valid_or_operator(self, customer_service):
        customer_service.return_value.request_post.return_value = _sw_customer("a" * 32, "10001")

        numbers = CustomerMergeSearchService().resolve_shopware_erp_numbers(
            customer_number="10001,10002", company="Musterfirma"
        )

        self.assertEqual(numbers, ["10001"])
        criteria = customer_service.return_value.request_post.call_args.kwargs["payload"]
        self.assertEqual([filter_.operator for filter_ in criteria.filter], ["or", "or"])

    @patch("shopware.services.CustomerService")
    def test_shopware_customer_id_resolves_customer_number(self, customer_service):
        customer_id = "a" * 32
        customer_service.return_value.get_by_id.return_value = _sw_customer(customer_id, "950009")

        numbers = CustomerMergeSearchService().resolve_shopware_customer_id_erp_numbers(
            customer_id=customer_id
        )

        self.assertEqual(numbers, ["950009"])
        customer_service.return_value.get_by_id.assert_called_once_with(customer_id)


class AddressSearchResultParsingTest(SimpleTestCase):
    def test_erp_numbers_are_collected_across_datasets_uniquely(self):
        result = {
            "datasets": [
                {"dataset": "Adressen", "records": [{"adrNr": "10001"}, {"adrNr": "10002"}]},
                {"dataset": "Ansprechpartner", "records": [{"adrNr": "10001"}, {"adrNr": "10003"}]},
            ]
        }
        self.assertEqual(
            CustomerMergeSearchService._erp_numbers_from_address_search_result(result),
            ["10001", "10002", "10003"],
        )


class MicrotechResolutionRoutingTest(SimpleTestCase):
    @patch.object(CustomerMergeSearchService, "start_microtech_customer_search")
    def test_multiple_numbers_start_one_customer_search_each(self, mock_search):
        mock_search.side_effect = [{"job_id": 1}, {"job_id": 2}]

        jobs = CustomerMergeSearchService().start_microtech_resolution_search(
            customer_number="10001, 10002",
        )

        self.assertEqual(mock_search.call_count, 2)
        self.assertEqual(jobs, [
            {"job_id": 1, "search_kind": "customer"},
            {"job_id": 2, "search_kind": "customer"},
        ])

    @patch.object(CustomerMergeSearchService, "start_microtech_customer_search")
    def test_company_does_not_start_a_microtech_search(self, mock_search):
        jobs = CustomerMergeSearchService().start_microtech_resolution_search(
            company="? Insulation ?",
        )

        self.assertEqual(jobs, [])
        mock_search.assert_not_called()

    @patch.object(CustomerMergeSearchService, "start_microtech_customer_search")
    def test_new_customer_numbers_are_not_looked_up_in_microtech(self, mock_search):
        mock_search.return_value = {"job_id": 8}
        jobs = CustomerMergeSearchService().start_microtech_resolution_search(
            customer_number="13013, 900000, 950035",
        )

        mock_search.assert_called_once_with("13013", purpose="resolve")
        self.assertEqual(jobs, [{"job_id": 8, "search_kind": "customer"}])


class ShopwareCustomerMergeTest(SimpleTestCase):
    source = "a" * 32
    target = "b" * 32
    operation = "c" * 32
    billing = "d" * 32
    shipping = "e" * 32

    def setUp(self):
        self.client_patch = patch("shopware.services.CustomerService")
        self.client = self.client_patch.start().return_value
        self.addCleanup(self.client_patch.stop)
        self.service = ShopwareCustomerMergeService()

    def response(self, *, preview=False, copied=True):
        data = {
            "sourceId": self.source, "targetId": self.target,
            "credentialSourceId": self.source if copied else self.target,
            "credentialsCopied": copied, "addressesMoved": 5, "ordersMoved": 501,
            "defaultBillingAddressId": self.billing, "defaultShippingAddressId": self.shipping,
        }
        if preview:
            data.update({
                "previewToken": "snapshot-token",
                "defaultBillingAddressId": self.billing, "defaultShippingAddressId": self.shipping,
            })
        else:
            data.update({
                "operationId": self.operation, "status": "merged", "sourceDeleted": True,
                "lastLogin": "2026-09-14T10:00:00+00:00",
                "verified": {field: True for field in self.service.VERIFIED_FIELDS},
            })
        return data

    def merge(self, **overrides):
        kwargs = {
            "keep_sw_id": self.target, "delete_sw_id": self.source,
            "operation_id": self.operation, "preview_token": "snapshot-token",
        }
        return self.service.merge(**{**kwargs, **overrides})

    def upstream_error(self, status, code=None, detail="Ein sicherer Plugin-Fehlertext."):
        response = MagicMock()
        response.status_code = status
        response.json.return_value = {"errors": [{"code": code, "detail": detail}]} if code else {}
        cause = RuntimeError("raw upstream error must never be exposed")
        cause.response = response
        wrapper = RuntimeError("wrapper includes sensitive response")
        wrapper.__cause__ = cause
        return wrapper

    def test_preview_uses_only_plugin_and_authoritative_credential_source(self):
        self.client._request_with_retry.return_value = self.response(preview=True)
        result = self.service.preview(keep_sw_id=self.target, delete_sw_id=self.source)
        self.assertEqual(result["credentialSourceId"], self.source)
        self.client._request_with_retry.assert_called_once_with(
            "request_post", "/_action/gc-customer-merge/preview",
            payload={"targetId": self.target, "sourceId": self.source},
        )
        self.client.get_by_id.assert_not_called()

    def test_newer_source_credentials_keep_selected_target(self):
        self.client._request_with_retry.return_value = self.response()
        result = self.merge()
        self.assertEqual(result["targetId"], self.target)
        self.assertEqual(result["credentialSourceId"], self.source)
        self.assertTrue(result["credentialsCopied"])
        self.assertEqual(result["addressesMoved"], 5)
        self.assertEqual(result["ordersMoved"], 501)
        # merge() also reads the ERP numbers up front, so assert the execute
        # call specifically instead of expecting a single request.
        self.client._request_with_retry.assert_any_call(
            "request_post", "/_action/gc-customer-merge/execute",
            payload={
                "sourceId": self.source, "targetId": self.target,
                "previewToken": "snapshot-token", "operationId": self.operation,
            },
        )
        self.client.request_patch.assert_not_called()
        self.client.request_delete.assert_not_called()
        self.client.update_customer.assert_not_called()

    def test_merge_captures_erp_customer_numbers_before_deletion(self):
        def side_effect(method, path, payload=None):
            if path == "/search/customer":
                return {"data": [
                    {"id": self.source, "attributes": {"customerNumber": "10001"}},
                    {"id": self.target, "attributes": {"customerNumber": "10002"}},
                ]}
            return self.response()

        self.client._request_with_retry.side_effect = side_effect
        result = self.merge()
        # The captured numbers ride along so the local cleanup can fall back to
        # them when a stored Shopware id no longer matches.
        self.assertEqual(result["sourceCustomerNumber"], "10001")
        self.assertEqual(result["targetCustomerNumber"], "10002")

    def test_customer_number_lookup_failure_never_blocks_merge(self):
        def side_effect(method, path, payload=None):
            if path == "/search/customer":
                raise RuntimeError("SW6 search must never abort a confirmed merge")
            return self.response()

        self.client._request_with_retry.side_effect = side_effect
        result = self.merge()
        self.assertEqual(result["status"], "merged")
        self.assertNotIn("sourceCustomerNumber", result)

    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Order")
    @patch("customer.services.customer_merge.Address")
    @patch("customer.services.customer_merge.Customer")
    def test_cleanup_falls_back_to_erp_number_when_api_id_drifted(
        self, customer_model, address_model, order_model, atomic,
    ):
        source = MagicMock(pk=7, erp_nr="10001", api_id="")
        source.name = "Quelle"
        source.addresses.select_for_update.return_value = []
        target = MagicMock(pk=8, erp_nr="10002", api_id=self.target)
        target.name = "Ziel"
        target.addresses.select_for_update.return_value = []

        def by_key(**kwargs):
            if kwargs.get("api_id__iexact") == self.source:
                return []  # stored Shopware id no longer matches any local customer
            if kwargs.get("erp_nr") == "10001":
                return [source]
            if kwargs.get("api_id__iexact") == self.target:
                return [target]
            return []

        customer_model.objects.select_for_update.return_value.filter.side_effect = by_key
        address_model.objects.filter.return_value.update.return_value = 3
        order_model.objects.filter.return_value.update.return_value = 5
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False

        result = self.service.cleanup_django_source_after_merge(
            source_sw_id=self.source, target_sw_id=self.target,
            source_erp_nr="10001", target_erp_nr="10002",
        )

        self.assertEqual(result["status"], "deleted")
        self.assertEqual(result["orders_moved"], 5)
        self.assertEqual(result["addresses_moved"], 3)
        source.delete.assert_called_once()
        order_model.objects.filter.return_value.update.assert_called_once_with(customer=target)

    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Customer")
    def test_cleanup_without_erp_number_still_reports_already_removed(
        self, customer_model, atomic,
    ):
        customer_model.objects.select_for_update.return_value.filter.return_value = []
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False

        result = self.service.cleanup_django_source_after_merge(
            source_sw_id=self.source, target_sw_id=self.target,
        )
        self.assertEqual(result["status"], "already_removed")

    def test_target_credentials_can_be_retained(self):
        self.client._request_with_retry.return_value = self.response(copied=False)
        self.assertFalse(self.merge()["credentialsCopied"])

    def test_never_logged_in_target_retains_credentials_and_null_timestamp(self):
        response = self.response(copied=False)
        response["lastLogin"] = None
        self.client._request_with_retry.return_value = response
        for result in (self.merge(), self.service.status(operation_id=self.operation)):
            self.assertEqual(result["targetId"], self.target)
            self.assertEqual(result["credentialSourceId"], self.target)
            self.assertFalse(result["credentialsCopied"])
            self.assertIsNone(result["lastLogin"])

    def test_no_password_fields_leave_adapter(self):
        response = self.response()
        response.update({"password": "hidden", "legacyPassword": "hidden", "hash": "hidden", "email": "hidden"})
        response["verified"]["password"] = "hidden"
        self.client._request_with_retry.return_value = response
        result = self.merge()
        self.assertNotIn("hidden", json.dumps(result))
        self.assertEqual(set(result["verified"]), set(self.service.VERIFIED_FIELDS))

    def test_defaults_are_sent_only_if_selected(self):
        self.client._request_with_retry.return_value = self.response(preview=True)
        self.service.preview(
            keep_sw_id=self.target, delete_sw_id=self.source,
            default_billing_address_id=self.billing, default_shipping_address_id="",
        )
        payload = self.client._request_with_retry.call_args.kwargs["payload"]
        self.assertEqual(payload["defaultBillingAddressId"], self.billing)
        self.assertNotIn("defaultShippingAddressId", payload)

    def test_preview_and_execute_keep_identical_default_selection(self):
        for selected in ("", self.billing):
            with self.subTest(selected=selected):
                self.client._request_with_retry.return_value = self.response(preview=True)
                self.service.preview(
                    keep_sw_id=self.target, delete_sw_id=self.source,
                    default_billing_address_id=selected,
                )
                preview_payload = self.client._request_with_retry.call_args.kwargs["payload"].copy()
                self.client._request_with_retry.return_value = self.response()
                self.merge(default_billing_address_id=selected)
                execute_payload = self.client._request_with_retry.call_args.kwargs["payload"].copy()
                execute_payload.pop("operationId")
                execute_payload.pop("previewToken")
                self.assertEqual(execute_payload, preview_payload)
                self.assertNotIn("defaultShippingAddressId", execute_payload)

    def test_final_result_must_match_explicitly_selected_defaults(self):
        self.client._request_with_retry.return_value = self.response()
        result = self.merge(default_billing_address_id=self.billing, default_shipping_address_id=self.shipping)
        self.assertEqual(result["defaultBillingAddressId"], self.billing)
        for key in ("default_billing_address_id", "default_shipping_address_id"):
            with self.subTest(key=key), self.assertRaises(ShopwareMergeError) as raised:
                self.merge(**{key: "f" * 32})
            self.assertTrue(raised.exception.uncertain)

    def test_ids_are_validated_before_api_calls(self):
        for value in ("", "abc", "../customer", None, "f" * 33):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.merge(keep_sw_id=value)
        self.client._request_with_retry.assert_not_called()

    def test_identical_ids_are_rejected(self):
        with self.assertRaisesMessage(ValueError, "unterschiedlich"):
            self.merge(keep_sw_id=self.source)
        self.client._request_with_retry.assert_not_called()

    def test_execute_requires_preview_and_operation(self):
        for overrides in ({"preview_token": ""}, {"preview_token": {}}, {"operation_id": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.merge(**overrides)
        self.client._request_with_retry.assert_not_called()

    def test_repeated_execute_keeps_same_operation_and_preview(self):
        self.client._request_with_retry.return_value = self.response()
        self.merge()
        first = self.client._request_with_retry.call_args
        self.merge()
        self.assertEqual(first, self.client._request_with_retry.call_args)

    def test_swapped_target_or_incomplete_verification_is_not_success(self):
        bad_results = []
        data = self.response()
        data["targetId"], data["sourceId"] = self.source, self.target
        bad_results.append(data)
        for field in self.service.VERIFIED_FIELDS:
            data = self.response()
            data["verified"][field] = False
            bad_results.append(data)
        for field, value in (
            ("sourceDeleted", False), ("operationId", "f" * 32),
            ("addressesMoved", True), ("ordersMoved", -1),
            ("credentialsCopied", False), ("credentialSourceId", "f" * 32),
            ("defaultBillingAddressId", None), ("defaultShippingAddressId", ""),
        ):
            data = self.response()
            data[field] = value
            bad_results.append(data)
        for data in bad_results:
            with self.subTest(data=data):
                self.client._request_with_retry.return_value = data
                with self.assertRaises(ShopwareMergeError) as raised:
                    self.merge()
                self.assertTrue(raised.exception.uncertain)

    def test_malformed_preview_or_changed_defaults_prevents_execution(self):
        for field, value in (("previewToken", ""), ("defaultBillingAddressId", "f" * 32)):
            with self.subTest(field=field):
                data = self.response(preview=True)
                data[field] = value
                self.client._request_with_retry.return_value = data
                with self.assertRaises(ShopwareMergeError) as raised:
                    self.service.preview(
                        keep_sw_id=self.target, delete_sw_id=self.source,
                        default_billing_address_id=self.billing,
                    )
                self.assertFalse(raised.exception.uncertain)

    def test_status_returns_confirmed_operation(self):
        self.client._request_with_retry.return_value = self.response()
        result = self.service.status(operation_id=self.operation)
        self.assertEqual(result["operationId"], self.operation)
        self.client._request_with_retry.assert_called_once_with(
            "request_get", f"/_action/gc-customer-merge/status/{self.operation}"
        )

    def test_status_not_found_is_not_a_successful_merge(self):
        self.client._request_with_retry.return_value = {"status": "not_found", "operationId": self.operation}
        self.assertEqual(self.service.status(operation_id=self.operation)["status"], "not_found")

    def test_status_rejects_wrong_operation(self):
        self.client._request_with_retry.return_value = {"status": "not_found", "operationId": "f" * 32}
        with self.assertRaises(ShopwareMergeError):
            self.service.status(operation_id=self.operation)

    def test_stale_preview_returns_safe_code_and_message(self):
        self.client._request_with_retry.side_effect = self.upstream_error(
            409, "GC_MERGE_PREVIEW_STALE", "Die Kundendaten wurden seit der Vorschau geändert."
        )
        with self.assertRaises(ShopwareMergeError) as raised:
            self.merge()
        self.assertEqual(raised.exception.code, "GC_MERGE_PREVIEW_STALE")
        self.assertEqual(raised.exception.status, 409)
        self.assertFalse(raised.exception.uncertain)
        self.assertIn("seit der Vorschau", str(raised.exception))

    def test_operation_conflict_and_server_errors_require_status_check(self):
        for status, code in ((409, "GC_MERGE_OPERATION_CONFLICT"), (500, "GC_MERGE_FAILED")):
            with self.subTest(code=code):
                self.client._request_with_retry.side_effect = self.upstream_error(status, code)
                with self.assertRaises(ShopwareMergeError) as raised:
                    self.merge()
                self.assertTrue(raised.exception.uncertain)

    def test_connection_failure_does_not_log_or_expose_raw_exception(self):
        self.client._request_with_retry.side_effect = RuntimeError("password=super-secret")
        with self.assertRaises(ShopwareMergeError) as raised:
            self.merge()
        self.assertNotIn("super-secret", str(raised.exception))
        self.assertTrue(raised.exception.uncertain)
        self.assertIn("Vorgangsstatus", str(raised.exception))

    def test_missing_plugin_never_falls_back_to_entity_mutations(self):
        self.client._request_with_retry.side_effect = self.upstream_error(404)
        with self.assertRaisesMessage(ShopwareMergeError, "GecoCustomerMerge"):
            self.merge()
        self.client.request_patch.assert_not_called()
        self.client.request_delete.assert_not_called()
        self.client.get_by_id.assert_not_called()

    def test_permission_error_is_actionable(self):
        self.client._request_with_retry.side_effect = self.upstream_error(403)
        with self.assertRaisesMessage(ShopwareMergeError, "Merge-ACL") as raised:
            self.merge()
        # Permission may have changed after an earlier timed-out execution.
        # Losing the operation ID would lose the only safe way to recover it.
        self.assertTrue(raised.exception.uncertain)


class ShopwareCustomerMergeViewTest(SimpleTestCase):
    def request(self, body=None, *, query="", method="post", permitted=True):
        factory = RequestFactory()
        if method == "post":
            request = factory.post("/", data=json.dumps(body), content_type="application/json")
        else:
            request = factory.get("/" + query)
        request.user = MagicMock()
        request.user.has_perms.return_value = permitted
        request.user.has_perm.return_value = permitted
        return request

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_preview_is_separate_from_execution(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.preview.return_value = {"previewToken": "token"}
        result = customer_merge_shopware_api(self.request({
            "action": "preview", "keep_sw_id": "b" * 32, "delete_sw_id": "a" * 32,
        }))
        self.assertEqual(result.status_code, 200)
        service_class.return_value.preview.assert_called_once()
        self.assertTrue(service_class.return_value.preview.call_args.kwargs["include_comparison"])
        service_class.return_value.merge.assert_not_called()

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_old_unguarded_execute_contract_is_rejected(self, service_class):
        from customer.views import customer_merge_shopware_api
        result = customer_merge_shopware_api(self.request({"keep_sw_id": "b" * 32, "delete_sw_id": "a" * 32}))
        self.assertEqual(result.status_code, 400)
        service_class.return_value.merge.assert_not_called()

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_execute_passes_stable_operation_and_token(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.merge.return_value = {
            "status": "merged", "sourceId": "a" * 32, "targetId": "b" * 32,
            "sourceCustomerNumber": "10001", "targetCustomerNumber": "10002",
        }
        service_class.return_value.cleanup_django_source_after_merge.return_value = {
            "status": "deleted", "orders_moved": 2, "addresses_moved": 1,
        }
        result = customer_merge_shopware_api(self.request({
            "action": "execute", "keep_sw_id": "b" * 32, "delete_sw_id": "a" * 32,
            "operation_id": "c" * 32, "preview_token": "snapshot",
        }))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(service_class.return_value.merge.call_args.kwargs["operation_id"], "c" * 32)
        self.assertEqual(service_class.return_value.merge.call_args.kwargs["preview_token"], "snapshot")
        # The captured ERP numbers are forwarded so the cleanup can fall back to
        # them when the stored Shopware id no longer matches.
        service_class.return_value.cleanup_django_source_after_merge.assert_called_once_with(
            source_sw_id="a" * 32, target_sw_id="b" * 32,
            source_erp_nr="10001", target_erp_nr="10002",
        )
        self.assertEqual(json.loads(result.content)["djangoCleanup"]["status"], "deleted")

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_status_uses_get_without_starting_an_operation(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.status.return_value = {"status": "not_found"}
        result = customer_merge_shopware_api(self.request(method="get", query="?action=status&operation_id=" + "c" * 32))
        self.assertEqual(result.status_code, 200)
        service_class.return_value.status.assert_called_once_with(operation_id="c" * 32)
        service_class.return_value.merge.assert_not_called()

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_confirmed_status_retries_local_source_cleanup(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.status.return_value = {
            "status": "merged", "sourceId": "a" * 32, "targetId": "b" * 32,
        }
        service_class.return_value.cleanup_django_source_after_merge.return_value = {
            "status": "already_removed", "orders_moved": 0, "addresses_moved": 0,
        }
        result = customer_merge_shopware_api(self.request(
            method="get", query="?action=status&operation_id=" + "c" * 32,
        ))
        self.assertEqual(result.status_code, 200)
        # The status recovery path has no pre-merge snapshot, so no ERP numbers
        # are available and the cleanup relies on api_id alone.
        service_class.return_value.cleanup_django_source_after_merge.assert_called_once_with(
            source_sw_id="a" * 32, target_sw_id="b" * 32,
            source_erp_nr="", target_erp_nr="",
        )

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_permission_denied_before_any_plugin_call(self, service_class):
        from customer.views import customer_merge_shopware_api
        result = customer_merge_shopware_api(self.request({"action": "execute"}, permitted=False))
        self.assertEqual(result.status_code, 403)
        service_class.assert_not_called()

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_stale_preview_is_exposed_with_structured_error(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.merge.side_effect = ShopwareMergeError(
            "Neue Vorschau erforderlich.", code="GC_MERGE_PREVIEW_STALE", status=409,
        )
        result = customer_merge_shopware_api(self.request({"action": "execute"}))
        self.assertEqual(result.status_code, 409)
        self.assertEqual(json.loads(result.content)["code"], "GC_MERGE_PREVIEW_STALE")

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_non_object_json_is_rejected(self, service_class):
        from customer.views import customer_merge_shopware_api
        result = customer_merge_shopware_api(self.request([]))
        self.assertEqual(result.status_code, 400)
        service_class.return_value.merge.assert_not_called()

    @patch("customer.views.ShopwareCustomerMergeService")
    def test_unexpected_errors_are_not_leaked(self, service_class):
        from customer.views import customer_merge_shopware_api
        service_class.return_value.merge.side_effect = RuntimeError("password=secret")
        result = customer_merge_shopware_api(self.request({"action": "execute"}))
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("secret", result.content.decode())


class CustomerSyncDirectionServiceTest(TestCase):
    @patch("shopware.services.CustomerService")
    def test_import_shopware_address_creates_missing_local_customer_by_shopware_id(
        self, customer_service
    ):
        shopware_customer_id = "0196a3dfc5d670dc84590dfaf9078e19"
        shopware_address_id = "53de4ecb66cd522186401fd64a8fd0d4"
        customer_service.return_value.get_by_id.return_value = {
            "data": [{
                "id": shopware_customer_id,
                "type": "customer",
                "attributes": {
                    "customerNumber": "10001",
                    "firstName": "Erika",
                    "lastName": "Muster",
                    "email": "erika@example.invalid",
                    "addresses": [{
                        "id": shopware_address_id,
                        "type": "customer_address",
                        "attributes": {
                            "customerId": shopware_customer_id,
                            "firstName": "Erika",
                            "lastName": "Muster",
                            "street": "Musterstraße 1",
                            "zipcode": "12345",
                            "city": "Berlin",
                        },
                    }],
                    "defaultBillingAddressId": shopware_address_id,
                },
            }],
        }

        result = CustomerSyncDirectionService().import_shopware_address(
            shopware_customer_id=shopware_customer_id,
            shopware_address_id=shopware_address_id,
        )

        self.assertTrue(result["customer_created"])
        customer = Customer.objects.get(pk=result["customer_id"])
        address = customer.addresses.get(pk=result["address_id"])
        customer_service.return_value.get_by_id.assert_called_once_with(shopware_customer_id)
        self.assertEqual(customer.erp_nr, "10001")
        self.assertEqual(customer.api_id, shopware_customer_id)
        self.assertEqual(customer.name, "Erika Muster")
        self.assertEqual(address.api_id, shopware_address_id)
        self.assertEqual(address.city, "Berlin")
        self.assertTrue(address.is_invoice)

    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Address")
    @patch("customer.services.customer_merge.Customer")
    @patch("shopware.services.CustomerService")
    def test_export_django_address_creates_and_links_one_shopware_address(
        self, customer_service, customer_model, address_model, atomic
    ):
        customer = MagicMock(pk=7, erp_nr="10001", api_id="")
        address = MagicMock(
            pk=42,
            customer_id=7,
            customer=customer,
            api_id="",
            name1="Beispiel GmbH",
            name2="Erika Muster",
            first_name="Erika",
            last_name="Muster",
            street="Musterstraße 1",
            postal_code="12345",
            city="Berlin",
            country_code="DE",
            department="",
            email="erika@example.invalid",
            phone="",
            is_invoice=True,
            is_shipping=True,
        )
        address_model.objects.select_related.return_value.filter.return_value.first.return_value = address
        address_model.objects.select_for_update.return_value.filter.return_value.first.return_value = address
        customer_links = customer_model.objects.alias.return_value.filter.return_value
        address_links = address_model.objects.alias.return_value.filter.return_value
        customer_links.exists.return_value = address_links.exists.return_value = False
        customer_links.exclude.return_value.first.return_value = None
        address_links.exclude.return_value.exists.return_value = False
        customer_model.objects.select_for_update.return_value.filter.return_value.first.return_value = customer
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False

        shopware_customer_id = "a" * 32
        shopware_address_id = CustomerSyncDirectionService._generated_shopware_address_id(address)
        customer_service.return_value.get_by_customer_number.return_value = {
            "data": [{
                "id": shopware_customer_id, "customerNumber": "10001",
                "attributes": {"salutationId": "c" * 32, "addresses": []},
            }],
        }
        customer_service.return_value.request_post.side_effect = [
            {"data": [{"id": "d" * 32}]},
            {},
        ]

        result = CustomerSyncDirectionService().export_django_address(
            erp_nr="10001", django_address_id=42,
        )

        self.assertTrue(result["created"])
        self.assertEqual(result["shopware_address_id"], shopware_address_id)
        create_call = customer_service.return_value.request_post.call_args_list[1]
        self.assertEqual(create_call.args[0], "/customer-address")
        self.assertEqual(create_call.kwargs["payload"]["id"], shopware_address_id)
        self.assertEqual(create_call.kwargs["payload"]["customerId"], shopware_customer_id)
        self.assertEqual(create_call.kwargs["payload"]["street"], "Musterstraße 1")
        self.assertEqual(create_call.kwargs["payload"]["countryId"], "d" * 32)
        self.assertEqual(create_call.kwargs["payload"]["salutationId"], "c" * 32)
        customer_service.return_value.update_customer.assert_called_once_with(
            shopware_customer_id,
            {
                "defaultBillingAddressId": shopware_address_id,
                "defaultShippingAddressId": shopware_address_id,
            },
        )
        self.assertEqual(customer.api_id, shopware_customer_id)
        self.assertEqual(address.api_id, shopware_address_id)

    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Address")
    @patch("customer.services.customer_merge.Customer")
    @patch("shopware.services.CustomerService")
    def test_export_django_address_patches_existing_shopware_address_by_id(
        self, customer_service, customer_model, address_model, atomic
    ):
        customer = MagicMock(pk=7, erp_nr="10001", api_id="a" * 32)
        address = MagicMock(
            pk=42,
            customer_id=7,
            customer=customer,
            api_id="b" * 32,
            name1="Beispiel GmbH",
            name2="Erika Muster",
            first_name="Erika",
            last_name="Muster",
            street="Musterstraße 1",
            postal_code="12345",
            city="Berlin",
            country_code="DE",
            department="",
            email="",
            phone="",
            is_invoice=False,
            is_shipping=False,
        )
        address_model.objects.select_related.return_value.filter.return_value.first.return_value = address
        address_model.objects.select_for_update.return_value.filter.return_value.first.return_value = address
        customer_links = customer_model.objects.alias.return_value.filter.return_value
        address_links = address_model.objects.alias.return_value.filter.return_value
        customer_links.exists.return_value = address_links.exists.return_value = False
        customer_links.exclude.return_value.first.return_value = None
        address_links.exclude.return_value.exists.return_value = False
        customer_model.objects.select_for_update.return_value.filter.return_value.first.return_value = customer
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False

        shopware_customer_id = "a" * 32
        customer_service.return_value.get_by_customer_number.return_value = {
            "data": [{
                "id": shopware_customer_id, "customerNumber": "10001",
                "attributes": {
                    "salutationId": "c" * 32,
                    "addresses": [{"id": "b" * 32}],
                    "defaultBillingAddressId": "e" * 32,
                    "defaultShippingAddressId": "e" * 32,
                },
            }],
        }
        customer_service.return_value.request_post.return_value = {"data": [{"id": "d" * 32}]}

        result = CustomerSyncDirectionService().export_django_address(
            erp_nr="10001", django_address_id=42,
        )

        self.assertFalse(result["created"])
        self.assertEqual(result["shopware_address_id"], "b" * 32)
        patch_call = customer_service.return_value.request_patch.call_args
        self.assertEqual(patch_call.args[0], "/customer-address/" + "b" * 32)
        self.assertEqual(patch_call.kwargs["payload"]["street"], "Musterstraße 1")
        # An address without a default role must never rewrite existing defaults.
        customer_service.return_value.update_customer.assert_not_called()

    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Address")
    @patch("customer.services.customer_merge.Customer")
    @patch("shopware.services.CustomerService")
    def test_export_django_address_reinserts_deleted_address_with_same_id(
        self, customer_service, customer_model, address_model, atomic
    ):
        customer = MagicMock(pk=7, erp_nr="10001", api_id="a" * 32)
        address = MagicMock(
            pk=42,
            customer_id=7,
            customer=customer,
            api_id="b" * 32,
            name1="Beispiel GmbH",
            name2="Erika Muster",
            first_name="Erika",
            last_name="Muster",
            street="Musterstraße 1",
            postal_code="12345",
            city="Berlin",
            country_code="DE",
            department="",
            email="",
            phone="",
            is_invoice=True,
            is_shipping=True,
        )
        address_model.objects.select_related.return_value.filter.return_value.first.return_value = address
        address_model.objects.select_for_update.return_value.filter.return_value.first.return_value = address
        customer_links = customer_model.objects.alias.return_value.filter.return_value
        address_links = address_model.objects.alias.return_value.filter.return_value
        customer_links.exists.return_value = address_links.exists.return_value = False
        customer_links.exclude.return_value.first.return_value = None
        address_links.exclude.return_value.exists.return_value = False
        customer_model.objects.select_for_update.return_value.filter.return_value.first.return_value = customer
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False

        shopware_customer_id = "a" * 32
        customer_service.return_value.get_by_customer_number.return_value = {
            "data": [{
                "id": shopware_customer_id, "customerNumber": "10001",
                "attributes": {"salutationId": "c" * 32, "addresses": []},
            }],
        }
        customer_service.return_value.request_post.side_effect = [
            {"data": [{"id": "d" * 32}]},
            {},
        ]

        result = CustomerSyncDirectionService().export_django_address(
            erp_nr="10001", django_address_id=42,
        )

        self.assertTrue(result["created"])
        # The stored SW6 id is reused instead of generating a fresh one.
        self.assertEqual(result["shopware_address_id"], "b" * 32)
        create_call = customer_service.return_value.request_post.call_args_list[1]
        self.assertEqual(create_call.args[0], "/customer-address")
        self.assertEqual(create_call.kwargs["payload"]["id"], "b" * 32)
        self.assertEqual(create_call.kwargs["payload"]["customerId"], shopware_customer_id)
        customer_service.return_value.update_customer.assert_called_once_with(
            shopware_customer_id,
            {
                "defaultBillingAddressId": "b" * 32,
                "defaultShippingAddressId": "b" * 32,
            },
        )

    @patch("microtech.services.microtech_connection")
    @patch("customer.services.customer_merge.transaction.atomic")
    @patch("customer.services.customer_merge.Address")
    @patch("customer.services.customer_merge.Customer")
    @patch("shopware.services.CustomerService")
    def test_set_address_default_writes_all_three_systems(
        self, customer_service, customer_model, address_model, atomic, microtech_connection
    ):
        from customer.test_customer_upsert_microtech import _FakeMicrotechClient

        customer = MagicMock(pk=7, erp_nr="10001", api_id="a" * 32)
        address = MagicMock(
            pk=42,
            customer=customer,
            api_id="b" * 32,
            erp_ans_nr=3,
            erp_asp_nr=0,
        )
        other_address = MagicMock(pk=43, api_id="c" * 32, erp_ans_nr=2, erp_asp_nr=None)
        microtech_client = _FakeMicrotechClient()
        microtech_client.customer = {
            "customerNumber": "10001",
            "defaultShippingAddressNumber": 1,
            "defaultBillingAddressNumber": 1,
            "addresses": [
                {"addressSubNumber": 1, "isDefaultShipping": True,
                 "isDefaultBilling": True, "contacts": []},
                {"addressSubNumber": 2, "isDefaultShipping": False,
                 "isDefaultBilling": False,
                 "contacts": [{"contactNumber": 0, "isDefault": True}]},
                {"addressSubNumber": 3, "isDefaultShipping": False,
                 "isDefaultBilling": False,
                 "contacts": [{"contactNumber": 0, "isDefault": False}]},
            ],
        }
        microtech_connection.return_value.__enter__.return_value = microtech_client
        address_model.objects.select_related.return_value.filter.return_value.first.return_value = address
        candidates = address_model.objects.alias.return_value.filter.return_value.filter.return_value
        candidates.first.return_value = other_address
        candidates.count.return_value = 1
        candidates.filter.return_value.count.return_value = 0
        customer_model.objects.select_for_update.return_value.filter.return_value.first.return_value = customer
        atomic.return_value.__enter__.return_value = None
        atomic.return_value.__exit__.return_value = False
        customer_service.return_value.get_by_customer_number.return_value = {
            "data": [{
                "id": "a" * 32, "customerNumber": "10001",
                "attributes": {
                    "addresses": [{"id": "b" * 32}, {"id": "c" * 32}],
                    "defaultShippingAddressId": "c" * 32,
                },
            }],
        }

        with patch(
            "customer.services.customer_upsert_microtech.CustomerUpsertMicrotechService._build_customer_input",
            return_value={"taxCategory": 1},
        ) as build_customer_input:
            result = CustomerSyncDirectionService().set_address_default(
                erp_nr="10001", django_address_id=42, role="billing",
            )

        self.assertEqual(result["role"], "billing")
        self.assertIs(build_customer_input.call_args.kwargs["address"], other_address)
        customer_service.return_value.update_customer.assert_called_once_with(
            "a" * 32,
            {"defaultBillingAddressId": "b" * 32},
        )
        self.assertEqual(
            microtech_client.update_customer_calls[-1],
            ("10001", {"defaultShippingAddressNumber": 2,
                       "defaultBillingAddressNumber": 3, "taxCategory": 1}),
        )
        self.assertEqual(
            [a["addressSubNumber"] for a in microtech_client.customer["addresses"] if a["isDefaultShipping"]],
            [2],
        )
        self.assertEqual(
            [a["addressSubNumber"] for a in microtech_client.customer["addresses"] if a["isDefaultBilling"]],
            [3],
        )
        self.assertEqual(
            [c["contactNumber"] for c in microtech_client.customer["addresses"][2]["contacts"] if c["isDefault"]],
            [0],
        )
        customer.addresses.update.assert_called_once_with(is_invoice=False)
        customer.addresses.filter.assert_called_once_with(pk=42)
        customer.addresses.filter.return_value.update.assert_called_once_with(is_invoice=True)


class CustomerContactMappingTest(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(erp_nr="10001", api_id="a" * 32, company="Test GmbH")
        self.address = self.customer.addresses.create(
            name1="Firma", name2="Test GmbH", first_name="Ada", last_name="Muster",
            street="Hauptstraße 1", postal_code="12345", city="Berlin", country_code="DE",
            api_id="b" * 32, erp_nr=10001, erp_ans_nr=0, erp_asp_nr=0,
            is_shipping=True, is_invoice=True,
        )

    def test_change_of_customer_number_invalidates_only_old_erp_keys(self):
        linked = self.customer.addresses.create(erp_nr=10002, erp_ans_nr=0, erp_asp_nr=1)
        CustomerIdUpdateService().update_erp_nr(self.customer.pk, "10002")
        self.address.refresh_from_db()
        self.assertIsNone(self.address.erp_ans_nr)
        self.assertIsNone(self.address.erp_asp_nr)
        self.assertEqual(self.address.api_id, "b" * 32)
        linked.refresh_from_db()
        self.assertEqual((linked.erp_ans_nr, linked.erp_asp_nr), (0, 1))

    def test_shopware_merge_never_reuses_foreign_contact_number_on_survivor(self):
        source = Customer.objects.create(erp_nr="11002", api_id="c" * 32)
        moved = source.addresses.create(
            erp_nr=11002, erp_ans_nr=0, erp_asp_nr=0, first_name="Grace", api_id="d" * 32,
            is_shipping=True, is_invoice=True,
        )
        ShopwareCustomerMergeService().cleanup_django_source_after_merge(
            source_sw_id=source.api_id, target_sw_id=self.customer.api_id,
        )
        moved.refresh_from_db()
        self.assertIsNone(moved.erp_ans_nr)
        self.assertIsNone(moved.erp_asp_nr)
        self.assertEqual(moved.api_id, "d" * 32)
        self.assertEqual(moved.customer_id, self.customer.pk)
        self.assertFalse(moved.is_shipping or moved.is_invoice)
        self.address.refresh_from_db()
        self.assertEqual((self.address.erp_ans_nr, self.address.erp_asp_nr), (0, 0))

    def test_firma_and_na2_round_trip_keeps_company_separate_from_contact(self):
        service = CustomerSyncDirectionService()
        payload = service._shopware_address_payload(self.address)
        self.assertEqual(payload["company"], "Test GmbH")
        self.assertEqual((payload["firstName"], payload["lastName"]), ("Ada", "Muster"))
        for marker in ("Firma", "", None):
            with self.subTest(marker=marker):
                service._apply_shopware_customer(
                    self.customer, {"company": marker, "firstName": "Ada", "lastName": "Muster"},
                    shopware_customer_id=self.customer.api_id,
                )
                service._apply_shopware_address(
                    self.address, {**payload, "id": self.address.api_id, "company": marker},
                    customer=self.customer, default_billing_id=self.address.api_id,
                    default_shipping_id=self.address.api_id,
                )
                self.assertEqual(self.customer.company, "Test GmbH")
                self.assertEqual(self.address.company, "Test GmbH")
                self.assertEqual(self.address.name1, "Test GmbH")
                self.assertEqual(self.address.name2, "Ada Muster")

    @patch("shopware.services.CustomerService")
    def test_import_only_matches_the_actual_contact_and_keeps_other_erp_contacts(self, shopware):
        other = self.customer.addresses.create(
            erp_nr=10001, erp_ans_nr=0, erp_asp_nr=1, name1="Firma", name2="Test GmbH",
            street="Hauptstraße 1", postal_code="12345", city="Berlin", first_name="Grace", last_name="Muster",
        )
        shopware.return_value.get_by_customer_number.return_value = {"data": [{
            "id": self.customer.api_id, "customerNumber": "10001", "company": "Firma",
            "addresses": [{
                "id": "c" * 32, "street": "Hauptstraße 1", "zipcode": "12345", "city": "Berlin",
                "company": "Test GmbH", "firstName": "Grace", "lastName": "Muster",
            }],
            "defaultBillingAddressId": "c" * 32, "defaultShippingAddressId": "c" * 32,
        }]}
        CustomerSyncDirectionService().sync("10001", "shopware_to_django")
        self.address.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.address.first_name, "Ada")
        self.assertEqual(self.address.erp_asp_nr, 0)
        self.assertEqual(other.api_id, "c" * 32)
        self.assertEqual(self.customer.shipping_address, other)
        self.assertEqual(self.customer.billing_address, other)

    @patch("shopware.services.CustomerService")
    def test_export_never_patches_a_different_person_at_the_same_street(self, shopware):
        self.customer.addresses.create(
            name1="Firma", name2="Test GmbH", street="Hauptstraße 1", postal_code="12345",
            first_name="Grace", last_name="Muster", erp_ans_nr=0, erp_asp_nr=1,
        )
        shopware.return_value.get_by_id.return_value = {"data": [{"id": self.customer.api_id, "customerNumber": "10001", "addresses": [{
            "id": self.address.api_id, "street": "Hauptstraße 1", "zipcode": "12345",
        }]}]}
        CustomerSyncDirectionService().sync("10001", "django_to_shopware")
        shopware.return_value.request_patch.assert_called_once()
        patch_data = shopware.return_value.request_patch.call_args.kwargs["payload"]
        create_data = shopware.return_value.request_post.call_args.kwargs["payload"]
        self.assertEqual(patch_data["firstName"], "Ada")
        self.assertEqual(create_data["firstName"], "Grace")
        self.assertEqual(patch_data["company"], "Test GmbH")
        self.assertEqual(create_data["company"], "Test GmbH")

    @patch("microtech.services.microtech_connection")
    def test_full_export_does_not_reset_default_when_exporting_another_person(self, connection):
        from customer.test_customer_upsert_microtech import _FakeMicrotechClient

        self.customer.addresses.create(
            name1="Firma", name2="Test GmbH", first_name="Grace", last_name="Muster",
            erp_nr=10001, erp_ans_nr=0, erp_asp_nr=1,
        )
        client = _FakeMicrotechClient()
        client.customer = {
            "customerNumber": "10001", "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True,
                           "contacts": [{"contactNumber": 0, "isDefault": False},
                                        {"contactNumber": 1, "isDefault": True}]}],
        }
        connection.return_value.__enter__.return_value = client
        with patch("customer.services.customer_upsert_microtech.MicrotechGraphQLClientService", _FakeMicrotechClient):
            CustomerSyncDirectionService().sync("10001", "django_to_microtech")
        postal = client.customer["addresses"][0]
        self.assertTrue(postal["isDefaultBilling"] and postal["isDefaultShipping"])
        self.assertEqual([contact["isDefault"] for contact in postal["contacts"]], [True, False])
        self.assertEqual(postal["contacts"][1]["firstName"], "Grace")

    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    def test_selecting_same_address_repairs_both_roles_and_uses_one_contact(self, shopware, connection):
        from customer.test_customer_upsert_microtech import _FakeMicrotechClient

        self.customer.addresses.create(
            name1="Firma", name2="Test GmbH", first_name="Grace", last_name="Muster",
            erp_nr=10001, erp_ans_nr=0, erp_asp_nr=1, is_shipping=True, is_invoice=True,
        )
        shopware.return_value.get_by_customer_number.return_value = {"data": [{
            "id": self.customer.api_id, "customerNumber": "10001", "addresses": [{"id": self.address.api_id}],
            "defaultShippingAddressId": self.address.api_id,
            "defaultBillingAddressId": self.address.api_id,
        }]}
        client = _FakeMicrotechClient()
        client.customer = {
            "customerNumber": "10001", "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{"addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True,
                           "contacts": [{"contactNumber": 0, "isDefault": False},
                                        {"contactNumber": 1, "isDefault": True}]}],
        }
        connection.return_value.__enter__.return_value = client
        service = CustomerSyncDirectionService()
        service.set_address_default(erp_nr="10001", django_address_id=self.address.pk, role="billing")
        self.assertEqual(list(self.customer.addresses.filter(is_invoice=True)), [self.address])
        self.assertEqual(list(self.customer.addresses.filter(is_shipping=True)), [self.address])
        self.assertEqual([row["isDefault"] for row in client.customer["addresses"][0]["contacts"]], [True, False])
        self.assertEqual(len(client.update_customer_calls), 1)
        shopware.return_value.update_customer.reset_mock()
        self.address.erp_asp_nr = None
        self.address.save()
        with self.assertRaisesRegex(ValueError, "Ansprechpartner zuordnen"):
            service.set_address_default(erp_nr="10001", django_address_id=self.address.pk, role="billing")
        shopware.return_value.update_customer.assert_not_called()
        self.assertEqual(len(client.update_customer_calls), 1)


class CustomerDefaultContactIntegrationTest(TestCase):
    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    def test_missing_other_role_contact_is_rejected_before_writes(self, shopware_service, connection):
        customer = Customer.objects.create(erp_nr="10001", api_id="a" * 32)
        shipping = Address.objects.create(
            customer=customer, api_id="c" * 32, erp_ans_nr=2, erp_asp_nr=6,
        )
        Address.objects.create(
            customer=customer, api_id="b" * 32, erp_ans_nr=1,
            erp_asp_nr=None, is_invoice=True,
        )
        client = MagicMock()
        client.request_customer.return_value = {"customer": {
            "customerNumber": "10001", "addresses": [
                {"addressSubNumber": 1, "contacts": [
                    {"contactNumber": 4, "isDefault": True},
                    {"contactNumber": 5, "isDefault": True},
                ]},
                {"addressSubNumber": 2, "contacts": [
                    {"contactNumber": 6, "isDefault": False},
                ]},
            ],
        }}
        connection.return_value.__enter__.return_value = client
        shopware_service.return_value.get_by_customer_number.return_value = {
            "data": [{"id": "a" * 32, "customerNumber": "10001", "attributes": {
                "addresses": [{"id": "b" * 32}, {"id": "c" * 32}],
                "defaultBillingAddressId": "b" * 32,
            }}],
        }

        with self.assertRaisesRegex(ValueError, "eindeutiger Microtech-Ansprechpartner"):
            CustomerSyncDirectionService().set_address_default(
                erp_nr="10001", django_address_id=shipping.pk, role="shipping",
            )

        client.update_contact_person.assert_not_called()
        client.update_customer.assert_not_called()
        shopware_service.return_value.update_customer.assert_not_called()

    @patch("customer.services.customer_upsert_microtech.CustomerUpsertMicrotechService._build_customer_input",
           return_value={"taxCategory": 1})
    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    def test_selected_contact_is_sole_default_for_each_postal_role(self, shopware_service, connection, _build):
        from customer.test_customer_upsert_microtech import _FakeMicrotechClient

        customer = Customer.objects.create(erp_nr="10001", api_id="a" * 32)
        billing = Address.objects.create(
            customer=customer, api_id="b" * 32, erp_ans_nr=1, erp_asp_nr=4,
            first_name="Berta", is_invoice=True,
        )
        shipping = Address.objects.create(
            customer=customer, api_id="c" * 32, erp_ans_nr=2, erp_asp_nr=6,
            first_name="Sophie", is_shipping=True,
        )
        old_shipping_contact = Address.objects.create(
            customer=customer, api_id="c" * 32, erp_ans_nr=2, erp_asp_nr=7,
            first_name="Ramona", is_shipping=True,
        )
        client = _FakeMicrotechClient()
        client.customer = {
            "customerNumber": "10001", "defaultShippingAddressNumber": 1,
            "defaultBillingAddressNumber": 1,
            "addresses": [
                {"addressSubNumber": 1, "isDefaultShipping": True,
                 "isDefaultBilling": True,
                 "contacts": [{"contactNumber": 4, "isDefault": True}]},
                {"addressSubNumber": 2, "isDefaultShipping": False,
                 "isDefaultBilling": False,
                 "contacts": [{"contactNumber": 6, "isDefault": False},
                              {"contactNumber": 7, "isDefault": True}]},
            ],
        }
        connection.return_value.__enter__.return_value = client
        shopware_service.return_value.get_by_customer_number.return_value = {
            "data": [{"id": "a" * 32, "customerNumber": "10001", "attributes": {
                "addresses": [{"id": "b" * 32}, {"id": "c" * 32}],
                "defaultBillingAddressId": "b" * 32,
                "defaultShippingAddressId": "b" * 32,
            }}],
        }

        CustomerSyncDirectionService().set_address_default(
            erp_nr="10001", django_address_id=shipping.pk, role="shipping",
        )

        self.assertEqual(client.customer["defaultShippingAddressNumber"], 2)
        self.assertEqual(client.customer["defaultBillingAddressNumber"], 1)
        self.assertEqual(
            [c["contactNumber"] for c in client.customer["addresses"][0]["contacts"] if c["isDefault"]],
            [4],
        )
        self.assertEqual(
            [c["contactNumber"] for c in client.customer["addresses"][1]["contacts"] if c["isDefault"]],
            [6],
        )
        self.assertEqual(list(customer.addresses.filter(is_shipping=True).values_list("pk", flat=True)), [shipping.pk])
        self.assertEqual(list(customer.addresses.filter(is_invoice=True).values_list("pk", flat=True)), [billing.pk])
        old_shipping_contact.refresh_from_db()
        self.assertFalse(old_shipping_contact.is_shipping)


class CustomerMergeDjangoMutationViewTest(SimpleTestCase):
    def request(self, body, *, permitted=True):
        request = RequestFactory().post("/", data=json.dumps(body), content_type="application/json")
        request.user = MagicMock()
        request.user.has_perm.return_value = permitted
        return request

    @patch("customer.views.CustomerSyncDirectionService")
    def test_adopt_shopware_address_calls_single_address_import(self, service_class):
        from customer.views import customer_adopt_shopware_address_api
        service_class.return_value.import_shopware_address.return_value = {"address_id": 42}
        result = customer_adopt_shopware_address_api(self.request({
            "shopware_customer_id": "b" * 32, "shopware_address_id": "a" * 32,
        }))
        self.assertEqual(result.status_code, 200)
        service_class.return_value.import_shopware_address.assert_called_once_with(
            shopware_customer_id="b" * 32, shopware_address_id="a" * 32, copy_only=True, expected_erp_nr="",
            can_add_customer=True, can_add_address=True,
        )

    @patch("customer.views.CustomerSyncDirectionService")
    def test_adopt_django_address_calls_single_address_export(self, service_class):
        from customer.views import customer_adopt_django_address_api

        service_class.return_value.copy_address_to_shopware.return_value = {"shopware_address_id": "a" * 32}
        result = customer_adopt_django_address_api(self.request({
            "erp_nr": "10001", "django_address_id": 42,
        }))

        self.assertEqual(result.status_code, 200)
        service_class.return_value.copy_address_to_shopware.assert_called_once_with(
            erp_nr="10001", django_address_id=42,
        )

    @patch("microtech.services.microtech_connection")
    def test_change_default_contact_is_scoped_to_one_postal_address(self, connection):
        from customer.views import customer_update_ids_api

        def snapshot(selected):
            return {"customer": {"customerNumber": "10001", "addresses": [
                {"addressSubNumber": 0, "street": "Weg 1", "contacts": [
                    {"contactNumber": 0, "firstName": "Ada", "isDefault": selected == 0},
                    {"contactNumber": 1, "firstName": "Grace", "isDefault": selected == 1},
                ]},
                {"addressSubNumber": 1, "contacts": [{"contactNumber": 0, "isDefault": True}]},
            ]}}

        client = connection.return_value.__enter__.return_value
        confirmation = {
            "confirmed": True, "erp_nr": "10001", "ans_nr": 0, "asp_nr": 1,
            "person": ["Grace", ""], "postal": ["Weg 1", "", ""], "defaults": [0],
        }
        body = {"action": "set_microtech_standard_contact", "confirmation": confirmation}
        self.assertEqual(customer_update_ids_api(self.request(body, permitted=False)).status_code, 403)
        self.assertEqual(customer_update_ids_api(self.request({"action": body["action"]})).status_code, 400)
        connection.assert_not_called()
        client.request_customer.side_effect = [snapshot(0), snapshot(1)]
        response = customer_update_ids_api(self.request(body))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(client.method_calls, [
            call.request_customer("10001"),
            call.update_contact_person(10001, 0, 0, {"isDefault": False}),
            call.update_contact_person(10001, 0, 1, {"isDefault": True}),
            call.request_customer("10001"),
        ])
        client.reset_mock()
        client.request_customer.side_effect = None
        client.request_customer.return_value = snapshot(1)
        for changes in ({}, {"defaults": [1], "person": ["Ada", ""]},
                        {"defaults": [1], "postal": ["Andere Straße", "", ""]}, {"asp_nr": 99}):
            body["confirmation"] = {**confirmation, **changes}
            self.assertEqual(customer_update_ids_api(self.request(body)).status_code, 400)
        client.update_contact_person.assert_not_called()

    @patch("microtech.services.microtech_connection")
    def test_only_optional_default_can_be_cleared(self, connection):
        from customer.views import customer_update_ids_api

        client = connection.return_value.__enter__.return_value
        confirmation = {
            "confirmed": True, "erp_nr": "10001", "ans_nr": 0, "asp_nr": 0, "clear": True,
            "person": ["Ada", ""], "postal": ["Weg 1", "", ""], "defaults": [0],
        }
        body = {"action": "set_microtech_standard_contact", "confirmation": confirmation}

        def snapshot(active=True, **roles):
            return {"customer": {"customerNumber": "10001", **roles, "addresses": [
                {"addressSubNumber": 0, "street": "Weg 1", "contacts": [
                    {"contactNumber": 0, "firstName": "Ada", "isDefault": active},
                ]},
            ]}}

        for field in ("defaultShippingAddressNumber", "defaultBillingAddressNumber"):
            client.request_customer.return_value = snapshot(**{field: 0})
            self.assertEqual(customer_update_ids_api(self.request(body)).status_code, 400)
        for flag in ("isDefaultShipping", "isDefaultBilling"):
            client.request_customer.return_value = snapshot()
            client.request_customer.return_value["customer"]["addresses"][0][flag] = True
            self.assertEqual(customer_update_ids_api(self.request(body)).status_code, 400)
        client.update_contact_person.assert_not_called()
        client.request_customer.side_effect = [snapshot(), snapshot(False)]
        response = customer_update_ids_api(self.request(body))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(json.loads(response.content)["asp_nr"])
        client.update_contact_person.assert_called_once_with(10001, 0, 0, {"isDefault": False})

    @patch("microtech.services.microtech_connection")
    @patch("customer.services.customer_merge.Address")
    def test_mapping_an_extra_address_keeps_optional_default_unchanged(self, addresses, connection):
        local = addresses.objects.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value
        local.customer.erp_nr = "10001"
        addresses.objects.filter.return_value.exclude.return_value.exists.return_value = False
        local.is_shipping = local.is_invoice = False
        local.erp_ans_nr = local.erp_asp_nr = None
        local.first_name, local.last_name = "Ada", ""
        local.customer.addresses.exclude.return_value.filter.return_value.exclude.return_value.exists.return_value = False
        client = connection.return_value.__enter__.return_value
        postal = {"addressSubNumber": 2, "street": "Weg 1", "contacts": [
            {"contactNumber": 0, "firstName": "Ada", "isDefault": False},
            {"contactNumber": 1, "firstName": "Eva", "isDefault": True},
        ]}
        client.request_customer.return_value = {"customer": {"customerNumber": "10001", "addresses": [postal]}}
        confirmation = {
            "confirmed": True, "erp_nr": "10001", "standard_postal": False,
            "previous": {"ans_nr": None, "asp_nr": None}, "bridge_person": ["Ada", ""],
            "postal": ["Weg 1", "", ""], "defaults": [1], "person": ["Ada", ""],
        }
        service = CustomerIdUpdateService()
        # Exercise the service with mocked storage and no database transaction.
        assign = service.confirm_microtech_assignment.__wrapped__
        with patch.object(service, "update_microtech_address_mapping", return_value={}) as update:
            def link(number):
                return assign(service, address_id=10, ans_nr=2, asp_nr=number, confirmation=confirmation)

            link(0)
            update.assert_called_with(10, 2, 0)
            confirmation["person"] = ["", ""]
            link(None)
            update.assert_called_with(10, 2, None)
            postal["contacts"][1]["isDefault"] = False
            confirmation.update(person=["Ada", ""], defaults=[])
            link(0)
            postal["isDefaultBilling"] = True
            with self.assertRaisesRegex(ValueError, "Standardanschrift"):
                link(0)
            self.assertEqual(update.call_count, 3)
            client.update_contact_person.assert_not_called()
            postal["isDefaultBilling"] = False
            confirmation["set_standard_contact"] = True
            verified = {**postal, "contacts": [{**postal["contacts"][0], "isDefault": True}, postal["contacts"][1]]}
            client.request_customer.side_effect = [
                client.request_customer.return_value,
                {"customer": {"customerNumber": "10001", "addresses": [verified]}},
            ]
            link(0)
            client.update_contact_person.assert_called_once_with(10001, 2, 0, {"isDefault": True})

    @patch("microtech.services.microtech_connection")
    @patch("customer.services.customer_merge.Address")
    def test_direct_contact_change_on_shipping_address_never_moves_roles(self, addresses, connection):
        local = addresses.objects.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value
        local.customer.erp_nr = "10001"
        local.is_shipping = True
        local.erp_ans_nr, local.erp_asp_nr = 0, 1
        local.first_name, local.last_name = "Eva", ""
        local.name1, local.name2, local.email, local.phone = "Firma", "", "", ""
        addresses.objects.filter.return_value.exclude.return_value.exists.return_value = False
        client = connection.return_value.__enter__.return_value

        def snapshot(selected):
            return {"customer": {"customerNumber": "10001", "defaultShippingAddressNumber": 0, "addresses": [
                {"addressSubNumber": 0, "street": "Weg 1", "contacts": [
                    {"contactNumber": 0, "firstName": "Ada", "isDefault": selected == 0},
                    {"contactNumber": 1, "firstName": "Eva", "isDefault": selected == 1},
                ]},
            ]}}

        confirmation = {
            "confirmed": True, "erp_nr": "10001", "standard_postal": True, "contact_only": True,
            "set_standard_contact": True, "adopt_person": True, "bridge_person": ["Eva", ""],
            "previous": {"ans_nr": 0, "asp_nr": 1}, "postal": ["Weg 1", "", ""],
            "defaults": [1], "person": ["Ada", ""],
        }
        client.request_customer.side_effect = [snapshot(1), snapshot(0)]
        service = CustomerIdUpdateService()
        with patch.object(service, "update_microtech_address_mapping", return_value={"ans_nr": 0, "asp_nr": 0}) as update:
            result = service.confirm_microtech_assignment.__wrapped__(
                service, address_id=10, ans_nr=0, asp_nr=0, confirmation=confirmation,
            )
        update.assert_called_once_with(10, 0, 0)
        self.assertEqual(result["bridge_contact"]["first_name"], "Ada")
        self.assertEqual(client.method_calls, [
            call.request_customer("10001"),
            call.update_contact_person(10001, 0, 1, {"isDefault": False}),
            call.update_contact_person(10001, 0, 0, {"isDefault": True}),
            call.request_customer("10001"),
        ])

    def test_bridge_defaults_require_confirmation_and_address_permission(self):
        from customer.views import customer_set_address_default_api

        body = {"role": "bridge", "django_address_id": 11}
        self.assertEqual(customer_set_address_default_api(self.request(body, permitted=False)).status_code, 403)
        self.assertEqual(customer_set_address_default_api(self.request(body)).status_code, 400)

    @patch("django.contrib.admin.models.LogEntry.objects.log_actions")
    @patch("customer.services.customer_merge.transaction.atomic", return_value=nullcontext())
    @patch("customer.services.customer_merge.CustomerIdUpdateService._check_address_link")
    @patch("customer.services.customer_merge.Customer")
    @patch("customer.services.customer_merge.Address")
    @patch("microtech.services.microtech_connection")
    @patch("shopware.services.CustomerService")
    def test_agreed_role_changes_only_bridge_and_rechecks_snapshot(
        self, shopware, connection, addresses, customers, check_link, atomic, log,
    ):
        from customer.views import customer_set_address_default_api

        cid, aid = "a" * 32, "b" * 32
        target = Address(pk=11, erp_nr=10001, api_id=aid, erp_ans_nr=0, erp_asp_nr=0)
        customer = MagicMock(api_id=cid)
        customers.objects.select_for_update.return_value.filter.return_value.first.return_value = customer
        customer.addresses.select_for_update.return_value = [target]
        addresses.objects.filter.return_value.exists.return_value = True
        shop = {"id": cid, "customerNumber": "10001", "addresses": [{"id": aid}],
                "defaultShippingAddressId": aid, "defaultBillingAddressId": aid}
        shopware.return_value.get_by_customer_number.return_value = {"data": [shop]}
        postal = {"addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": True,
                  "contacts": [{"contactNumber": 0, "isDefault": True}]}
        mt = connection.return_value.__enter__.return_value
        mt.request_customer.return_value = {"customer": {
            "customerNumber": "10001", "defaultShippingAddressNumber": 0,
            "defaultBillingAddressNumber": 0, "addresses": [postal],
        }}
        confirmation = {"confirmed": True, "erp_nr": "10001", "customer_id": cid, "address_id": aid,
                        "ans_nr": 0, "asp_nr": 0, "roles": ["shipping"], "previous": {"is_shipping": []}}
        body = {"role": "bridge", "django_address_id": 11, "confirmation": confirmation}
        response = customer_set_address_default_api(self.request(body))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(shopware.return_value.method_calls, [call.get_by_customer_number("10001")])
        self.assertEqual(mt.method_calls, [call.request_customer("10001")])
        customer.addresses.filter.assert_called_once_with(pk=11)
        update = customer.addresses.filter.return_value.update
        update.assert_called_once_with(is_shipping=True)
        log.assert_called_once()

        # Each stale state must fail closed, without falling back to remote sync.
        for record, field, value in (
            (postal, "isDefaultShipping", False), (shop, "defaultShippingAddressId", "c" * 32),
            (postal["contacts"][0], "isDefault", False), (confirmation, "previous", {"is_shipping": [99]}),
        ):
            with self.subTest(field=field), patch.dict(record, {field: value}):
                self.assertEqual(customer_set_address_default_api(self.request(body)).status_code, 400)
        self.assertEqual(update.call_count, 1)
        self.assertEqual(log.call_count, 1)
        self.assertTrue(all(c[0] == "request_customer" for c in mt.method_calls))
        self.assertTrue(all(c[0] == "get_by_customer_number" for c in shopware.return_value.method_calls))

    @patch("customer.views._confirmed_contact_change")
    def test_set_address_default_dispatches_shared_default_sync(self, service_class):
        from customer.views import customer_set_address_default_api

        service_class.return_value = {"role": "shipping"}
        result = customer_set_address_default_api(self.request({
            "erp_nr": "10001", "django_address_id": 42, "role": "shipping",
        }))

        self.assertEqual(result.status_code, 200)
        self.assertEqual(service_class.call_args.kwargs["role"], "shipping")
        self.assertEqual(service_class.call_args.args[1]["django_address_id"], 42)

    @patch("customer.views._confirmed_contact_change")
    def test_set_address_default_exposes_microtech_record_lock(self, service_class):
        from customer.views import customer_set_address_default_api

        lock_message = "Der Datensatz ist durch einen anderen Benutzer gesperrt."
        service_class.side_effect = GraphQLMicrotechError(lock_message)

        result = customer_set_address_default_api(self.request({
            "erp_nr": "10001", "django_address_id": 42, "role": "shipping",
        }))

        self.assertEqual(result.status_code, 409)
        self.assertIn(lock_message, json.loads(result.content)["error"])

    @patch("customer.views.CustomerDeleteService")
    def test_delete_django_customer_uses_local_delete_service(self, service_class):
        from customer.views import customer_delete_django_api
        service_class.return_value.delete_django.return_value = {"deleted": "10001 (Test)"}
        result = customer_delete_django_api(self.request({"erp_nr": "10001"}))
        self.assertEqual(result.status_code, 200)
        service_class.return_value.delete_django.assert_called_once_with("10001")


class ShopwareMergeComparisonTest(SimpleTestCase):
    def setUp(self):
        self.client_patch = patch("shopware.services.CustomerService")
        self.client = self.client_patch.start().return_value
        self.addCleanup(self.client_patch.stop)
        self.service = ShopwareCustomerMergeService()
        self.source, self.target = "a" * 32, "b" * 32
        self.customers = [
            {"id": self.source, "customerNumber": "10001", "email": "source@example.invalid", "password": "NEVER-FORWARD"},
            {"id": self.target, "customerNumber": "10002", "email": "target@example.invalid"},
        ]
        self.addresses = [
            {"id": f"{index + 1:032x}", "customerId": self.source, "additionalAddressLine2": "Hinterhaus", "hash": "NEVER-FORWARD"}
            for index in range(105)
        ] + [{"id": "d" * 32, "customerId": self.target}]
        self.plan = {
            "sourceId": self.source, "targetId": self.target, "credentialSourceId": self.source,
            "credentialsCopied": True, "addressesMoved": 105, "ordersMoved": 501,
            "previewToken": "signed-plan", "defaultBillingAddressId": "d" * 32,
            "defaultShippingAddressId": "d" * 32,
        }
        self.client._request_with_retry.side_effect = self.api_response

    def api_response(self, method, path, *, payload):
        self.assertEqual(method, "request_post")
        if path == "/search/customer":
            return {"data": self.customers}
        if path == "/search/customer-address":
            start = (payload["page"] - 1) * payload["limit"]
            return {"data": self.addresses[start:start + payload["limit"]], "total": len(self.addresses)}
        self.assertEqual(path, "/_action/gc-customer-merge/preview")
        return self.plan

    def preview(self):
        return self.service.preview(include_comparison=True, keep_sw_id=self.target, delete_sw_id=self.source)

    def test_fresh_comparison_includes_every_address_and_no_hashes(self):
        result = self.preview()
        self.assertEqual(len(result["comparison"]["source"]["addresses"]), 105)
        self.assertEqual(len(result["comparison"]["target"]["addresses"]), 1)
        self.assertEqual(result["comparison"]["source"]["addresses"][-1]["additionalAddressLine2"], "Hinterhaus")
        self.assertNotIn("NEVER-FORWARD", json.dumps(result))
        calls = self.client._request_with_retry.call_args_list
        self.assertEqual([call.args[1] for call in calls], [
            "/search/customer", "/search/customer-address", "/search/customer-address",
            "/_action/gc-customer-merge/preview",
            "/search/customer", "/search/customer-address", "/search/customer-address",
        ])
        requested_fields = json.dumps([call.kwargs["payload"].get("includes") for call in calls])
        for field in ('"password"', '"legacyPassword"', '"hash"', '"customFields"'):
            self.assertNotIn(field, requested_fields)
        self.client.request_patch.assert_not_called()
        self.client.request_delete.assert_not_called()

    def test_changing_customer_during_preview_is_rejected(self):
        def response(method, path, *, payload):
            if path == "/_action/gc-customer-merge/preview":
                self.customers[0]["email"] = "changed@example.invalid"
            return self.api_response(method, path, payload=payload)
        self.client._request_with_retry.side_effect = response
        with self.assertRaises(ShopwareMergeError) as raised:
            self.preview()
        self.assertEqual(raised.exception.code, "GC_MERGE_PREVIEW_STALE")
        self.assertFalse(raised.exception.uncertain)

    def test_plugin_count_mismatch_rejects_incomplete_address_preview(self):
        self.plan["addressesMoved"] = 106
        with self.assertRaises(ShopwareMergeError) as raised:
            self.preview()
        self.assertEqual(raised.exception.code, "GC_MERGE_PREVIEW_STALE")

    def test_missing_customer_never_falls_back_to_search_cache(self):
        self.customers.pop()
        with self.assertRaises(ShopwareMergeError) as raised:
            self.preview()
        self.assertEqual(raised.exception.code, "GC_MERGE_COMPARISON_UNAVAILABLE")
        self.assertEqual(self.client._request_with_retry.call_count, 1)

    def test_repeating_address_page_is_rejected(self):
        self.addresses[100] = self.addresses[0]
        with self.assertRaises(ShopwareMergeError):
            self.preview()

    def test_upstream_errors_cannot_leak_secrets(self):
        self.client._request_with_retry.side_effect = RuntimeError("NEVER-FORWARD")
        with self.assertRaises(ShopwareMergeError) as raised:
            self.preview()
        self.assertNotIn("NEVER-FORWARD", str(raised.exception))


@skipUnless(shutil.which("node"), "Node is needed for the isolated browser-state checks")
class ShopwareMergeBrowserStateTest(SimpleTestCase):
    """Exercise the actual template JS with fake DOM/network and no database."""

    def test_template_has_one_confirmation_button_inside_native_dialog(self):
        from django.template.loader import get_template

        get_template("admin/customer_merge.html")  # Compile with Django, without rendering or DB access.
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        markup = template.split("<script>", 1)[0]
        modal = markup.split('<dialog id="sw-merge-modal"', 1)[1].split("</dialog>", 1)[0]
        self.assertEqual(markup.count('id="sw-merge-btn"'), 1)
        self.assertIn('id="sw-merge-btn"', modal)
        self.assertIn('aria-labelledby="sw-merge-modal-title"', modal)
        self.assertIn('id="sw-merge-preview"', modal)
        self.assertIn('id="sw-merge-result"', modal)
        self.assertLess(markup.index('id="sw-merge-section"'), markup.index('id="results-rows"'))

    def test_customer_merge_does_not_offer_microtech_customer_deletion(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        self.assertNotIn("microtech-Kunde markieren", template)
        self.assertNotIn("deleteMicrotechCustomer", template)
        self.assertNotIn("delete-microtech-customer", template)

    def test_customer_merge_prefills_and_searches_adrnr_from_order_link(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()

        self.assertIn("function startSearchFromOrderCustomer()", template)
        self.assertIn("new URLSearchParams(window.location.search).get('customer_number')", template)
        self.assertIn("document.getElementById('search-customer-number').value = customerNumber;", template)
        self.assertIn("startSearchFromOrderCustomer();", template)

    def test_customer_merge_search_button_bypasses_global_admin_loader(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        search_button = template.split('id="search-btn"', 1)[1].split(">", 1)[0]

        self.assertIn('data-admin-loader="off"', search_button)
        self.assertIn("customerMergeSearchForm.addEventListener('submit', startCustomerMergeSearch);", template)
        self.assertIn("customerMergeSearchButton.addEventListener('click', event =>", template)

    def test_customer_merge_search_supports_shopware_customer_ids(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()

        self.assertIn('id="search-shopware-customer-id"', template)
        self.assertIn("shopware_customer_id: document.getElementById('search-shopware-customer-id').value.trim()", template)
        self.assertNotIn('id="search-shopware-address-id"', template)

    def test_microtech_mapping_reads_the_microtech_field(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/_customer_merge_draft.js").read_text()
        self.assertIn("card.querySelectorAll('.microtech-number-field input')", template)

    def test_row_refetch_reloads_microtech_instead_of_leaving_its_loader_pending(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        function = "async function refetchRow(" + template.split(
            "async function refetchRow(", 1
        )[1].split("async function deleteDjangoCustomer", 1)[0]
        harness = f"""
const assert = require('node:assert/strict');
let searchData = {{'10001': {{shopware: {{id: 'sw-id'}}, microtech: {{erp_nr: '10001'}}}}}};
let searchErps = ['10001'];
const LOCAL_SYSTEM_KEYS = ['shopware', 'django'];
let initialized = null;
let loaded = null;
function initializeRowStates(numbers, options) {{ initialized = {{numbers, options}}; }}
function setCellState() {{}}
function renderRows() {{}}
async function loadCells(numbers, systems) {{ loaded = {{numbers, systems}}; }}
{function}
(async () => {{
  await refetchRow('10001', '10001');
  assert.equal(initialized.options.microtechState, 'loading');
  assert.deepEqual(loaded.numbers, ['10001']);
  assert.deepEqual(loaded.systems, ['django', 'microtech']);
  await refetchRow('10001', '10001', {{reloadShopware: true}});
  assert.deepEqual(loaded.systems, ['shopware', 'django', 'microtech']);
  assert.equal(searchData['10001'].shopware, undefined);
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", harness],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_js(self, assertions, *, saved=None):
        from django.template.loader import get_template

        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        self.assertIn('{% include "admin/_customer_merge_comparison.js" %}', template)
        comparison = get_template("admin/_customer_merge_comparison.js").render({})
        identifiers = get_template("admin/_customer_merge_identifiers.js").render({})
        assignment = get_template("admin/_customer_merge_assignment.js").render({})
        assignment += get_template("admin/_customer_merge_draft.js").render({})
        renderer = "function renderRows(" + template.split("function renderRows(", 1)[1].split("function renderToggle(", 1)[0]
        address_controls = "function renderRowCells(" + template.split("function renderRowCells(", 1)[1].split("/* ── Merge section", 1)[0]
        script = identifiers + assignment + comparison + renderer + address_controls + "const swMergeStorageKey =" + template.split("const swMergeStorageKey =", 1)[1].split("</script>", 1)[0]
        harness = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const elements = new Map();
const stored = new Map();
const savedOperation = SAVED_OPERATION;
if (savedOperation) stored.set('gc-sw6-merge-operation-v1', JSON.stringify(savedOperation));
let networkCalls = [];
let confirmCount = 0;
let refreshCount = 0;
let scheduledTimers = [];
const SYSTEMS = [
  {key: 'shopware', label: 'SW6', icon: 'shopping_bag'},
  {key: 'django', label: 'GC-Bridge', icon: 'database'},
  {key: 'microtech', label: 'Microtech', icon: 'precision_manufacturing'},
];
let searchData = {};
const element = id => {
  if (!elements.has(id)) elements.set(id, {
    value: '', innerHTML: '', disabled: false, open: false, hidden: false, listeners: {},
    attributes: {}, querySelectorAll() { return []; },
    setAttribute(key,value) { this.attributes[key]=value; }, removeAttribute(key) { delete this.attributes[key]; },
    addEventListener(name, handler) { this.listeners[name] = handler; },
    showModal() { this.open = true; },
    close() { this.open = false; this.listeners.close?.(); },
    classList: {removed: [], remove(name) { this.removed.push(name); }, add() {}},
  });
  return elements.get(id);
};
element('sw-merge-keep').value = 'b'.repeat(32);
element('sw-merge-delete').value = 'a'.repeat(32);
const sandbox = {
  assert, console, Uint8Array, AbortController, URLSearchParams,
  crypto: require('node:crypto').webcrypto,
  SYSTEMS, searchData,
  ADDRESS_GROUP_PAGE_SIZE: 50, visibleAddressGroupCounts: new Map(), selectedAddressIds: new Map(),
  getCellState: () => 'found', isRowLoading: () => false,
  columnStatusLabel: () => 'geladen',
  CSRF: 'test-only',
  sessionStorage: {getItem: key => stored.get(key) || null, setItem: (key, val) => stored.set(key, val), removeItem: key => stored.delete(key)},
  document: {getElementById: element},
  spinner: () => 'loading', esc: value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;'),
  comparisonFixture: (source = 'a'.repeat(32), target = 'b'.repeat(32)) => ({
    source: {id: source, customerNumber: '10001', email: 'quelle@example.invalid',
      addresses: Array.from({length: 5}, (_, index) => ({id: String(index + 1).repeat(32), customerId: source, street: 'Quellstraße ' + (index + 1)}))},
    target: {id: target, customerNumber: '10002', email: 'ziel@example.invalid',
      defaultBillingAddressId: 'd'.repeat(32), defaultShippingAddressId: 'd'.repeat(32),
      addresses: [{id: 'd'.repeat(32), customerId: target, street: 'Zielstraße 1'}]},
  }),
  collectShopwareCustomers: () => [], shopwareCustomerById: () => null,
  confirm: () => { confirmCount++; return true; },
  alert: message => { throw new Error(message); },
  setTimeout: callback => { scheduledTimers.push(callback); return scheduledTimers.length; }, clearTimeout: () => {},
  doSearch: () => { refreshCount++; },
  fetch: async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : null;
    networkCalls.push({url, body});
    if (body?.action === 'execute') {
      assert.equal(JSON.parse(stored.get('gc-sw6-merge-operation-v1')).operation_id, body.operation_id,
        'Idempotency key must be durable before the first HTTP write');
    }
    return sandbox.nextResponse(url, options);
  },
  nextResponse: async () => { throw new Error('simulated timeout'); },
  setNextResponse: handler => { sandbox.nextResponse = handler; },
  refetchRow: async () => { refreshCount++; },
  networkCalls, stored, elements,
  getConfirmCount: () => confirmCount,
  getRefreshCount: () => refreshCount,
  runScheduledTimers: () => { const callbacks = scheduledTimers.splice(0); callbacks.forEach(callback => callback()); },
};
const script = SCRIPT;
const assertions = ASSERTIONS;
vm.runInNewContext(script + '\n(async () => {' + assertions + '\n})().catch(error => { console.error(error); process.exitCode = 1; });', {...sandbox, process});
'''.replace("SCRIPT;", json.dumps(script) + ";").replace("ASSERTIONS;", json.dumps(assertions) + ";").replace("SAVED_OPERATION;", json.dumps(saved) + ";")
        result = subprocess.run([shutil.which("node"), "-"], input=harness, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_separate_rows_for_two_contacts_on_the_same_standard_postal(self):
        self.run_js(r'''
const nr = '31560', id = 'a'.repeat(32);
const roles = {is_shipping:true, is_invoice:true};
const contacts = [{asp_nr:0,first_name:'Ada'}, {asp_nr:1,first_name:'Eva',is_default:true}];
const addresses = contacts.map((c,i) => ({...(i ? roles : {}),id:String(i+1).repeat(32),firstName:c.first_name}));
const locals = addresses.map((a,i) => ({...(i ? roles : {}),id:i+1,api_id:a.id,first_name:a.firstName,erp_ans_nr:0,erp_asp_nr:i}));
searchData[nr] = {
  shopware:{id,addresses}, django:{api_id:id,addresses:locals},
  microtech:{erp_nr:nr,addresses:[{ans_nr:0,...roles,contacts}]},
};
const groups = addressComparisonGroups(nr);
assert.equal(groups.length,2);
assert.equal(groups[0].detail,'AnsNr 0 · AnspNr 0');
assert.equal(groups[1].detail,'AnsNr 0 · AnspNr 1');
assert.ok(groups[1].agreement);
for (const g of groups) {
  const i = g.django[0].microtechContactNumber;
  for (const key of ['django','shopware','microtech']) {
    assert.equal(g[key].length,1);
    assert.equal(g[key][0].isShipping,Boolean(i));
    assert.equal(g[key][0].isBilling,Boolean(i));
  }
  assert.equal(g.shopware[0].id,addresses[i].id);
  assert.equal(g.microtech[0].contacts[0].microtechContactNumber,i);
  assert.ok(g.microtech[0].deleteProtected);
  const html = renderContactGroups(nr,[g]);
  assert.ok(html.includes(contacts[i].first_name));
  assert.ok(!html.includes(contacts[1-i].first_name));
  assert.doesNotMatch(html,/contact-warning|doppelte Zuordnung|Mehrere Bridge-Adressen/);
}
stageContact({dataset:{erpNr:nr,ansNr:'0',aspNr:'0'}});
const steps = buildDraftPlan(nr).steps;
assert.equal(steps.length,1);
assert.equal(steps[0].body.address_id,1);
assert.equal(steps[0].body.asp_nr,0);
clearCustomerDraft(nr);
setDraftLink(nr,locals[0],{...linkValues(locals[0]),api_id:'b'.repeat(32)});
assert.equal(buildDraftPlan(nr).steps[0].body.changes.length,1);
setDraftLink(nr,locals[0],{...linkValues(locals[0]),asp_nr:1});
assert.throws(()=>buildDraftPlan(nr),/AnsNr 0 · AnspNr 1/);
assert.match(renderComparisonRow(nr),/AnsNr 0 und AnspNr 1 werden mehrfach verwendet/);
assert.equal(networkCalls.length,0);
''')

    def test_card_warnings_identify_duplicate_and_missing_numbers(self):
        self.run_js(r'''
const nr='10001';
const locals=[1,2].map(id=>({id,erp_ans_nr:2,erp_asp_nr:2}));
searchData[nr]={django:{addresses:locals},microtech:{addresses:[{ans_nr:2,contacts:[{asp_nr:2}]}]}};
const groups=()=>addressComparisonGroups(nr);
const pair=groups()[0];
for(const a of [...pair.django,...pair.microtech])
  assert.equal(a.contactWarning,'AnsNr 2 und AnspNr 2 werden mehrfach verwendet.');
for(const a of locals) a.erp_asp_nr=null;
assert.match(renderComparisonRow(nr),/AnsNr 2 wird mehrfach ohne AnspNr verwendet/);
locals[0].erp_asp_nr=0;
locals[0].is_shipping=true;
assert.match(renderComparisonRow(nr),/AnspNr 0 fehlt bei AnsNr 2 in Büro\+/);
locals[0].erp_ans_nr=9;
assert.match(renderComparisonRow(nr),/AnsNr 9 fehlt in Büro\+/);
assert.equal(networkCalls.length,0);
''')

    def test_unknown_contact_stays_separate_from_known_contacts_and_missing_number(self):
        self.run_js(r'''
const nr = '10001';
searchData[nr] = {
  django:{addresses:[{id:1,erp_ans_nr:0,erp_asp_nr:7},{id:2,erp_ans_nr:0,erp_asp_nr:null}]},
  microtech:{addresses:[{ans_nr:0,contacts:[{asp_nr:0}]}]},
};
const groups = addressComparisonGroups(nr);
assert.equal(groups.length,3);
assert.equal(groups[0].django.length,0);
assert.equal(groups[0].detail,'AnsNr 0 · AnspNr 0');
assert.equal(groups[2].django[0].id,2);
assert.equal(groups[2].detail,'AnsNr 0 · AnspNr —');
assert.equal(groups[1].django[0].id,1);
assert.equal(groups[1].microtech.length,0);
assert.match(groups[1].detail,/AnspNr 7 · nicht in Microtech gefunden/);
assert.doesNotMatch(renderContactGroups(nr,[groups[2]]),/data-transfer="from-microtech"/);
assert.equal(availableAddressIds(nr,'microtech').length,0);
''')

    def test_save_one_bridge_card_preserves_all_other_edits_and_never_deletes(self):
        self.run_js(r'''
const nr='31560', sw='a'.repeat(32);
const first={id:7,api_id:'',erp_ans_nr:0,erp_asp_nr:0};
const second={id:8,api_id:'',erp_ans_nr:0,erp_asp_nr:1};
const row=searchData[nr]={django:{id:5,addresses:[first,second,{id:9}]},shopware:{id:'b'.repeat(32)}};
const initial=renderComparisonRow(nr);
assert.equal((initial.match(/>speichern</g)||[]).length,3);
assert.equal((initial.match(/>Konto speichern</g)||[]).length,1);
assert.equal((initial.match(/>Alles speichern</g)||[]).length,2);
assert.match(bridgeSaveButton(nr,7),/disabled/);
setDraftLink(nr,first,{api_id:sw,ans_nr:0,asp_nr:2});
setDraftLink(nr,second,{api_id:'invalid',ans_nr:0,asp_nr:3});
const d=customerDraft(nr);
d.account['django.api_id']={system:'django',field:'api_id',value:row.shopware.id};
d.account['shopware.customerNumber']={system:'shopware',field:'customerNumber',value:'60000'};
addressSelection(nr,'django').add('9');
assert.doesNotMatch(bridgeSaveButton(nr,7),/disabled/);
setNextResponse(async (url,options)=>({ok:true,json:async()=>({saved:JSON.parse(options.body).changes})}));
await saveBridgeCard(nr,'7');
assert.equal(networkCalls.length,1);
const body=networkCalls[0].body;
assert.equal(body.action,'save_address_link_batch');
assert.equal(body.changes.length,1);
assert.equal(body.changes[0].address_id,7);
assert.equal(body.changes[0].previous.asp_nr,0);
assert.equal((body.deletions||[]).length,0);
assert.equal(first.api_id,sw);
assert.equal(first.erp_asp_nr,2);
assert.equal(second.erp_asp_nr,1);
assert.equal(d.links[7],undefined);
assert.equal(d.links[8].asp_nr,3);
assert.ok(addressSelection(nr,'django').has('9'));
assert.ok(d.account['django.api_id']);
assert.match(bridgeSaveButton(nr,7),/disabled/);
setNextResponse(async ()=>({ok:true,json:async()=>({new_api_id:row.shopware.id})}));
await saveBridgeCard(nr,'account');
assert.equal(networkCalls.length,2);
assert.equal(networkCalls[1].body.action,'update_shopware_id');
assert.equal(row.django.api_id,row.shopware.id);
assert.ok(d.account['shopware.customerNumber']);
assert.ok(d.links[8]);
assert.equal(getRefreshCount(),0);
assert.ok(hasMergeEdits(nr));
''')

    def test_save_progress_tracks_independent_cards_and_clears_after_error(self):
        self.run_js(r'''
const nr='10001', other='10002';
searchData[nr]={microtech:{erp_nr:nr,addresses:[{ans_nr:4,contacts:[{asp_nr:0,is_default:false}]}]}};
searchData[other]={django:{id:5,addresses:[]}};
stageContact({dataset:{erpNr:nr,ansNr:'4',aspNr:'0'}});
customerDraft(other).account.name={system:'django',field:'name',value:'Firma'};
const pending=[];
setNextResponse(()=>new Promise(resolve=>pending.push(resolve)));
const row=document.getElementById('row-'+nr), button=document.getElementById('contact-button');
row.querySelectorAll=selector=>{
  assert.equal(selector,'[data-save-contact="4-0"]');
  return [button];
};
const progress=()=>document.getElementById('merge-save-progress').innerHTML;
const contact=saveMicrotechCard({erpNr:nr,addressId:'4',contactId:'0'});
const account=saveBridgeCard(other,'account');
assert.equal(button.attributes['aria-busy'],'true');
assert.equal(row.inert,true);
assert.match(progress(),/10001 · Microtech/);
assert.match(progress(),/10002 · Bridge/);
pending[1]({ok:true,json:async()=>({new_name:'Firma'})});
await account;
assert.doesNotMatch(progress(),/10002/);
assert.match(progress(),/10001/);
pending[0]({ok:false,json:async()=>({error:'Microtech antwortet nicht'})});
await assert.rejects(contact,/antwortet nicht/);
assert.equal(progress(),'');
assert.equal(row.inert,false);
assert.equal(row.attributes['aria-busy'],undefined);
assert.ok(hasMergeEdits(nr));
''')

    def test_bulk_spinner_stays_visible_through_steps_and_reload(self):
        self.run_js(r'''
const nr='10001', local={id:1,erp_ans_nr:0,erp_asp_nr:0};
searchData[nr]={django:{id:5,addresses:[local]}};
setDraftLink(nr,local,{...linkValues(local),asp_nr:1});
customerDraft(nr).account.name={system:'django',field:'name',value:'Firma'};
confirmCustomerDraft=async ()=>'save';
const progress=()=>document.getElementById('merge-save-progress').innerHTML;
const messages=[];
setNextResponse(async()=>{messages.push(progress());return {ok:true,json:async()=>({})};});
let release;
const reloadStarted=new Promise(start=>{
  refetchRow=()=>new Promise(done=>{release=done;start();});
});
const save=saveCustomerDraft(nr);
await reloadStarted;
assert.match(messages[0],/Schritt 1 von 2/);
assert.match(messages[1],/Schritt 2 von 2/);
assert.match(progress(),/Daten werden neu geladen/);
assert.ok(savingCustomers.has(nr));
release();
await save;
assert.equal(progress(),'');
assert.ok(!savingCustomers.has(nr));
''')

    def test_numeric_postal_and_contact_order_ignores_role_and_default(self):
        self.run_js(r'''
const nr='10001';
searchData[nr]={
  shopware:{addresses:[{id:'sw',is_shipping:true}]},
  django:{addresses:[{id:7,erp_ans_nr:10,erp_asp_nr:1,is_shipping:true},{id:8}]},
  microtech:{addresses:[
    {ans_nr:10,is_shipping:true,contacts:[{asp_nr:1,is_default:true}]},
    {ans_nr:2,contacts:[{asp_nr:10,is_default:true},{asp_nr:2},{asp_nr:0}]},
    {ans_nr:0,contacts:[]},
  ]},
};
const details=()=>addressComparisonGroups(nr,{[nr]:projectedCustomer(nr)}).map(g=>g.detail);
const expected=['AnsNr 0 · AnspNr —','AnsNr 2 · AnspNr 0','AnsNr 2 · AnspNr 2',
  'AnsNr 2 · AnspNr 10','AnsNr 10 · AnspNr 1','noch nicht zugeordnet','noch nicht zugeordnet'];
assert.deepEqual(details(),expected);
stageContact({dataset:{erpNr:nr,ansNr:'2',aspNr:'0'}});
assert.deepEqual(details(),expected);
''')

    def test_contact_switch_requires_confirmation_before_any_card_or_bulk_write(self):
        self.run_js(r'''
const nr='10001', card={erpNr:nr,addressId:'0',contactId:'0'};
const local={id:7,erp_ans_nr:0,erp_asp_nr:1,first_name:'Eva'};
const postal={ans_nr:0,street:'Weg 1',contacts:[
  {asp_nr:1,first_name:'Eva',is_default:true},{asp_nr:0,first_name:'Ada',is_default:false}]};
searchData[nr]={django:{id:5,addresses:[local]},microtech:{erp_nr:nr,addresses:[postal]}};
stageContact({dataset:{erpNr:nr,ansNr:'0',aspNr:'0'}});
const prompts=[];
confirm=message=>{prompts.push(message);return false;};
confirmCustomerDraft=async ()=>'save';
await saveMicrotechCard(card);
await saveCustomerDraft(nr);
assert.equal(prompts.length,2);
assert.equal(prompts[0],prompts[1]);
assert.match(prompts[0],/AnsNr 0 · Weg 1\nEva \(AnspNr 1\) → Ada \(AnspNr 0\)/);
assert.equal(networkCalls.length,0);
assert.equal(local.erp_asp_nr,1);
assert.equal(customerDraft(nr).contacts[0].asp_nr,0);
assert.equal(customerDraft(nr).links[7].asp_nr,0);
assert.ok(!savingCustomers.has(nr));
confirm=()=>true;
setNextResponse(async()=>({ok:true,json:async()=>({ans_nr:0,asp_nr:0,bridge_contact:{first_name:'Ada'}})}));
await saveMicrotechCard(card);
assert.equal(networkCalls.length,1);
assert.ok(!hasMergeEdits(nr));
assert.ok(postal.contacts[1].is_default);
''')

    def test_direct_contact_save_keeps_other_drafts_and_rebases_sw_edit(self):
        self.run_js(r'''
const nr='10001', card={erpNr:nr,addressId:'0',contactId:'0'};
const local={id:7,erp_ans_nr:0,erp_asp_nr:1,api_id:'a'.repeat(32),first_name:'Eva',is_shipping:true};
const postal={ans_nr:0,is_shipping:true,contacts:[
  {asp_nr:1,first_name:'Eva',is_default:true},{asp_nr:0,first_name:'Ada',is_default:false}]};
searchData[nr]={django:{id:5,addresses:[local,{id:8}]},microtech:{erp_nr:nr,addresses:[
  postal,{ans_nr:2,contacts:[{asp_nr:5,is_default:false}]}]}};
assert.match(renderComparisonRow(nr),/data-save-contact="0-0"[^>]*disabled>speichern</);
setDraftLink(nr,local,{...linkValues(local),api_id:'b'.repeat(32)});
stageContact({dataset:{erpNr:nr,ansNr:'0',aspNr:'0'}});
stageContact({dataset:{erpNr:nr,ansNr:'2',aspNr:'5'}});
const draft=customerDraft(nr);
draft.account.name={system:'django',field:'name',value:'Firma'};
draft.roles.billing=7;
addressSelection(nr,'django').add('8');
const html=renderComparisonRow(nr);
assert.match(html,/data-save-contact="0-0"[^>]*>speichern</);
assert.doesNotMatch(html,/data-save-contact="0-0"[^>]*disabled/);
assert.match(html,/data-save-contact="0-1"[^>]*disabled/);
await saveMicrotechCard({...card,contactId:'1'});
assert.equal(networkCalls.length,0);
setNextResponse(async()=>({ok:true,json:async()=>({ans_nr:0,asp_nr:0,bridge_contact:{first_name:'Ada'}})}));
await Promise.all([saveMicrotechCard(card),saveMicrotechCard(card)]);
assert.equal(networkCalls.length,1);
const body=networkCalls[0].body;
assert.equal(body.action,'update_microtech_address_mapping');
assert.equal(body.address_id,7);
assert.equal(body.asp_nr,0);
assert.equal(body.confirmation.previous.asp_nr,1);
assert.equal(body.confirmation.set_standard_contact,true);
assert.deepEqual([...body.confirmation.defaults],[1]);
assert.equal(local.first_name,'Ada');
assert.equal(local.erp_asp_nr,0);
assert.equal(local.api_id,'a'.repeat(32));
assert.equal(draft.links[7].previous.asp_nr,0);
assert.equal(draft.links[7].api_id,'b'.repeat(32));
assert.equal(draft.contacts[0],undefined);
assert.equal(draft.contacts[2].asp_nr,5);
assert.equal(draft.roles.billing,7);
assert.ok(draft.account.name);
assert.ok(addressSelection(nr,'django').has('8'));
assert.deepEqual(postal.contacts.map(p=>p.is_default),[false,true]);
assert.match(renderComparisonRow(nr),/data-save-contact="0-0"[^>]*disabled/);
assert.equal(getRefreshCount(),0);
''')

    def test_microtech_card_optional_clear_rejects_deletion_and_retains_failed_draft(self):
        self.run_js(r'''
const nr='10001', card={erpNr:nr,addressId:'2',contactId:'0'};
const person={asp_nr:0,is_default:true};
searchData[nr]={microtech:{erp_nr:nr,addresses:[{ans_nr:2,contacts:[person]}]}};
stageContact({dataset:{erpNr:nr,ansNr:'2',aspNr:'0'}});
addressSelection(nr,'microtech').add('2');
await assert.rejects(saveMicrotechCard(card),/Löschen/);
assert.equal(networkCalls.length,0);
addressSelection(nr,'microtech').clear();
setNextResponse(async()=>({ok:false,json:async()=>({error:'Standard hat sich geändert'})}));
await assert.rejects(saveMicrotechCard(card),/Standard hat sich geändert/);
assert.ok(customerDraft(nr).contacts[2].clear);
assert.ok(person.is_default);
assert.ok(!savingCustomers.has(nr));
setNextResponse(async()=>({ok:true,json:async()=>({asp_nr:null})}));
await saveMicrotechCard(card);
assert.equal(networkCalls[1].body.action,'set_microtech_standard_contact');
assert.equal(networkCalls[1].body.confirmation.clear,true);
assert.equal(person.is_default,false);
assert.ok(!hasMergeEdits(nr));
''')

    def test_rejected_card_save_keeps_changes_and_prevents_cross_card_side_effects(self):
        self.run_js(r'''
const nr='31560', first={id:1,api_id:'',erp_ans_nr:0,erp_asp_nr:0};
searchData[nr]={django:{id:5,addresses:[first,{id:2,erp_ans_nr:0,erp_asp_nr:1}]}};
setDraftLink(nr,first,{api_id:'',ans_nr:0,asp_nr:1});
await assert.rejects(saveBridgeCard(nr,'1'),/bereits der Bridge-Adresse/);
setDraftLink(nr,first,{api_id:'',ans_nr:0,asp_nr:2});
addressSelection(nr,'django').add('1');
await assert.rejects(saveBridgeCard(nr,'1'),/Löschen/);
addressSelection(nr,'django').clear();
const d=customerDraft(nr);
d.contacts[0]={linkedId:1};
await assert.rejects(saveBridgeCard(nr,'1'),/Alles speichern/);
delete d.contacts[0];
assert.equal(networkCalls.length,0);
setNextResponse(async()=>({ok:false,json:async()=>({error:'Zuordnung geändert'})}));
await assert.rejects(saveBridgeCard(nr,'1'),/Zuordnung geändert/);
assert.equal(networkCalls.length,1);
assert.equal(first.erp_asp_nr,0);
assert.equal(d.links[1].asp_nr,2);
assert.ok(!savingCustomers.has(nr));
''')

    def test_shopware_ids_are_selectable_read_only_inputs(self):
        self.run_js(r'''
const id = 'a'.repeat(32);
const html = shopwareAddressTools({id});
for (const field of [html,shopwareCustomerMapping('31560',{id})]) {
  assert.match(field,/<input type="text"[^>]+readonly/);
  assert.ok(field.includes('value="'+id+'"'));
  assert.ok(field.includes('this.select()'));
  assert.doesNotMatch(field,/disabled|data-id-key=/);
}
stageMergeField({readOnly:true},'31560');
assert.equal(mergeDrafts.size,0);
assert.ok(html.includes(id));
assert.doesNotMatch(html, /draggable|ondrag|ID zuordnen|ID kopieren|<button/);
assert.equal(networkCalls.length,0);
''')

    def test_address_copy_requires_confirmation_for_each_direction(self):
        self.run_js(r'''
const nr = '10001', customer = 'a'.repeat(32), address = 'b'.repeat(32);
searchData[nr] = {shopware:{id:customer}};
setNextResponse(async () => ({ok:true, json:async () => ({})}));
const card = {dataset:{erpNr:nr, street:'Gartenweg 1', contactId:'0'}, querySelector:() => ({textContent:'Ada Muster'})};
const button = {dataset:{}, isConnected:true, disabled:false, innerHTML:'arrow', closest:() => card};
let review, accepted;
reviewAssignment = async options => { review = options; return accepted; };
for (const [action, source, target, id, endpoint] of [
  ['from-shopware', 'Shopware', 'GC-Bridge', address, 'adopt-shopware-address'],
  ['to-shopware', 'GC-Bridge', 'Shopware', '11', 'adopt-django-address'],
  ['from-microtech', 'Microtech', 'GC-Bridge', '0', 'transfer-microtech-address'],
  ['to-microtech', 'GC-Bridge', 'Microtech', '11', 'transfer-microtech-address'],
]) {
  button.dataset.transfer = action;
  card.dataset.addressId = id;
  const copy = () => transferMergeAddress(button);
  const before = networkCalls.length;
  accepted = null;
  review = null;
  await copy();
  assert.equal(review.title, `Adresse wirklich von ${source} nach ${target} kopieren?`);
  assert.equal(review.confirmOnly, true);
  assert.match(review.note, /Ada Muster · Gartenweg 1/);
  assert.equal(review.note.includes('alle ihre Ansprechpartner'), action === 'to-microtech');
  assert.equal(networkCalls.length, before);
  assert.equal(getRefreshCount(), before);
  accepted = true;
  button.isConnected = false;
  await copy();
  assert.equal(networkCalls.length, before);
  button.isConnected = true;
  await copy();
  assert.equal(networkCalls.length,before);
  assert.equal(Object.values(customerDraft(nr).copies)[0].endpoint,endpoint);
  confirmCustomerDraft = async ()=>'save';
  await saveCustomerDraft(nr);
  assert.equal(networkCalls.length, before + 1);
  assert.equal(getRefreshCount(), before + 1);
  assert.equal(networkCalls[before].url, '/admin/customer-merge/api/' + endpoint + '/');
  assert.equal(button.disabled, false);
  assert.equal(button.innerHTML, 'arrow');
}
''')

    def test_microtech_copies_are_staged_per_contact(self):
        self.run_js(r'''
const nr = '31560';
searchData[nr] = {microtech:{erp_nr:nr,addresses:[{ans_nr:0,contacts:[{asp_nr:0},{asp_nr:1}]}]}};
const card = {dataset:{erpNr:nr,addressId:'0',contactId:'0'},querySelector:()=>null};
const button = {dataset:{transfer:'from-microtech'},isConnected:true,closest:()=>card};
reviewAssignment = async () => true;
await transferMergeAddress(button);
const groups = addressComparisonGroups(nr);
const staged = i => renderContactGroups(nr,[groups[i]]).includes('data-transfer="from-microtech" aria-pressed="true"');
assert.ok(staged(0));
assert.ok(!staged(1));
card.dataset.contactId = '1';
await transferMergeAddress(button);
assert.deepEqual(buildDraftPlan(nr).steps.map(step=>step.body.asp_nr), [0,1]);
await transferMergeAddress(button);
assert.deepEqual(buildDraftPlan(nr).steps.map(step=>step.body.asp_nr), [0]);
assert.equal(networkCalls.length,0);
''')

    def test_explicit_pair_selects_the_same_contact_by_number_or_checkbox(self):
        self.run_js(r'''
const nr = '10001';
const postal = {ans_nr:0, is_shipping:true, contacts:[
  {asp_nr:1,first_name:'Eva',is_default:true},{asp_nr:0,first_name:'Ada',is_default:false},
]};
const local = {id:11,erp_ans_nr:0,erp_asp_nr:1,first_name:'Eva',is_shipping:true};
searchData = {[nr]:{django:{addresses:[local]},microtech:{erp_nr:nr,addresses:[postal]}}};
const control = {dataset:{erpNr:nr,ansNr:'0',aspNr:'0'}};
stageContact(control);
assert.equal(networkCalls.length,0);
assert.equal(projectedCustomer(nr).django.addresses[0].erp_asp_nr,0);
assert.equal(projectedCustomer(nr).microtech.addresses[0].contacts[1].is_default,true);
const steps = buildDraftPlan(nr).steps;
assert.equal(steps[0].body.action,'save_address_link_batch');
assert.equal(steps[0].body.changes[0].asp_nr,0);
const body = steps[1].body;
assert.equal(body.action,'update_microtech_address_mapping');
assert.equal(body.address_id,11);
assert.equal(body.ans_nr,0);
assert.equal(body.asp_nr,0);
assert.equal(body.confirmation.set_standard_contact,true);
assert.deepEqual([...body.confirmation.defaults],[1]);
assert.equal(local.erp_asp_nr,1);
assert.equal(postal.contacts[1].is_default,false);
''')

    def test_distinct_secondary_contact_can_be_kept_or_removed_separately(self):
        self.run_js(r'''
const nr = '31560', sw = 'a'.repeat(32), defaults = {is_shipping:true,is_invoice:true};
const extra = {id:11,erp_ans_nr:0,erp_asp_nr:0};
const main = {id:12,erp_ans_nr:0,erp_asp_nr:1,...defaults};
searchData[nr] = {
  django:{id:5,addresses:[extra,main]},
  shopware:{id:'b'.repeat(32),addresses:[{id:sw,...defaults}]},
  microtech:{erp_nr:nr,addresses:[{ans_nr:0,...defaults,contacts:[
    {asp_nr:0,is_default:false},{asp_nr:1,is_default:true},
  ]}]},
};
for (const clear of [false,true]) {
  clearCustomerDraft(nr);
  setDraftLink(nr,main,{...linkValues(main),api_id:sw});
  assert.deepEqual(buildDraftPlan(nr).steps[0].body.deletions,[]);
  if (clear) setDraftLink(nr,extra,{api_id:'',ans_nr:null,asp_nr:null});
  assert.deepEqual(availableAddressIds(nr,'django'),['11']);
  assert.equal(availableAddressIds(nr,'microtech').length,0);
  assert.equal(availableAddressIds(nr,'shopware').length,0);
  toggleAddr({checked:true,value:'11'},nr,'django');
  const steps = buildDraftPlan(nr).steps;
  assert.equal(steps.length,2);
  assert.equal(steps[0].endpoint,'update-ids');
  const {action,changes,deletions} = steps[0].body;
  assert.equal(action,'save_address_link_batch');
  assert.deepEqual(changes,[{address_id:12,previous:linkValues(main),api_id:sw,ans_nr:0,asp_nr:1}]);
  assert.deepEqual(deletions,[]);
  assert.deepEqual(steps[1],{endpoint:'delete-addresses',body:{erp_nr:nr,address_ids:[11]}});
  toggleAddr({checked:false,value:'11'},nr,'django');
  if (clear) assert.throws(()=>buildDraftPlan(nr),/beide Microtech-Nummern/);
}
assert.equal(networkCalls.length,0);
''')

    def test_only_colliding_bridge_deletions_are_included_in_the_link_batch(self):
        self.run_js(r'''
const nr = '10001', sw = 'a'.repeat(32);
const target = {id:11,erp_ans_nr:0,erp_asp_nr:1};
const source = {id:12,api_id:sw.toUpperCase(),erp_ans_nr:2,erp_asp_nr:0};
searchData[nr] = {django:{id:5,addresses:[target,source,{id:13,erp_ans_nr:3,erp_asp_nr:0}]}};
setDraftLink(nr,target,{...linkValues(target),api_id:sw});
toggleAddr({checked:true,value:'13'},nr,'django');
assert.throws(()=>buildDraftPlan(nr),/bereits vergeben/);
toggleAddr({checked:true,value:'12'},nr,'django');
const steps = buildDraftPlan(nr).steps;
assert.equal(steps.length,2);
assert.deepEqual(steps[0].body.deletions,[{address_id:12,previous:linkValues(source)}]);
assert.deepEqual(steps[1],{endpoint:'delete-addresses',body:{erp_nr:nr,address_ids:[13]}});
const draft = customerDraft(nr);
for (const body of [{django_address_id:12},{direction:'export',address_id:12}]) {
  draft.copies.test = {body};
  assert.throws(()=>buildDraftPlan(nr),/Kopie/);
  delete draft.copies.test;
}
draft.contacts[2] = {linkedId:12};
assert.throws(()=>buildDraftPlan(nr),/Kontakt/);
delete draft.contacts[2];
confirmCustomerDraft = async ()=>'save';
setNextResponse(async () => ({ok:false,json:async()=>({error:'Zuordnung geändert'})}));
await assert.rejects(saveCustomerDraft(nr),/Zuordnung geändert/);
assert.equal(networkCalls.length,1);
assert.equal(networkCalls[0].body.action,'save_address_link_batch');
assert.equal(addressSelection(nr,'django').size,2);
''')

    def test_save_all_and_discard_without_requests(self):
        self.run_js(r'''
const nr='10001', other='10002';
const local={id:7,api_id:'a'.repeat(32),erp_ans_nr:0,erp_asp_nr:0};
searchData[nr]={django:{id:5,addresses:[local,{...local,id:8,api_id:'b'.repeat(32),erp_ans_nr:1}]}};
const html=renderComparisonRow(nr);
assert.equal((html.match(/>Alles speichern<\/button>/g)||[]).length,2);
assert.doesNotMatch(html,/Zuordnung speichern|Markierte löschen|>Speichern</);
setDraftLink(nr,local,{...linkValues(local),api_id:'b'.repeat(32)});
assert.throws(()=>buildDraftPlan(nr),/bereits vergeben/);
setDraftLink(nr,searchData[nr].django.addresses[1],{api_id:local.api_id,ans_nr:1,asp_nr:0});
assert.equal(buildDraftPlan(nr).steps[0].body.changes.length,2);
customerDraft(other).account.name={field:'name',system:'django',value:'Eva'};
confirmCustomerDraft=async ()=>'discard';
await saveCustomerDraft(nr);
assert.equal(hasMergeEdits(nr),false);
assert.equal(hasMergeEdits(other),true);
assert.equal(networkCalls.length,0);
assert.equal(local.api_id,'a'.repeat(32));
''')

    def test_sole_matching_contact_is_suggested_without_refilling_empty_fields(self):
        self.run_js(r'''
const nr = '12754';
const place = {street:'Feldweg 3',postal_code:'74076',city:'Heilbronn'};
const local = {...place, id:8, is_shipping:true, first_name:'  ANN   MARIE ', last_name:'Müller', erp_ans_nr:null, erp_asp_nr:null};
const person = {first_name:'Ann Marie',last_name:'Mu\u0308ller',asp_nr:0,is_default:false};
const postal = {...place,ans_nr:0,contacts:[person]};
const data = searchData[nr] = {django:{addresses:[local]},microtech:{erp_nr:nr,addresses:[postal]}};
const original = JSON.stringify(data);
const groups = addressComparisonGroups(nr);
const bridge = groups.flatMap(group => group.django)[0];
assert.equal(bridge.contactWarning, 'Microtech-Zuordnung noch offen.');
assert.match(editableMicrotechMapping(bridge), /value=""[^>]+aria-label="microtech AnspNr"/);
assert.match(editableMicrotechMapping(bridge), /class="contact-suggestion" data-suggested>Vorschlag · AnsNr 0 · AnspNr 0/);
const remote = groups.flatMap(group => group.microtech).find(a => a.suggestedLocal);
const card = comparisonAddressCard(nr, 'microtech', remote);
assert.match(card, /postal-person-check/);
assert.doesNotMatch(card, /<select|Zugeordnete Bridge-Adresse|Kontaktzuordnung prüfen/);
stageContact({dataset:{erpNr:nr,ansNr:'0',aspNr:'0'}});
assert.equal(JSON.stringify(data),original);
assert.equal(networkCalls.length,0);
const change=buildDraftPlan(nr).steps[0].body.changes[0];
assert.equal(change.asp_nr,0);
assert.equal(change.ans_nr,0);
assert.equal(change.previous.ans_nr,null);
assert.equal(change.previous.asp_nr,null);
''')

    def test_sole_contact_suggestion_requires_unambiguous_name_and_postal_record(self):
        self.run_js(r'''
const nr='12';
const local={id:4,first_name:'Mia',last_name:'Neumann',erp_ans_nr:0,erp_asp_nr:null};
const person={first_name:'Mia',last_name:'Neumann',asp_nr:1};
const postal={ans_nr:0,contacts:[person]};
const data=searchData[nr]={django:{addresses:[local]},microtech:{erp_nr:nr,addresses:[postal]}};
const candidate=()=>singleContactSuggestion(nr,local);
assert.equal(candidate().person,person);
postal.contacts.push({...person,asp_nr:2});
assert.equal(candidate(),null);
postal.contacts.pop();
for(const key of ['first_name','last_name']){
  const old=local[key];local[key]='';assert.equal(candidate(),null);
  local[key]='Andere';assert.equal(candidate(),null);local[key]=old;
}
local.erp_asp_nr=0;assert.equal(candidate(),null);local.erp_asp_nr=null;
data.django.addresses.push({...local,id:9,erp_asp_nr:1});assert.equal(candidate(),null);
data.django.addresses.pop();
data.microtech.erp_nr='13';assert.equal(candidate(),null);data.microtech.erp_nr=nr;
data.microtech.addresses.push({...postal});assert.equal(candidate(),null);
data.microtech.addresses.pop();
local.erp_ans_nr=4;assert.equal(candidate(),null);
local.erp_ans_nr=null;assert.equal(candidate(),null);
assert.equal(networkCalls.length,0);
''')

    def test_failed_registration_prevents_pending_deletions(self):
        self.run_js(r'''
const nr='10001';
const local={id:11,api_id:'a'.repeat(32),erp_ans_nr:0,erp_asp_nr:0};
searchData[nr]={django:{id:5,addresses:[local,{id:12}]}};
setDraftLink(nr,local,{...linkValues(local),asp_nr:1});
addressSelection(nr,'django').add('12');
confirmCustomerDraft=async (key,hasDeletes)=>{assert.equal(hasDeletes,true);return 'save';};
setNextResponse(async()=>({ok:false,json:async()=>({error:'Zuordnung geändert'})}));
await assert.rejects(saveCustomerDraft(nr),/Zuordnung geändert/);
assert.equal(networkCalls.length,1);
assert.equal(hasMergeEdits(nr),true);
assert.equal(savingCustomers.size,0);
''')

    def test_shopware_fields_block_swaps_and_respect_the_selected_address_id(self):
        self.run_js(r'''
const sw = {id:'a'.repeat(32), addresses:[
  {id:'b'.repeat(32), firstName:'Ada', street:'Weg 1', zipcode:'89000', city:'Ulm'},
]};
searchData['10'] = {shopware:sw, django:{addresses:[
  {id:5, first_name:'Ada', street:'Weg 1', postal_code:'89000', city:'Ulm'},
]}};
sw.addresses.push({...sw.addresses[0], id:'c'.repeat(32),street:'Neue Straße 2'});
const button = {}, note = {}, status = {};
const wrapper = {classList:{toggle(){}},querySelector:s=>s==='button'?button:s==='.identifier-status'?status:note};
const input = {dataset:{idKey:'customer_id'},value:sw.addresses[0].id,
  closest:s=>s==='.shopware-id-field'?wrapper:null, setAttribute(){},setCustomValidity(){}};
assert.equal(checkShopwareId(input),false);
assert.ok(button.disabled);
assert.match(note.textContent,/Adress-ID im Kundenstamm/);
input.dataset.idKey = 'address_id';
input.value = sw.id;
assert.equal(checkShopwareId(input),false);
assert.ok(button.disabled);
assert.match(note.textContent,/Kunden-ID im Adressfeld/);
input.value = sw.addresses[0].id;
assert.equal(checkShopwareId(input),true);
assert.equal(button.disabled,false);
assert.equal(note.textContent,'');
assert.equal(networkCalls.length,0);
button.closest = () => wrapper;
const chosen = sw.addresses[1].id;
const local = searchData['10'].django.addresses[0];
local.api_id = chosen;
const field = editableShopwareMapping('SW6-Adress-ID',chosen,'update_shopware_address_id','address_id',5,'10');
assert.match(field,/id-match/);
assert.doesNotMatch(field,/id-mismatch/);
local.api_id = '';
setDraftLink('10',local,{...linkValues(local),api_id:chosen});
assert.equal(buildDraftPlan('10').steps[0].body.changes[0].api_id,chosen);
assert.equal(networkCalls.length,0);
''')

    def test_timeout_keeps_durable_operation_and_retry_uses_same_id(self):
        self.run_js(r'''
const selection = swMergeSelection();
openShopwareMergeModal();
swMergePreview = {selection, data: {sourceId: selection.delete_sw_id, targetId: selection.keep_sw_id,
  credentialsCopied: true, addressesMoved: 5, ordersMoved: 501, previewToken: 'snapshot'}};
await executeShopwareMerge();
assert.equal(networkCalls.length, 1);
assert.ok(swMergePending);
assert.equal(swMergeRetryAllowed, false);
const original = JSON.stringify(networkCalls[0].body);
const operation = swMergePending.operation_id;
await executeShopwareMerge();
assert.equal(networkCalls.length, 1, 'A pending operation blocks creating a new key');
// Check the API first; only then permit resending the exact original request.
nextResponse = async () => ({ok: true, json: async () => ({status: 'not_found', operationId: operation})});
// The fetch closure uses the outer harness object, so override fetch for this stage.
fetch = async (url, options) => {
  networkCalls.push({url, body: options.body ? JSON.parse(options.body) : null});
  return {ok: true, json: async () => ({status: 'not_found', operationId: operation})};
};
await checkShopwareMergeStatus();
assert.equal(swMergeRetryAllowed, true);
assert.ok(networkCalls[1].url.includes(operation));
fetch = async (url, options) => {
  networkCalls.push({url, body: JSON.parse(options.body)});
  throw new Error('still unavailable');
};
await retryShopwareMerge();
assert.equal(JSON.stringify(networkCalls[2].body), original);
assert.equal(swMergePending.operation_id, operation);
''')

    def test_reload_exposes_recovery_before_any_customer_search(self):
        self.run_js(r'''
assert.equal(swMergePending.operation_id, 'c'.repeat(32));
assert.ok(elements.get('results-area').classList.removed.includes('hidden'));
assert.ok(elements.get('sw-merge-result').innerHTML.includes('wiederhergestellt'));
assert.equal(elements.get('sw-merge-btn').disabled, true);
assert.equal(elements.get('sw-merge-retry-btn').disabled, true);
assert.equal(networkCalls.length, 0, 'Recovery never starts a merge automatically');
''', saved={
            "action": "execute", "keep_sw_id": "b" * 32, "delete_sw_id": "a" * 32,
            "operation_id": "c" * 32, "preview_token": "existing-snapshot",
        })

    def test_ui_does_not_add_resolved_defaults_to_signed_selection(self):
        self.run_js(r'''
const source = 'a'.repeat(32), target = 'b'.repeat(32);
fetch = async (url, options) => {
  const body = JSON.parse(options.body);
  networkCalls.push({url, body});
  if (body.action === 'preview') return {ok: true, json: async () => ({
    sourceId: source, targetId: target, credentialSourceId: source, credentialsCopied: true,
    addressesMoved: 5, ordersMoved: 1, previewToken: 'signed-with-omitted-defaults',
    defaultBillingAddressId: 'd'.repeat(32), defaultShippingAddressId: 'e'.repeat(32),
    comparison: comparisonFixture(source, target),
  })};
  throw new Error('simulated timeout');
};
await loadShopwareMergePreview();
assert.equal(swMergePreview.data.defaultBillingAddressId, 'd'.repeat(32));
await executeShopwareMerge();
assert.equal(networkCalls.length, 2);
const previewBody = networkCalls[0].body, executeBody = networkCalls[1].body;
for (const body of [previewBody, executeBody]) {
  assert.equal(Object.hasOwn(body, 'default_billing_address_id'), false);
  assert.equal(Object.hasOwn(body, 'default_shipping_address_id'), false);
}
assert.equal(executeBody.keep_sw_id, previewBody.keep_sw_id);
assert.equal(executeBody.delete_sw_id, previewBody.delete_sw_id);
assert.equal(executeBody.preview_token, 'signed-with-omitted-defaults');
''')

    def test_merge_section_has_no_default_address_selectors(self):
        self.run_js(r'''
collectShopwareCustomers = () => [
  {id: 'a'.repeat(32), number: 'A', email: 'a@example.invalid'},
  {id: 'b'.repeat(32), number: 'B', email: 'b@example.invalid'},
];
renderShopwareMergeSection();
const html = elements.get('sw-merge-section').innerHTML;
for (const id of ['sw-merge-defaults', 'sw-merge-billing', 'sw-merge-shipping']) {
  assert.equal(html.includes(id), false);
}
assert.ok(html.includes('Standardadressen des richtigen Kunden bleiben erhalten'));
assert.ok(html.includes('Falscher Kunde – wird nach Prüfung gelöscht'));
assert.ok(html.includes('Richtiger Kunde – bleibt erhalten'));
assert.ok(html.includes('id="sw-merge-delete"'));
assert.ok(html.includes('id="sw-merge-keep"'));
assert.equal(html.includes('id="sw-merge-btn"'), false, 'Merge can only be confirmed inside the modal');
assert.equal(html.includes('id="sw-merge-preview"'), false, 'Preview content belongs to the modal');
assert.ok(html.includes('>Vorschau laden</button>'));
assert.deepEqual(Object.keys(swMergeSelection()).sort(), ['delete_sw_id', 'keep_sw_id']);
''')

    def test_modal_compares_all_addresses_and_keeps_target_profile(self):
        self.run_js(r'''
const comparison = comparisonFixture();
comparison.source.firstName = '<img src=x onerror=alert(1)>';
comparison.target.firstName = 'Ziel-Vorname';
comparison.source.lastLogin = '2026-09-14T10:00:00Z';
comparison.source.addresses[0].additionalAddressLine2 = 'Hinterhaus / 3. Stock';
const html = renderShopwareMergeComparison({comparison, sourceId: comparison.source.id,
  targetId: comparison.target.id, credentialSourceId: comparison.source.id, credentialsCopied: true,
  addressesMoved: 5, ordersMoved: 501, defaultBillingAddressId: 'd'.repeat(32), defaultShippingAddressId: 'd'.repeat(32)});
assert.equal((html.match(/<details open/g) || []).length, 6);
for (const value of ['Quellstraße 5', 'Zielstraße 1', 'Hinterhaus / 3. Stock', 'Ziel-Vorname', 'quelle@example.invalid', 'ziel@example.invalid', 'Geschützt · Konto 10001']) assert.ok(html.includes(value), value);
assert.equal(html.includes('<img'), false);
assert.ok(html.includes('&lt;img'));
assert.ok(html.includes('Lieferadresse'));
assert.ok(html.includes('Rechnungsadresse'));
assert.ok(html.includes('merge-direction'));
assert.ok(html.includes('Ziel vorher: ziel@example.invalid'));
''')

    def test_missing_login_retains_target_pair_in_comparison(self):
        self.run_js(r'''
const comparison = comparisonFixture();
const html = renderShopwareMergeComparison({comparison, sourceId: comparison.source.id,
  targetId: comparison.target.id, credentialsCopied: false, addressesMoved: 5, ordersMoved: 1});
assert.ok(html.includes('Noch nie eingeloggt'));
assert.ok(html.includes('Geschützt · Konto 10002'));
assert.ok(html.includes('Das Login-Paar des Zielkunden bleibt erhalten'));
''')

    def test_identifier_cards_only_show_editable_shopware_mappings(self):
        self.run_js(r'''
const raw = {id: 42, erp_nr: '10001', erp_id: 2345, name: 'Brückenname', api_id: 'a'.repeat(32), addresses: [{
  id: 81, api_id: 'c'.repeat(32), erp_nr: 10001, erp_ans_id: 75, erp_ans_nr: 2,
  erp_asp_id: 88, erp_asp_nr: 3, erp_combined_id: '10001-75-88',
}]};
const normalized = normalize(raw, 'django');
const customerHtml = customerIdentifiers('10001', 'django', raw, normalized);
const bridgeNameHtml = editableBridgeCustomerName('10001', raw, normalized);
for (const value of ['AdrNr', '10001', 'SW6-Kunden-ID', raw.api_id, 'update_shopware_id']) assert.ok(customerHtml.includes(value), value);
for (const value of ['Name GC-Bridge', raw.name, 'data-customer-id']) assert.ok(bridgeNameHtml.includes(value), value);
assert.ok(customerHtml.includes('GC-Bridge-Kunde löschen'));
assert.ok(customerHtml.includes('deleteDjangoCustomer'));
assert.ok(customerHtml.includes('shopware-id-field'));
assert.ok(customerHtml.includes('<textarea'));
const shopwareHtml = shopwareCustomerMapping('10001', {id: raw.api_id});
assert.ok(shopwareHtml.includes('shopware-id-field'));
assert.ok(shopwareHtml.includes('shopware-id-value'));
assert.ok(shopwareHtml.includes(raw.api_id));
for (const hidden of ['Django-ID', 'ERP-ID', '2345', 'ERP-Kombi-ID', 'AnsId', 'AnsNr', 'AspId', 'AspNr']) assert.equal(customerHtml.includes(hidden), false, hidden);
const addressHtml = editableShopwareMapping('SW6-Adress-ID', normalized.addresses[0].apiId, 'update_shopware_address_id', 'address_id', raw.addresses[0].id, '10001');
assert.ok(addressHtml.includes(raw.addresses[0].api_id));
assert.ok(addressHtml.includes('update_shopware_address_id'));
const microtechMappingHtml = editableMicrotechMapping(normalized.addresses[0]);
assert.ok(microtechMappingHtml.includes('Microtech-Zuordnung'));
assert.ok(microtechMappingHtml.includes('AnsNr'));
assert.ok(microtechMappingHtml.includes('AnspNr'));
assert.equal(Object.hasOwn(normalized.addresses[0], 'addressNumber'), false);
assert.equal(identifierRows([['Test', 0]]).includes('<dd>0</dd>'), true);
assert.ok(identifierRows([['Test', '<script>']]).includes('&lt;script&gt;'));
const microtech = normalize({status: 'microtech-com', addresses: [{ans_id: 10001, ans_nr: 2, contact_numbers: [1, 3]}]}, 'microtech');
assert.deepEqual(microtech.extra, []);
assert.equal(Object.hasOwn(microtech.addresses[0], 'identifiers'), false);
assert.equal(microtech.addresses[0].microtechAddressNumber, 2);
assert.deepEqual(microtech.addresses[0].contacts.map(contact => contact.microtechContactNumber), [1, 3]);
const shopware = normalize({addresses: [{id: 'sw-address', company: 'Muster GmbH', salutation: 'Herr', title: 'Dr.', firstName: 'Max', lastName: 'Mustermann'}]}, 'shopware');
assert.equal(shopware.addresses[0].contactName, 'Herr Dr. Max Mustermann');
''')

    def test_identifier_comparison_status_only_shows_for_filled_values(self):
        self.run_js(r'''
assert.ok(comparisonIdentityStatus(['same', 'SAME']).includes('✓ identisch'));
assert.ok(comparisonIdentityStatus(['first', 'second']).includes('≠ unterschiedlich'));
assert.equal(comparisonIdentityStatus(['only-one', '']), '');
assert.ok(comparisonIdentityStatus([0, '0']).includes('✓ identisch'));
assert.ok(addressGroupShopwareIdStatus({shopware: [{id: 'address'}], django: [{apiId: 'ADDRESS'}]}).includes('✓ identisch'));
assert.ok(addressGroupShopwareIdStatus({shopware: [{id: 'first'}], django: [{apiId: 'second'}]}).includes('≠ unterschiedlich'));

searchData = {
  '10001': {
    shopware: {id: 'customer-id', customerNumber: '10001', addresses: [{id: 'address-id'}]},
    django: {id: 71, api_id: 'wrong-customer-id', erp_nr: '10001', addresses: [
      {id: 11, api_id: 'address-id', erp_ans_nr: 2, erp_asp_nr: 3},
    ]},
    microtech: {erp_nr: '10002', addresses: [{ans_nr: 2, contact_numbers: [3]}]},
  },
};
const mismatchHtml = renderComparisonRow('10001');
assert.equal(mismatchHtml.includes('Kennungsabgleich'), false);
assert.ok(mismatchHtml.includes('SW6-Kunden-ID'));
assert.ok(mismatchHtml.includes('Kundennr.'));
assert.ok(mismatchHtml.includes('SW6-Adress-ID'));
assert.ok(mismatchHtml.includes('≠ unterschiedlich'));
assert.ok(mismatchHtml.includes('✓ identisch'));

searchData['10001'].django.api_id = 'customer-id';
searchData['10001'].microtech.erp_nr = '10001';
const correctedHtml = renderComparisonRow('10001');
assert.ok(correctedHtml.includes('✓ identisch'));
assert.equal(correctedHtml.includes('≠ unterschiedlich'), false);
''')

    def test_delivery_and_billing_have_separate_controls_in_the_left_column(self):
        self.run_js(r'''
const roles = [{is_shipping:true, is_invoice:false}, {is_shipping:false, is_invoice:true}];
const row = searchData['10001'] = {
  shopware: {id:'customer', addresses:roles.map((r,i) => ({...r, id:'sw'+i}))},
  django: {id:71, api_id:'customer', addresses:roles.map((r,i) =>
    ({...r, id:11+i, api_id:'sw'+i, erp_ans_nr:i, erp_asp_nr:0}))},
  microtech: {erp_nr:'10001', addresses:roles.map((r,i) =>
    ({...r, ans_nr:i, contacts:[{asp_nr:0, is_default:true}]}))},
};
const html = renderContactGroups('10001', addressComparisonGroups('10001'));
const rows = html.split('<div class="comparison-label comparison-address-label').slice(1);
assert.equal(rows.length, 2);
rows.forEach((row, i) => {
  const firstCell = row.indexOf('<div class="comparison-cell');
  const label = row.slice(0, firstCell);
  assert.equal((label.match(/class="address-role-row"/g)||[]).length, 1);
  assert.doesNotMatch(row.slice(firstCell), /class="address-role-check"/);
  const checks = [...label.matchAll(/<button[^>]+role="checkbox"[^>]+>/g)].map(m=>m[0]);
  assert.equal(checks.length, 2);
  assert.match(checks[0], /data-role="shipping"/);
  assert.match(checks[1], /data-role="billing"/);
  assert.match(checks[i], /aria-checked="true"/);
  assert.match(checks[1-i], /aria-checked="false"/);
  assert.doesNotMatch(checks[1-i], /disabled/);
});
''')

    def test_address_actions_show_only_open_roles_and_explain_blocked_mappings(self):
        self.run_js(r'''
const row = searchData['10001'] = {
  shopware: {id:'customer', addresses:[{id:'one', is_shipping:true, is_invoice:true}]},
  django: {id:71, api_id:'customer', addresses:[{id:11, api_id:'one', erp_ans_nr:0, erp_asp_nr:0}]},
  microtech: {erp_nr:'10001', addresses:[{ans_nr:0, is_shipping:true, is_invoice:true,
    contacts:[{asp_nr:0, is_default:true}]}]},
};
const render = () => renderComparisonRow('10001');
const local = row.django.addresses[0];
const checks = () => [...render().matchAll(/<button[^>]+role="checkbox"[^>]+>/g)].map(m => m[0]);
assert.equal(checks().length, 2);
assert.equal((render().match(/class="address-role-row"/g)||[]).length, 1);
assert.ok(checks().every(html => html.includes('aria-checked="mixed"') && html.includes('data-local-only="true"')));
assert.equal((render().match(/class="contact-warning"/g)||[]).length, 1);
assert.doesNotMatch(render(), /Kontaktzuordnung prüfen/);
assert.match(render(), /Standardlieferanschrift/);
assert.match(render(), /Standardrechnungsanschrift/);
assert.doesNotMatch(render(), /Für alle drei Systeme/);
local.is_shipping = true;
assert.match(checks()[0], /aria-checked="true"/);
assert.match(checks()[1], /aria-checked="mixed"/);
local.is_invoice = true;
assert.ok(checks().every(html => html.includes('aria-checked="true"') && html.includes('disabled')));
local.api_id = 'deleted';
assert.match(render(), /passende SW6-Adresse prüfen/);
assert.ok(checks().every(html => html.includes('disabled')));
local.api_id = 'one';
local.is_shipping = local.is_invoice = false;
// Split SW6 defaults, only the shipping address is present in Microtech.
local.street = row.microtech.addresses[0].street = 'Alte Straße 1';
row.shopware.addresses[0].street = 'Neue Straße 2';
row.shopware.addresses[0].is_invoice = false;
row.shopware.addresses.push({id:'two', is_invoice:true});
row.django.addresses.push({id:12, api_id:'two', erp_ans_nr:1, erp_asp_nr:0});
assert.match(render(), /AnsNr 1 fehlt in Büro\+/);
assert.match(checks()[0], /data-local-only="true"/);
assert.doesNotMatch(checks()[0], /disabled/);
row.microtech.addresses[0].is_shipping = false;
// The operator may select both roles before the batch is checked.
assert.doesNotMatch(checks()[0], /disabled/);
assert.doesNotMatch(checks()[1], /disabled/);
row.microtech.addresses.push({ans_nr:1, contacts:[{asp_nr:0, is_default:true}]});
assert.doesNotMatch(checks()[0], /disabled/);
assert.doesNotMatch(render(), /Zuerst die SW6-Rechnungsadresse/);
assert.match(checks()[2], /aria-checked="false"/);
assert.equal(networkCalls.length, 0);
let review;
reviewAssignment = async options => { review = options; return options.choices[0]; };
setNextResponse(async () => ({ok:true, json:async () => ({success:true})}));
row.microtech.addresses[0].is_shipping = true;
const button = {dataset:{role:'shipping', localOnly:'true'}, closest:sel =>
  sel === '.address-role-row' ? {dataset:{erpNr:'10001',addressId:'11'}} : null};
stageAddressRole(button);
assert.equal(networkCalls.length,0);
confirmCustomerDraft=async ()=>'save';
await saveCustomerDraft('10001');
assert.equal(networkCalls.length, 1);
assert.equal(networkCalls[0].body.role, 'bridge');
assert.deepEqual([...networkCalls[0].body.confirmation.roles], ['shipping']);
''')

    def test_contact_row_requires_matching_names_ids_and_roles_for_green(self):
        self.run_js(r'''
searchData = {'10001': {
  shopware: {id: 'sw-customer', addresses: [
    {id: 'sw-address', salutation: 'Frau', firstName: 'Ada', is_shipping: true, is_invoice: true},
  ]},
  django: {id: 71, api_id: 'sw-customer', addresses: [
    {id: 11, api_id: 'sw-address', erp_ans_nr: 0, erp_asp_nr: 0, first_name: 'Ada', is_shipping: true, is_invoice: true},
  ]},
  microtech: {addresses: [
    {ans_nr: 0, is_shipping: true, is_invoice: true, contacts: [{asp_nr: 0, title: 'Frau', first_name: 'ADA', is_default: true}]},
  ]},
}};
const row = () => renderComparisonRow('10001');
const {shopware, django, microtech} = searchData['10001'];
assert.equal((row().match(/contact-agreement/g)||[]).length, 4, 'Label and all three cells form one green row');
assert.equal((row().match(/contact-role active/g)||[]).length, 6);
assert.ok(!row().includes('Alle drei stimmen überein'));
assert.ok(!row().includes('contact-warning'));
assert.ok(row().includes('class="postal-person-check" checked disabled'));
django.api_id = '';
assert.ok(!row().includes('contact-agreement'), 'An unlinked customer cannot be green');
django.api_id = 'sw-customer';
django.addresses[0].company='Muster GmbH';
django.addresses[0].street='Weg 1';
microtech.addresses[0].street='Weg 2';
assert.ok(row().includes('Muster GmbH'));
Object.assign(shopware.addresses[0],{street:'Weg 3',zipcode:'00000',city:'Neustadt'});
Object.assign(django.addresses[0],{postal_code:'11111',city:'Altstadt'});
assert.ok(!row().includes('Anschrift weicht'));
assert.ok(row().includes('contact-agreement'));
microtech.addresses[0].street='Weg 1';
django.addresses[0].api_id = 'SWADDRESS';
assert.ok(row().includes('contact-agreement'), 'Hyphens and case are immaterial for SW6 IDs');
django.addresses[0].api_id = 'sw-address';
microtech.addresses[0].is_invoice = false;
assert.ok(!row().includes('contact-agreement'), 'One matching role is insufficient');
assert.equal((row().match(/contact-role active/g)||[]).length, 5);
assert.ok(row().includes('contact-warning'));
shopware.addresses[0].is_invoice = django.addresses[0].is_invoice = false;
assert.ok(row().includes('contact-agreement'), 'A shared shipping role suffices if none uses this address for billing');
shopware.addresses[0].firstName='Grace';
assert.ok(row().includes('In Shopware ist Grace zugeordnet'));
assert.ok(!row().includes('contact-agreement'));
shopware.addresses[0].firstName='Ada';
microtech.addresses[0].contacts[0].first_name='Grace';
assert.ok(row().includes('In Büro+ ist Frau Grace zugeordnet'));
assert.ok(!row().includes('contact-agreement'));
microtech.addresses[0].contacts[0].first_name='Ada';
django.addresses[0].api_id = 'different-sw-address';
assert.ok(row().includes('SW6-Adress-ID passt zu keiner Adresse'));
assert.ok(!row().includes('contact-agreement'));
django.addresses[0].api_id = 'sw-customer';
assert.ok(row().includes('SW6-Kunden-ID im Feld für die Adress-ID'));
assert.ok(!row().includes('contact-agreement'));
django.addresses[0].api_id = 'sw-address';
django.addresses[0].erp_ans_nr = 1;
assert.ok(!row().includes('contact-agreement'));
''')

    def test_explicit_shopware_address_ids_win_over_street_matches_but_must_be_unique(self):
        self.run_js(r'''
searchData = {'10001': {
  shopware: {id: 'sw-customer', addresses: [
    {id: 'a', firstName: 'Ada', street: 'Parkweg 1'},
    {id: 'b', firstName: 'Ada', street: 'Hofweg 2'},
  ]},
  django: {addresses: [
    {id: 11, api_id: 'b', first_name: 'Ada', street: 'Parkweg 1', erp_ans_nr: 0},
    {id: 12, api_id: 'a', first_name: 'Ada', street: 'Hofweg 2', erp_ans_nr: 1},
  ]},
}};
let html = renderComparisonRow('10001');
assert.doesNotMatch(html, /Anschrift weicht|SW6-Adress-ID prüfen|id-mismatch/);
assert.equal((html.match(/SW6-Adress-ID ✓ identisch/g)||[]).length, 2);
const [first, second] = searchData['10001'].django.addresses;
first.api_id = 'a';
assert.ok(renderComparisonRow('10001').includes('SW6-Adress-ID a ist 2-mal zugeordnet'));
second.api_id = 'B';
assert.ok(!renderComparisonRow('10001').includes('contact-conflict'));
delete searchData['10001'].shopware;
assert.ok(!renderComparisonRow('10001').includes('SW6-Adress-ID passt zu keiner Adresse'), 'Loading does not imply a mismatch');
''')

    def test_optional_postal_contact_is_visible_without_requiring_a_default(self):
        self.run_js(r'''
const postal = {ans_nr:3, contacts:[{asp_nr:0, first_name:'Ada', is_default:false},
                                   {asp_nr:1, first_name:'Eva', is_default:false}]};
searchData = {'10001': {microtech:{erp_nr:'10001', addresses:[postal]}}};
const render = () => renderComparisonRow('10001');
const html = render();
assert.match(html, /<small data-saved="Optional">Optional<\/small>/);
assert.doesNotMatch(html, /Kein Standard|contact-warning|has-conflict/);
assert.equal((html.match(/postal-person-check/g)||[]).length,2);
assert.equal((html.match(/data-system="microtech"/g)||[]).length,2);
postal.contacts[1].is_default = true;
stageContact({dataset:{erpNr:'10001',ansNr:'3',aspNr:'1'}});
assert.equal(buildDraftPlan('10001').steps[0].body.confirmation.clear,true);
clearCustomerDraft('10001');
assert.match(render(), /Optionalen Standard entfernen/);
postal.contacts[1].is_default = false;
for (const role of ['is_shipping','is_invoice']) {
  postal[role] = true;
  assert.match(render(), /Kein Standard gesetzt/);
  assert.match(render(), /<small data-saved="Erforderlich">Erforderlich<\/small>/);
  postal[role] = false;
}
''')

    def test_actual_default_contact_and_bridge_selection_are_visible_per_address(self):
        self.run_js(r'''
searchData = {'10001': {
  shopware: {addresses: [{id: 'sw-id', firstName: 'Ada', is_shipping: true, is_invoice: true}]},
  django: {addresses: [{id: 5, api_id: 'sw-id', first_name: 'Ada', erp_ans_nr: 0, erp_asp_nr: 1,
    is_shipping: true, is_invoice: true}]},
  microtech: {addresses: [
    {ans_nr: 0, is_shipping: true, is_invoice: true, contacts: [
      {asp_nr: 1, first_name: 'Ada', is_default: false},
      {asp_nr: 2, first_name: 'Grace', is_default: true},
    ]},
    {ans_nr: 1, contacts: [{asp_nr: 0, first_name: 'Eve', is_default: true}]},
  ]},
}};
let groups = addressComparisonGroups('10001');
const card = (i, system) => comparisonAddressCard('10001', system, groups[i][system][0]);
const standardCount = (i, system) => (card(i, system).match(/contact-role active/g)||[]).length;
assert.equal(standardCount(0, 'django'), 2);
assert.equal(standardCount(0, 'microtech'), 0);
assert.equal(standardCount(1, 'microtech'), 2);
assert.ok(card(0, 'microtech').includes('In Büro+ ist Grace Standard'));
assert.ok(card(0, 'microtech').indexOf('contact-warning') < card(0, 'microtech').indexOf('contact-person'));
const list = card(1, 'microtech').split('<section class="postal-contacts"')[1].split('</section>')[0];
assert.equal((list.match(/postal-person-check/g)||[]).length, 1);
assert.match(list, /checked\s+data-erp-nr="10001" data-ans-nr="0" data-asp-nr="2"/);
assert.ok(list.includes('In der Bridge übernehmen'));
assert.ok(list.includes('Grace'));
assert.ok(!list.includes('Ada'));
assert.equal(groups.length,3);
assert.match(card(2, 'microtech'), /checked\s+data-erp-nr="10001" data-ans-nr="1" data-asp-nr="0"/);
assert.ok(!renderComparisonRow('10001').includes('contact-agreement'));
assert.ok(!renderComparisonRow('10001').includes('>Standard-Ansprechpartner<'));
const contacts = searchData['10001'].microtech.addresses[0].contacts;
contacts[1].first_name = 'Ada';
groups = addressComparisonGroups('10001');
assert.ok(card(0, 'django').includes('In Büro+ ist Ada (AnspNr 2) Standard'));
for (const system of ['shopware','django']) assert.ok(card(0, system).includes('<small>(AnspNr 1)</small>'));
assert.match(card(0, 'microtech'), /<span>AnsNr 0<\/span>\s*<span>AnspNr 1<\/span>/);
assert.ok(card(0, 'microtech').includes('AnspNr 2'));
contacts[1].first_name = 'Grace';
contacts[0].is_default = true;
groups = addressComparisonGroups('10001');
assert.ok(card(0, 'microtech').includes('AnsNr 0 hat 2 Standardansprechpartner'));
assert.ok(!renderComparisonRow('10001').includes('contact-agreement'));
contacts[0].is_default = contacts[1].is_default = false;
groups = addressComparisonGroups('10001');
assert.ok(card(0, 'microtech').includes('Standardansprechpartner für AnsNr 0 fehlt'));
assert.equal(standardCount(0, 'microtech'), 0);
contacts[0].is_default = true;
groups = addressComparisonGroups('10001');
assert.ok(!card(0, 'microtech').includes('contact-warning'));
assert.ok(renderComparisonRow('10001').includes('contact-agreement'));
assert.equal(groups.length,3);
''')

    def test_address_comparison_groups_microtech_contacts_with_their_bridge_mapping(self):
        self.run_js(r'''
searchData = {
  '10001': {
    shopware: {addresses: [
      {id: 'sw-billing', company: 'Beispiel GmbH', street: 'Rechnungsweg 1'},
      {id: 'sw-shipping', company: 'Beispiel GmbH', street: 'Lieferweg 2'},
    ]},
    django: {id: 71, addresses: [
      {id: 11, api_id: 'sw-billing', erp_ans_nr: 0, erp_asp_nr: 0, name1: 'Beispiel GmbH', street: 'Rechnungsweg 1'},
      {id: 12, api_id: 'sw-shipping', erp_ans_nr: 1, erp_asp_nr: 0, name1: 'Beispiel GmbH', street: 'Lieferweg 2'},
    ]},
    microtech: {addresses: [
      {ans_nr: 0, name1: 'Beispiel GmbH', street: 'Rechnungsweg 1', contacts: [
        {asp_nr: 0, first_name: 'Britta', last_name: 'Heidel'},
        {asp_nr: 1, first_name: 'Max', last_name: 'Mustermann'},
      ]},
      {ans_nr: 1, name1: 'Beispiel GmbH', street: 'Lieferweg 2', contacts: [
        {asp_nr: 0, first_name: 'Britta', last_name: 'Heidel'},
      ]},
    ]},
  },
};
const groups = addressComparisonGroups('10001');
assert.equal(groups.length, 3);
assert.equal(groups[0].detail, 'AnsNr 0 · AnspNr 0');
assert.equal(groups[0].shopware[0].id, 'sw-billing');
assert.equal(groups[0].django[0].id, 11);
assert.equal(groups[0].microtech[0].contacts.length, 1);
assert.equal(groups[1].detail, 'AnsNr 0 · AnspNr 1');
assert.equal(groups[1].django.length, 0);
assert.equal(groups[2].detail, 'AnsNr 1 · AnspNr 0');
assert.equal(groups[2].django[0].id, 12);
const microtechHtml = comparisonAddressCard('10001', 'microtech', groups[0].microtech[0]);
assert.ok(!microtechHtml.includes('addr-cb-'));
assert.ok(microtechHtml.includes('data-asp-nr="0"'));
assert.equal((microtechHtml.match(/postal-person-check/g)||[]).length, 1);
assert.doesNotMatch(microtechHtml, /<select|Zugeordnete Bridge-Adresse/);
assert.ok(microtechHtml.indexOf('Britta Heidel') < microtechHtml.indexOf('Beispiel GmbH'));
assert.ok(addressGroupShopwareIdStatus(groups[0]).includes('SW6-Adress-ID ✓ identisch'));
assert.ok(microtechHtml.includes('Britta Heidel'));
assert.ok(!microtechHtml.includes('Max Mustermann'));
assert.ok(comparisonAddressCard('10001', 'microtech', groups[1].microtech[0]).includes('Max Mustermann'));
assert.doesNotMatch(microtechHtml, /microtech-number-pair|Microtech-Kennung|contact-footer/);
assert.ok(microtechHtml.includes('<small>AnspNr 0</small>'));
assert.match(microtechHtml, /<span>AnsNr 0<\/span>\s*<span>AnspNr 0<\/span>/);
assert.match(microtechReferences({microtechAddressNumber:7,contacts:[]}), /AnsNr 7.*AnspNr —/s);
assert.equal(microtechHtml.includes('Zuordnungen &amp; Kennungen'), false);
assert.equal(microtechHtml.includes('<details'), false);
const shopwareHtml = comparisonAddressCard('10001', 'shopware', groups[0].shopware[0]);
assert.ok(shopwareHtml.includes('comparison-address-copy'));
assert.ok(shopwareHtml.includes('from-shopware'));
assert.ok(shopwareHtml.includes('arrow_forward'));
const comparisonHtml = renderComparisonRow('10001');
assert.ok(comparisonHtml.includes('comparison-matrix'));
assert.equal((comparisonHtml.match(/comparison-address-cell/g) || []).length, 9);
assert.ok(!comparisonHtml.includes('Stammdaten'));
const account = comparisonHtml.indexOf('<h3>Konto</h3>');
const addresses = comparisonHtml.indexOf('<h3>Adressen</h3>');
assert.ok(account >= 0 && account < comparisonHtml.indexOf('Kennungen'));
assert.ok(addresses > comparisonHtml.indexOf('Ergänzung') && addresses < comparisonHtml.indexOf('Zum Löschen'));
''')

    def test_missing_shop_account_explains_disabled_address_transfer(self):
        self.run_js(r'''
const nr = '10001';
const address = {id: 42};
searchData[nr] = {microtech: {erp_nr: nr}};
const arrows = () => addressTransferArrows(nr, 'django', address);
const hint = '<span>Kein Shopkonto vorhanden</span>';
for (const state of ['loading', 'failed', 'not_found']) {
  getCellState = () => state;
  const html = arrows();
  assert.match(html, /data-transfer="to-shopware"[^>]*\bdisabled\b/);
  assert.equal(html.includes(hint), state === 'not_found');
  assert.doesNotMatch(html, /data-transfer="to-microtech"[^>]*\bdisabled\b/);
}
searchData[nr].shopware = {id: 'a'.repeat(32)};
getCellState = () => 'found';
assert.doesNotMatch(arrows(), /\bdisabled\b/);
assert.ok(!arrows().includes(hint));
''')

    def test_single_feature_header_preserves_status_and_order_for_each_customer(self):
        self.run_js(r'''
for (const nr of ['10001','10002']) {
  searchData[nr]={django:{addresses:[{id:7}]}};
  const html=renderComparisonRow(nr);
  assert.equal((html.match(/class="comparison-head"/g)||[]).length,1);
  assert.equal((html.match(/>Merkmal</g)||[]).length,1);
  const header=html.split('class="comparison-matrix"')[0];
  assert.match(header,/Merkmal[\s\S]*Shopware[\s\S]*Bridge[\s\S]*Büro\+/);
  for (const {key} of SYSTEMS) assert.ok(header.includes('id="column-status-'+nr+'-'+key+'"'));
}
''')

    def test_large_address_comparison_renders_in_pages(self):
        self.run_js(r'''
searchData = {
  '10001': {
    shopware: {addresses: []},
    django: {id: 71, addresses: []},
    microtech: {addresses: Array.from({length: 120}, (_, index) => ({
      ans_nr: index,
      name1: `Adresse ${index}`,
      contacts: [{asp_nr: 0, first_name: 'Kontakt', last_name: String(index)}],
    }))},
  },
};
let html = renderComparisonRow('10001');
assert.equal((html.match(/comparison-address-cell/g) || []).length, 150);
assert.ok(html.includes('Weitere 50 von 70 Adresszuordnungen anzeigen'));
showMoreAddressGroups({dataset: {erpNr: '10001'}});
html = elements.get('row-10001').outerHTML;
assert.equal((html.match(/comparison-address-cell/g) || []).length, 300);
assert.ok(html.includes('Weitere 20 von 20 Adresszuordnungen anzeigen'));
''')

    def test_numeric_order_is_applied_before_pagination_even_for_defaults(self):
        self.run_js(r'''
searchData = {'10001': {
  django: {addresses: [{id: 5, first_name: 'Ada', erp_ans_nr: 0, erp_asp_nr: 54, is_shipping: true}]},
  microtech: {addresses: [{ans_nr: 0, is_shipping: true, contacts: Array.from({length: 55}, (_, i) => ({
    asp_nr: i, first_name: i === 54 ? 'Ada' : i === 53 ? 'Grace' : 'Kontakt ' + i,
    is_default: i === 53,
  }))}]},
}};
const html = renderComparisonRow('10001');
assert.ok(html.includes('data-contact-id="49"'));
assert.ok(!html.includes('data-contact-id="54"'));
assert.ok(!html.includes('data-asp-nr="53"'));
assert.equal(addressComparisonGroups('10001').length,55);
assert.equal((html.match(/postal-person-check/g)||[]).length, 50);
searchData['10001'].django.addresses = [];
searchData['10001'].microtech.addresses[0].is_shipping = false;
const unlinked = renderComparisonRow('10001');
assert.equal((unlinked.match(/postal-person-check/g)||[]).length, 50);
showMoreAddressGroups({dataset:{erpNr:'10001'}});
assert.equal((elements.get('row-10001').outerHTML.match(/postal-person-check/g)||[]).length, 55);
assert.ok(!unlinked.includes('data-contact-id="53"'));
assert.ok(elements.get('row-10001').outerHTML.includes('data-contact-id="53"'));
''')

    def test_deletion_notice_is_scoped_to_marked_cards(self):
        self.run_js(r'''
const nr='10001';
searchData[nr]={
  shopware:{addresses:[{id:'a'},{id:'b'}]},
  django:{addresses:[{id:11,api_id:'a',erp_ans_nr:0,erp_asp_nr:0},{id:12,api_id:'b'}]},
  microtech:{addresses:[{ans_nr:0,contacts:[{asp_nr:0,is_default:true}]}]},
};
const marked=()=>[...renderComparisonRow(nr).matchAll(/<article [^>]+>[\s\S]*?<\/article>/g)]
  .map(m=>m[0]).filter(card=>card.includes('Adresse soll gelöscht werden'));
assert.equal(marked().length,0);
toggleAddr({checked:true,value:'11'},nr,'django');
assert.equal(marked().length,1);
assert.match(marked()[0],/data-system="django"[^>]*data-address-id="11"/);
assert.match(marked()[0],/address-delete-notice[\s\S]*<circle[\s\S]*<path/);
toggleAllAddr({checked:true},nr,'shopware');
assert.equal(marked().length,3);
toggleAddr({checked:false,value:'11'},nr,'django');
assert.ok(marked().every(card=>card.includes('data-system="shopware"')));
toggleAllAddr({checked:false},nr,'shopware');
assert.equal(marked().length,0);
assert.equal(networkCalls.length,0);
''')

    def test_only_secondary_addresses_can_be_marked_for_deletion(self):
        self.run_js(r'''
const nr = '60041';
const row = searchData[nr] = {
  shopware:{id:'shop',addresses:[{id:'a',is_shipping:true},{id:'b'},{id:'c'}]},
  django:{addresses:[
    {id:11,api_id:'a',erp_ans_nr:0,erp_asp_nr:0},
    {id:12,api_id:'b',is_invoice:true,erp_ans_nr:1,erp_asp_nr:0},
    {id:13,api_id:'c',erp_ans_nr:2,erp_asp_nr:0},
  ]},
  microtech:{addresses:[0,1,2].map(ans_nr=>({ans_nr,contacts:[
    {asp_nr:0,is_default:true},{asp_nr:1,is_default:false},
  ]}))},
};
let html = renderComparisonRow(nr);
for (const [sys,allowed,protectedId] of [['django','13','11'],['shopware','c','b']]) {
  const available = availableAddressIds(nr,sys);
  assert.equal(available.join(','),allowed);
  assert.equal(html.split('addr-cb-addr-group-60041-'+sys).length-1,1);
  toggleAddr({checked:true,value:protectedId},nr,sys);
  assert.equal(addressSelection(nr,sys).size,0);
  toggleAllAddr({checked:true},nr,sys);
  assert.equal([...addressSelection(nr,sys)].join(','),allowed);
}
assert.ok(!availableAddressIds(nr,'microtech').includes('0'));
assert.ok(!availableAddressIds(nr,'microtech').includes('1'));
assert.ok(html.includes('Alle Nebenadressen markieren'));
assert.ok(html.includes('0/1'));
assert.ok(html.includes('postal-person-check'));
row.microtech.addresses[2].is_shipping = true;
html = renderComparisonRow(nr);
assert.ok(!html.includes('Adresse soll gelöscht werden'));
assert.ok(!html.includes('addr-cb-addr-group-'));
assert.ok(!html.includes('Markierte löschen'));
assert.ok(!html.includes('Alle Nebenadressen markieren'));
assert.equal(addressSelection(nr,'django').size,0);
assert.equal(addressSelection(nr,'shopware').size,0);
addressSelection(nr,'django').add('11');
assert.throws(()=>buildDraftPlan(nr),/geschützt/);
assert.equal(networkCalls.length,0);
assert.equal(getConfirmCount(),0);
row.microtech.addresses[2].is_shipping = false;
toggleAllAddr({checked:true},nr,'django');
setNextResponse(async () => ({ok:true,json:async()=>({deleted:1})}));
confirmCustomerDraft=async ()=>'save';
await saveCustomerDraft(nr);
assert.equal(networkCalls.length,1);
assert.deepEqual([...networkCalls[0].body.address_ids],[13]);
''')

    def test_select_all_addresses_includes_hidden_pages_for_bridge_only(self):
        self.run_js(r'''
searchData = {'60041': {
  shopware: {addresses: []},
  django: {id: 44, addresses: Array.from({length: 120}, (_, index) => ({id: index + 1}))},
  microtech: {addresses: Array.from({length: 120}, (_, index) => ({
    ans_nr: index, contacts: [{asp_nr: 0}, {asp_nr: 1}],
  }))},
}};
let html = renderComparisonRow('60041');
assert.ok(html.includes('Alle Nebenadressen markieren'));
assert.ok(html.includes('0/120'));
toggleAllAddr({checked: true}, '60041', 'django');
assert.equal(selectedAddressIds.get('60041:django').size, 120);
assert.ok(!html.includes('del-btn-addr-group-60041-microtech'));
showMoreAddressGroups({dataset: {erpNr: '60041'}});
html = elements.get('row-60041').outerHTML;
assert.ok(html.includes('120/120'));
toggleAddr({checked: false, value: '70'}, '60041', 'django');
assert.equal(selectedAddressIds.get('60041:django').size, 119);
assert.ok(elements.get('row-60041').outerHTML.includes('119/120'));
''')

    def test_modal_close_invalidates_preview_without_starting_merge(self):
        self.run_js(r'''
openShopwareMergeModal();
swMergePreview = {selection: swMergeSelection(), data: {previewToken: 'discard-me'}};
closeShopwareMergeModal();
assert.equal(elements.get('sw-merge-modal').open, false);
assert.equal(swMergePreview, null);
await executeShopwareMerge();
assert.equal(networkCalls.length, 0);
assert.equal(stored.size, 0);
''')

    def test_failed_or_incomplete_preview_never_enables_merge(self):
        self.run_js(r'''
swMergePreview = {selection: swMergeSelection(), data: {previewToken: 'old'}};
fetch = async () => ({ok: true, json: async () => ({sourceId: 'a'.repeat(32), targetId: 'b'.repeat(32)})});
await loadShopwareMergePreview();
assert.equal(swMergePreview, null);
assert.equal(elements.get('sw-merge-btn').disabled, true);
assert.equal(elements.get('sw-merge-modal').open, true);
assert.ok(elements.get('sw-merge-preview').innerHTML.includes('Vergleichsdaten fehlen'));
await executeShopwareMerge();
assert.equal(stored.size, 0);
''')

    def test_busy_modal_blocks_dismissal_but_pending_can_be_reopened(self):
        self.run_js(r'''
openShopwareMergeModal();
setShopwareMergeBusy(true);
let prevented = false;
elements.get('sw-merge-modal').listeners.cancel({preventDefault: () => {prevented = true;}});
closeShopwareMergeModal();
assert.equal(prevented, true);
assert.equal(elements.get('sw-merge-modal').open, true);
setShopwareMergeBusy(false);
swMergePending = {operation_id: 'c'.repeat(32)};
showShopwareMergePending('Ergebnis unbekannt');
closeShopwareMergeModal();
assert.ok(swMergePending);
await loadShopwareMergePreview();
assert.equal(elements.get('sw-merge-modal').open, true);
assert.ok(elements.get('sw-merge-result').innerHTML.includes('Ergebnis unbekannt'));
assert.equal(networkCalls.length, 0);
''')

    def test_status_mismatching_selected_default_keeps_recovery(self):
        self.run_js(r'''
swMergePending = {action: 'execute', ...swMergeSelection(), operation_id: 'c'.repeat(32),
  preview_token: 'x', default_billing_address_id: 'd'.repeat(32)};
stored.set(swMergeStorageKey, JSON.stringify(swMergePending));
fetch = async () => ({ok: true, json: async () => ({status: 'merged',
  operationId: 'c'.repeat(32), sourceId: 'a'.repeat(32), targetId: 'b'.repeat(32),
  defaultBillingAddressId: 'f'.repeat(32), defaultShippingAddressId: 'e'.repeat(32),
  addressesMoved: 5, ordersMoved: 1, credentialsCopied: true,
})});
await checkShopwareMergeStatus();
assert.ok(swMergePending);
assert.equal(stored.size, 1);
assert.ok(elements.get('sw-merge-result').innerHTML.includes('passt nicht'));
''')

    def test_page_entrypoint_only_exposes_verified_shopware_merge(self):
        template = (Path(__file__).resolve().parents[1] / "templates/admin/customer_merge.html").read_text()
        entrypoint = template.split("function renderMergeSection()", 1)[1].split("/* ── Verified Shopware merge", 1)[0]

        self.assertIn("renderShopwareMergeSection();", entrypoint)
        self.assertIn("document.getElementById('merge-section').innerHTML = '';", entrypoint)
        self.assertNotIn("renderDjangoMergeSection", template)
        self.assertNotIn('id="merge-sw-orders"', template)
        self.assertNotIn("/admin/customer-merge/api/merge/", template)
        self.assertIn("Falscher Kunde – wird nach Prüfung gelöscht", template)
        self.assertIn("Richtiger Kunde – bleibt erhalten", template)

    def test_stale_preview_requires_new_preview_and_confirmation(self):
        self.run_js(r'''
const selection = swMergeSelection();
openShopwareMergeModal();
swMergePreview = {selection, data: {sourceId: selection.delete_sw_id, targetId: selection.keep_sw_id,
  credentialsCopied: true, addressesMoved: 5, ordersMoved: 1, previewToken: 'stale'}};
fetch = async () => ({ok: false, json: async () => ({error: 'Neue Vorschau erforderlich.',
  code: 'GC_MERGE_PREVIEW_STALE', uncertain: false})});
await executeShopwareMerge();
assert.equal(swMergePending, null);
assert.equal(swMergePreview, null);
assert.equal(stored.size, 0);
assert.equal(elements.get('sw-merge-btn').disabled, true);
assert.ok(elements.get('sw-merge-result').innerHTML.includes('erneut bestätigen'));
const confirms = getConfirmCount();
await executeShopwareMerge();
assert.equal(getConfirmCount(), confirms, 'No re-execution without a new authoritative preview');
''')

    def test_successful_status_clears_pending_and_rejects_other_target(self):
        self.run_js(r'''
openShopwareMergeModal();
swMergePending = {action: 'execute', ...swMergeSelection(), operation_id: 'c'.repeat(32), preview_token: 'x'};
stored.set(swMergeStorageKey, JSON.stringify(swMergePending));
assert.throws(() => completeShopwareMerge({operationId: swMergePending.operation_id,
  sourceId: swMergePending.delete_sw_id, targetId: 'f'.repeat(32)}));
assert.ok(swMergePending, 'Mismatch must retain the original operation for recovery');
completeShopwareMerge({operationId: swMergePending.operation_id, sourceId: swMergePending.delete_sw_id,
  targetId: swMergePending.keep_sw_id, addressesMoved: 5, ordersMoved: 501, credentialsCopied: true});
assert.equal(swMergePending, null);
assert.equal(stored.size, 0);
assert.ok(elements.get('sw-merge-result').innerHTML.includes('Passwort-Hash wurden gemeinsam'));
assert.equal(elements.get('sw-merge-modal').open, true, 'The success message remains visible briefly');
runScheduledTimers();
assert.equal(elements.get('sw-merge-modal').open, false);
assert.equal(getRefreshCount(), 1);
''')


class ShopwareCustomerAddressDeleteTest(SimpleTestCase):
    @patch("shopware.services.CustomerService")
    def test_default_addresses_are_not_deleted(self, customer_service_class):
        service = customer_service_class.return_value
        service.get_by_id.return_value = {
            "data": [{
                "id": "customer-id",
                "attributes": {
                    "defaultBillingAddressId": "billing-id",
                    "addresses": [{"id": "billing-id"}, {"id": "other-id"}],
                },
            }]
        }

        with self.assertRaisesMessage(ValueError, "Standard-Liefer"):
            ShopwareCustomerAddressService().delete_addresses(
                customer_id="customer-id", address_ids=["billing-id"]
            )

        service.request_delete.assert_not_called()

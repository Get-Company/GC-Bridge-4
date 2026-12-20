from unittest.mock import Mock, patch
from uuid import UUID

from django.contrib import admin
from django.test import RequestFactory, TestCase

from customer.models import Address, Customer
from customer.services.customer_merge import CustomerIdUpdateService, CustomerSyncDirectionService
from customer.views import customer_update_ids_api


CUSTOMER = "0196a3dfc5d670dc84590dfaf9078e19"
ADDRESS = "53de4ecb66cd522186401fd64a8fd0d4"
OTHER = "019752213763701a84dc1406c07a16d0"
NEW_ADDRESS = "019a5bbc4f9b70679f2f25b5371fbcea"


def dashed(value):
    return str(UUID(value)).upper()


class ShopwareIdentifierTest(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(erp_nr="46555", api_id=CUSTOMER)
        self.address = Address.objects.create(customer=self.customer, api_id=ADDRESS)
        self.service = CustomerIdUpdateService()
        self.shopware = self.enterContext(patch("shopware.services.CustomerService")).return_value

    def test_api_rejects_mixed_targets_swapped_and_missing_values_before_writing(self):
        for action, key, wrong_id, target, permission in (
            ("update_shopware_id", "customer_id", ADDRESS, self.customer.pk, "customer.change_customer"),
            ("update_shopware_address_id", "address_id", CUSTOMER, self.address.pk, "customer.change_address"),
        ):
            payload = {"action": action, key: target}
            for body in (
                payload, {**payload, "value": None}, {**payload, "value": wrong_id},
                {**payload, "customer_id": self.customer.pk, "address_id": self.address.pk, "value": ""},
                {**payload, key: True, "value": ""}, {**payload, key: -1, "value": ""},
            ):
                with self.subTest(body=body):
                    request = RequestFactory().post("/", data=body, content_type="application/json")
                    request.user = Mock()
                    self.assertEqual(customer_update_ids_api(request).status_code, 400)
            request = RequestFactory().post("/", data={**payload, "value": ""}, content_type="application/json")
            request.user = Mock()
            request.user.has_perm.return_value = False
            self.assertEqual(customer_update_ids_api(request).status_code, 403)
            request.user.has_perm.assert_called_once_with(permission)
        self.assert_unchanged()
        self.shopware.get_by_id.assert_not_called()

    def test_customer_corrected_without_changing_numbers_or_other_address_links(self):
        self.shopware.get_by_id.return_value = {
            "data": [{"id": dashed(OTHER), "customerNumber": "900012", "apiAlias": "customer"}],
            "total": 1,
        }
        result = self.service.update_shopware_id(self.customer.pk, f" {dashed(OTHER)} ")
        self.assertEqual(result["new_api_id"], OTHER)
        self.customer.refresh_from_db()
        self.address.refresh_from_db()
        self.assertEqual((self.customer.erp_nr, self.customer.api_id), ("46555", OTHER))
        self.assertEqual(self.address.api_id, ADDRESS)
        self.shopware.get_by_id.assert_called_once_with(OTHER)
        self.shopware.update_customer_number.assert_not_called()

    def test_json_api_address_checked_against_normalized_parent(self):
        self.customer.api_id = dashed(CUSTOMER)
        self.customer.save()
        self.shopware.get_by_id.return_value = {
            "data": [{
                "type": "customer",
                "id": CUSTOMER,
                "attributes": {"addresses": {"data": [{
                    "type": "customer_address", "id": dashed(OTHER),
                    "attributes": {"customerId": dashed(CUSTOMER)},
                }]}},
            }],
            "meta": {"total": 1},
        }
        self.service.update_shopware_address_id(self.address.pk, dashed(OTHER))
        self.address.refresh_from_db()
        self.assertEqual(self.address.api_id, OTHER)
        self.shopware.get_by_id.assert_called_once_with(CUSTOMER)

    def test_empty_input_only_removes_the_explicit_link(self):
        self.service.update_shopware_id(self.customer.pk, " ")
        self.customer.refresh_from_db()
        self.address.refresh_from_db()
        self.assertEqual(self.customer.api_id, "")
        self.assertEqual(self.address.api_id, ADDRESS)
        self.service.update_shopware_address_id(self.address.pk, "")
        self.address.refresh_from_db()
        self.assertEqual(self.address.api_id, "")
        self.shopware.get_by_id.assert_not_called()

    def test_invalid_inputs_never_clear_or_request_a_mapping(self):
        for value in (None, False, 123, "1234", "z" * 32, "-" + OTHER, OTHER[:16] + "-" + OTHER[16:]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Kunden-ID"):
                    self.service.update_shopware_id(self.customer.pk, value)
                with self.assertRaisesRegex(ValueError, "Adress-ID"):
                    self.service.update_shopware_address_id(self.address.pk, value)
        self.shopware.get_by_id.assert_not_called()
        self.assert_unchanged()

    def test_swapped_local_ids_rejected_even_with_dashes(self):
        with self.assertRaisesRegex(ValueError, "Adress-ID"):
            self.service.update_shopware_id(self.customer.pk, dashed(ADDRESS))
        with self.assertRaisesRegex(ValueError, "Kunden-ID"):
            self.service.update_shopware_address_id(self.address.pk, dashed(CUSTOMER))
        self.shopware.get_by_id.assert_not_called()
        self.assert_unchanged()

    def test_legacy_mappings_block_double_assignment_even_on_another_customer(self):
        other = Customer.objects.create(erp_nr="12754", api_id=f" {dashed(OTHER)} ")
        with self.assertRaisesRegex(ValueError, "bereits"):
            self.service.update_shopware_id(self.customer.pk, OTHER)
        with self.assertRaisesRegex(ValueError, "Kunden-ID"):
            self.service.update_shopware_address_id(self.address.pk, OTHER)
        other.api_id = ""
        other.save()
        Address.objects.create(customer=other, api_id=dashed(OTHER))
        with self.assertRaisesRegex(ValueError, "bereits"):
            self.service.update_shopware_address_id(self.address.pk, OTHER)
        with self.assertRaisesRegex(ValueError, "Adress-ID"):
            self.service.update_shopware_id(self.customer.pk, OTHER)
        self.shopware.get_by_id.assert_not_called()
        self.assert_unchanged()

    def test_doubly_linked_shopware_customer_is_ambiguous_for_address(self):
        Customer.objects.create(erp_nr="12754", api_id=dashed(CUSTOMER))
        with self.assertRaisesRegex(ValueError, "mehreren"):
            self.service.update_shopware_address_id(self.address.pk, OTHER)
        self.shopware.get_by_id.assert_not_called()
        self.assert_unchanged()

    def test_missing_or_invalid_local_customer_id_blocks_address_link(self):
        for parent_id in ("", "broken"):
            with self.subTest(value=parent_id):
                self.customer.api_id = parent_id
                self.customer.save()
                with self.assertRaisesRegex(ValueError, "Kunden-ID"):
                    self.service.update_shopware_address_id(self.address.pk, OTHER)
        self.shopware.get_by_id.assert_not_called()
        self.address.refresh_from_db()
        self.assertEqual(self.address.api_id, ADDRESS)

    def test_both_endpoints_reject_unverified_customer_even_when_address_is_present(self):
        valid = {"id": CUSTOMER, "customerNumber": "99999", "addresses": [{"id": OTHER}]}
        for response in (
            None, [], {}, {"data": []}, {"data": valid}, {"data": [None]}, {"data": [valid, valid]},
            {"data": [valid], "total": 2}, {"data": [valid], "meta": {"total": 0}},
            {"data": [valid], "total": True},
            {"data": [valid], "errors": [{"detail": "unknown"}]},
            {"data": [{"customerNumber": "99999", "addresses": [{"id": OTHER}]}]},
            {"data": [{"id": CUSTOMER, "addresses": [{"id": OTHER}]}]},
            {"data": [{**valid, "id": ADDRESS}]}, {"data": [{**valid, "attributes": "invalid"}]},
            {"data": [{**valid, "attributes": {"id": ADDRESS}}]},
            {"data": [{**valid, "attributes": {"addresses": []}}]},
            {"data": [{**valid, "customerNumber": []}]},
            {"data": [{**valid, "attributes": {"customerNumber": "10000"}}]},
            {"data": [{**valid, "type": "customer", "customerNumber": {}}]},
            {"data": [{**valid, "type": "customer_address"}]},
            {"data": [{**valid, "apiAlias": "order_customer"}]},
            {"data": [{**valid, "type": "customer", "attributes": {"type": "customer_address"}}]},
        ):
            with self.subTest(response=response):
                self.shopware.get_by_id.return_value = response
                with self.assertRaises(ValueError):
                    self.service.update_shopware_id(self.customer.pk, CUSTOMER)
                with self.assertRaises(ValueError):
                    self.service.update_shopware_address_id(self.address.pk, OTHER)
                self.assert_unchanged()

    def test_unrelated_or_ambiguous_remote_address_is_rejected(self):
        for addresses in (
            None, {}, [], [{"id": ADDRESS}], [{"id": OTHER}, {"id": dashed(OTHER)}],
            [{"id": OTHER, "customerId": ADDRESS}], [{"id": OTHER, "attributes": {"customerId": ADDRESS}}],
            [{"id": OTHER, "customerId": CUSTOMER, "attributes": {"customerId": ADDRESS}}],
            [{"id": OTHER, "type": "customer"}], [{"id": OTHER, "apiAlias": "order_address"}],
            [{"id": OTHER, "customerNumber": "12345"}],
            [{"id": OTHER, "relationships": {"customer": {"data": {"type": "customer", "id": ADDRESS}}}}],
            [{"id": OTHER, "attributes": {"id": ADDRESS}}],
        ):
            with self.subTest(addresses=addresses):
                self.shopware.get_by_id.return_value = {
                    "data": [{"id": CUSTOMER, "type": "customer", "addresses": addresses}],
                }
                with self.assertRaises(ValueError):
                    self.service.update_shopware_address_id(self.address.pk, OTHER)
                self.assert_unchanged()

    def test_connection_failure_never_commits_or_leaks_response_details(self):
        self.shopware.get_by_id.side_effect = RuntimeError("sensitive content")
        for update, pk in (
            (self.service.update_shopware_id, self.customer.pk),
            (self.service.update_shopware_address_id, self.address.pk),
        ):
            with self.assertRaises(ValueError) as raised:
                update(pk, OTHER)
            self.assertNotIn("sensitive content", str(raised.exception))
            self.assert_unchanged()

    def test_existing_swapped_customer_id_cannot_be_used_to_create_a_shopware_address(self):
        response = {"data": [{"id": CUSTOMER, "customerNumber": "46555", "addresses": []}]}
        self.shopware.get_by_id.return_value = response
        self.shopware.get_by_customer_number.return_value = response
        self.address.api_id = dashed(CUSTOMER)
        self.address.save()
        sync = CustomerSyncDirectionService()
        with self.assertRaises(ValueError):
            sync.export_django_address(erp_nr="46555", django_address_id=self.address.pk)
        with self.assertRaises(ValueError):
            sync.sync("46555", "django_to_shopware")
        self.shopware.request_post.assert_not_called()
        self.shopware.request_patch.assert_not_called()
        self.shopware.update_customer_number.assert_not_called()

    def test_bulk_sync_stops_before_auto_linking_wrong_entity_or_foreign_address(self):
        self.customer.api_id = ""
        self.customer.save()
        for data in (
            {"id": ADDRESS, "customerNumber": "46555", "type": "customer_address", "addresses": []},
            {"id": CUSTOMER, "customerNumber": "46555", "addresses": [{"id": CUSTOMER}]},
            {"id": CUSTOMER, "customerNumber": "46555", "addresses": [{"id": ADDRESS, "customerId": OTHER}]},
            {"id": CUSTOMER, "customerNumber": "99999", "addresses": []},
        ):
            self.shopware.get_by_customer_number.return_value = {"data": [data]}
            for direction in ("django_to_shopware", "shopware_to_django"):
                with self.subTest(data=data, direction=direction), self.assertRaises(ValueError):
                    CustomerSyncDirectionService().sync("46555", direction)
                self.customer.refresh_from_db()
                self.address.refresh_from_db()
                self.assertEqual(self.customer.api_id, "")
                self.assertEqual(self.address.api_id, ADDRESS)
        self.shopware.request_post.assert_not_called()
        self.shopware.request_patch.assert_not_called()
        self.shopware.update_customer_number.assert_not_called()

    def assert_unchanged(self):
        self.customer.refresh_from_db()
        self.address.refresh_from_db()
        self.assertEqual(self.customer.api_id, CUSTOMER)
        self.assertEqual(self.address.api_id, ADDRESS)


class ShopwareIdentifierAdminTest(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(erp_nr="46555", api_id=CUSTOMER)
        self.address = Address.objects.create(customer=self.customer, api_id=ADDRESS)
        self.customer_form = admin.site._registry[Customer].form
        self.address_form = admin.site._registry[Address].form
        self.shopware = self.enterContext(patch("shopware.services.CustomerService")).return_value

    def test_editing_unrelated_fields_or_unlinking_never_requires_shopware(self):
        customer = self.customer_form(
            {"erp_nr": "46555", "api_id": CUSTOMER, "name": "Kosmo-Data"}, instance=self.customer,
        )
        address = self.address_form(
            {"customer": self.customer.pk, "api_id": ADDRESS, "city": "Würzburg"}, instance=self.address,
        )
        for form in (customer, address):
            self.assertTrue(form.is_valid(), form.errors)
            form.save()
        clear = self.customer_form({"erp_nr": "46555", "api_id": ""}, instance=self.customer)
        self.assertTrue(clear.is_valid(), clear.errors)
        self.assertEqual(clear.save().api_id, "")
        self.shopware.get_by_id.assert_not_called()

    def test_admin_rejects_swapped_ids_before_saving(self):
        forms = (
            self.customer_form({"erp_nr": "46555", "api_id": dashed(ADDRESS)}, instance=self.customer),
            self.address_form({"customer": self.customer.pk, "api_id": CUSTOMER}, instance=self.address),
        )
        for form in forms:
            self.assertFalse(form.is_valid())
            self.assertIn("api_id", form.errors)
        self.shopware.get_by_id.assert_not_called()

    def test_new_records_cannot_bypass_validation_by_copying_initial_values(self):
        self.shopware.get_by_id.return_value = {"data": []}
        forms = (
            self.customer_form({"erp_nr": "12754", "api_id": OTHER}, initial={"api_id": OTHER}),
            self.address_form({"customer": self.customer.pk, "api_id": OTHER}, initial={"api_id": OTHER}),
        )
        for form in forms:
            self.assertFalse(form.is_valid())
            self.assertIn("api_id", form.errors)
        self.assertEqual(self.shopware.get_by_id.call_count, 2)

    def test_new_address_and_edited_customer_save_canonical_ids(self):
        self.shopware.get_by_id.return_value = {"data": [{"id": OTHER, "customerNumber": "900012"}]}
        form = self.customer_form({"erp_nr": "46555", "api_id": dashed(OTHER)}, instance=self.customer)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().api_id, OTHER)
        self.shopware.get_by_id.return_value = {"data": [{
            "id": OTHER, "customerNumber": "900012",
            "addresses": [{"id": NEW_ADDRESS, "customerId": OTHER}],
        }]}
        form = self.address_form({"customer": self.customer.pk, "api_id": dashed(NEW_ADDRESS)})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().api_id, NEW_ADDRESS)

    def test_new_owner_must_have_the_same_address_even_when_address_id_is_unchanged(self):
        other = Customer.objects.create(erp_nr="12754", api_id=OTHER)
        self.shopware.get_by_id.return_value = {"data": [{"id": OTHER, "customerNumber": "12754", "addresses": []}]}
        form = self.address_form({"customer": other.pk, "api_id": ADDRESS}, instance=self.address)
        self.assertFalse(form.is_valid())
        self.assertIn("api_id", form.errors)
        self.shopware.get_by_id.assert_called_once_with(OTHER)
        self.address.refresh_from_db()
        self.assertEqual(self.address.customer_id, self.customer.pk)


class ShopwareIdentifierImportTest(TestCase):
    def setUp(self):
        self.shopware = self.enterContext(patch("shopware.services.CustomerService")).return_value
        self.customer = {
            "id": CUSTOMER, "customerNumber": "900012", "apiAlias": "customer",
            "defaultShippingAddressId": dashed(ADDRESS),
            "addresses": [{"id": ADDRESS, "customerId": CUSTOMER, "apiAlias": "customer_address", "city": "Bonn"}],
        }

    def import_address(self):
        return CustomerSyncDirectionService().import_shopware_address(
            shopware_customer_id=dashed(CUSTOMER), shopware_address_id=dashed(ADDRESS),
        )

    def test_import_never_writes_ambiguous_mistyped_or_foreign_data(self):
        for rows in (
            [self.customer, self.customer],
            [{**self.customer, "type": "customer_address"}],
            [{**self.customer, "id": OTHER}],
            [{**self.customer, "addresses": [{"id": ADDRESS, "type": "customer"}]}],
            [{**self.customer, "addresses": [{"id": ADDRESS, "customerId": OTHER}]}],
            [{**self.customer, "addresses": [{"id": ADDRESS}, {"id": dashed(ADDRESS)}]}],
        ):
            with self.subTest(rows=rows):
                self.shopware.get_by_id.return_value = {"data": rows}
                with self.assertRaises(ValueError):
                    self.import_address()
                self.assertFalse(Customer.objects.exists())
                self.assertFalse(Address.objects.exists())

    def test_import_reuses_dashed_ids_and_preserves_intentionally_different_customer_number(self):
        owner = Customer.objects.create(erp_nr="46555", api_id=dashed(CUSTOMER))
        existing = Address.objects.create(customer=owner, api_id=dashed(ADDRESS))
        self.shopware.get_by_id.return_value = {"data": [self.customer]}
        result = self.import_address()
        self.assertEqual(result["address_id"], existing.pk)
        self.assertFalse(result["customer_created"])
        owner.refresh_from_db()
        existing.refresh_from_db()
        self.assertEqual((owner.erp_nr, owner.api_id), ("46555", CUSTOMER))
        self.assertEqual((existing.api_id, existing.city), (ADDRESS, "Bonn"))
        self.assertTrue(existing.is_shipping)
        self.shopware.get_by_id.assert_called_once_with(CUSTOMER)

    def test_foreign_mapped_address_prevents_local_customer_creation(self):
        owner = Customer.objects.create(erp_nr="46555", api_id=OTHER)
        Address.objects.create(customer=owner, api_id=dashed(ADDRESS))
        self.shopware.get_by_id.return_value = {"data": [self.customer]}
        with self.assertRaisesRegex(ValueError, "bereits"):
            self.import_address()
        self.assertEqual(Customer.objects.count(), 1)

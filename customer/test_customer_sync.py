from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase

from customer.models import Address, Customer
from customer.services.customer_sync import CustomerSyncService
from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService


class OrderAddressRetentionTest(SimpleTestCase):
    @patch("orders.models.Order.objects.filter")
    def test_microtech_refresh_keeps_addresses_used_by_orders(self, orders):
        customer = MagicMock()
        billing = MagicMock()
        shipping = MagicMock()
        billing.values_list.return_value = [1035]
        shipping.values_list.return_value = [1032]
        orders.side_effect = [billing, shipping]
        customer.addresses.exclude.return_value.count.return_value = 1

        deleted = CustomerSyncService._delete_stale_addresses(customer, [1040])

        self.assertEqual(deleted, 1)
        customer.addresses.exclude.assert_called_once_with(pk__in={1032, 1035, 1040})
        customer.addresses.exclude.return_value.delete.assert_called_once_with()


class CustomerSyncContactBatchTest(SimpleTestCase):
    def test_graphql_contacts_are_grouped_with_their_default_flag(self):
        grouped = CustomerSyncService()._load_contacts_by_address(customer={
            "customerNumber": "36415",
            "addresses": [
                {"addressSubNumber": 4, "contacts": [
                    {"contactNumber": 1, "firstName": "Ada", "lastName": "Lovelace", "isDefault": False},
                    {"contactNumber": 2, "firstName": "Grace", "lastName": "Hopper", "isDefault": True},
                ]},
                {"addressSubNumber": 9, "contacts": [
                    {"contactNumber": 1, "firstName": "Edsger", "lastName": "Dijkstra", "isDefault": True},
                ]},
            ],
        })

        self.assertEqual([contact["asp_nr"] for contact in grouped[4]], [1, 2])
        self.assertEqual([contact["is_default"] for contact in grouped[4]], [False, True])
        self.assertEqual(grouped[9][0]["last_name"], "Dijkstra")


class CustomerSyncDefaultContactTest(TestCase):
    def _sync(self, contacts, *, name1="Testfirma", name2=""):
        erp = MagicMock(spec=["request_customer"])
        erp.request_customer.return_value = {"customer": {
            "customerNumber": "36415", "erpAddressNumber": 36415,
            "name1": name1, "name2": name2, "email": "office@example.org",
            "defaultShippingAddressNumber": 0, "defaultBillingAddressNumber": 0,
            "addresses": [{
                "addressNumber": 36415, "addressSubNumber": 0,
                "name1": name1, "name2": name2, "email": "postal@example.org",
                "street": "Testweg 1", "zipCode": "12345", "city": "Musterstadt", "country": "DE",
                "contacts": contacts,
            }],
        }}
        result = CustomerSyncService().sync_from_microtech("36415", erp=erp)
        erp.request_customer.assert_called_once_with("36415")
        return result

    def test_only_selected_contact_receives_default_roles_and_old_flags_are_repaired(self):
        customer = Customer.objects.create(erp_nr="36415", name="Testfirma")
        Address.objects.create(
            customer=customer, erp_ans_id=20, erp_ans_nr=0, erp_asp_id=101, erp_asp_nr=1,
            first_name="Ada", is_shipping=True, is_invoice=True,
        )
        Address.objects.create(
            customer=customer, erp_ans_id=20, erp_ans_nr=0, erp_asp_id=102, erp_asp_nr=2,
            first_name="Grace", is_shipping=True, is_invoice=True,
        )

        customer = self._sync([
            {"contactNumber": 1, "firstName": "Ada", "isDefault": False},
            {"contactNumber": 2, "firstName": "Grace", "isDefault": True},
        ])

        rows = list(customer.addresses.order_by("erp_asp_nr"))
        self.assertEqual([row.erp_asp_nr for row in rows], [1, 2])
        self.assertEqual([(row.is_shipping, row.is_invoice) for row in rows], [(False, False), (True, True)])
        self.assertEqual(customer.shipping_address.erp_asp_nr, 2)
        self.assertEqual([(row.erp_ans_id, row.erp_asp_id) for row in rows], [(20, 101), (20, 102)])

    def test_ambiguous_remote_defaults_do_not_select_an_arbitrary_contact(self):
        customer = self._sync([
            {"contactNumber": 1, "firstName": "Ada", "isDefault": True},
            {"contactNumber": 2, "firstName": "Grace", "isDefault": True},
        ])

        self.assertEqual(customer.addresses.count(), 2)
        self.assertFalse(customer.addresses.filter(is_shipping=True).exists())
        self.assertFalse(customer.addresses.filter(is_invoice=True).exists())
        with self.assertRaisesRegex(ValueError, "no unique shipping contact selected"):
            CustomerUpsertMicrotechService().upsert_customer(customer)

    def test_shared_erp_contact_keeps_distinct_shopware_role_rows(self):
        customer = Customer.objects.create(erp_nr="36415", name="Testfirma")
        billing = Address.objects.create(
            customer=customer, api_id="b" * 32, erp_ans_nr=0, erp_asp_nr=1,
            is_invoice=True,
        )
        shipping = Address.objects.create(
            customer=customer, api_id="c" * 32, erp_ans_nr=0, erp_asp_nr=1,
            is_shipping=True,
        )

        customer = self._sync([
            {"contactNumber": 1, "firstName": "Ada", "isDefault": True},
        ])

        self.assertEqual(customer.addresses.count(), 2)
        self.assertEqual(list(customer.addresses.filter(is_invoice=True).values_list("pk", flat=True)), [billing.pk])
        self.assertEqual(list(customer.addresses.filter(is_shipping=True).values_list("pk", flat=True)), [shipping.pk])
        billing.refresh_from_db()
        shipping.refresh_from_db()
        self.assertEqual(billing.api_id, "b" * 32)
        self.assertEqual(shipping.api_id, "c" * 32)

    def test_company_from_microtech_name2_when_name1_is_firma(self):
        customer = self._sync([], name1="Firma", name2="Kosmo-Data GmbH")
        self.assertEqual(customer.company, "Kosmo-Data GmbH")

    def test_existing_shopware_company_is_preserved(self):
        Customer.objects.create(erp_nr="36415", company="Shopware GmbH")
        customer = self._sync([], name1="Firma", name2="Microtech GmbH")
        self.assertEqual(customer.company, "Shopware GmbH")

    def test_graphql_preserves_ids_and_uses_contact_mail_and_postal_company(self):
        Customer.objects.create(erp_nr="36415", company="Firma", erp_id=435)
        customer = self._sync([
            {"contactNumber": 0, "firstName": "Ada", "isDefault": True, "email": "ada@example.org"},
            {"contactNumber": 1, "firstName": "Grace", "isDefault": False},
        ], name1="Firma", name2="Test GmbH")
        self.assertEqual(customer.erp_id, 435)
        self.assertEqual(customer.name, "Test GmbH")
        self.assertEqual(customer.company, "Test GmbH")
        self.assertEqual(customer.billing_address.erp_asp_nr, 0)
        self.assertEqual(customer.billing_address.company, "Test GmbH")
        self.assertEqual(customer.billing_address.email, "ada@example.org")
        self.assertEqual(customer.addresses.get(erp_asp_nr=1).email, "postal@example.org")
        self.assertIsNone(customer.billing_address.erp_ans_id)
        self.assertIsNone(customer.billing_address.erp_asp_id)

    def test_ambiguous_shared_shopware_role_never_uses_database_order(self):
        customer = Customer.objects.create(erp_nr="36415")
        for letter in ("a", "b"):
            customer.addresses.create(
                api_id=letter * 32, erp_ans_nr=0, erp_asp_nr=0, is_shipping=True,
            )
        self._sync([{"contactNumber": 0, "isDefault": True}])
        self.assertEqual(customer.addresses.count(), 2)
        self.assertFalse(customer.addresses.filter(is_shipping=True).exists())
        self.assertFalse(customer.addresses.filter(is_invoice=True).exists())

    def test_partial_or_malformed_snapshot_never_removes_local_mappings(self):
        customer = Customer.objects.create(erp_nr="36415", name="Original")
        local = customer.addresses.create(api_id="a" * 32, erp_nr=36415, erp_ans_nr=2, erp_asp_nr=0, is_invoice=True)
        erp = MagicMock(spec=["request_customer"])
        contact = {"contactNumber": 0, "isDefault": True}
        for rows in (
            None, [{"addressSubNumber": 2}], [{"addressSubNumber": 2, "contacts": None}],
            [{"addressSubNumber": 2, "contacts": [contact, contact]}],
            [{"addressSubNumber": 2, "contacts": [{**contact, "addressSubNumber": 4}]}],
            [{"addressSubNumber": 0.5, "contacts": [contact]}],
            [{"addressSubNumber": 2, "contacts": [{**contact, "contactNumber": True}]}],
            [{"addressSubNumber": 2, "contacts": [{**contact, "isDefault": "false"}]}],
            [{"addressSubNumber": 2, "contacts": [{"contactNumber": 0}]}],
        ):
            erp.request_customer.return_value = {"customer": {
                "customerNumber": "36415", "name1": "Wrong", "addresses": rows,
            }}
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                CustomerSyncService().sync_from_microtech("36415", erp=erp)
        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original")
        erp.request_customer.return_value = {"customer": {"customerNumber": "36415", "addresses": []}}
        CustomerSyncService().sync_from_microtech("36415", erp=erp)
        self.assertEqual(customer.billing_address, local)
        self._sync([{"contactNumber": 0, "isDefault": True}])
        self.assertTrue(customer.addresses.filter(pk=local.pk, api_id=local.api_id, erp_ans_nr=2).exists())

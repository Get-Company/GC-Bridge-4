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
        erp = MagicMock()
        erp.request_customer.return_value = {"customer": {
            "customerNumber": "36415",
            "addresses": [{"addressSubNumber": 0, "contacts": contacts}],
        }}
        address_dataset = MagicMock()
        address_dataset.find.return_value = True
        address_dataset.get_field.side_effect = {
            "AdrNr": "36415", "Na1": name1, "Na2": name2, "EMail1": "", "AdrId": 10,
            "ReAnsNr": 0, "LiAnsNr": 0,
        }.get
        postal_dataset = MagicMock()
        postal_dataset.set_range.return_value = True
        postal_dataset.range_eof.side_effect = [False, True]
        postal_dataset.get_field.side_effect = {
            "ID": 20, "AnsNr": 0, "Na1": "Testfirma", "Na2": "", "Na3": "",
            "Str": "Testweg 1", "PLZ": "12345", "Ort": "Musterstadt", "Land": "DE",
            "EMail1": "", "Tel1": "",
        }.get
        with patch("customer.services.customer_sync.MicrotechAdresseService", return_value=address_dataset), patch(
            "customer.services.customer_sync.MicrotechAnschriftService", return_value=postal_dataset
        ):
            return CustomerSyncService().sync_from_microtech("36415", erp=erp)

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

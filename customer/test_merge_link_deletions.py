import json
from unittest.mock import Mock, patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from customer.models import Address, Customer
from customer.views import customer_update_ids_api


class MergeLinkDeletionTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username="merge-editor")
        self.user.has_perm = Mock(return_value=True)
        self.customer = Customer.objects.create(erp_nr="31560")
        self.main = self.customer.addresses.create(
            erp_ans_nr=0, erp_asp_nr=1, is_shipping=True, is_invoice=True,
        )
        self.extra = self.customer.addresses.create(erp_ans_nr=0, erp_asp_nr=0)
        self.link = {
            "address_id": self.main.pk, "previous": {"api_id": "", "ans_nr": 0, "asp_nr": 1},
            "api_id": "a" * 32, "ans_nr": 0, "asp_nr": 1,
        }
        self.remove = {"address_id": self.extra.pk, "previous": {"api_id": "", "ans_nr": 0, "asp_nr": 0}}

    def submit(self, deletions):
        request = RequestFactory().post("/admin/customer-merge/api/update-ids/", {
            "action": "save_address_link_batch", "customer_id": self.customer.pk,
            "changes": [self.link], "deletions": deletions,
        }, content_type="application/json")
        request.user = self.user
        return customer_update_ids_api(request)

    @patch("customer.views._backfill_orders_after_mapping", return_value={})
    def test_different_contact_survives_linking_the_standard_address(self, backfill):
        self.assertEqual(self.submit([]).status_code, 200)
        self.extra.refresh_from_db()
        self.main.refresh_from_db()
        self.assertEqual(self.main.api_id, self.link["api_id"])
        self.assertEqual(self.extra.erp_asp_nr, 0)
        backfill.assert_called_once_with(self.main.pk)

    @patch("customer.views._backfill_orders_after_mapping", return_value={})
    def test_only_the_reviewed_secondary_address_is_removed(self, backfill):
        self.extra.erp_asp_nr = 1
        self.extra.save()
        self.remove["previous"]["asp_nr"] = 1
        self.assertEqual(self.submit([]).status_code, 400)
        self.assertEqual(self.submit([self.remove]).status_code, 200)
        self.main.refresh_from_db()
        self.assertEqual(self.main.api_id, self.link["api_id"])
        self.assertTrue(self.main.is_shipping and self.main.is_invoice)
        self.assertFalse(Address.objects.filter(pk=self.extra.pk).exists())
        self.assertEqual(json.loads(LogEntry.objects.get().change_message)["deleted_addresses"], [self.remove])
        backfill.assert_called_once_with(self.main.pk)

    def test_late_shopware_collision_rolls_back_deletion(self):
        other = Customer.objects.create(erp_nr="45631")
        other.addresses.create(api_id=self.link["api_id"])
        response = self.submit([self.remove])
        self.assertEqual(response.status_code, 400)
        self.assertIn("bereits vergeben", json.loads(response.content)["error"])
        self.extra.refresh_from_db()
        self.main.refresh_from_db()
        self.assertEqual(self.main.api_id, "")
        self.assertFalse(LogEntry.objects.exists())

    def test_rejects_stale_foreign_repeated_or_protected_deletions(self):
        foreign = Customer.objects.create(erp_nr="45631").addresses.create(erp_ans_nr=0, erp_asp_nr=0)
        for invalid in (
            [dict(self.remove, previous={})], [self.remove, self.remove],
            [self.remove, dict(self.remove, address_id=foreign.pk)],
            [self.remove, {"address_id": self.main.pk, "previous": self.link["previous"]}],
        ):
            self.assertEqual(self.submit(invalid).status_code, 400)
        self.extra.is_invoice = True
        self.extra.save()
        response = self.submit([self.remove])
        self.assertEqual(response.status_code, 400)
        self.assertIn("geschützt", json.loads(response.content)["error"])
        self.assertEqual(Address.objects.count(), 3)

    def test_change_permission_alone_cannot_delete(self):
        self.user.has_perm.side_effect = lambda name: name == "customer.change_address"
        self.assertEqual(self.submit([self.remove]).status_code, 403)
        self.assertEqual(self.customer.addresses.count(), 2)

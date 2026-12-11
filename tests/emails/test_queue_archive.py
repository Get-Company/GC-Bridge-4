from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from emails.models import EmailCampaign, EmailCampaignQueueEntry
from newsletter.models import NewsletterRecipient


class EmailQueueArchiveTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="queue-archive-admin", password="test-password"
        )
        self.client.force_login(self.user)
        self.campaign = EmailCampaign.objects.create(internal_title="Archivtest")

    def create_entry(self, suffix, status, *, sent_at=None):
        recipient = NewsletterRecipient.objects.create(
            shopware_id=f"archive-{suffix}", email=f"{suffix}@example.com"
        )
        return EmailCampaignQueueEntry.objects.create(
            campaign=self.campaign,
            recipient=recipient,
            email=recipient.email,
            status=status,
            sent_at=sent_at,
            rendered_html=f"<p>{suffix}</p>",
        )

    def test_sent_entries_move_to_read_only_archive_without_losing_data(self):
        now = timezone.now()
        older = self.create_entry("older", EmailCampaignQueueEntry.Status.SENT, sent_at=now - timedelta(days=1))
        newer = self.create_entry("newer", EmailCampaignQueueEntry.Status.SENT, sent_at=now)
        active = [
            self.create_entry(status, status)
            for status in (
                EmailCampaignQueueEntry.Status.QUEUED,
                EmailCampaignQueueEntry.Status.SENDING,
                EmailCampaignQueueEntry.Status.FAILED,
                EmailCampaignQueueEntry.Status.CANCELLED,
            )
        ]

        queue = self.client.get(reverse("admin:emails_emailcampaignqueueentry_changelist"))
        archive = self.client.get(reverse("admin:emails_archivedemailcampaignqueueentry_changelist"))

        self.assertEqual(queue.status_code, 200)
        self.assertEqual(archive.status_code, 200)
        self.assertEqual([entry.pk for entry in queue.context["cl"].result_list], [entry.pk for entry in reversed(active)])
        self.assertEqual([entry.pk for entry in archive.context["cl"].result_list], [newer.pk, older.pk])
        self.assertEqual(EmailCampaignQueueEntry.objects.count(), 6)
        self.assertEqual(
            archive.context["cl"].result_list[0].rendered_html,
            "<p>newer</p>",
        )

        detail_url = reverse("admin:emails_archivedemailcampaignqueueentry_change", args=[newer.pk])
        detail = self.client.get(detail_url)
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "newer@example.com")
        self.assertEqual(self.client.post(detail_url, {"status": "queued"}).status_code, 403)
        newer.refresh_from_db()
        self.assertEqual(newer.status, EmailCampaignQueueEntry.Status.SENT)

    def test_staff_with_queue_view_permission_can_read_archive(self):
        viewer = get_user_model().objects.create_user(
            username="queue-archive-viewer", password="test-password", is_staff=True
        )
        viewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="emails",
                codename="view_emailcampaignqueueentry",
            )
        )
        self.create_entry("sent", EmailCampaignQueueEntry.Status.SENT, sent_at=timezone.now())
        self.client.force_login(viewer)

        response = self.client.get(reverse("admin:emails_archivedemailcampaignqueueentry_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["cl"].result_list), 1)

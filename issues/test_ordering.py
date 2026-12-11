from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue, IssueMessage


class IssueListOrderingTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            id=1, username="issue-list-admin", password="test-password"
        )
        self.client.force_login(self.user)

    def test_list_uses_latest_reply_and_allows_reverse_sorting(self):
        now = timezone.now()
        replied = Issue.objects.create(title="Älteres Issue mit neuer Antwort")
        newer = Issue.objects.create(title="Neueres Issue ohne Antwort")
        earlier_reply = Issue.objects.create(title="Issue mit älterer Antwort")
        Issue.objects.filter(pk=replied.pk).update(created_at=now - timedelta(days=4))
        Issue.objects.filter(pk=newer.pk).update(created_at=now - timedelta(days=2))
        Issue.objects.filter(pk=earlier_reply.pk).update(created_at=now - timedelta(days=3))

        old_message = IssueMessage.objects.create(issue=replied, author=self.user, text="Erste Antwort")
        latest_message = IssueMessage.objects.create(issue=replied, author=self.user, text="Neue Antwort")
        other_message = IssueMessage.objects.create(issue=earlier_reply, author=self.user, text="Ältere Antwort")
        initial_message = IssueMessage.objects.create(
            issue=newer, author=self.user, text="Anfangsnachricht", is_initial=True
        )
        IssueMessage.objects.filter(pk=old_message.pk).update(created_at=now - timedelta(days=3))
        IssueMessage.objects.filter(pk=latest_message.pk).update(created_at=now - timedelta(hours=1))
        IssueMessage.objects.filter(pk=other_message.pk).update(created_at=now - timedelta(days=1))
        IssueMessage.objects.filter(pk=initial_message.pk).update(created_at=now + timedelta(days=1))

        url = reverse("admin:issues_issue_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [issue.pk for issue in response.context["cl"].result_list],
            [replied.pk, earlier_reply.pk, newer.pk],
        )
        self.assertContains(response, "Zuletzt beantwortet am")
        self.assertEqual(
            response.context["cl"].result_list[0].last_answered_at,
            now - timedelta(hours=1),
        )
        self.assertIsNone(response.context["cl"].result_list[2].last_answered_at)

        ascending = self.client.get(url, {"o": "7"})
        self.assertEqual(ascending.status_code, 200)
        self.assertEqual(
            [issue.pk for issue in ascending.context["cl"].result_list],
            [newer.pk, earlier_reply.pk, replied.pk],
        )

    def test_archive_uses_latest_reply_too(self):
        older = Issue.objects.create(
            title="Archiv mit Antwort", status=Issue.Status.CLOSED, resolution_note="Erledigt"
        )
        newer = Issue.objects.create(
            title="Archiv ohne Antwort", status=Issue.Status.CLOSED, resolution_note="Erledigt"
        )
        IssueMessage.objects.create(issue=older, author=self.user, text="Nachtrag")

        response = self.client.get(reverse("admin:issues_archivedissue_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [issue.pk for issue in response.context["cl"].result_list],
            [older.pk, newer.pk],
        )

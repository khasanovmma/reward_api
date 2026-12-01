import threading
from datetime import timedelta
from unittest import mock

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from rewards.api.v1.services import request_daily_reward
from rewards.models import RewardLog, ScheduledReward
from rewards.services import RewardNotDueError, grant_scheduled_reward
from rewards.tasks import process_scheduled_reward

User = get_user_model()


class RewardEndpointsTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="test_user", password="qweasdzxc#123")
        refresh = RefreshToken.for_user(self.user)
        self.access_token = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.access_token}")

    def test_get_reward_list_empty(self):
        url = reverse("rewards:reward-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_post_reward_request_once_per_day(self):
        url = reverse("rewards:reward-request")

        response = self.client.post(url)
        self.assertEqual(response.status_code, 201)
        self.assertIn("Reward successfully scheduled", response.data["detail"])

        response = self.client.post(url)
        self.assertEqual(response.status_code, 400)
        self.assertIn("only request a reward once per day", response.data["detail"].lower())


class GrantScheduledRewardTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="test_user", password="qweasdzxc#123")

    def _reward(self, execute_at):
        return ScheduledReward.objects.create(
            user=self.user, amount=10, execute_at=execute_at
        )

    def test_due_reward_is_granted(self):
        reward = self._reward(timezone.now() - timedelta(seconds=1))

        self.assertTrue(grant_scheduled_reward(reward.pk))

        self.user.refresh_from_db()
        self.assertEqual(self.user.coins, 10)
        self.assertEqual(RewardLog.objects.filter(user=self.user, amount=10).count(), 1)
        self.assertFalse(ScheduledReward.objects.filter(pk=reward.pk).exists())

    def test_repeated_delivery_does_not_grant_twice(self):
        reward = self._reward(timezone.now() - timedelta(seconds=1))

        self.assertTrue(grant_scheduled_reward(reward.pk))
        self.assertFalse(grant_scheduled_reward(reward.pk))

        self.user.refresh_from_db()
        self.assertEqual(self.user.coins, 10)
        self.assertEqual(RewardLog.objects.count(), 1)

    def test_reward_not_due_yet_is_not_granted(self):
        reward = self._reward(timezone.now() + timedelta(minutes=5))

        with self.assertRaises(RewardNotDueError):
            grant_scheduled_reward(reward.pk)

        self.user.refresh_from_db()
        self.assertEqual(self.user.coins, 0)
        self.assertTrue(ScheduledReward.objects.filter(pk=reward.pk).exists())

    def test_task_retries_at_reward_time_when_early(self):
        reward = self._reward(timezone.now() + timedelta(minutes=5))

        with mock.patch.object(
            process_scheduled_reward, "retry", side_effect=Retry()
        ) as retry_mock:
            with self.assertRaises(Retry):
                process_scheduled_reward(reward.pk)

        self.assertEqual(retry_mock.call_args.kwargs["eta"], reward.execute_at)

    def test_task_is_published_after_commit(self):
        execute_at = timezone.now() + timedelta(minutes=5)

        with mock.patch.object(process_scheduled_reward, "apply_async") as apply_mock:
            with self.captureOnCommitCallbacks(execute=True):
                reward = self._reward(execute_at)
                apply_mock.assert_not_called()

        apply_mock.assert_called_once_with((reward.pk,), eta=execute_at)


def run_in_parallel(func, *args, workers=2):
    """Запускает func одновременно в нескольких потоках со своими соединениями к БД."""
    barrier = threading.Barrier(workers)
    results, errors = [], []

    def target():
        try:
            barrier.wait()
            results.append(func(*args))
        except Exception as exc:
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=target) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results, errors


@mock.patch.object(process_scheduled_reward, "apply_async")
class ConcurrencyTest(TransactionTestCase):
    """Гонки проверяются на настоящих параллельных транзакциях (PostgreSQL)."""

    def setUp(self):
        self.user = User.objects.create_user(username="test_user", password="qweasdzxc#123")

    def test_parallel_task_delivery_grants_reward_once(self, _apply_mock):
        reward = ScheduledReward.objects.create(
            user=self.user, amount=10, execute_at=timezone.now() - timedelta(seconds=1)
        )

        results, errors = run_in_parallel(grant_scheduled_reward, reward.pk, workers=4)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, False, False, True])
        self.user.refresh_from_db()
        self.assertEqual(self.user.coins, 10)
        self.assertEqual(RewardLog.objects.count(), 1)

    def test_parallel_requests_schedule_one_reward_per_day(self, _apply_mock):
        results, errors = run_in_parallel(request_daily_reward, self.user, workers=4)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 3)
        self.assertTrue(all(isinstance(error, ValueError) for error in errors))
        self.assertEqual(ScheduledReward.objects.filter(user=self.user).count(), 1)

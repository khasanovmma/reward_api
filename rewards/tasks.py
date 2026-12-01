from celery import shared_task

from rewards.services import RewardNotDueError, grant_scheduled_reward


@shared_task(bind=True, max_retries=3)
def process_scheduled_reward(self, reward_id):
    try:
        return grant_scheduled_reward(reward_id)
    except RewardNotDueError as exc:
        # Пришли раньше срока — перепланируем на точное время награды.
        raise self.retry(exc=exc, eta=exc.execute_at)

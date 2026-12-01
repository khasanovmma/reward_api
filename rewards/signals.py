from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from rewards.models import ScheduledReward
from rewards.tasks import process_scheduled_reward


@receiver(post_save, sender=ScheduledReward)
def schedule_reward_task(sender, instance, created, **kwargs):
    if not created:
        return

    reward_id, execute_at = instance.pk, instance.execute_at

    # Публикуем задачу только после коммита транзакции: иначе воркер может
    # взять её раньше, чем строка станет видна в БД, а при откате транзакции
    # в очереди останется задача для награды, которой не существует.
    transaction.on_commit(
        lambda: process_scheduled_reward.apply_async((reward_id,), eta=execute_at)
    )

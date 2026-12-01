from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from rewards.models import RewardLog, ScheduledReward

User = get_user_model()


class RewardNotDueError(Exception):
    """Задача пришла раньше срока награды."""

    def __init__(self, execute_at):
        super().__init__(f"Reward is not due until {execute_at.isoformat()}")
        self.execute_at = execute_at


def grant_scheduled_reward(reward_id: int) -> bool:
    """Начисляет отложенную награду ровно один раз.

    Возвращает True, если награда начислена, и False, если её уже нет
    (обработана раньше или удалена).

    - select_for_update блокирует строку награды: если задача доставлена дважды
      (повторная доставка брокером, ретрай), второй воркер дождётся первого
      и увидит, что награды больше нет — двойного начисления не будет;
    - F("coins") + amount — атомарный UPDATE на стороне БД, без потери обновлений
      при параллельных изменениях пользователя.
    """
    with transaction.atomic():
        reward = ScheduledReward.objects.select_for_update().filter(pk=reward_id).first()
        if reward is None:
            return False

        if reward.execute_at > timezone.now():
            raise RewardNotDueError(reward.execute_at)

        User.objects.filter(pk=reward.user_id).update(coins=F("coins") + reward.amount)
        RewardLog.objects.create(user_id=reward.user_id, amount=reward.amount)
        reward.delete()

    return True

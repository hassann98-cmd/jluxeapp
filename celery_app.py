import os
from celery import Celery

# آدرس Redis از متغیر محیطی خوانده می‌شود تا لازم نباشد برای تغییر آن سورس را دست بزنید.
BROKER = os.environ.get('JLUXE_CELERY_BROKER_URL', 'redis://localhost:6379/0')
BACKEND = os.environ.get('JLUXE_CELERY_RESULT_BACKEND', BROKER)

celery = Celery('woo_sync', broker=BROKER, backend=BACKEND)

celery.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='UTC',
    enable_utc=True,
)
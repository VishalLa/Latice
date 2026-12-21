from app.shared import create_celery

celery_app = create_celery(
    name="ledger",
    include=[],
)

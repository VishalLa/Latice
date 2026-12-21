from app.shared import create_celery

celery_app = create_celery(
    name="matcher",
    include=["matcher.tasks"],
)

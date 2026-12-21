from app.shared import create_celery

DEFAULT_INCLUDE: list[str] = []

celery_app = create_celery(name="Lattic", include=DEFAULT_INCLUDE)

"""Background tasks. Judging runs here when JUDGE_MODE=queue (django-q2 + `manage.py qcluster`)."""
from .views import judge_submission


def judge_submission_task(submission_id):
    judge_submission(submission_id)

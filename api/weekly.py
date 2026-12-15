from api_runtime import NewsbotRequestHandler


class handler(NewsbotRequestHandler):
    task = "weekly"
    allow_cron_get = True

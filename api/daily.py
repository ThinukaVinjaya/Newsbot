from api_runtime import NewsbotRequestHandler


class handler(NewsbotRequestHandler):
    task = "daily"
    allow_cron_get = True

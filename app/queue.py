from redis import Redis
from rq import Queue

from flask import current_app


def create_redis_connection(redis_url):
    return Redis.from_url(redis_url)


def get_redis_connection():
    return create_redis_connection(current_app.config['REDIS_URL'])


def get_queue(queue_name=None):
    name = queue_name or current_app.config['RQ_QUEUE_NAME']
    return Queue(name, connection=get_redis_connection())

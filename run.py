from app import create_app
from config import Config
import os

app = create_app(Config)


def _env_flag(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {'1', 'true', 'yes', 'on'}

if __name__ == '__main__':
    app.run(
        debug=_env_flag('DXTONIA_DEBUG', False),
        use_reloader=_env_flag('DXTONIA_USE_RELOADER', False),
        host=os.environ.get('DXTONIA_HOST', '127.0.0.1'),
        port=int(os.environ.get('DXTONIA_PORT', '5000')),
    )

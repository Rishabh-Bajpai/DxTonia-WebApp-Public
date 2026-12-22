import logging


def _get_sentry_sdk():
    import sentry_sdk

    return sentry_sdk


def _get_flask_integration():
    from sentry_sdk.integrations.flask import FlaskIntegration

    return FlaskIntegration


def init_monitoring(app):
    dsn = app.config.get('SENTRY_DSN')
    if not dsn:
        app.config['SENTRY_ENABLED'] = False
        return False

    try:
        sentry_sdk = _get_sentry_sdk()
        flask_integration = _get_flask_integration()
        sentry_sdk.init(
            dsn=dsn,
            environment=app.config.get('SENTRY_ENVIRONMENT') or 'development',
            integrations=[flask_integration()],
            traces_sample_rate=float(app.config.get('SENTRY_TRACES_SAMPLE_RATE', 0.0) or 0.0),
        )
    except Exception:
        app.logger.exception('Failed to initialize Sentry monitoring')
        app.config['SENTRY_ENABLED'] = False
        return False

    app.config['SENTRY_ENABLED'] = True
    app.logger.info('Sentry monitoring initialized for environment %s', app.config.get('SENTRY_ENVIRONMENT') or 'development')
    return True


def monitoring_enabled(app=None):
    if app is not None:
        return bool(app.config.get('SENTRY_ENABLED'))

    try:
        from flask import current_app

        return bool(current_app.config.get('SENTRY_ENABLED'))
    except Exception:
        return False


def add_breadcrumb(*, category, message, level='info', data=None):
    if not monitoring_enabled():
        return None

    try:
        sentry_sdk = _get_sentry_sdk()
        return sentry_sdk.add_breadcrumb(
            category=category,
            message=message,
            level=level,
            data=data or {},
        )
    except Exception:
        logging.getLogger(__name__).debug('Failed to record Sentry breadcrumb', exc_info=True)
        return None


def capture_exception_with_context(exc, *, tags=None, contexts=None, extras=None):
    if not monitoring_enabled():
        return None

    try:
        sentry_sdk = _get_sentry_sdk()
        scope_ctx = sentry_sdk.new_scope() if hasattr(sentry_sdk, 'new_scope') else sentry_sdk.push_scope()
        with scope_ctx as scope:
            for key, value in (tags or {}).items():
                scope.set_tag(key, value)
            for key, value in (contexts or {}).items():
                scope.set_context(key, value)
            for key, value in (extras or {}).items():
                scope.set_extra(key, value)
            return sentry_sdk.capture_exception(exc)
    except Exception:
        logging.getLogger(__name__).debug('Failed to capture Sentry exception', exc_info=True)
        return None


def capture_message_with_context(message, *, level='error', tags=None, contexts=None, extras=None):
    if not monitoring_enabled():
        return None

    try:
        sentry_sdk = _get_sentry_sdk()
        scope_ctx = sentry_sdk.new_scope() if hasattr(sentry_sdk, 'new_scope') else sentry_sdk.push_scope()
        with scope_ctx as scope:
            for key, value in (tags or {}).items():
                scope.set_tag(key, value)
            for key, value in (contexts or {}).items():
                scope.set_context(key, value)
            for key, value in (extras or {}).items():
                scope.set_extra(key, value)
            return sentry_sdk.capture_message(message, level=level)
    except Exception:
        logging.getLogger(__name__).debug('Failed to capture Sentry message', exc_info=True)
        return None

import os
from flask import Flask, jsonify
from sqlalchemy import text
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from flask_migrate import Migrate
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv

# Extensions are initialized by the application factory.
db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()
migrate = Migrate()
limiter = Limiter(key_func=get_remote_address, default_limits=['300 per hour'])


def create_app(test_config=None):
    load_dotenv()
    app = Flask(__name__)
    database_url = os.getenv('DATABASE_URL', 'sqlite:///carbontrack.sqlite3')
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql+psycopg://', 1)
    elif database_url.startswith('postgresql://') and '+psycopg' not in database_url:
        database_url = database_url.replace('postgresql://', 'postgresql+psycopg://', 1)
    secret = os.getenv('SECRET_KEY')
    if not secret and os.getenv('FLASK_ENV', 'production') == 'production':
        raise RuntimeError('SECRET_KEY must be configured in the hosting environment.')
    app.config.update(
        SECRET_KEY=secret or 'local-development-only-change-me',
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={'pool_pre_ping': True, 'pool_recycle': 300},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.getenv('COOKIE_SECURE', 'true').lower() == 'true',
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SECURE=os.getenv('COOKIE_SECURE', 'true').lower() == 'true',
        REMEMBER_COOKIE_SAMESITE='Lax',
        WTF_CSRF_TIME_LIMIT=3600,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        ENERGY_PROFILER_ENABLED=os.getenv('ENERGY_PROFILER_ENABLED', 'true').lower() == 'true',
        SOFTWARE_ANALYZER_ENABLED=os.getenv('SOFTWARE_ANALYZER_ENABLED', 'true').lower() == 'true',
        PERMANENT_SESSION_LIFETIME=__import__('datetime').timedelta(days=7),
        RATELIMIT_STORAGE_URI=os.getenv('RATELIMIT_STORAGE_URI', 'memory://'),
    )
    if test_config:
        app.config.update(test_config)
    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = 'web.login'
    login_manager.login_message_category = 'info'
    csrf.init_app(app)
    migrate.init_app(app, db)
    limiter.init_app(app)

    from . import models
    from .routes import web
    from .api import api
    from .intelligence import intelligence
    from .benchmark import benchmark
    from .device_intelligence import energy_tools
    from .assistant import support
    from .reliability import seed_factor
    from .security import configure_security
    for blueprint in (web, api, intelligence, benchmark, energy_tools, support):
        app.register_blueprint(blueprint)
    if app.config['SOFTWARE_ANALYZER_ENABLED']:
        from .software_analyzer import software_analyzer
        app.register_blueprint(software_analyzer)
    if app.config['ENERGY_PROFILER_ENABLED']:
        from .energy_profiler import energy_profiler
        app.register_blueprint(energy_profiler)
    configure_security(app)

    @app.get('/health')
    def health():
        try:
            db.session.execute(text('SELECT 1'))
            db.session.remove()
            return jsonify(status='ok', service='CarbonTrack', database='connected'), 200
        except Exception:
            db.session.rollback()
            app.logger.exception('Health check database connection failed')
            return jsonify(status='unavailable', service='CarbonTrack'), 503

    @app.context_processor
    def inject_globals():
        from flask_wtf.csrf import generate_csrf
        return {'app_name': 'CarbonTrack', 'csrf_token_value': generate_csrf()}

    @app.after_request
    def security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        if request_is_https() or app.config.get('SESSION_COOKIE_SECURE'):
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
        return response

    with app.app_context():
        # Additive tables and factor seed share a PostgreSQL transaction lock.
        with db.engine.begin() as connection:
            if connection.dialect.name == 'postgresql':
                connection.execute(text('SELECT pg_advisory_xact_lock(73192026)'))
            db.metadata.create_all(bind=connection)
            seed_factor(connection)
    return app


def request_is_https():
    from flask import request
    return request.is_secure


@login_manager.user_loader
def load_user(user_id):
    from .models import User
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None

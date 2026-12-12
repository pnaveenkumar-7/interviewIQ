import sys, os
# Ensure the project root is on the Python path for imports
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
from sqlalchemy.pool import StaticPool
from app import create_app
from app.extensions import db


@pytest.fixture(scope="session")
def app():
    """Create an isolated Flask application instance for the test session.
    Uses an in‑memory SQLite database so no persistent data is touched.
    """
    test_config = {
        "TESTING": True,
        "DEBUG": False,
        "CAMERA_DEBUG": False,
        "FOLLOWUP_ENABLED": False,
        "COMPARISON_NARRATION_ENABLED": False,
        "THREED_ROOM_ENABLED": False,
        "STUDY_RECORDING_ENABLED": False,
        "ALLOW_SELF_REGISTRATION": True,
        "FACE_VERIFICATION_ENFORCED": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "poolclass": StaticPool,
            "connect_args": {"check_same_thread": False},
        },
        "SECRET_KEY": "test-secret-key-for-unit-tests",
    }
    app = create_app(test_config=test_config)
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture(autouse=True)
def clean_tables(app):
    """Reset DB state before each test for complete isolation."""
    # Disable optional features that may alter behaviour during tests
    app.config["FOLLOWUP_ENABLED"] = False
    app.config["COMPARISON_NARRATION_ENABLED"] = False
    app.config["THREED_ROOM_ENABLED"] = False
    app.config["ALLOW_SELF_REGISTRATION"] = True
    app.config["FACE_VERIFICATION_ENFORCED"] = False
    app.config["DEBUG"] = False
    app.config["CAMERA_DEBUG"] = False
    with app.app_context():
        db.session.rollback()
        for table in reversed(db.metadata.sorted_tables):
            db.session.execute(table.delete())
        db.session.commit()
        db.session.expire_all()
        db.session.remove()


@pytest.fixture
def client(app):
    """Provide a Flask test client for request‑level tests."""
    return app.test_client()

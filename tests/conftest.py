import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

workspace = TemporaryDirectory()
os.environ.update(
    DATABASE_URL=f"sqlite:///{Path(workspace.name) / 'trustdesk.db'}",
    AGENT_PASSWORD="test-agent",
    MANAGER_PASSWORD="test-manager",
    JWT_SECRET="test-secret-with-more-than-32-chars",
    AI_PROVIDER="demo",
    EAGER_JOBS="true",
)

from fastapi.testclient import TestClient
from trustdesk.api import app
from trustdesk.db import Base, engine
from trustdesk.ingest import seed


@pytest.fixture
def client():
    app.state.limiter.reset()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    seed()
    return TestClient(app)


def sign_in(client, role):
    response = client.post("/auth/login", json={"role": role, "password": f"test-{role}"})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}"}

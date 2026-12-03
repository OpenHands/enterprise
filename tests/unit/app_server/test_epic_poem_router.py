"""Unit tests for the epic poem demo endpoint."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.app_server.v1_router import router as v1_router


@pytest.fixture
def test_client():
    app = FastAPI()
    app.include_router(v1_router)
    client = TestClient(app)
    yield client


def test_get_epic_poem_name(test_client):
    response = test_client.get('/api/v1/epic-poem/name')
    assert response.status_code == 200
    body = response.json()
    assert body == {'name': 'The OpenHands Epic'}

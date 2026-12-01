"""Unit tests for the epic poem demo endpoint."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.app_server.epic_poem_router import router as epic_poem_router


@pytest.fixture
def test_client():
    app = FastAPI()
    app.include_router(epic_poem_router)
    client = TestClient(app)
    yield client


def test_get_epic_poem_name(test_client):
    response = test_client.get('/name')
    assert response.status_code == 200
    body = response.json()
    assert body == {'name': 'The OpenHands Epic'}

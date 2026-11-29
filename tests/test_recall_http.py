import pytest
from fastapi.testclient import TestClient

from wheelturn.api import create_app
from wheelturn.lathe_register.export import digest
from wheelturn.lathe_register.storage import LatheCertificate


@pytest.fixture
def client(pairing_sheet_desk, tmp_path):
    return TestClient(create_app(pairing_sheet_desk, LatheCertificate(tmp_path / 'recall-http.sqlite3')))


def _publish(client):
    plan = client.get('/api/plan').json()
    payload = {'document': plan['document'], 'expected_version': plan['version'],
               'budget': plan['plan']['budget'], 'operator': '原签发员'}
    assert client.post('/api/releases', json=payload).status_code == 200
    return plan


def test_http_recall_reads_back_the_frozen_release_and_is_idempotent(client, pairing_sheet_desk):
    plan = _publish(client)
    target = next(row['key'] for row in plan['plan']['rows'] if row['status'] == 'scheduled')
    request = {'expected_version': 1, 'operator': '复核员',
               'measurements': [{'key': target, 'revision': 1}], 'note': '实测误录'}
    first = client.post('/api/releases/1/recalls', json=request)
    assert first.status_code == 200, first.text
    body = first.json()
    assert target in body['stopped']
    assert body['units_reassigned'] == 0 and body['units_freed'] >= 1
    assert body['release_document'] == plan['document']
    # Retry returns the same ruling, no new adjudication.
    retry = client.post('/api/releases/1/recalls', json=request)
    assert retry.status_code == 200 and retry.json()['replay'] is True
    assert retry.json()['document'] == body['document']
    # The immutable signed plan is still readable exactly as issued.
    frozen = client.get('/api/releases/1').json()
    assert frozen['release']['document'] == plan['document']
    assert digest(frozen['plan']) == plan['document']
    listed = client.get('/api/releases/1/recalls').json()['items']
    assert len(listed) == 1 and listed[0]['recall_id'] == body['recall_id']


def test_http_recall_guards_and_candidates(client, pairing_sheet_desk):
    plan = _publish(client)
    target = next(row['key'] for row in plan['plan']['rows'] if row['status'] == 'scheduled')
    stale = client.post('/api/releases/1/recalls', json={
        'expected_version': 9, 'operator': '复核员', 'measurements': [{'key': target}]})
    assert stale.status_code == 409
    missing = client.post('/api/releases/99/recalls', json={
        'expected_version': 1, 'operator': '复核员', 'measurements': [{'key': target}]})
    assert missing.status_code == 404
    not_adopted = client.post('/api/releases/1/recalls', json={
        'expected_version': 1, 'operator': '复核员',
        'measurements': [{'key': '1704-0006', 'revision': 2}]})
    assert not_adopted.status_code == 422 and 'recall_not_adopted' in not_adopted.text
    candidates = client.get('/api/releases/1/recall-candidates')
    assert candidates.status_code == 200
    assert candidates.json()['release_version'] == 1
    assert client.get('/api/releases/99/recall-candidates').status_code == 404

"""Where the scope gateway keeps its CA."""

from server.cyber.gateway.__main__ import confdir


def test_an_existing_ca_is_used_from_a_private_copy(tmp_path):
    # Arrange: a CA in a folder that may be read-only (a mounted Secret).
    (tmp_path / 'mitmproxy-ca.pem').write_text('synthetic key and certificate')

    # Act
    used = confdir({'CYBER_GATEWAY_CONFDIR': str(tmp_path)})

    # Assert
    assert used != str(tmp_path)
    with open(f'{used}/mitmproxy-ca.pem') as copied:
        assert copied.read() == 'synthetic key and certificate'


def test_a_folder_without_a_ca_is_used_as_it_is(tmp_path):
    # Act: local development, where the gateway creates its CA on first start.
    used = confdir({'CYBER_GATEWAY_CONFDIR': str(tmp_path)})

    # Assert
    assert used == str(tmp_path)

import json

import httpx
import pytest

from tests.test_gmail_downloads import Harness


@pytest.mark.parametrize('error,diagnostic', [
    (httpx.ConnectTimeout('PRIVATE TOKEN URL'), 'connect_timeout'),
    (httpx.ReadTimeout('PRIVATE TOKEN URL'), 'read_timeout'),
    (httpx.ConnectError('PRIVATE TOKEN URL'), 'connection_failed'),
    (httpx.ReadError('PRIVATE TOKEN URL'), 'connection_interrupted'),
    (httpx.RemoteProtocolError('PRIVATE TOKEN URL'), 'protocol_error'),
])
@pytest.mark.parametrize('stage', ['metadata', 'attachment_data'])
def test_transport_failures_log_static_category_and_stage_without_private_response(error, diagnostic, stage, capsys):
    h = Harness()
    callback = lambda: (_ for _ in ()).throw(error)
    if stage == 'metadata': h.on_manifest = callback
    else: h.on_download = callback
    result = h.manager.fetch_content(owner='one', goal='Summarize Gmail attachment 1')
    output = capsys.readouterr().out
    assert not result['verified'] and result['code'] == 'read_unavailable'
    assert result['diagnostic'] == diagnostic and result['stage'] == stage
    assert f'stage={stage}' in output and f'diagnostic={diagnostic}' in output
    assert all(secret not in output + json.dumps(result) for secret in ['PRIVATE', 'TOKEN', 'private_attachment_ref', 'synthetic-access'])
    assert h.manager.entries['one']['busy'] is False
    assert h.reads.attachment_selection('one')  # Failed fetch did not switch to an old/different email.


def test_malformed_attachment_diagnostic_does_not_echo_raw_bytes(capsys):
    h = Harness(); h.download_override = {'size': len(h.raw), 'data': 'PRIVATE INVALID DATA!'}
    result = h.manager.fetch_content(owner='one', goal='Read Gmail attachment 1')
    output = capsys.readouterr().out
    assert not result['verified'] and 'diagnostic=invalid_attachment_response' in output
    assert 'PRIVATE' not in output + json.dumps(result)

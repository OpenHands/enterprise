from openhands.app_server.app_conversation.auto_pause import (
    _has_unanswered_message,
    _last_agent_message,
)


def _finish(message: str) -> dict:
    return {
        'kind': 'ActionEvent',
        'source': 'agent',
        'action': {'kind': 'FinishAction', 'message': message},
    }


def _message(source: str, text: str) -> dict:
    return {
        'kind': 'MessageEvent',
        'source': source,
        'llm_message': {'role': source, 'content': [{'type': 'text', 'text': text}]},
    }


def _state_update() -> dict:
    return {'kind': 'ConversationStateUpdateEvent', 'source': 'environment'}


def test_last_agent_message_reads_the_finish_action():
    events = [_state_update(), _finish('all done'), _message('user', 'go')]
    assert _last_agent_message(events) == 'all done'


def test_last_agent_message_reads_an_agent_reply():
    events = [_message('agent', 'which file?'), _message('user', 'go')]
    assert _last_agent_message(events) == 'which file?'


def test_last_agent_message_without_one():
    assert _last_agent_message([_message('user', 'go')]) == '(no final message)'


def test_user_message_after_the_last_agent_step_is_unanswered():
    events = [_state_update(), _message('user', 'one more'), _finish('done')]
    assert _has_unanswered_message(events)


def test_answered_message():
    events = [_state_update(), _finish('done'), _message('user', 'go')]
    assert not _has_unanswered_message(events)

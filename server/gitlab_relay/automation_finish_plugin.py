"""The stock prompt runner's finish requirement in a fresh brokered sandbox."""

import json
import shlex

FINISH_TOOL_REQUIRED_MESSAGE = (
    'The task appears complete, but automation runs must end by calling the '
    'finish tool. Please call the finish tool now with the final task outcome.'
)


def finish_plugin_files(root: str) -> dict[str, bytes]:
    """Build the fixed finish plugin with no caller-provided file data."""
    marker = shlex.quote(f'{root}/state/finish_tool_used')
    state = shlex.quote(f'{root}/state')
    deny = shlex.quote(
        json.dumps(
            {
                'decision': 'deny',
                'reason': 'finish tool was not used',
                'additionalContext': FINISH_TOOL_REQUIRED_MESSAGE,
            }
        )
    )

    def hook(name: str, command: str) -> dict:
        return {'hooks': [{'name': name, 'command': command, 'timeout': 5}]}

    hooks = {
        'session_start': [
            hook('reset-finish-tool-marker', f'mkdir -p {state} && rm -f {marker}')
        ],
        'post_tool_use': [
            {
                'matcher': '/(?:finish|FinishTool)/',
                **hook('mark-finish-tool-used', f'mkdir -p {state} && touch {marker}'),
            }
        ],
        'stop': [
            hook(
                'require-finish-tool',
                f'test -f {marker} && exit 0; echo {deny}; exit 2',
            )
        ],
    }
    manifest = {
        'name': 'automation-finish-required',
        'version': '1.0.0',
        'description': 'Automation runs end by calling the finish tool.',
    }
    return {
        f'{root}/.plugin/plugin.json': json.dumps(manifest, indent=2).encode(),
        f'{root}/hooks/hooks.json': json.dumps(hooks, indent=2).encode(),
    }

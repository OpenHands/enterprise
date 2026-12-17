"""In-process stand-in for runtime-api's warm runtime config endpoints.

Like runtime-api, it authenticates every request with ``X-API-Key``. A saved
config replaces a ConfigMap (``source: file``) config of the same name, and
deleting the saved one brings the ConfigMap config back.

It also starts, reports and stops runtimes. A started runtime stays
``starting``; a test sets ``app.state.runtimes[session_id]`` to the state it
needs.
"""

from datetime import UTC, datetime

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

API_KEY = 'runtime-api-key'


def create_fake_runtime_api() -> FastAPI:
    app = FastAPI()
    app.state.configs = {}
    app.state.overridden_file_configs = {}
    app.state.runtimes = {}
    # The SANDBOX_EGRESS_GROUPS catalog (PRD-224). None answers 404, as a
    # runtime-api without egress group support does.
    app.state.egress_groups = None
    # Set to mimic a runtime-api that does not keep a config's egress group.
    app.state.drop_egress_group = False

    def require_api_key(x_api_key: str | None):
        if x_api_key != API_KEY:
            raise HTTPException(401, 'Invalid API key')

    @app.get('/api/warm-runtime-configs')
    def list_configs(request: Request, x_api_key: str | None = Header(None)):
        require_api_key(x_api_key)
        return {
            'configs': [
                {'name': name, **config}
                for name, config in request.app.state.configs.items()
            ]
        }

    @app.put('/api/admin/warm-runtime-configs/{name}')
    def save(
        name: str,
        request: Request,
        body: dict,
        x_api_key: str | None = Header(None),
    ):
        require_api_key(x_api_key)
        if body.get('idle_seconds') is not None and body['idle_seconds'] <= 0:
            raise HTTPException(
                422,
                [{'loc': ['body', 'idle_seconds'], 'msg': 'must be greater than 0'}],
            )
        if request.app.state.drop_egress_group:
            body.pop('egress_group', None)
        existing = request.app.state.configs.get(name)
        if existing and existing.get('source') == 'file':
            request.app.state.overridden_file_configs[name] = existing
        request.app.state.configs[name] = {**body, 'source': 'db'}
        return {'name': name, **request.app.state.configs[name]}

    @app.get('/api/egress-groups')
    def egress_groups(request: Request, x_api_key: str | None = Header(None)):
        require_api_key(x_api_key)
        if request.app.state.egress_groups is None:
            raise HTTPException(404, 'Not Found')
        return {
            'groups': list(request.app.state.egress_groups),
            'label_key': 'sandbox.openhands.dev/egress-group',
        }

    @app.delete('/api/admin/warm-runtime-configs/{name}')
    def delete(name: str, request: Request, x_api_key: str | None = Header(None)):
        require_api_key(x_api_key)
        if name not in request.app.state.configs:
            raise HTTPException(404, f'Configuration "{name}" not found')
        del request.app.state.configs[name]
        restored = request.app.state.overridden_file_configs.pop(name, None)
        if restored:
            request.app.state.configs[name] = restored
        return {'message': 'deleted'}

    @app.post('/start')
    def start(request: Request, body: dict, x_api_key: str | None = Header(None)):
        require_api_key(x_api_key)
        runtimes = request.app.state.runtimes
        runtimes[body['session_id']] = {
            'runtime_id': f'runtime-{len(runtimes) + 1}',
            'session_id': body['session_id'],
            'status': 'starting',
            'status_detail': None,
            'image': body['image'],
            'warm_runtime_config_name': body['warm_runtime_config_name'],
            'last_state_change': datetime.now(UTC).isoformat(),
        }
        return runtimes[body['session_id']]

    @app.get('/sessions/{session_id}')
    def get_session(
        session_id: str, request: Request, x_api_key: str | None = Header(None)
    ):
        require_api_key(x_api_key)
        runtime = request.app.state.runtimes.get(session_id)
        if runtime is None:
            # runtime-api reports its own errors under ``error``.
            return JSONResponse({'error': 'Runtime not found'}, status_code=404)
        return runtime

    @app.post('/stop')
    def stop(request: Request, body: dict, x_api_key: str | None = Header(None)):
        require_api_key(x_api_key)
        for runtime in request.app.state.runtimes.values():
            if runtime['runtime_id'] == body['runtime_id']:
                runtime['status'] = 'stopped'
        return {'message': 'stopped'}

    return app

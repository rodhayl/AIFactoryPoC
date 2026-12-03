import copy
import pytest
from orchestrator.serve_status import private_bridge_targets, private_https_targets


@pytest.fixture
def serve():
    return {'TCP': {'443': {'HTTPS': True}, '9444': {'HTTPS': True}},
            'Web': {'vm.tailnet.ts.net:443': {'Handlers': {
                '/connectors/jira/events': {'Proxy': 'http://127.0.0.1:8383/connectors/jira/events'}}},
                'vm.tailnet.ts.net:9444': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:47614'}}}},
            'AllowFunnel': {'vm.tailnet.ts.net:443': True}}


def test_unrelated_public_service_does_not_make_private_bridge_public(serve):
    before = copy.deepcopy(serve)
    assert private_bridge_targets(serve, 47614) == [('vm.tailnet.ts.net:9444', 47614)]
    assert serve == before  # no network or policy mutation
    with pytest.raises(ValueError, match='Funnel'):
        private_https_targets(serve)  # general inventory retains global contract


@pytest.mark.parametrize('proxy', ['http://127.0.0.1:47614', 'http://localhost:47614/x',
                                  'http://[::1]:47614', 'https://127.0.0.1:47614'])
def test_public_alias_to_same_backend_is_rejected(serve, proxy):
    serve['Web']['vm.tailnet.ts.net:443']['Handlers']['/connectors/jira/events']['Proxy'] = proxy
    with pytest.raises(ValueError, match='Funnel'):
        private_bridge_targets(serve, 47614)


def test_funnel_on_bridge_endpoint_is_rejected(serve):
    serve['AllowFunnel']['vm.tailnet.ts.net:9444'] = True
    with pytest.raises(ValueError, match='Funnel'):
        private_bridge_targets(serve, 47614)


@pytest.mark.parametrize('case', ['no-https', 'extra-route', 'non-root', 'localhost',
                                 'non-loopback', 'path', 'userinfo', 'tcp-alias',
                                 'foreground', 'services', 'unknown-funnel', 'malformed-proxy'])
def test_ambiguous_or_nonprivate_routes_are_rejected(serve, case):
    handlers = serve['Web']['vm.tailnet.ts.net:9444']['Handlers']
    if case == 'no-https': serve['TCP']['9444']['HTTPS'] = False
    elif case == 'extra-route': handlers['/other'] = {'Proxy': 'http://127.0.0.1:8381'}
    elif case == 'non-root': handlers['/bridge'] = handlers.pop('/')
    elif case == 'localhost': handlers['/']['Proxy'] = 'http://localhost:47614'
    elif case == 'non-loopback': handlers['/']['Proxy'] = 'http://100.64.0.1:47614'
    elif case == 'path': handlers['/']['Proxy'] += '/v1/bridge'
    elif case == 'userinfo': handlers['/']['Proxy'] = 'http://user:password@127.0.0.1:47614'
    elif case == 'tcp-alias': serve['TCP']['9999'] = {'TCPForward': '127.0.0.1:47614'}
    elif case == 'foreground': serve['Foreground'] = {'unknown': {}}
    elif case == 'services': serve['Services'] = {'unknown': {}}
    elif case == 'unknown-funnel': serve['AllowFunnel']['unknown.ts.net:9999'] = True
    elif case == 'malformed-proxy': handlers['/']['Proxy'] = 'http://127.0.0.1:bad'
    with pytest.raises(ValueError): private_bridge_targets(serve, 47614)


def test_unrelated_funnel_is_not_enough_without_bridge_route(serve):
    del serve['Web']['vm.tailnet.ts.net:9444']
    assert private_bridge_targets(serve, 47614) == []


def foreground_route(*, listen=10000, backend=8385, public=True):
    endpoint = f'vm.tailnet.ts.net:{listen}'
    return {'TCP': {str(listen): {'HTTPS': True}},
            'Web': {endpoint: {'Handlers': {'/': {'Proxy': f'http://127.0.0.1:{backend}'}}}},
            'AllowFunnel': {endpoint: public}}


def test_unrelated_foreground_funnel_is_inspected_without_changing_it(serve):
    serve['Foreground'] = {'session': foreground_route()}
    before = copy.deepcopy(serve)
    assert private_bridge_targets(serve, 47614) == [('vm.tailnet.ts.net:9444', 47614)]
    assert serve == before


def test_unrelated_unix_proxy_is_not_an_alias_of_tcp_bridge(serve):
    handler = serve['Web']['vm.tailnet.ts.net:443']['Handlers']['/connectors/jira/events']
    handler['Proxy'] = 'unix:///run/other/service.sock'
    assert private_bridge_targets(serve, 47614) == [('vm.tailnet.ts.net:9444', 47614)]
    handler['Proxy'] = 'unix://localhost:47614'
    with pytest.raises(ValueError, match='Proxy Serve no verificable'):
        private_bridge_targets(serve, 47614)


@pytest.mark.parametrize(('route', 'error'), [
    (foreground_route(backend=47614), 'Funnel público'),
    (foreground_route(backend=47614, public=False), 'Foreground también alcanza'),
    (foreground_route(listen=9444), 'Foreground también alcanza'),
    ({'TCP': {'9999': {'TCPForward': '127.0.0.1:47614'}}}, 'forwarding TCP'),
])
def test_foreground_cannot_expose_or_shadow_bridge(serve, route, error):
    serve['Foreground'] = {'session': route}
    with pytest.raises(ValueError, match=error):
        private_bridge_targets(serve, 47614)

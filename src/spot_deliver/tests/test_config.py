import pytest

from spot_deliver import config

BASE = {'graph': 'g', 'targets': {'table': {'waypoint': 'wp1', 'surface_height_m': 0.74}}}


def _with(**kw):
    t = dict(BASE['targets']['table'], **kw)
    return {'graph': 'g', 'targets': {'table': t}}


def test_defaults():
    cfg = config.parse(BASE)
    t = cfg.target('table')
    assert t.waypoint == 'wp1' and t.reach_m == 0.75 and t.approach.is_noop()
    assert not t.is_floor


def test_floor_and_approach():
    t = config.parse(_with(surface_height_m=0.0, approach={'dx_m': 0.3, 'dyaw_deg': 90})).target('table')
    assert t.is_floor and t.approach.dx_m == 0.3 and t.approach.dyaw_deg == 90


@pytest.mark.parametrize('kw', [{'surface_height_m': 1.5}, {'surface_height_m': -0.1},
                                {'waypoint': ''}, {'reach_m': 1.2},
                                {'approach': {'dx_m': 5}}])
def test_invalid(kw):
    with pytest.raises(ValueError):
        config.parse(_with(**kw))


def test_missing_targets_and_height():
    with pytest.raises(ValueError):
        config.parse({'graph': 'g'})
    with pytest.raises(ValueError):
        config.parse({'targets': {'t': {'waypoint': 'w'}}})


def test_unknown_target():
    with pytest.raises(KeyError):
        config.parse(BASE).target('nope')


def test_graph_relative_to_yaml(tmp_path):
    (tmp_path / 'deliver.yaml').write_text('graph: mygraph\ntargets:\n  t: {waypoint: w, surface_height_m: 0}\n')
    assert config.load(tmp_path / 'deliver.yaml').graph == tmp_path / 'mygraph'

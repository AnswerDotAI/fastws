import os, shutil, subprocess, pytest
import tomllib
import fastws.core as core
from fastws.cargo import _render_sccache_config


def test_setup_preserves_existing_destinations(tmp_path):
    marker = tmp_path/'keep.txt'
    marker.write_text('personal work')
    with pytest.raises(SystemExit, match='exists'): core.ws_setup('org/base', str(tmp_path))
    assert marker.read_text() == 'personal work'
    link = tmp_path/'link'
    link.symlink_to(tmp_path/'missing')
    with pytest.raises(SystemExit, match='exists'): core.ws_setup('org/base', str(link))
    assert link.is_symlink() and not (tmp_path/'missing').exists()


def test_sccache_config_merge_and_schema(tmp_path):
    ws1, ws2 = tmp_path/'ws1', tmp_path/'ws2'
    ws1.mkdir()
    ws2.mkdir()
    existing = 'server_startup_timeout_ms = 5000\n\n[dist]\nscheduler_url = "http://1.2.3.4:10600"\n\n[cache.multilevel]\nchain = ["disk", "s3"]\n\n[cache.s3]\nbucket = "aai-sccache-us"\n'
    rendered = _render_sccache_config(ws1, existing)
    assert _render_sccache_config(ws1, rendered) == rendered
    merged = _render_sccache_config(ws2, rendered)
    data = tomllib.loads(merged)
    assert data['server_startup_timeout_ms'] == 5000 and data['dist']['scheduler_url'] == 'http://1.2.3.4:10600'
    assert data['basedirs'] == [str(ws1.resolve()), str(ws2.resolve())]
    assert set(data['cache']) == {'disk'}
    if os.name != 'nt' and (sc := shutil.which('sccache')):
        env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), SCCACHE_SERVER_UDS=str(tmp_path/'sc.sock'))
        cfg = tmp_path/'sccache.toml'
        cfg.write_text(merged)
        r = subprocess.run([sc, '--stop-server'], env=env | {'SCCACHE_CONF': str(cfg)}, capture_output=True, text=True)
        assert 'Stopping sccache server' in r.stdout, r.stderr

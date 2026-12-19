"""Check the dedicated blog nginx template and attachment routing."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def render_config(tmp_path):
    allow_map = tmp_path / "allow.map.conf"
    index_page = hashlib.sha256(b"index.md").hexdigest() + ".html"
    allow_map.write_text(
        'map $uri $sb_fs_allowed { default 0; "/.fs/assets/photo.png" 1; }\n'
        'map $uri $sb_fs_allowed_asset { default 0; "/assets/photo.png" 1; }\n'
        f'map $uri $sb_page {{ default ""; "/" {index_page}; "/index" {index_page}; }}\n'
    )
    redirects_map = tmp_path / "redirects.map.conf"
    redirects_map.write_text('map $uri $sb_redirect { default ""; }\n')
    mime_types = tmp_path / "mime.types"
    mime_types.write_text("types {}\n")
    (tmp_path / "logs").mkdir()
    (tmp_path / "nginx/tmp").mkdir(parents=True)

    def quote(value):
        return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'

    config = (ROOT / "site/sb-blog-nginx.conf").read_text()
    config = config.replace('/etc/nginx/sb-fs-allow.map.conf', quote(allow_map))
    config = config.replace('/etc/nginx/sb-redirects.map.conf', quote(redirects_map))
    config = config.replace('@STATIC@', quote(tmp_path / 'static'))
    config = config.replace('@SPACE@', quote(str(tmp_path / 'space') + '/'))
    config = config.replace('@WEB@', quote(tmp_path / 'web'))
    # The service's fixed OCI runtime and MIME paths are not available on all test hosts.
    for relative in ('nginx.pid', 'tmp/body', 'tmp/proxy', 'tmp/fastcgi', 'tmp/uwsgi', 'tmp/scgi'):
        config = config.replace('/home/ubuntu/sb-site/nginx/' + relative, quote(tmp_path / 'nginx' / relative))
    config = config.replace('/etc/nginx/mime.types', quote(mime_types))
    return config


def test_attachment_routes_are_allowlisted_and_unknown_pages_are_denied(tmp_path):
    config = render_config(tmp_path)
    assert re.search(r'location\s+\^~\s+/\.fs/\s*\{\s*'
                     r'if\s*\(\$sb_fs_allowed\s*=\s*0\)\s*\{\s*return 404;\s*\}'
                     r'\s*alias\s+"[^"]+/space/";\s*\}', config)
    assert re.search(r'location\s+~\*\s+\\\.\(jpe\?g\|png\|pdf\|txt\|docx\)\$\s*\{\s*'
                     r'if\s*\(\$sb_fs_allowed_asset\s*=\s*0\)\s*\{\s*return 404;\s*\}'
                     r'\s*root\s+"[^"]+/space/";\s*\}', config)
    assert 'if ($sb_page = "") { return 404; }' in config
    assert 'try_files /$sb_page =404;' in config
    assert 'proxy_pass' not in config
    assert not any(path in config for path in ('location = /.config', 'location = /.tooling',
                                                'location = /.dashboard', 'location = /.auth'))


def test_rendered_nginx_config(tmp_path):
    config = render_config(tmp_path)
    maps = (tmp_path / 'allow.map.conf').read_text()
    assert 'map $uri $sb_page { default "";' in maps
    for path in ('/.config', '/.tooling', '/.dashboard', '/.auth'):
        assert path not in maps
    nginx = shutil.which('nginx')
    if nginx is None:
        pytest.skip('nginx is not on PATH')
    if os.geteuid() == 0:
        pytest.skip('nginx configuration tests must not run as root')
    config_file = tmp_path / 'nginx.conf'
    config_file.write_text(config)
    result = subprocess.run(
        [nginx, '-t', '-p', str(tmp_path), '-c', str(config_file)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_static_and_web_files_use_generation_roots():
    text = (ROOT / "site/sb-blog-nginx.conf").read_text(encoding="utf-8")
    assert "root @STATIC@;" in text
    assert "location = /index.xml {\n      root @WEB@;" in text
    assert re.search(r'location ~ \^/\(favicon\\\.ico\|icon\\\.png\|apple-touch-icon\\\.png\|og-image\\\.png\)\$ \{\s*root @WEB@;', text)
    assert "location ~ ^/(reader\\.css|reader\\.js|search\\.json)$ { try_files $uri =404; }" in text
    assert "alias @SPACE@;" in text and "root @SPACE@;" in text
    assert "if ($sb_page = \"\") { return 404; }" in text
    assert "proxy_pass" not in text
    assert not any(path in text for path in ("location = /.config", "location = /.tooling",
                                               "location = /.dashboard", "location = /.auth"))


def test_template_placeholders_are_static_generation_paths(tmp_path):
    text = (ROOT / "site/sb-blog-nginx.conf").read_text(encoding="utf-8")
    rendered = render_config(tmp_path)
    assert all(placeholder not in rendered for placeholder in ('@STATIC@', '@SPACE@', '@WEB@', '@READER@'))
    assert str(tmp_path / 'static') in rendered
    assert str(tmp_path / 'space') + '/' in rendered
    assert str(tmp_path / 'web') in rendered
    assert "proxy_set_header" not in text and "sub_filter" not in text

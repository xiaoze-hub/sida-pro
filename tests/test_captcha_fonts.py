"""验证码字体发现（跨平台）单测 —— issue #98「Windows 运行登录验证码不显示」。

根因：`_FONT_CANDIDATES` 只有 Linux 路径，Windows 上一个都不存在 → `_font()` 抛
`CaptchaUnavailable` → `/api/auth/captcha` 503 → 登录页验证码区域空白。
"""
from __future__ import annotations

import os

import pytest

from src.core import captcha as cap


def test_candidates_include_windows_fonts(monkeypatch, tmp_path):
    """Windows 环境必须把 %WINDIR%\\Fonts\\*.ttf 放进候选。"""
    monkeypatch.setenv("WINDIR", r"C:\Windows")
    monkeypatch.delenv("CAPTCHA_FONT", raising=False)
    monkeypatch.setattr(os, "name", "nt")
    paths = cap._candidate_paths()
    lowered = [p.lower() for p in paths]
    assert "c:\\windows\\fonts\\arialbd.ttf" in lowered
    assert "c:\\windows\\fonts\\segoeui.ttf" in lowered


def test_captcha_font_env_override_has_priority(monkeypatch, tmp_path):
    fake = tmp_path / "my.ttf"
    fake.write_bytes(b"not-a-real-font")
    monkeypatch.setenv("CAPTCHA_FONT", str(fake))
    paths = cap._candidate_paths()
    assert paths[0] == str(fake)


def test_font_uses_env_override(tmp_path):
    """CAPTCHA_FONT 指向真实字体时应直接用它。"""
    real = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    if not os.path.exists(real):
        pytest.skip("本机没有 DejaVu，跳过（CI 的 Linux runner 有）")
    os.environ["CAPTCHA_FONT"] = real
    try:
        font = cap._font(30)
    finally:
        os.environ.pop("CAPTCHA_FONT", None)
    assert font.getbbox("A")[3] - font.getbbox("A")[1] >= 18


def test_font_falls_back_to_pillow_scalable_default(monkeypatch):
    """系统一个字体都没有（精简 Windows / scratch 镜像）也必须能出图，而不是 503。"""
    monkeypatch.delenv("CAPTCHA_FONT", raising=False)
    monkeypatch.setattr(cap.os.path, "exists", lambda p: False)
    font = cap._font(30)
    bbox = font.getbbox("A")
    assert bbox[3] - bbox[1] >= 18  # 不是 11px 位图字体


def test_render_png_works_without_system_fonts(monkeypatch):
    """端到端：没有系统字体时仍要产出合法 PNG（回归 issue #98）。"""
    monkeypatch.delenv("CAPTCHA_FONT", raising=False)
    monkeypatch.setattr(cap.os.path, "exists", lambda p: False)
    png = cap.render_png("AB23C", seed=7)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 800


def test_render_png_raises_when_nothing_available(monkeypatch):
    """连 Pillow 内置字体都没有时，必须显式报错而不是发一张看不清的废图。"""
    monkeypatch.delenv("CAPTCHA_FONT", raising=False)
    monkeypatch.setattr(cap.os.path, "exists", lambda p: False)
    monkeypatch.setattr(cap, "_scalable_default", lambda size: None)
    with pytest.raises(cap.CaptchaUnavailable):
        cap.render_png("AB23C", seed=1)


def test_render_png_does_not_leak_answer_in_metadata():
    """PNG 里不能带明文答案（PNG tEXt 块会泄露）。"""
    png = cap.render_png("QWERT", seed=3)
    assert b"QWERT" not in png

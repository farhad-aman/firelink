from pathlib import Path

from firelink import platform


def test_open_and_reveal_commands_on_darwin(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_text("x")
    assert platform.open_command(target, platform="darwin") == ["open", str(target)]
    assert platform.reveal_command(target, platform="darwin") == ["open", "-R", str(target)]


def test_open_and_reveal_commands_on_linux(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_text("x")
    assert platform.open_command(target, platform="linux") == ["xdg-open", str(target)]
    assert platform.reveal_command(target, platform="linux") == ["xdg-open", str(tmp_path)]
    assert platform.reveal_command(tmp_path, platform="linux") == ["xdg-open", str(tmp_path)]


def test_clipboard_commands_on_darwin():
    assert platform.clipboard_read_command(platform="darwin") == ["pbpaste"]
    assert platform.clipboard_write_command(platform="darwin") == ["pbcopy"]


def test_clipboard_commands_on_linux_prefer_wayland_then_x11():
    only_wl = lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else ("/usr/bin/wl-copy" if name == "wl-copy" else None)
    assert platform.clipboard_read_command(platform="linux", which=only_wl, env={"WAYLAND_DISPLAY": "wayland-0"}) == [
        "wl-paste", "--no-newline"
    ]
    assert platform.clipboard_write_command(platform="linux", which=only_wl, env={"WAYLAND_DISPLAY": "wayland-0"}) == [
        "wl-copy"
    ]
    both = lambda name: f"/usr/bin/{name}" if name in ("wl-paste", "wl-copy", "xclip") else None
    assert platform.clipboard_read_command(platform="linux", which=both, env={}) == [
        "xclip", "-selection", "clipboard", "-o"
    ]
    assert platform.clipboard_write_command(platform="linux", which=both, env={}) == [
        "xclip", "-selection", "clipboard", "-i"
    ]

    only_xclip = lambda name: f"/usr/bin/{name}" if name == "xclip" else None
    assert platform.clipboard_read_command(platform="linux", which=only_xclip, env={}) == [
        "xclip", "-selection", "clipboard", "-o"
    ]
    assert platform.clipboard_write_command(platform="linux", which=only_xclip, env={}) == [
        "xclip", "-selection", "clipboard", "-i"
    ]

    only_xsel = lambda name: f"/usr/bin/{name}" if name == "xsel" else None
    assert platform.clipboard_read_command(platform="linux", which=only_xsel, env={}) == [
        "xsel", "--clipboard", "--output"
    ]
    assert platform.clipboard_write_command(platform="linux", which=only_xsel, env={}) == [
        "xsel", "--clipboard", "--input"
    ]

    assert platform.clipboard_read_command(platform="linux", which=lambda _n: None, env={}) is None
    assert platform.clipboard_write_command(platform="linux", which=lambda _n: None, env={}) is None

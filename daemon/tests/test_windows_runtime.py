import pytest

from codex_lite_daemon.windows_runtime import default_execution_environment, windows_working_directory


@pytest.mark.parametrize(("path", "windows"), [
    ("/mnt/c/dev/日本語 workspace", r"C:\dev\日本語 workspace"),
    ("/mnt/d", "D:\\"),
    ("/home/user/project", None),
    ("/mnt/c/../d/project", None),
    ("/mnt/c/path:stream", None),
    ("/mnt/c/NUL", None),
])
def test_project_windows_path_mapping(path, windows):
    assert windows_working_directory(path) == windows
    assert default_execution_environment(path) == ("windows" if windows else "wsl")

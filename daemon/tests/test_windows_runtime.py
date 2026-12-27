import pytest

from codex_lite_daemon.windows_runtime import default_execution_environment, windows_path_to_wsl, windows_working_directory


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


@pytest.mark.parametrize(("path", "distro", "windows"), [
    ("/home/user/日本語 workspace", "Ubuntu-24.04", r"\\wsl.localhost\Ubuntu-24.04\home\user\日本語 workspace"),
    ("/home/user/project", "Development Linux", r"\\wsl.localhost\Development Linux\home\user\project"),
    ("/mnt/d/project", "Ubuntu-24.04", r"D:\project"),
    ("/home/user/../project", "Ubuntu-24.04", None),
    ("/home/user/project", r"bad\share", None),
    ("//server/share", "Ubuntu-24.04", None),
])
def test_windows_maps_wsl_projects_without_changing_execution_default(path, distro, windows):
    assert windows_working_directory(path, distro) == windows
    if path.startswith("/home/"):
        assert default_execution_environment(path) == "wsl"


@pytest.mark.parametrize(("path", "mapped"), [
    (r"D:\project\image.png", "/mnt/d/project/image.png"),
    (r"\\?\C:\project\image.png", "/mnt/c/project/image.png"),
    (r"\\?\UNC\wsl.localhost\Ubuntu\home\user\image.png", "/home/user/image.png"),
    (r"\\wsl$\Other\home\user\image.png", None),
    (r"\\fileserver\share\image.png", None),
])
def test_windows_activity_paths_only_map_local_drives_and_this_distribution(path, mapped):
    assert windows_path_to_wsl(path, "Ubuntu") == mapped

import pytest


@pytest.fixture(autouse=True)
def _isolated_shapes(tmp_path, monkeypatch):
    path = tmp_path.parent / "shapes" / tmp_path.name / "shapes.json"
    monkeypatch.setenv("CODE_RUNNER_SHAPES_PATH", str(path))


@pytest.fixture(autouse=True)
def _isolated_approvals(tmp_path, monkeypatch):
    path = tmp_path / "home" / ".config" / "code-runner" / "approved-servers.json"
    monkeypatch.setattr("code_runner.server_approvals.approvals_path", lambda: path)

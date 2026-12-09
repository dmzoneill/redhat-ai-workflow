"""Deploy logs must omit kubeconfig paths and bonfire arguments."""

import logging

import pytest

from tool_modules.aa_bonfire.src import common, tools_basic, tools_extra

SECRET_KUBECONFIG = "/home/secret/kube/config.e"
SECRET_DIGEST = "ab" * 32
SECRET_TEMPLATE = "cd" * 20
BILLING_COMPONENT = "tower-analytics-billing-clowdapp"
APP_CFG = {
    "image_base": "quay.io/example/automation-analytics-backend",
    "component": BILLING_COMPONENT,
    "app_name": "tower-analytics",
    "ref_env": "insights-production",
}


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Join captured log messages."""
    return "\n".join(record.getMessage() for record in caplog.records)


def _stub_deploy(monkeypatch: pytest.MonkeyPatch, module: object) -> None:
    """Replace config and bonfire execution with in-memory stand-ins."""
    monkeypatch.setattr(module, "get_app_config", lambda billing=False: dict(APP_CFG))
    monkeypatch.setattr(module, "get_ephemeral_kubeconfig", lambda: SECRET_KUBECONFIG)

    async def _run(*_args, **_kwargs):
        return True, "deployed"

    monkeypatch.setattr(module, "run_bonfire", _run)


def _assert_secrets_hidden(logged: str) -> None:
    """Kubeconfig paths and billing component names stay out of logs."""
    assert SECRET_KUBECONFIG not in logged
    assert BILLING_COMPONENT not in logged


@pytest.mark.asyncio
async def test_run_bonfire_does_not_log_arguments_or_kubeconfig(caplog, monkeypatch):
    """The shared bonfire runner does not log argv or the kubeconfig path."""
    monkeypatch.setattr(common, "get_ephemeral_kubeconfig", lambda: SECRET_KUBECONFIG)

    async def _auth(*_args, **_kwargs):
        return True, ""

    async def _run_cmd(*_args, **_kwargs):
        return True, "ok"

    monkeypatch.setattr(common, "ensure_cluster_auth", _auth)
    monkeypatch.setattr(common, "run_cmd", _run_cmd)

    with caplog.at_level(logging.INFO):
        ok, output = await common.run_bonfire(
            ["deploy", "--set-parameter", f"comp/IMAGE_TAG={SECRET_DIGEST}", SECRET_KUBECONFIG]
        )

    assert ok is True
    assert output == "ok"
    logged = _logged(caplog)
    assert "Running bonfire" in logged
    assert SECRET_DIGEST not in logged
    assert SECRET_KUBECONFIG not in logged
    assert "IMAGE_TAG" not in logged


@pytest.mark.asyncio
async def test_deploy_aa_log_omits_sensitive_command(caplog, monkeypatch):
    """AA deploy logs the namespace and leaves the command out of the log."""
    _stub_deploy(monkeypatch, tools_basic)

    async def _run_cmd(*_args, **_kwargs):
        return True, "{}"

    monkeypatch.setattr(tools_basic, "run_cmd", _run_cmd)

    with caplog.at_level(logging.INFO):
        result = await tools_basic.bonfire_deploy_aa_impl(
            "ephemeral-ns",
            SECRET_TEMPLATE,
            SECRET_DIGEST,
            billing=True,
        )

    logged = _logged(caplog)
    assert "Deploying AA namespace=ephemeral-ns" in logged
    _assert_secrets_hidden(logged)
    assert SECRET_DIGEST not in logged
    assert SECRET_TEMPLATE not in logged
    assert "quay.io" not in logged
    assert "IMAGE_TAG" not in logged
    assert SECRET_KUBECONFIG in result[0].text


@pytest.mark.asyncio
async def test_local_deploy_log_omits_sensitive_command(caplog, monkeypatch):
    """Local deploy logs the namespace and leaves the command out of the log."""
    _stub_deploy(monkeypatch, tools_extra)

    with caplog.at_level(logging.INFO):
        result = await tools_extra.bonfire_deploy_aa_local_impl("ephemeral-ns", billing=True)

    logged = _logged(caplog)
    assert "Local deploy namespace=ephemeral-ns" in logged
    _assert_secrets_hidden(logged)
    assert "bonfire deploy" not in logged
    assert SECRET_KUBECONFIG in result[0].text

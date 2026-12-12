"""DEV-166: importing a client module has no logging side effects."""


def test_importing_client_config_does_not_configure_root_logging():
    """DEV-166: importing any client module used to hijack root logging and
    create a $HOME log file as an import side effect."""
    import pathlib

    from coding_model_client import config as client_config

    src = pathlib.Path(client_config.__file__).read_text()
    module_level = [ln for ln in src.splitlines()
                    if ln.startswith("logging.basicConfig")]
    assert not module_level, "basicConfig must live inside setup_logging()"
    assert hasattr(client_config, "setup_logging")

import pathlib
import subprocess


ROOT = pathlib.Path(__file__).resolve().parents[1]
INSTALL_SCRIPTS = tuple(path for path in (
    ROOT / "scripts" / "install.sh",
    ROOT.parents[0] / "mksaas-template" / "public" / "install.sh",
) if path.exists())


def read_script(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def test_install_script_has_valid_bash_syntax():
    for script in INSTALL_SCRIPTS:
        subprocess.run(["bash", "-n", str(script)], check=True)


def test_install_script_accepts_deploy_page_order_settings():
    for path in INSTALL_SCRIPTS:
        script = read_script(path)

        for name in (
            "SPLIT_ORDER_ENABLED",
            "SPLIT_ORDER_THRESHOLD",
            "SPLIT_ORDER_MIN_VALUE",
            "SPLIT_ORDER_MAX_VALUE",
            "MIN_ORDER_SIZE_SOL",
            "MIN_ORDER_SIZE_ETH",
            "MIN_ORDER_SIZE_BTC",
        ):
            assert f"PRE_{name}" in script
            assert f"{name}=" in script


def test_install_script_preserves_existing_install_data():
    for path in INSTALL_SCRIPTS:
        script = read_script(path)

        assert 'rm -rf "$INSTALL_DIR"' not in script
        assert "backup_existing_file" in script
        assert "data/accounts.json" in script


def test_install_script_handles_low_friction_ubuntu_setup():
    for path in INSTALL_SCRIPTS:
        script = read_script(path)

        assert "ensure_root" in script
        assert "install_docker_compose" in script
        assert "docker-compose-plugin" in script
        assert "systemctl enable --now docker" in script
        assert '[ -n "$SUDO_USER" ]' not in script
        assert '${SUDO_USER:-}' in script


def test_install_script_uses_persistent_device_id_for_license_verify():
    for path in INSTALL_SCRIPTS:
        script = read_script(path)

        assert "generate_device_id" in script
        assert 'DEVICE_ID_FILE="$INSTALL_DIR/data/.device_id"' in script
        assert '\\"device_id\\": \\"$DEVICE_ID\\"' in script
        assert '"device_id": "install-script"' not in script

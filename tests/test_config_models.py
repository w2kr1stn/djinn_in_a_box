"""Tests for config/models.py Pydantic configuration models."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from djinn_in_a_box.config.models import (
    AppConfig,
    BuildConfig,
    BuildNetwork,
    ConfigSyncConfig,
    ResourceLimits,
    ServeConfig,
    ShellConfig,
    validate_memory_format,
)


class TestValidateMemoryFormat:
    """Tests for validate_memory_format helper function."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("12G", "12G"),
            ("4096M", "4096M"),
            ("512K", "512K"),
            ("8g", "8G"),  # lowercase normalized
            ("1024m", "1024M"),
            ("256k", "256K"),
        ],
    )
    def test_valid_formats(self, value: str, expected: str) -> None:
        """Test valid memory format strings are accepted and normalized."""
        result = validate_memory_format(value)
        assert result == expected

    @pytest.mark.parametrize(
        "value",
        [
            "",  # empty
            "12",  # no suffix
            "G12",  # suffix before number
            "12 G",  # space
            "12GB",  # two-letter suffix
            "12.5G",  # decimal
            "-12G",  # negative
            "12T",  # invalid suffix
            "abc",  # non-numeric
        ],
    )
    def test_invalid_formats(self, value: str) -> None:
        """Test invalid memory format strings raise ValueError."""
        with pytest.raises(ValueError, match="Invalid memory format"):
            validate_memory_format(value)


class TestResourceLimits:
    """Tests for ResourceLimits model."""

    def test_memory_format_normalization(self) -> None:
        """Test that lowercase memory suffixes are normalized to uppercase."""
        limits = ResourceLimits(memory_limit="8g", memory_reservation="2g")
        assert limits.memory_limit == "8G"
        assert limits.memory_reservation == "2G"

    def test_invalid_memory_format(self) -> None:
        """Test that invalid memory format raises validation error."""
        with pytest.raises(ValidationError, match="Invalid memory format"):
            ResourceLimits(memory_limit="invalid")

    def test_cpu_reservation_cannot_exceed_limit(self) -> None:
        """Test that cpu_reservation cannot exceed cpu_limit."""
        # Valid: reservation <= limit
        limits = ResourceLimits(cpu_limit=4, cpu_reservation=2)
        assert limits.cpu_reservation == 2

        # Invalid: reservation > limit
        with pytest.raises(ValidationError, match="cannot exceed"):
            ResourceLimits(cpu_limit=2, cpu_reservation=4)


class TestShellConfig:
    """Tests for ShellConfig model."""

    def test_omp_theme_path_expansion(self, mock_home: Path) -> None:
        """Test that tilde in omp_theme_path is expanded."""
        shell = ShellConfig.model_validate({"omp_theme_path": "~/.config/theme.omp.json"})
        # Should be expanded to absolute path
        assert shell.omp_theme_path is not None
        assert shell.omp_theme_path.is_absolute()
        assert str(shell.omp_theme_path).endswith(".config/theme.omp.json")


class TestConfigSyncConfig:
    def test_defaults_to_claude(self) -> None:
        assert ConfigSyncConfig().source == "claude"

    @pytest.mark.parametrize("source", ["claude", "codex", "opencode"])
    def test_accepts_supported_sources(self, source: str) -> None:
        config = ConfigSyncConfig.model_validate({"source": source})
        assert config.source == source

    def test_rejects_unknown_source(self) -> None:
        with pytest.raises(ValidationError):
            ConfigSyncConfig.model_validate({"source": "unknown"})


class TestAppConfig:
    """Tests for AppConfig model."""

    def test_code_dir_tilde_expansion(self, mock_home: Path) -> None:
        """Test that tilde in code_dir is expanded."""
        projects_dir = mock_home / "projects"
        projects_dir.mkdir()

        config = AppConfig.model_validate({"code_dir": "~/projects"})
        assert config.code_dir == projects_dir

    def test_code_dir_validation_not_exists(self, tmp_path: Path) -> None:
        """Test that non-existent code_dir raises validation error."""
        nonexistent = tmp_path / "does_not_exist"
        with pytest.raises(ValidationError, match="code_dir does not exist"):
            AppConfig(code_dir=nonexistent)

    def test_code_dir_validation_not_directory(self, tmp_path: Path) -> None:
        """Test that file (not directory) code_dir raises validation error."""
        file_path = tmp_path / "file.txt"
        file_path.touch()
        with pytest.raises(ValidationError, match="code_dir is not a directory"):
            AppConfig(code_dir=file_path)

    @pytest.mark.parametrize("workspace", [None, "projects", "aimi"])
    def test_nested_model_from_dict(self, tmp_path: Path, workspace: str | None) -> None:
        """Test creating AppConfig from nested dictionary (TOML-like)."""
        data = {
            "code_dir": str(tmp_path),
            "timezone": "UTC",
            "resources": {
                "cpu_limit": 4,
                "memory_limit": "8G",
            },
            "shell": {
                "skip_mounts": True,
            },
        }
        if workspace is not None:
            data["workspace"] = workspace
        config = AppConfig.model_validate(data)
        assert config.resources.cpu_limit == 4
        assert config.shell.skip_mounts is True
        assert config.workspace == (workspace or "projects")
        assert config.workspace_target == Path(f"/home/dev/{workspace or 'projects'}")
        assert "workspace_target" not in config.model_dump(mode="json")


class TestServeConfig:
    def test_default_port(self, tmp_path: Path) -> None:
        first = AppConfig(code_dir=tmp_path)
        second = AppConfig(code_dir=tmp_path)
        assert first.serve.opencode_host_port == 49380
        assert first.serve is not second.serve

    @pytest.mark.parametrize("port", [1024, 49381, 65535])
    def test_accepts_port_in_range(self, tmp_path: Path, port: int) -> None:
        config = AppConfig.model_validate(
            {
                "code_dir": tmp_path,
                "serve": {"opencode_host_port": port},
            }
        )
        assert config.serve.opencode_host_port == port

    @pytest.mark.parametrize("port", [1023, 65536, "abc"])
    def test_rejects_invalid_port(self, port: object) -> None:
        with pytest.raises(ValidationError, match="opencode_host_port"):
            ServeConfig.model_validate({"opencode_host_port": port})

    def test_rejects_unknown_settings(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            ServeConfig.model_validate({"host_ip": "0.0.0.0"})

    def test_is_frozen(self) -> None:
        config = ServeConfig()
        with pytest.raises(ValidationError, match="frozen"):
            config.opencode_host_port = 49381


class TestBuildNetwork:
    """BuildKit accepts default/host/none only — a named network is rejected."""

    def test_default_is_conservative(self, tmp_path: Path) -> None:
        assert AppConfig(code_dir=tmp_path).build.network == "default"

    @pytest.mark.parametrize("mode", ["default", "host"])
    def test_accepts_the_offered_modes(self, tmp_path: Path, mode: BuildNetwork) -> None:
        assert AppConfig(code_dir=tmp_path, build=BuildConfig(network=mode)).build.network == mode

    @pytest.mark.parametrize("mode", ["djinn-network", "none", "", "HOST"])
    def test_rejects_everything_else(self, mode: str) -> None:
        """Values arrive from untyped TOML, so validation is the only gate.

        `none` is refused deliberately: buildkit accepts it, but no layer of this
        image can be built without a network. A named network buildkit itself refuses.
        """
        with pytest.raises(ValidationError):
            BuildConfig.model_validate({"network": mode})


@pytest.mark.parametrize(
    ("name", "entry", "cause"),
    [
        ("archive", {"source": "/unplugged", "target": "/archive"}, None),
        ("archive.disk", {"volume": True, "target": "/data", "backup": "none"}, None),
        *[
            ("archive", {"source": "/unplugged", "target": "/archive", "read_only": mode}, None)
            for mode in (True, False)
        ],
        *[
            (
                "archive",
                {"source": "/src", "target": "/dst", "read_only": mode},
                "invalid read_only: value must be a boolean",
            )
            for mode in ("true", 1)
        ],
        *[
            (
                "archive",
                {"volume": True, "target": "/dst", "backup": "none", "read_only": mode},
                "invalid read_only: field is not supported for this mount kind",
            )
            for mode in (True, False)
        ],
        ("bad name", {"source": "/src", "target": "/dst"}, "name"),
        ("x", {"target": "/dst"}, "source"),
        ("x", {"source": "/src"}, "target"),
        ("x", {"source": "relative", "target": "/dst"}, "absolute"),
        ("x", {"source": "/src:bad", "target": "/dst"}, "colon"),
        ("x", {"source": "/src", "target": "relative"}, "absolute"),
        ("x", {"volume": False, "target": "/dst", "backup": "data"}, "true"),
        ("x", {"volume": 1, "target": "/dst", "backup": "data"}, "true"),
        ("x", {"volume": "true", "target": "/dst", "backup": "data"}, "true"),
        ("x", {"volume": True, "target": "/dst"}, "backup"),
        ("x", {"volume": True, "target": "/dst", "backup": "bad"}, "backup"),
        ("x", {"volume": True, "source": "/src", "target": "/dst", "backup": "data"}, "source"),
        ("x", {"volume": True, "marker": "m", "target": "/dst", "backup": "data"}, "marker"),
        ("x", {"source": "/src", "target": "/dst", "backup": "data"}, "backup"),
        ("x", {"source": "/src", "target": "/dst", "unknown": True}, "unknown"),
        *[
            ("x", {"source": "/src", "target": "/dst", "marker": marker}, "marker")
            for marker in ("", ".", "..", "sub/m", "sub\\m")
        ],
        *[
            ("x", {**{"source": "/src", "target": "/dst"}, field: value}, "NUL")
            for field, value in [("source", "/bad\0"), ("target", "/bad\0"), ("marker", "bad\0")]
        ],
        ("x", {"source": 1, "target": "/dst"}, "string"),
        ("x", {"source": "/src", "target": 1}, "string"),
    ],
    ids=[
        "offline-bind",
        "volume",
        "bind-readonly",
        "bind-readwrite",
        "read-only-string",
        "read-only-integer",
        "volume-readonly",
        "volume-readwrite",
        "name",
        "source-required",
        "target-required",
        "source-absolute",
        "source-colon",
        "target-absolute",
        "false",
        "integer",
        "coerced",
        "backup-required",
        "backup-category",
        "volume-source",
        "volume-marker",
        "bind-backup",
        "unsupported",
        "marker-empty",
        "marker-dot",
        "marker-dotdot",
        "marker-slash",
        "marker-backslash",
        "source-nul",
        "target-nul",
        "marker-nul",
        "source-string",
        "target-string",
    ],
)
def test_declaration_schema(tmp_path, name, entry, cause):
    from pydantic import ValidationError

    if cause is None:
        config = AppConfig(code_dir=tmp_path, mounts={name: entry})
        from djinn_in_a_box.config.declarations import BindDeclaration

        assert config.mounts[name].target == entry["target"]
        if isinstance(config.mounts[name], BindDeclaration):
            assert config.mounts[name].read_only is entry.get("read_only", False)
        assert not (tmp_path / "unplugged").exists()
    else:
        # Values and identities must be useful without relying on Pydantic punctuation.
        with pytest.raises(ValidationError) as exc:
            AppConfig(code_dir=tmp_path, mounts={name: entry})
        if cause.startswith("invalid read_only:"):
            assert f"Declared mount '{name}': {cause}." in str(exc.value)
        text = str(exc.value).lower()
        assert name in text
        assert ("contain" if cause == "colon" else cause.lower()) in text

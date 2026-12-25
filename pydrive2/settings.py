import copy
from os import PathLike

SETTINGS_FILE = "settings.yaml"
SETTINGS_STRUCT = {
    "client_config_backend": {
        "type": str,
        "required": True,
        "default": "file",
        "requires": {
            "file": ("client_config_file",),
            "settings": ("client_config",),
            "service": ("service_config",),
        },
    },
    "save_credentials": {
        "type": bool,
        "required": True,
        "default": False,
        "requires": {True: ("save_credentials_backend",), False: ()},
    },
    "get_refresh_token": {"type": bool, "required": False},
    "client_config_file": {
        "type": str | PathLike,
        "required": False,
        "default": "client_secrets.json",
    },
    "save_credentials_backend": {
        "type": str,
        "required": False,
        "requires": {
            "file": ("save_credentials_file",),
            "dictionary": ("save_credentials_dict", "save_credentials_key"),
        },
    },
    "client_config": {
        "type": dict,
        "required": False,
        "struct": {
            "client_id": {"type": str, "required": True},
            "client_secret": {"type": str, "required": True},
            "auth_uri": {
                "type": str,
                "required": True,
                "default": "https://accounts.google.com/o/oauth2/auth",
            },
            "token_uri": {
                "type": str,
                "required": True,
                "default": "https://oauth2.googleapis.com/token",
            },
            "redirect_uri": {
                "type": str,
                "required": True,
                "default": "http://localhost",
            },
        },
    },
    "service_config": {
        "type": dict,
        "required": False,
        "struct": {
            "client_user_email": {
                "type": str,
                "required": True,
                "default": None,
            },
            "client_service_email": {"type": str, "required": False},
            "client_pkcs12_file_path": {
                "type": str | PathLike,
                "required": False,
            },
            "client_json_file_path": {
                "type": str | PathLike,
                "required": False,
            },
            "client_json_dict": {
                "type": dict,
                "required": False,
                "struct": {},
            },
            "client_json": {"type": str, "required": False},
        },
    },
    "oauth_scope": {
        "type": list,
        "required": True,
        "struct": str,
        "default": ["https://www.googleapis.com/auth/drive"],
    },
    "save_credentials_file": {
        "type": str | PathLike,
        "required": False,
        "non_empty": True,
    },
    "save_credentials_dict": {"type": dict, "required": False, "struct": {}},
    "save_credentials_key": {"type": str, "required": False},
}

__all__ = [
    "SETTINGS_FILE",
    "SETTINGS_STRUCT",
    "InvalidConfigError",
    "LoadSettingsFile",
    "SettingsError",
    "ValidateSettings",
]


class SettingsError(OSError):
    """Error while loading/saving settings"""


class InvalidConfigError(OSError):
    """Error trying to read client configuration."""


def LoadSettingsFile(filename=SETTINGS_FILE):
    """Loads settings file in yaml format given file name.

    :param filename: path for settings file. 'settings.yaml' by default.
    :type filename: str.
    :raises: SettingsError
    """
    problem = None
    try:
        with open(filename, "rb") as stream:
            import yaml

            loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
            try:
                data = yaml.load(stream, Loader=loader)
            except (yaml.YAMLError, ValueError) as exc:
                # The parser's own message can quote the file, which may hold secrets.
                problem = type(exc).__name__
                mark = getattr(exc, "problem_mark", None)
                if mark is not None:
                    problem += (
                        f" at line {mark.line + 1}, column {mark.column + 1}"
                    )
    except OSError as exc:
        raise SettingsError(
            f"Cannot read settings file {filename}: {exc.strerror or exc}"
        ) from exc
    if problem is not None:
        # Raising here keeps the parser exception out of the error chain.
        raise SettingsError(
            f"Cannot read settings file {filename}: invalid YAML ({problem})"
        ) from None
    if data is not None and not isinstance(data, dict):
        raise SettingsError(
            f"Settings file {filename} must hold a mapping of settings"
        )
    return data


def ValidateSettings(data):
    """Validate settings in place and fill defaults for the selected backends.

    :param data: dictionary containing all settings.
    :type data: dict.
    :raises: InvalidConfigError
    """
    if not isinstance(data, dict):
        raise InvalidConfigError("Settings must be a mapping")
    _ValidateSettingsStruct(data, SETTINGS_STRUCT)


def _ValidateSettingsStruct(data, struct, *, active=True):
    """Check supplied values in all sections, requiring keys only in active ones."""
    validated = set()

    def validate(key, *, required):
        if key in validated:
            return
        rule = struct[key]
        value = data.get(key)
        if value is None:
            if not required:
                return
            if "default" not in rule:
                raise InvalidConfigError(f"Missing required setting {key}")
            value = data[key] = copy.deepcopy(rule["default"])
        elif not isinstance(value, rule["type"]):
            raise InvalidConfigError(
                f"Setting {key} should be type {rule['type']}"
            )

        validated.add(key)
        if rule.get("non_empty") and not value:
            raise InvalidConfigError(f"Setting {key} cannot be empty")
        if rule["type"] is dict:
            _ValidateSettingsStruct(value, rule["struct"], active=required)
        elif rule["type"] is list and not all(
            isinstance(item, rule["struct"]) for item in value
        ):
            raise InvalidConfigError(
                f"Setting {key} should be list of {rule['struct']}"
            )
        if "requires" in rule:
            if value not in rule["requires"]:
                raise InvalidConfigError(f"Unknown {key}: {value!r}")
            for child in rule["requires"][value]:
                validate(child, required=True)

    for key, rule in struct.items():
        validate(key, required=active and rule["required"])

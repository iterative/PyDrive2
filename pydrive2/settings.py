import copy

import yaml
from yaml import YAMLError, load

SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

SETTINGS_FILE = "settings.yaml"
SETTINGS_STRUCT = {
    "client_config_backend": {
        "type": str,
        "required": True,
        "default": "file",
        "allowed": ("file", "settings", "service"),
        "dependency": [
            {"value": "file", "attribute": ["client_config_file"]},
            {"value": "settings", "attribute": ["client_config"]},
            {"value": "service", "attribute": ["service_config"]},
        ],
    },
    "save_credentials": {
        "type": bool,
        "required": True,
        "default": False,
        "dependency": [
            {"value": True, "attribute": ["save_credentials_backend"]}
        ],
    },
    "get_refresh_token": {"type": bool, "required": False},
    "client_config_file": {
        "type": str,
        "required": False,
        "default": "client_secrets.json",
    },
    "save_credentials_backend": {
        "type": str,
        "required": False,
        "allowed": ("file", "dictionary"),
        "dependency": [
            {"value": "file", "attribute": ["save_credentials_file"]},
            {
                "value": "dictionary",
                "attribute": ["save_credentials_dict", "save_credentials_key"],
            },
        ],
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
            "client_pkcs12_file_path": {"type": str, "required": False},
            "client_json_file_path": {"type": str, "required": False},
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
        "type": str,
        "required": False,
        "non_empty": True,
    },
    "save_credentials_dict": {"type": dict, "required": False, "struct": {}},
    "save_credentials_key": {"type": str, "required": False},
}


class SettingsError(IOError):
    """Error while loading/saving settings"""


class InvalidConfigError(IOError):
    """Error trying to read client configuration."""


def LoadSettingsFile(filename=SETTINGS_FILE):
    """Loads settings file in yaml format given file name.

    :param filename: path for settings file. 'settings.yaml' by default.
    :type filename: str.
    :raises: SettingsError
    """
    try:
        with open(filename, "rb") as stream:
            data = load(stream, Loader=SafeLoader)
    except OSError as exc:
        raise SettingsError(
            f"Cannot read settings file {filename}: {exc.strerror or exc}"
        ) from exc
    except (YAMLError, ValueError) as exc:
        # The parser's own message can quote the file, which may hold secrets.
        problem = type(exc).__name__
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            problem += f" at line {mark.line + 1}, column {mark.column + 1}"
        raise SettingsError(
            f"Cannot read settings file {filename}: invalid YAML ({problem})"
        ) from None
    if data is not None and not isinstance(data, dict):
        raise SettingsError(
            f"Settings file {filename} must hold a mapping of settings"
        )
    return data


def ValidateSettings(data):
    """Validates if current settings is valid.

    :param data: dictionary containing all settings.
    :type data: dict.
    :raises: InvalidConfigError
    """
    if not isinstance(data, dict):
        raise InvalidConfigError("Settings must be a mapping")
    _ValidateSettingsStruct(data, SETTINGS_STRUCT)


def _ValidateSettingsStruct(data, struct):
    """Check supplied settings and require dependencies of the chosen backend."""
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
        if "allowed" in rule and value not in rule["allowed"]:
            raise InvalidConfigError(f"Unknown {key}: {value!r}")
        if rule.get("non_empty") and not value:
            raise InvalidConfigError(f"Setting {key} cannot be empty")
        if rule["type"] is dict:
            _ValidateSettingsStruct(value, rule["struct"])
        elif rule["type"] is list and not all(
            isinstance(item, rule["struct"]) for item in value
        ):
            raise InvalidConfigError(
                f"Setting {key} should be list of {rule['struct']}"
            )
        for dependency in rule.get("dependency", ()):
            if value == dependency["value"]:
                for child in dependency["attribute"]:
                    validate(child, required=True)

    for key, rule in struct.items():
        validate(key, required=rule["required"])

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


_MISSING = object()


def _ValidateSettingsStruct(data, struct):
    """Validates if provided data fits provided structure.

    :param data: dictionary containing settings.
    :type data: dict.
    :param struct: dictionary containing structure information of settings.
    :type struct: dict.
    :raises: InvalidConfigError
    """
    validated: set[str] = set()
    # Validate required elements and any optional elements that are provided.
    for key in struct:
        if key in validated:
            continue
        if struct[key]["required"]:
            _ValidateSettingsElement(data, struct, key, validated)
        elif key in data:
            value = data[key]
            if value is not None:
                _ValidateSettingsElement(
                    data, struct, key, validated, value=value
                )


def _ValidateSettingsElement(
    data, struct, key, validated=None, value=_MISSING
):
    """Validates if provided element of settings data fits provided structure.

    :param data: dictionary containing settings.
    :type data: dict.
    :param struct: dictionary containing structure information of settings.
    :type struct: dict.
    :param key: key of the settings element to validate.
    :type key: str.
    :param validated: keys already validated for this mapping.
    :type validated: set[str] | None.
    :param value: pre-fetched value for key when already read from data.
    :raises: InvalidConfigError
    """
    if validated is not None:
        if key in validated:
            return
        validated.add(key)
    # Check if data exists. If not, check if default value exists.
    if value is _MISSING:
        value = data.get(key)
    data_type = struct[key]["type"]
    if value is None:
        try:
            default = struct[key]["default"]
        except KeyError:
            raise InvalidConfigError(
                f"Missing required setting {key}"
            ) from None
        else:
            value = data[key] = copy.deepcopy(default)
    # If data exists, Check type of the data
    elif not isinstance(value, data_type):
        raise InvalidConfigError(f"Setting {key} should be type {data_type}")
    allowed = struct[key].get("allowed")
    if allowed is not None and value not in allowed:
        raise InvalidConfigError(f"Unknown {key}: {value!r}")
    if struct[key].get("non_empty") and not value:
        raise InvalidConfigError(f"Setting {key} cannot be empty")
    # If type of this data is dict, check if structure of the data is valid.
    if data_type is dict:
        _ValidateSettingsStruct(value, struct[key]["struct"])
    # If type of this data is list, check if all values in the list is valid.
    elif data_type is list:
        for element in value:
            if not isinstance(element, struct[key]["struct"]):
                raise InvalidConfigError(
                    f"Setting {key} should be list of {struct[key]['struct']}"
                )
    # Check dependency of this attribute.
    dependencies = struct[key].get("dependency")
    if dependencies:
        for dependency in dependencies:
            if value == dependency["value"]:
                for reqkey in dependency["attribute"]:
                    if validated is None or reqkey not in validated:
                        _ValidateSettingsElement(
                            data, struct, reqkey, validated
                        )

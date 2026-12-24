import json
import os
from configparser import ConfigParser
from typing import Any

default_lang_dict: dict[str, Any] = {}
lang_dict: dict[str, Any] = {}


def load_lang(lang: str) -> None:
    global lang_dict, default_lang_dict
    root_dir = os.path.dirname(__file__)
    with open(os.path.join(root_dir, "lang/en_US.json")) as f:
        default_lang_dict = json.load(f)
    with open(os.path.join(root_dir, f"lang/{lang}.json")) as f:
        lang_dict = json.load(f)


def tr_cli(option: str, *argv: Any, **kwargs: Any) -> str:
    try:
        if option in lang_dict['cli'] and lang_dict['cli'][option]:
            string = lang_dict['cli'][option]
        else:
            string = default_lang_dict['cli'][option]
    except KeyError:
        raise KeyError(f"Missed strings in language file: '{option}'. ") from None
    return _tr(string, *argv, **kwargs)


def tr_web(option: str, *argv: Any, **kwargs: Any) -> str:
    try:
        if option in lang_dict['web'] and lang_dict['web'][option]:
            string = lang_dict['web'][option]
        else:
            string = default_lang_dict['web'][option]
    except KeyError:
        raise KeyError(f"Missed strings in language file: '{option}'. ") from None
    return _tr(string, *argv, **kwargs)


def _tr(string: str, *argv: Any, **kwargs: Any) -> str:
    if argv or kwargs:
        try:
            formatted = string.format(*argv, **kwargs)
            return formatted
        except KeyError as e:
            raise KeyError(
                "Missed/Unexpected placeholder {{{placeholder}}} in string "
                "'{string}'. ".format(placeholder=str(e).strip("'"),
                                      string=string)) from e
        except TypeError as e:
            raise KeyError(
                f"Missed placeholder in string '{string}'. ") from e
    else:
        return string


def commands(command: str, config: ConfigParser) -> str:
    try:
        string = config.get("commands", command)
        return string
    except KeyError:
        raise KeyError(f"Missed command in configuration file: '{command}'. ") from None

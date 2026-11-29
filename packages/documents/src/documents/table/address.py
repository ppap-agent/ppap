"""One-based column and cell addresses in original tables."""

import re


def col_name(number: int) -> str:
    if type(number) is not int or number < 1:
        raise ValueError(f"Invalid column: {number}")
    text = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        text = chr(65 + remainder) + text
    return text


def col_number(text: str | int) -> int:
    if isinstance(text, int) and text > 0:
        return text
    if not re.fullmatch("[A-Z]+", str(text)):
        raise ValueError(f"Invalid column: {text}")
    number = 0
    for letter in str(text):
        number = number * 26 + ord(letter) - 64
    return number


def ref(row: int, column: int) -> str:
    return f"{col_name(column)}{row}"

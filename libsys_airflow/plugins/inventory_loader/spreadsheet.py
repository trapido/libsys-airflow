"""Read the inventory loader spreadsheet into a list of plain dicts (pandas + openpyxl)."""

import pandas as pd

from libsys_airflow.plugins.inventory_loader.mappings import COLUMNS, SHEET_NAME


def read_rows(file) -> list[dict]:
    """
    Returns one dict per non-empty row, keyed by the field names in mappings.COLUMNS,
    plus ``row_number`` (the Excel row, for display). Raises ValueError for a bad file.
    """
    try:
        workbook = pd.ExcelFile(file, engine="openpyxl")
    except Exception as error:
        raise ValueError(
            f"Could not open the file as an Excel (.xlsx) workbook: {error}"
        )

    if SHEET_NAME not in workbook.sheet_names:
        raise ValueError(
            f"Sheet '{SHEET_NAME}' not found. Sheets: {workbook.sheet_names}"
        )

    # IMPORTANT: keep both settings. By default pandas guesses a type for every column and
    # treats text such as "NA" or "nan" as missing, which would silently damage values:
    # the MARC language code "nan" would vanish, ISBN "0123456789" would lose its zero.
    # dtype=str reads every cell as the text Excel holds (31 -> "31", "31 pages" unchanged)
    # and keep_default_na=False keeps empty cells as "" instead of NaN.
    frame = workbook.parse(SHEET_NAME, dtype=str, keep_default_na=False)

    # column header in the spreadsheet (without the trailing "*") -> field name
    fields = {}
    for column in frame.columns:
        name = str(column).rstrip("*").strip()
        if name in COLUMNS:
            fields[column] = COLUMNS[name]

    missing = [
        header for header, field in COLUMNS.items() if field not in fields.values()
    ]
    if missing:
        found = [
            str(c).rstrip("*").strip() for c in frame.columns if "Unnamed" not in str(c)
        ]
        raise ValueError(f"Missing columns in row 1: {missing}. Columns found: {found}")

    result = []
    for position, record in enumerate(frame.to_dict("records")):
        row = {field: record[column].strip() for column, field in fields.items()}
        if any(row.values()):
            row["row_number"] = position + 2  # row 1 holds the headers
            result.append(row)
    return result

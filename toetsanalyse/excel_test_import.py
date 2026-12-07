"""Read and validate the ToetsVizier question workbook without changing the database."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from string import ascii_uppercase

from openpyxl import load_workbook

from .database import STANDARD_TAXONOMIES, SubjectDatabase
from .results import ResultValidationError, normalize_multiple_choice_response

TEST_COLUMNS = "formaatversie titel vak niveau leerjaar periode".split()
QUESTION_COLUMNS = "vraagnummer opgave_nummer opgave_titel onderwerp vraagtype max_punten antwoordsleutel".split()
PROPERTY_COLUMNS = "classificatie_id naam type niveau leerjaar volgnummer waarde".split()
TAXONOMY_COLUMNS = "taxonomie_id naam standaard volgnummer waarde".split()
PROPERTY_SHEET = "Vraagclassificaties"
TAXONOMY_SHEET = "Taxonomieën"
OPTION_TYPES = {"keuzelijst", "meerkeuze"}
PROPERTY_TYPES = OPTION_TYPES | {"tekst", "getal", "ja/nee", "opmerking"}
STANDARD_NAMES = {name.casefold(): name for name in STANDARD_TAXONOMIES}
PERIODS = tuple([f"Periode {n}" for n in range(1, 5)] + [f"Toetsweek {n}" for n in range(1, 4)] + ["Anders"])


class TestImportError(ValueError):
    """A validation issue with a source coordinate."""


class DuplicateImportTitle(TestImportError):
    """The target context already contains this title."""


def fail(sheet, row, column, reason):
    raise TestImportError(f"{sheet}, rij {row}, kolom {column}: {reason}")


def clean(value):
    return "" if value is None else str(value).strip()


def integer(value, minimum, maximum):
    if isinstance(value, bool):
        return None
    try:
        n = Decimal(clean(value))
        if n.is_finite() and minimum <= n <= maximum and n == n.to_integral_value():
            return int(n)
    except InvalidOperation:
        pass
    return None


def identifier(value, sheet, row, col):
    value = clean(value)
    if not value:
        fail(sheet, row, col, "een identificatie is verplicht.")
    return value


def choice_order(rows):
    return tuple(dict.fromkeys(value for order, row, value in sorted(rows)))


@dataclass
class Definition:
    name: str
    kind: str
    row: int
    options: tuple[str, ...] = ()


@dataclass
class ImportedQuestion:
    number: str
    exercise_number: str
    exercise_title: str
    description: str
    points: int
    answer: str | None
    properties: dict[str, str] = field(default_factory=dict)
    taxonomies: dict[str, str] = field(default_factory=dict)


@dataclass
class ExcelTest:
    title: str
    subject: str
    level: str
    grade: str
    period: str
    row: int
    questions: list[ImportedQuestion]
    properties: dict[str, Definition]
    taxonomies: dict[str, Definition]
    warnings: tuple[str, ...] = ()

    @property
    def total_points(self):
        return sum(question.points for question in self.questions)


def sheet_data(workbook, name, required, *, legacy_question_type=False):
    if name not in workbook.sheetnames:
        fail(name, 1, "(tabblad)", "verplicht tabblad ontbreekt.")
    sheet = workbook[name]
    rows = enumerate(sheet.iter_rows(), 1)
    _, header = next(rows, (1, ()))
    headers = [clean(cell.value) for cell in header]
    legacy = headers.count("vraagtype") == 2 and "classificatie_vraagtype" not in headers and legacy_question_type
    if legacy:
        second = [i for i, key in enumerate(headers) if key == "vraagtype"][1]
        headers[second] = "classificatie_vraagtype"
    seen = set()
    for col in headers:
        if col and col in seen:
            fail(name, 1, col, "dubbele kolomkop.")
        seen.add(col)
    for col in required:
        if col not in seen:
            fail(name, 1, col, "verplichte kolom ontbreekt.")
    data = []
    for row_number, cells in rows:
        if not any(clean(cell.value) for cell in cells):
            continue
        row = {}
        for index, cell in enumerate(cells):
            key = headers[index] if index < len(headers) else ""
            if cell.value is None:
                continue
            if not key:
                fail(name, row_number, getattr(cell, "column_letter", str(index + 1)), "waarde zonder kolomkop.")
            if cell.data_type in ("f", "e"):
                fail(name, row_number, key, "gebruik een vaste waarde, geen formule of Excel-fout.")
            row[key] = cell.value
        data.append((row_number, row))
    return [h for h in headers if h], data, legacy


def read_properties(rows, level, grade, legacy):
    definitions = {}
    option_rows = defaultdict(list)
    applicable = set()
    names = {}
    seen_rows = set()
    legacy_definition = False
    for pos, row in rows:
        key = identifier(row.get("classificatie_id"), PROPERTY_SHEET, pos, "classificatie_id")
        name = identifier(row.get("naam"), PROPERTY_SHEET, pos, "naam")
        if legacy and key == "vraagtype" and name == "Vraagtype":
            key = "classificatie_vraagtype"
            legacy_definition = True
        field_type = clean(row.get("type")).lower()
        if field_type not in PROPERTY_TYPES:
            fail(PROPERTY_SHEET, pos, "type", "onbekend classificatietype.")
        old = definitions.setdefault(key, Definition(name, field_type, pos))
        if (old.name, old.kind) != (name, field_type):
            fail(PROPERTY_SHEET, pos, "classificatie_id", "naam of type wijkt af voor dezelfde ID.")
        if names.setdefault(name.casefold(), key) != key:
            fail(PROPERTY_SHEET, pos, "naam", "dezelfde naam heeft meerdere classificatie-ID's.")
        row_level = clean(row.get("niveau")).casefold()
        row_grade = clean(row.get("leerjaar"))
        if row_grade and integer(row_grade, 1, 6) is None:
            fail(PROPERTY_SHEET, pos, "leerjaar", "gebruik een geheel leerjaar van 1 t/m 6.")
        row_grade = str(integer(row_grade, 1, 6)) if row_grade else ""
        matches = (not row_level or row_level == level.casefold()) and (not row_grade or row_grade == grade)
        if matches:
            applicable.add(key)
        value = clean(row.get("waarde"))
        order = clean(row.get("volgnummer"))
        if value:
            if field_type not in OPTION_TYPES:
                fail(PROPERTY_SHEET, pos, "waarde", "dit type heeft geen keuzewaarden.")
            order = integer(order, 1, 1_000_000)
            if order is None:
                fail(PROPERTY_SHEET, pos, "volgnummer", "gebruik een positief geheel volgnummer.")
            identity = (key, row_level, row_grade, value)
            if identity in seen_rows:
                fail(PROPERTY_SHEET, pos, "waarde", "de optie komt al voor voor dit niveau en leerjaar.")
            seen_rows.add(identity)
            if matches:
                option_rows[key].append((order, pos, value))
        elif order:
            fail(PROPERTY_SHEET, pos, "waarde", "bij een volgnummer hoort een keuzewaarde.")
    if legacy and not legacy_definition:
        fail("Vragen", 1, "vraagtype", "dubbele kolomkop zonder herkenbare standaardclassificatie Vraagtype.")
    for key, definition in definitions.items():
        definition.options = choice_order(option_rows[key])
    return definitions, applicable


def read_taxonomies(rows):
    definitions = {}
    names = {}
    options = defaultdict(list)
    for pos, row in rows:
        key = identifier(row.get("taxonomie_id"), TAXONOMY_SHEET, pos, "taxonomie_id")
        name = identifier(row.get("naam"), TAXONOMY_SHEET, pos, "naam")
        standard_flag = clean(row.get("standaard")).casefold()
        if standard_flag not in {"true", "1", "ja", "false", "0", "nee"}:
            fail(TAXONOMY_SHEET, pos, "standaard", "gebruik waar/onwaar (ja/nee of 1/0).")
        is_standard = standard_flag in {"true", "1", "ja"}
        if is_standard != (name in STANDARD_TAXONOMIES) or (key in STANDARD_NAMES and STANDARD_NAMES[key] != name):
            fail(TAXONOMY_SHEET, pos, "naam", "gebruik de exacte naam van een standaardtaxonomie.")
        kind = "standard" if is_standard else "custom"
        previous = definitions.setdefault(key, Definition(name, kind, pos))
        if (previous.name, previous.kind) != (name, kind):
            fail(TAXONOMY_SHEET, pos, "taxonomie_id", "naam of standaardstatus wijkt af voor dezelfde ID.")
        if names.setdefault(name.casefold(), key) != key:
            fail(TAXONOMY_SHEET, pos, "naam", "dezelfde naam heeft meerdere taxonomie-ID's.")
        value = identifier(row.get("waarde"), TAXONOMY_SHEET, pos, "waarde")
        if is_standard and value not in STANDARD_TAXONOMIES[name]:
            fail(TAXONOMY_SHEET, pos, "waarde", f"geen exacte waarde van {name}: {value!r}.")
        order = integer(row.get("volgnummer"), 1, 1_000_000)
        if order is None:
            fail(TAXONOMY_SHEET, pos, "volgnummer", "gebruik een positief geheel volgnummer.")
        if any(previous_value == value for _, _, previous_value in options[key]):
            fail(TAXONOMY_SHEET, pos, "waarde", "dubbele taxonomiewaarde.")
        options[key].append((order, pos, value))
    for key, definition in definitions.items():
        definition.options = choice_order(options[key])
        if definition.kind == "standard" and set(definition.options) != set(STANDARD_TAXONOMIES[definition.name]):
            fail(TAXONOMY_SHEET, definition.row, "waarde", f"de standaardwaarden van {definition.name} zijn onvolledig.")
    return definitions


def validate_property(value, key, definition, row):
    if definition.kind in OPTION_TYPES and value not in definition.options:
        fail("Vragen", row, key, f"{value!r} is geen keuzeoptie voor dit niveau en leerjaar.")
    if definition.kind == "ja/nee" and value not in {"Ja", "Nee"}:
        fail("Vragen", row, key, "gebruik Ja of Nee.")
    if definition.kind == "getal":
        try:
            if math.isfinite(float(value.replace(",", "."))):
                return
        except ValueError:
            pass
        fail("Vragen", row, key, "gebruik een geldig getal.")


def read_excel_test(path: Path | str) -> ExcelTest:
    try:
        workbook = load_workbook(path, read_only=True, keep_links=False)
    except Exception as error:
        raise TestImportError(f"Excel-bestand niet leesbaar: {error}") from error
    try:
        _, meta, _ = sheet_data(workbook, "Toets", TEST_COLUMNS)
        if len(meta) != 1:
            fail("Toets", meta[1][0] if len(meta) > 1 else 2, "titel", "verwacht precies één gegevensrij.")
        row_num, row = meta[0]
        if integer(row.get("formaatversie"), 1, 1) != 1:
            fail("Toets", row_num, "formaatversie", "alleen formaatversie 1 wordt ondersteund.")
        title, subject, level, raw_period = (
            identifier(row.get(col), "Toets", row_num, col) for col in ("titel", "vak", "niveau", "periode")
        )
        level = level.casefold()
        grade = integer(row.get("leerjaar"), 1, 6)
        if grade is None:
            fail("Toets", row_num, "leerjaar", "gebruik een heel leerjaar van 1 t/m 6.")
        grade = str(grade)
        period = next((p for p in PERIODS if p.casefold() == raw_period.casefold()), raw_period)
        if match := re.fullmatch(r"tw\s*([1-3])", raw_period, re.IGNORECASE):
            period = f"Toetsweek {match[1]}"
        headers, question_rows, legacy = sheet_data(
            workbook, "Vragen", QUESTION_COLUMNS, legacy_question_type=True
        )
        _, property_rows, _ = sheet_data(workbook, PROPERTY_SHEET, PROPERTY_COLUMNS)
        _, taxonomy_rows, _ = sheet_data(workbook, TAXONOMY_SHEET, TAXONOMY_COLUMNS)
        properties, applicable = read_properties(property_rows, level, grade, legacy)
        taxonomies = read_taxonomies(taxonomy_rows)
        for key in properties.keys() & (taxonomies.keys() | set(QUESTION_COLUMNS)):
            fail(PROPERTY_SHEET, properties[key].row, "classificatie_id", "de ID is al in gebruik als andere kolom.")
        for key in taxonomies.keys() & set(QUESTION_COLUMNS):
            fail(TAXONOMY_SHEET, taxonomies[key].row, "taxonomie_id", "de ID is al in gebruik als vaste kolom.")
        for key in headers:
            if key not in QUESTION_COLUMNS and key not in properties and key not in taxonomies:
                fail("Vragen", 1, key, "geen gekoppelde classificatie of taxonomie gevonden.")
        if not question_rows:
            fail("Vragen", 2, "vraagnummer", "minstens één vraag is verplicht.")
        questions, numbers, used_properties, used_taxonomies = [], set(), set(), set()
        for pos, raw in question_rows:
            number = identifier(raw.get("vraagnummer"), "Vragen", pos, "vraagnummer")
            if number.casefold() in numbers:
                fail("Vragen", pos, "vraagnummer", f"dubbel vraagnummer: {number}.")
            numbers.add(number.casefold())
            points = integer(raw.get("max_punten"), 1, 1000)
            if points is None:
                fail("Vragen", pos, "max_punten", "gebruik een geheel aantal punten van 1 t/m 1000.")
            question_type = clean(raw.get("vraagtype")).casefold()
            if question_type not in {"open", "meerkeuze"}:
                fail("Vragen", pos, "vraagtype", "gebruik open of meerkeuze.")
            answer = clean(raw.get("antwoordsleutel"))
            if question_type == "meerkeuze":
                try:
                    answer = normalize_multiple_choice_response(answer)
                except ResultValidationError as error:
                    fail("Vragen", pos, "antwoordsleutel", str(error))
                if not answer:
                    fail("Vragen", pos, "antwoordsleutel", "bij meerkeuze is een antwoordletter verplicht.")
                if answer not in ascii_uppercase:
                    fail("Vragen", pos, "antwoordsleutel", "gebruik een antwoordletter van A t/m Z.")
            elif answer:
                fail("Vragen", pos, "antwoordsleutel", "laat de antwoordsleutel leeg bij een open vraag.")
            question = ImportedQuestion(
                number, clean(raw.get("opgave_nummer")), clean(raw.get("opgave_titel")),
                clean(raw.get("onderwerp")), points, answer or None,
            )
            for key in headers:
                value = clean(raw.get(key))
                if not value:
                    continue
                if key in properties:
                    if key not in applicable:
                        fail("Vragen", pos, key, "de classificatie geldt niet voor dit niveau en leerjaar.")
                    validate_property(value, key, properties[key], pos)
                    question.properties[key] = value
                    used_properties.add(key)
                elif key in taxonomies:
                    if value not in taxonomies[key].options:
                        fail("Vragen", pos, key, f"{value!r} is geen exacte waarde van {taxonomies[key].name}.")
                    question.taxonomies[key] = value
                    used_taxonomies.add(key)
            questions.append(question)
        return ExcelTest(
            title, subject, level, grade, period, row_num, questions,
            {key: properties[key] for key in headers if key in used_properties},
            {key: taxonomies[key] for key in headers if key in used_taxonomies},
            ("De oude dubbele kolomkop ‘vraagtype’ is gelezen als technisch vraagtype en aparte classificatie Vraagtype.",)
            if legacy else (),
        )
    except TestImportError:
        raise
    except (ValueError, TypeError, OSError, SyntaxError) as error:
        raise TestImportError(f"Excel-bestand niet leesbaar: {error}") from error
    finally:
        workbook.close()


def title_exists(database: SubjectDatabase, year_id: int, plan: ExcelTest, title: str) -> bool:
    rows = database.rows(
        "SELECT name, period, level, grade_year FROM tests WHERE school_year_id=?", (year_id,)
    )

    def period_key(value):
        raw = clean(value).casefold()
        match = re.fullmatch(r"(?:tw|toetsweek)\s*([1-3])", raw)
        return f"toetsweek {match[1]}" if match else raw

    return any(
        clean(row["name"]).casefold() == title.strip().casefold()
        and clean(row["level"]).casefold() == plan.level.casefold()
        and clean(row["grade_year"]) == plan.grade
        and period_key(row["period"]) == period_key(plan.period)
        for row in rows
    )


def validate_target(database: SubjectDatabase, year_id: int, plan: ExcelTest):
    """Check the target without writing. Repeat under the write lock at save time."""
    if not database.scalar("SELECT 1 FROM school_years WHERE id=?", (year_id,)):
        fail("Toets", plan.row, "leerjaar", "selecteer eerst een geldig schooljaar in het vakbestand.")
    subject = database.meta("subject_name")
    if subject.strip().casefold() != plan.subject.casefold():
        fail("Toets", plan.row, "vak", f"Excel vermeldt {plan.subject!r}, het geopende vakbestand is {subject!r}.")
    properties = defaultdict(list)
    for row in database.rows("SELECT id, name, field_type, choices_json FROM property_definitions"):
        properties[clean(row["name"]).casefold()].append(row)
    found_properties = {}
    for key, definition in plan.properties.items():
        rows = properties[definition.name.casefold()]
        if len(rows) > 1:
            fail(PROPERTY_SHEET, definition.row, "naam", "meerdere bestaande classificaties hebben deze naam.")
        if rows:
            existing = rows[0]
            compatibility = existing["field_type"] == definition.kind or (
                existing["field_type"] in OPTION_TYPES and definition.kind in OPTION_TYPES
            )
            if not compatibility:
                fail(PROPERTY_SHEET, definition.row, "type",
                     f"{definition.name!r} bestaat als {existing['field_type']!r}, niet als {definition.kind!r}.")
            try:
                options = json.loads(existing["choices_json"] or "[]")
                if not isinstance(options, list) or not all(isinstance(v, str) for v in options):
                    raise ValueError
            except ValueError:
                fail(PROPERTY_SHEET, definition.row, "waarde", "de bestaande keuzelijst is niet leesbaar.")
            found_properties[key] = (existing["id"], options)
    taxonomies = defaultdict(list)
    for row in database.rows("SELECT id, name, is_standard FROM taxonomy_definitions"):
        taxonomies[clean(row["name"]).casefold()].append(row)
    found_taxonomies = {}
    for key, definition in plan.taxonomies.items():
        rows = taxonomies[definition.name.casefold()]
        if len(rows) > 1:
            fail(TAXONOMY_SHEET, definition.row, "naam", "meerdere bestaande taxonomieën hebben deze naam.")
        if not rows:
            if definition.kind == "standard":
                fail(TAXONOMY_SHEET, definition.row, "naam", "de standaardtaxonomie ontbreekt in het vakbestand.")
            continue
        existing = rows[0]
        if bool(existing["is_standard"]) != (definition.kind == "standard"):
            fail(TAXONOMY_SHEET, definition.row, "standaard", "de bestaande taxonomie heeft een andere standaardstatus.")
        values = {row["name"]: row["id"] for row in database.rows(
            "SELECT id, name FROM taxonomy_values WHERE taxonomy_id=?", (existing["id"],)
        )}
        if definition.kind == "standard" and not set(definition.options) <= values.keys():
            fail(TAXONOMY_SHEET, definition.row, "waarde", "exacte standaardwaarden ontbreken in het vakbestand.")
        found_taxonomies[key] = (existing["id"], values)
    return found_properties, found_taxonomies


def save_excel_test(database: SubjectDatabase, year_id: int, plan: ExcelTest, *, title: str | None = None) -> int:
    title = plan.title if title is None else title.strip()
    if not title:
        fail("Toets", plan.row, "titel", "vul een nieuwe toetstitel in.")
    conn = database.connection
    if conn.in_transaction:
        raise TestImportError("Rond de lopende wijziging in het vakbestand af vóór het importeren.")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        old_properties, old_taxonomies = validate_target(database, year_id, plan)
        if title_exists(database, year_id, plan, title):
            raise DuplicateImportTitle(
                f"Toets, rij {plan.row}, kolom titel: {title!r} bestaat al in deze context."
            )
        test_id = database.insert_test(
            year_id, title, plan.period, "Proefwerk", plan.level, plan.grade
        )
        property_ids = {}
        for key, definition in plan.properties.items():
            if key in old_properties:
                property_id, existing = old_properties[key]
                combined = list(dict.fromkeys([*existing, *definition.options]))
                conn.execute(
                    "UPDATE property_definitions SET choices_json=?, is_active=1 WHERE id=?",
                    (json.dumps(combined, ensure_ascii=False) if combined else None, property_id),
                )
            else:
                property_id = conn.execute(
                    "INSERT INTO property_definitions(name, field_type, choices_json) VALUES(?, ?, ?)",
                    (definition.name, definition.kind, json.dumps(definition.options, ensure_ascii=False)
                     if definition.options else None),
                ).lastrowid
            property_ids[key] = property_id
            conn.execute("INSERT INTO test_property_selections VALUES(?, ?)", (test_id, property_id))
            conn.executemany("INSERT INTO test_property_option_selections VALUES(?, ?, ?)",
                             [(test_id, property_id, option) for option in definition.options])
        taxonomy_ids, value_ids = {}, {}
        for key, definition in plan.taxonomies.items():
            if key in old_taxonomies:
                taxonomy_id, values = old_taxonomies[key]
            else:
                taxonomy_id = conn.execute(
                    "INSERT INTO taxonomy_definitions(name, is_standard) VALUES(?, 0)", (definition.name,)
                ).lastrowid
                values = {}
            taxonomy_ids[key] = taxonomy_id
            start = database.scalar(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM taxonomy_values WHERE taxonomy_id=?", (taxonomy_id,)
            )
            for value in definition.options:
                if value not in values:
                    values[value] = conn.execute(
                        "INSERT INTO taxonomy_values(taxonomy_id, name, sort_order) VALUES(?, ?, ?)",
                        (taxonomy_id, value, start),
                    ).lastrowid
                    start += 1
            value_ids[key] = values
            conn.execute("INSERT INTO test_taxonomy_selections VALUES(?, ?)", (test_id, taxonomy_id))
        for order, question in enumerate(plan.questions):
            database.insert_matrix_question(test_id, {
                "question_number": question.number,
                "subquestion": None,
                "maximum_score": question.points,
                "short_description": question.description,
                "shared_title": question.exercise_title,
                "exercise_number": question.exercise_number or None,
                "import_order": order,
                "expected_time_minutes": None,
                "is_multiple_choice": int(question.answer is not None),
                "multiple_choice_answer": question.answer,
                "taxonomy_values": {taxonomy_ids[k]: value_ids[k][v] for k, v in question.taxonomies.items()},
                "property_values": {property_ids[k]: v for k, v in question.properties.items()},
            })
    return test_id

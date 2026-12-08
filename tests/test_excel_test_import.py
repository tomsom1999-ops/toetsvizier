import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from toetsanalyse.database import STANDARD_TAXONOMIES, SubjectDatabase
from toetsanalyse.results import test_questions as saved_questions
from toetsanalyse.excel_test_import import (
    DuplicateImportTitle, TestImportError, read_excel_test, save_excel_test, validate_target,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QPushButton
    from toetsanalyse.app import TestsPage
except ModuleNotFoundError:
    QApplication = None


def example():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Toets"
    sheet.append(["formaatversie", "titel", "vak", "niveau", "leerjaar", "periode"])
    sheet.append([1, "Proeftoets", "Natuurkunde", "vwo", 4, "TW1"])
    sheet = workbook.create_sheet("Vragen")
    sheet.append(["vraagnummer", "opgave_nummer", "opgave_titel", "onderwerp", "vraagtype", "max_punten",
                  "antwoordsleutel", "hoofdstuk", "classificatie_vraagtype", "leerdoel", "rtti", "bloom", "obit"])
    sheet.append([2, 1, "Beweging", "Basketbal", "meerkeuze", 1, "C", "Kracht"])
    sheet.append([1, 2, "Snelheid", "Fietsen", "open", 3, None, "Snelheid", "Verklaring", None, "T1"])
    sheet = workbook.create_sheet("Vraagclassificaties")
    sheet.append(["classificatie_id", "naam", "type", "niveau", "leerjaar", "volgnummer", "waarde"])
    sheet.append(["hoofdstuk", "Hoofdstuk", "keuzelijst", "vwo", 4, 2, "Kracht"])
    sheet.append(["hoofdstuk", "Hoofdstuk", "keuzelijst", "vwo", 4, 1, "Snelheid"])
    sheet.append(["hoofdstuk", "Hoofdstuk", "keuzelijst", "vwo", 5, 1, "Energie"])
    sheet.append(["hoofdstuk", "Hoofdstuk", "keuzelijst", "havo", 4, 1, "Geluid"])
    sheet.append(["classificatie_vraagtype", "Vraagtype", "keuzelijst", None, None, 1, "Verklaring"])
    sheet.append(["leerdoel", "Leerdoel", "tekst"])
    sheet = workbook.create_sheet("Taxonomieën")
    sheet.append(["taxonomie_id", "naam", "standaard", "volgnummer", "waarde"])
    for name, labels in STANDARD_TAXONOMIES.items():
        for order, label in enumerate(labels, 1):
            sheet.append([name.lower(), name, True, order, label])
    workbook.create_sheet("Instructies")["A1"] = "=1/0"  # not read
    return workbook


class ExcelTestImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "toets.xlsx"
        self.db = SubjectDatabase.create(Path(self.tmp.name) / "subject.db", "Natuurkunde", "2026-2027")
        self.addCleanup(self.db.close)
        self.year = self.db.scalar("SELECT id FROM school_years")
        self.book = example()
        self.addCleanup(self.book.close)

    def plan(self):
        self.book.save(self.path)
        return read_excel_test(self.path)

    def snapshot(self):
        return tuple(self.db.connection.iterdump())

    def test_import_saves_order_metadata_existing_options_and_active_indelingen(self):
        conn = self.db.connection
        with conn:
            old_test = self.db.insert_test(self.year, "Oud", "Periode 4", "Proefwerk", "vwo", "4")
            prop = conn.execute("INSERT INTO property_definitions(name, field_type, choices_json) VALUES(?, ?, ?)",
                                ("Hoofdstuk", "keuzelijst", json.dumps(["Oud hoofdstuk", "Kracht"]))).lastrowid
            old_q = self.db.insert_matrix_question(old_test, {
                "question_number": "1", "subquestion": None, "maximum_score": 1, "short_description": "",
                "expected_time_minutes": None, "is_multiple_choice": 0, "multiple_choice_answer": None,
                "property_values": {prop: "Oud hoofdstuk"}, "taxonomy_values": {},
            })
        rtti_id = self.db.scalar("SELECT id FROM taxonomy_definitions WHERE name='RTTI'")
        plan = self.plan()
        before = self.snapshot()
        validate_target(self.db, self.year, plan)
        self.assertEqual(self.snapshot(), before)
        ident = save_excel_test(self.db, self.year, plan)
        questions = saved_questions(self.db, ident)
        self.assertEqual([q["label"] for q in questions], ["2", "1"])
        self.assertEqual([q["multiple_choice_answer"] for q in questions], ["C", None])
        self.assertEqual([q["exercise_number"] for q in questions], ["1", "2"])
        self.assertEqual(questions[0]["shared_title"], "Beweging")
        self.assertEqual(questions[1]["short_description"], "Fietsen")
        self.assertEqual(self.db.scalar("SELECT period FROM tests WHERE id=?", (ident,)), "Toetsweek 1")
        self.assertEqual(json.loads(self.db.scalar("SELECT choices_json FROM property_definitions WHERE id=?", (prop,))),
                         ["Oud hoofdstuk", "Kracht", "Snelheid"])
        self.assertEqual(self.db.scalar("SELECT value FROM question_property_values WHERE question_id=?", (old_q,)),
                         "Oud hoofdstuk")
        self.assertEqual([r["value"] for r in self.db.rows(
            "SELECT value FROM test_property_option_selections WHERE test_id=? AND property_id=? ORDER BY rowid",
            (ident, prop))], ["Snelheid", "Kracht"])
        self.assertEqual([r["name"] for r in self.db.rows(
            "SELECT name FROM property_definitions JOIN test_property_selections ON id=property_id "
            "WHERE test_id=? ORDER BY name", (ident,))], ["Hoofdstuk", "Vraagtype"])
        self.assertEqual([r["taxonomy_id"] for r in self.db.rows(
            "SELECT taxonomy_id FROM test_taxonomy_selections WHERE test_id=?", (ident,))], [rtti_id])
        self.assertEqual(self.db.scalar(
            "SELECT name FROM taxonomy_values v JOIN question_taxonomy_values q ON v.id=q.taxonomy_value_id "
            "WHERE q.question_id=?", (questions[1]["id"],)), "T1")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM question_taxonomy_values WHERE question_id=?",
                                        (questions[0]["id"],)), 0)

    def test_import_migrates_a_version_eight_vakbestand(self):
        path = self.db.path
        with self.db.connection:
            self.db.connection.execute('ALTER TABLE matrix_questions DROP COLUMN exercise_number')
            self.db.connection.execute('ALTER TABLE matrix_questions DROP COLUMN import_order')
            self.db.connection.execute('ALTER TABLE matrix_questions ADD COLUMN TEXT')
            self.db.connection.execute('ALTER TABLE matrix_questions ADD COLUMN INTEGER')
            self.db.set_meta('schema_version', '8')
            old_test = self.db.insert_test(self.year, 'Bestaande toets', 'Periode 4', 'Proefwerk', 'vwo', '4')
        with patch('toetsanalyse.database.BACKUP_DIR', path.parent / 'backups'):
            reopened = SubjectDatabase.open(path)
        self.addCleanup(reopened.close)
        backup, = (path.parent / 'backups').glob('*-voor-update-v8-naar-v9-*.db')
        self.assertTrue(backup.is_file())

        ident = save_excel_test(reopened, self.year, self.plan())

        questions = saved_questions(reopened, ident)
        self.assertEqual([q['label'] for q in questions], ['2', '1'])
        self.assertEqual([q['exercise_number'] for q in questions], ['1', '2'])
        self.assertEqual(reopened.scalar('SELECT name FROM tests WHERE id=?', (old_test,)), 'Bestaande toets')

    def test_attachment(self):
        attachment = os.environ.get("TOETSVIZIER_IMPORT_FIXTURE")
        if not attachment:
            self.skipTest("Stel TOETSVIZIER_IMPORT_FIXTURE in voor de aangeleverde werkmap.")
        plan = read_excel_test(attachment)
        ident = save_excel_test(self.db, self.year, plan)
        rows = {q["label"]: q for q in saved_questions(self.db, ident)}
        self.assertEqual(len(rows), 18)
        self.assertEqual(sum(q["maximum_score"] for q in rows.values()), 48)
        self.assertEqual([rows[str(i)]["multiple_choice_answer"] for i in range(1, 5)], ["C", "C", "B", "A"])
        self.assertEqual([rows[str(i)]["maximum_score"] for i in (6, 17)], [3, 3])
        self.assertEqual({p.name for p in plan.properties.values()},
                         {"Vraagsoort", "Domein (examenprogramma) vwo", "Hoofdstuk_Newton vwo 4"})
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM test_property_selections WHERE test_id=?", (ident,)), 3)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM test_taxonomy_selections WHERE test_id=?", (ident,)), 0)

    def test_legacy_question_type_mapping(self):
        self.book["Vragen"]["I1"] = "vraagtype"
        self.book["Vraagclassificaties"]["A6"] = "vraagtype"
        plan = self.plan()
        self.assertTrue(plan.warnings)
        self.assertEqual(plan.questions[1].properties["classificatie_vraagtype"], "Verklaring")
        self.assertIsNone(plan.questions[1].answer)

    def test_excel_errors_have_source_coordinates_and_change_nothing(self):
        cases = [
            ("Vragen", "A3", 2, r"Vragen, rij 3, kolom vraagnummer: dubbel"),
            ("Vragen", "H2", "Energie", r"Vragen, rij 2, kolom hoofdstuk: .*geen keuzeoptie"),
            ("Vragen", "G2", None, r"Vragen, rij 2, kolom antwoordsleutel: .*verplicht"),
            ("Vragen", "G2", "A/B", r"Vragen, rij 2, kolom antwoordsleutel:"),
            ("Vragen", "G3", "A", r"Vragen, rij 3, kolom antwoordsleutel: laat"),
            ("Vragen", "F3", 0, r"Vragen, rij 3, kolom max_punten:"),
            ("Vragen", "K3", "t1", r"Vragen, rij 3, kolom rtti: .*geen exacte"),
            ("Vragen", "P1", "onbekend", r"Vragen, rij 1, kolom onbekend:"),
            ("Toets", "A2", 2, r"Toets, rij 2, kolom formaatversie:"),
            ("Vragen", "F1", "punten", r"Vragen, rij 1, kolom max_punten:"),
        ]
        for sheet, cell, value, message in cases:
            with self.subTest(sheet=sheet, cell=cell, value=value):
                original = self.book[sheet][cell].value
                before = self.snapshot()
                self.book[sheet][cell].value = value
                try:
                    with self.assertRaisesRegex(TestImportError, message):
                        self.plan()
                    self.assertEqual(self.snapshot(), before)
                finally:
                    self.book[sheet][cell].value = original

    def test_missing_sheet(self):
        del self.book["Taxonomieën"]
        with self.assertRaisesRegex(TestImportError, r"Taxonomieën, rij 1, kolom .*tabblad ontbreekt"):
            self.plan()

    def test_wrong_subject_and_existing_type_conflict_before_writes(self):
        self.book["Toets"]["C2"] = "Wiskunde"
        before = self.snapshot()
        with self.assertRaisesRegex(TestImportError, r"Toets, rij 2, kolom vak:"):
            validate_target(self.db, self.year, self.plan())
        self.assertEqual(self.snapshot(), before)
        self.book["Toets"]["C2"] = "Natuurkunde"
        self.db.execute("INSERT INTO property_definitions(name, field_type) VALUES('Hoofdstuk', 'tekst')")
        before = self.snapshot()
        with self.assertRaisesRegex(TestImportError, r"Vraagclassificaties, rij 2, kolom type:"):
            validate_target(self.db, self.year, self.plan())
        self.assertEqual(self.snapshot(), before)

    def test_duplicate_title_can_be_renamed_and_context_is_respected(self):
        plan = self.plan()
        save_excel_test(self.db, self.year, plan)
        before = self.snapshot()
        with self.assertRaises(DuplicateImportTitle):
            save_excel_test(self.db, self.year, plan, title=" PROEFTOETS ")
        self.assertEqual(self.snapshot(), before)
        save_excel_test(self.db, self.year, plan, title="Andere titel")
        self.db.add_school_year("2027-2028")
        new_year = self.db.scalar("SELECT id FROM school_years WHERE name='2027-2028'")
        save_excel_test(self.db, new_year, plan)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tests"), 3)

    def test_sql_failure_rolls_back_test_questions_new_classification_and_modified_options(self):
        self.db.execute("UPDATE property_definitions SET choices_json=? WHERE name='Vraagtype'", ('["Oud"]',))
        self.db.execute("""
            CREATE TRIGGER reject_second_imported_question BEFORE INSERT ON matrix_questions
            WHEN NEW.import_order=1 BEGIN SELECT RAISE(ABORT, 'proeffout na eerste vraag'); END
        """)
        before = self.snapshot()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "proeffout na eerste vraag"):
            save_excel_test(self.db, self.year, self.plan())
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.db.connection.in_transaction)

    @unittest.skipIf(QApplication is None, "PySide6 ontbreekt")
    def test_imported_question_can_be_edited_without_filling_a_blank_taxonomy(self):
        from toetsanalyse.question_dialogs import QuestionDialog

        app = QApplication.instance() or QApplication([])
        ident = save_excel_test(self.db, self.year, self.plan())
        row = dict(self.db.rows("SELECT * FROM matrix_questions WHERE test_id=? AND import_order=0", (ident,))[0])
        tax = self.db.scalar("SELECT id FROM taxonomy_definitions WHERE name='RTTI'")
        values = [dict(value) for value in self.db.rows(
            "SELECT id, name FROM taxonomy_values WHERE taxonomy_id=? ORDER BY sort_order", (tax,)
        )]
        with patch.object(QMessageBox, "warning") as warn:
            dialog = QuestionDialog([], [{"id": tax, "name": "RTTI", "values": values}], row)
            dialog.accept()
            warn.assert_not_called()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        self.assertIsNone(dialog.taxonomy_value(tax))
        with self.db.connection:
            self.db.save_matrix_question_classifications(row["id"], {
                "taxonomy_values": {tax: dialog.taxonomy_value(tax)}, "property_values": {},
            })
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM question_taxonomy_values WHERE question_id=?",
                                        (row["id"],)), 0)

    @unittest.skipIf(QApplication is None, "PySide6 ontbreekt")
    def test_toetsen_action_preview_cancel_confirm_and_rename(self):
        app = QApplication.instance() or QApplication([])
        self.book.save(self.path)
        page = TestsPage(self.db, None)
        self.addCleanup(page.close)
        buttons = [b for b in page.findChildren(QPushButton) if b.text() == "Toets importeren uit Excel"]
        self.assertEqual(len(buttons), 1)
        self.assertFalse(buttons[0].isEnabled())
        page.set_year(self.year)
        self.assertTrue(buttons[0].isEnabled())
        seen = []

        def accept(dialog):
            seen.append(dialog.text())
            return QMessageBox.StandardButton.Ok

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.path), "")):
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel):
                buttons[0].click()
            self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tests"), 0)
            with patch.object(QMessageBox, "exec", accept):
                buttons[0].click()
                self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tests"), 1)
                with patch.object(QInputDialog, "getText", return_value=("", False)):
                    buttons[0].click()
                self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tests"), 1)
                with patch.object(QInputDialog, "getText", return_value=("Proeftoets 2", True)):
                    buttons[0].click()
        self.assertIn("Vragen: 2", seen[0])
        self.assertIn("Totale maximumscore: 4", seen[0])
        self.assertIn("Vraagclassificaties: Hoofdstuk, Vraagtype", seen[0])
        self.assertIn("Taxonomieën: RTTI", seen[0])
        self.assertTrue(seen[1].startswith("Toets: Proeftoets 2\n"))
        self.assertEqual(page.table.currentRow() >= 0, True)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tests"), 2)
